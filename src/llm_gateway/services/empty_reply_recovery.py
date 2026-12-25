"""Empty-reply recovery: replay once when the model answered with nothing.

Self-hosted models (vLLM, SGLang) sometimes return ``200`` with no text and no
tool calls: the tool-call parser swallowed a malformed call, or the whole
answer went into ``reasoning_content``. Coding agents then fail with "the
model returned an empty response" (VS Code Copilot shows a 422).

For OpenAI-style chat completions the gateway reads the start of the reply:

* non-streaming: the JSON body;
* streaming: SSE events are held back until the first text or tool-call delta
  arrives, then everything is released and streamed as usual. Reasoning deltas
  are held too, but only up to ``REASONING_PEEK_CHARS``; past that the stream
  is released and no longer checked, so thinking models are not delayed.

When the reply ends with nothing usable, the request is sent once more, built
to avoid the usual causes of a repeat:

* non-streaming, so vLLM uses its whole-reply tool parser, which returns the
  raw text when a call does not parse (the streaming parser drops it);
* a fresh vLLM ``cache_salt``, so a bad prefix-cache entry is not reused;
* a temperature of at least ``REPLAY_MIN_TEMPERATURE``, so a greedy decode
  that ended at once is not repeated token for token.

Tool calls the model wrote as text (Qwen3-Coder ``<function=...>`` XML or
Hermes ``<tool_call>{json}</tool_call>``) are turned into real ``tool_calls``.
When the replay is still empty but the model wrote reasoning, that reasoning is
served as the answer. Otherwise the client gets a ``502`` naming what came back
(finish reason, tokens). A streaming client gets the replay as SSE.
``EMPTY_REPLY_RETRY=false`` turns this off.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from typing import Any, AsyncIterator, Optional

import httpx

from ..observability.internal_llm import record_internal_llm_call
from .context_recovery_dispatch import RetryResult, _BufferedStream, _forward_headers

logger = logging.getLogger(__name__)

RESPONSE_HEADER = "X-Gateway-Empty-Retry"
REASONING_PEEK_CHARS = 2000
MAX_PEEK_BYTES = 512 * 1024
ERROR_CODE = "empty_upstream_reply"
REPLAY_MIN_TEMPERATURE = 0.6
MAX_REASONING_KEEP = 64 * 1024
# A streaming reply is judged in the request handler for at most HOLD_S; past that the
# response starts (headers sent) and the check continues inside the body, sending SSE
# comment lines every KEEPALIVE_S so the client and proxies see the stream is alive.
# After PEEK_MAX_S with nothing usable the held bytes are released unchecked.
KEEPALIVE_BYTES = b": gateway-keepalive\n\n"
REPLAY_MIN_MAX_TOKENS = 2048


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.getenv(name, "") or default)
        return v if v > 0 else default
    except ValueError:
        return default


def hold_seconds() -> float:
    return _env_float("EMPTY_REPLY_HOLD_S", 2.0)


def keepalive_seconds() -> float:
    return _env_float("EMPTY_REPLY_KEEPALIVE_S", 5.0)


def peek_max_seconds() -> float:
    return _env_float("EMPTY_REPLY_PEEK_MAX_S", 90.0)


def enabled() -> bool:
    return os.getenv("EMPTY_REPLY_RETRY", "true").strip().lower() not in ("0", "false", "no", "off")


def applies(path: str, body: Any, status: int) -> bool:
    return (enabled() and status == 200 and isinstance(body, dict) and bool(body.get("messages"))
            and "chat/completions" in (path or "") and body.get("n", 1) in (1, None))


_THINK_COMPLETE_RE = re.compile(r"<think>.*?</think>", re.S | re.I)
_THINK_OPEN_RE = re.compile(r"<think>.*", re.S | re.I)


def _visible_outside_think(text: str) -> str:
    stripped = _THINK_COMPLETE_RE.sub("", text)
    stripped = _THINK_OPEN_RE.sub("", stripped)
    return stripped.strip()


def _extract_think_only(text: str) -> str:
    parts = [m.group(0)[7:-8] for m in _THINK_COMPLETE_RE.finditer(text)]
    remainder = _THINK_COMPLETE_RE.sub("", text)
    if "<think>" in remainder.lower():
        idx = remainder.lower().find("<think>")
        parts.append(remainder[idx + 7:])
    return "".join(parts)


def _has_text(v: Any, *, ignore_think_only: bool = False) -> bool:
    if isinstance(v, str):
        if ignore_think_only and "<think>" in v.lower():
            return bool(_visible_outside_think(v))
        return bool(v.strip())
    if isinstance(v, list):  # content parts
        return any(
            _has_text(p.get("text") if isinstance(p, dict) else p, ignore_think_only=ignore_think_only)
            for p in v
        )
    return False


def message_is_empty(data: Any) -> bool:
    """True for a chat completion whose choices carry no text and no tool call."""
    if not isinstance(data, dict) or "error" in data:
        return False
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    for ch in choices:
        msg = (ch or {}).get("message") or {}
        if _has_text(msg.get("content"), ignore_think_only=True) or msg.get("tool_calls") or msg.get("function_call"):
            return False
    return True


class _Peek:
    """Tracks SSE deltas until something usable appears."""

    def __init__(self) -> None:
        self.buf = b""
        self.pending = b""
        self.usable = False
        self.reasoning = 0
        self._in_think = False
        self._think_buf = ""

    def _feed_content(self, text: Any) -> None:
        if not isinstance(text, str) or not text:
            return
        if "<" not in text and not self._in_think:
            if text.strip():
                self.usable = True
            return
        self._think_buf += text
        while self._think_buf and not self.usable:
            lower = self._think_buf.lower()
            if not self._in_think:
                idx = lower.find("<think>")
                if idx == -1:
                    # Wait only if a partial "<think>" prefix sits at the tail.
                    tail = lower.lstrip()
                    if tail and "<think>".startswith(tail):
                        break
                    if self._think_buf.strip():
                        self.usable = True
                    self._think_buf = ""
                    break
                before = self._think_buf[:idx]
                if before.strip():
                    self.usable = True
                    self._think_buf = ""
                    break
                self._in_think = True
                self._think_buf = self._think_buf[idx + 7:]
            else:
                idx = lower.find("</think>")
                if idx == -1:
                    safe = max(0, len(self._think_buf) - 8)
                    if safe > 0:
                        self.reasoning += safe
                        self._think_buf = self._think_buf[safe:]
                    break
                self.reasoning += idx
                self._in_think = False
                self._think_buf = self._think_buf[idx + 8:]

    def feed(self, chunk: bytes) -> None:
        self.buf += chunk
        self.pending += chunk
        while b"\n" in self.pending and not self.usable:
            line, self.pending = self.pending.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                ev = json.loads(payload)
            except ValueError:
                self.usable = True  # not ours to judge; pass it on
                return
            if not isinstance(ev, dict) or "error" in ev:
                self.usable = True
                return
            for ch in ev.get("choices") or []:
                d = (ch or {}).get("delta") or {}
                if d.get("tool_calls") or d.get("function_call"):
                    self.usable = True
                    return
                if "content" in d:
                    self._feed_content(d.get("content"))
                    if self.usable:
                        return
                for k in ("reasoning_content", "reasoning"):
                    if isinstance(d.get(k), str):
                        self.reasoning += len(d[k])

    @property
    def release(self) -> bool:
        return (self.usable or self.reasoning > REASONING_PEEK_CHARS
                or len(self.buf) > MAX_PEEK_BYTES)


class _Empty:
    """What an empty reply did carry: finish reason, token count, reasoning."""

    def __init__(self) -> None:
        self.finish_reason: Optional[str] = None
        self.completion_tokens: Optional[int] = None
        self.reasoning_tokens: Optional[int] = None
        self.reasoning = ""
        self.id: Optional[str] = None
        self.created: Optional[int] = None
        self.model: Optional[str] = None

    def _meta(self, ev: dict) -> None:
        self.id = self.id or ev.get("id")
        self.created = self.created or ev.get("created")
        self.model = self.model or ev.get("model")
        usage = ev.get("usage")
        if isinstance(usage, dict):
            if isinstance(usage.get("completion_tokens"), int):
                self.completion_tokens = usage["completion_tokens"]
            details = usage.get("completion_tokens_details")
            rt = details.get("reasoning_tokens") if isinstance(details, dict) else usage.get("reasoning_tokens")
            if isinstance(rt, int):
                self.reasoning_tokens = rt

    def _reason(self, text: Any) -> None:
        if isinstance(text, str) and len(self.reasoning) < MAX_REASONING_KEEP:
            self.reasoning += text

    @classmethod
    def from_json(cls, data: Any) -> "_Empty":
        info = cls()
        if isinstance(data, dict):
            info._meta(data)
            for ch in data.get("choices") or []:
                ch = ch or {}
                info.finish_reason = ch.get("finish_reason") or info.finish_reason
                msg = ch.get("message") or {}
                for k in ("reasoning_content", "reasoning"):
                    info._reason(msg.get(k))
                raw_c = msg.get("content")
                if isinstance(raw_c, str) and "<think>" in raw_c.lower() and not _visible_outside_think(raw_c):
                    info._reason(_extract_think_only(raw_c))
        return info

    @classmethod
    def from_sse(cls, raw: bytes) -> "_Empty":
        info = cls()
        raw_content_parts: list[str] = []
        for line in raw.split(b"\n"):
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            info._meta(ev)
            for ch in ev.get("choices") or []:
                ch = ch or {}
                info.finish_reason = ch.get("finish_reason") or info.finish_reason
                d = ch.get("delta") or {}
                for k in ("reasoning_content", "reasoning"):
                    info._reason(d.get(k))
                if isinstance(d.get("content"), str):
                    raw_content_parts.append(d["content"])
        joined_content = "".join(raw_content_parts)
        if joined_content and "<think>" in joined_content.lower() and not _visible_outside_think(joined_content):
            info._reason(_extract_think_only(joined_content))
        return info

    def describe(self) -> str:
        rt = f", reasoning_tokens={self.reasoning_tokens}" if self.reasoning_tokens is not None else ""
        return (f"finish_reason={self.finish_reason or 'none'}, "
                f"completion_tokens={self.completion_tokens if self.completion_tokens is not None else 'unknown'}"
                f"{rt}, reasoning_chars={len(self.reasoning)}")

    @property
    def truncated_in_reasoning(self) -> bool:
        """True when the model exhausted ``max_tokens`` inside reasoning rather than failing."""
        return self.finish_reason == "length" and bool((self.reasoning or "").strip())


class _PrefixStream(httpx.AsyncByteStream):
    """Held-back bytes first, then the rest of the upstream stream."""

    def __init__(self, prefix: bytes, rest: AsyncIterator[bytes], upstream: httpx.Response):
        self._prefix, self._rest, self._upstream = prefix, rest, upstream

    async def __aiter__(self):
        if self._prefix:
            yield self._prefix
        async for chunk in self._rest:
            yield chunk

    async def aclose(self) -> None:
        await self._upstream.aclose()


def _request_of(r: httpx.Response):
    try:
        return r.request
    except RuntimeError:
        return None


async def _inspect(r: httpx.Response, streaming: bool):
    """``(empty, response_to_stream, info)``; ``info`` is set only when empty."""
    if r.headers.get("content-encoding", "identity").lower() not in ("", "identity"):
        return False, r, None
    if not streaming:
        content = await r.aread()
        try:
            data = json.loads(content)
            empty = message_is_empty(data)
        except ValueError:
            data, empty = None, False
        rebuilt = httpx.Response(status_code=r.status_code, headers=dict(r.headers),
                                 stream=_BufferedStream(content), request=_request_of(r))
        return empty, rebuilt, (_Empty.from_json(data) if empty else None)

    peek = _Peek()
    it = r.aiter_raw().__aiter__()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + hold_seconds()
    ended = True
    while True:
        task = asyncio.ensure_future(it.__anext__())
        done, _ = await asyncio.wait({task}, timeout=max(deadline - loop.time(), 0.0))
        if not done:
            return False, _Pending(r, it, peek, task, loop.time()), None
        try:
            chunk = task.result()
        except StopAsyncIteration:
            break
        peek.feed(chunk)
        if peek.release:
            ended = False
            break
    if ended:
        await r.aclose()
        rebuilt = httpx.Response(status_code=r.status_code, headers=dict(r.headers),
                                 stream=_BufferedStream(peek.buf), request=_request_of(r))
        empty = not peek.usable
        return empty, rebuilt, (_Empty.from_sse(peek.buf) if empty else None)
    rebuilt = httpx.Response(status_code=r.status_code, headers=dict(r.headers),
                             stream=_PrefixStream(peek.buf, it, r), request=_request_of(r))
    return False, rebuilt, None


class _Pending:
    """A streaming reply still undecided when the hold time ran out."""

    def __init__(self, upstream: httpx.Response, it, peek: _Peek, task, started: float):
        self.upstream, self.it, self.peek, self.task, self.started = upstream, it, peek, task, started

    def response(self, **replay_kw) -> httpx.Response:
        hdrs = {k: v for k, v in self.upstream.headers.items()
                if k.lower() not in ("content-length", "content-encoding")}
        return httpx.Response(self.upstream.status_code, headers=hdrs,
                              stream=_GuardedStream(self, replay_kw),
                              request=_request_of(self.upstream))


def _sse_error(resp_body: bytes, status: int) -> bytes:
    try:
        err = json.loads(resp_body).get("error")
    except Exception:  # noqa: BLE001
        err = None
    if not isinstance(err, dict):
        err = {"message": f"Upstream answered HTTP {status} on the empty-reply replay.",
               "type": "upstream_error", "code": ERROR_CODE}
    return _sse_event({"error": err}) + b"data: [DONE]\n\n"


class _GuardedStream(httpx.AsyncByteStream):
    """Keeps judging an undecided stream after the response has started.

    Sends SSE comment keep-alives while it waits, releases the held bytes as soon as
    something usable arrives (or after ``PEEK_MAX_S``), and replays once if the stream
    ends empty, still sending keep-alives during the replay.
    """

    def __init__(self, pending: _Pending, replay_kw: dict):
        self.p, self.kw = pending, replay_kw
        self._replay_task: Optional[asyncio.Task] = None

    async def _wait(self, task, timeout: float):
        done, _ = await asyncio.wait({task}, timeout=max(timeout, 0.0))
        return bool(done)

    async def __aiter__(self):
        p = self.p
        loop = asyncio.get_running_loop()
        keep = keepalive_seconds()
        give_up = p.started - hold_seconds() + peek_max_seconds()
        task = p.task
        while True:
            if not await self._wait(task, min(keep, give_up - loop.time())):
                if loop.time() >= give_up:
                    logger.info("Empty-reply check released an undecided stream for '%s' after %.0f s",
                                self.kw.get("model"), peek_max_seconds())
                    yield p.peek.buf
                    try:
                        yield await task
                    except StopAsyncIteration:
                        return
                    async for chunk in p.it:
                        yield chunk
                    return
                yield KEEPALIVE_BYTES
                continue
            try:
                chunk = task.result()
            except StopAsyncIteration:
                break
            p.peek.feed(chunk)
            if p.peek.release:
                yield p.peek.buf
                async for chunk in p.it:
                    yield chunk
                return
            task = asyncio.ensure_future(p.it.__anext__())

        await p.upstream.aclose()
        if p.peek.usable:
            yield p.peek.buf
            return
        first = _Empty.from_sse(p.peek.buf)
        if first.truncated_in_reasoning:
            logger.info("Model '%s' hit finish_reason=length inside reasoning; passing stream through without replay",
                        self.kw.get("model"))
            yield p.peek.buf
            return
        self._replay_task = asyncio.ensure_future(_replay(first, streaming=True, **self.kw))
        while not await self._wait(self._replay_task, keep):
            yield KEEPALIVE_BYTES
        res = self._replay_task.result()
        r2 = res.response
        raw = b"".join([c async for c in r2.aiter_raw()])
        await r2.aclose()
        if r2.status_code != 200:
            yield _sse_error(raw, r2.status_code)
            return
        yield raw

    async def aclose(self) -> None:
        for t in (self.p.task, self._replay_task):
            if t is not None and not t.done():
                t.cancel()
        await self.p.upstream.aclose()


async def inspect(r: httpx.Response, streaming: bool) -> tuple[bool, httpx.Response]:
    """``(empty, response_to_stream)``. The returned response is always iterable."""
    empty, rebuilt, _ = await _inspect(r, streaming)
    return empty, rebuilt


# --- Tool calls written as text ------------------------------------------------

_TOOL_BLOCK = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.S)
_XML_FUNC = re.compile(r"<function=([^>\s]+)>\s*(.*?)\s*(?:</function>|$)", re.S)
_XML_PARAM = re.compile(r"<parameter=([^>\s]+)>\n?(.*?)\n?</parameter>", re.S)


def _tool_schemas(body: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for t in body.get("tools") or []:
        fn = (t or {}).get("function") or {}
        if isinstance(fn.get("name"), str):
            out[fn["name"]] = ((fn.get("parameters") or {}).get("properties") or {})
    return out


def _param_value(raw: str, schema: dict) -> Any:
    if (schema or {}).get("type") == "string":
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def extract_text_tool_calls(text: str, body: dict) -> tuple[list[dict], str]:
    """Tool calls written as text in ``text``, plus the text left around them.

    Only calls to tools the request offered are taken; anything else leaves
    ``text`` untouched (returns ``[]``).
    """
    if not isinstance(text, str) or ("<tool_call>" not in text and "<function=" not in text):
        return [], text
    schemas = _tool_schemas(body)
    if not schemas:
        return [], text
    calls: list[dict] = []
    blocks = [m.group(1) for m in _TOOL_BLOCK.finditer(text)] or [text]
    for block in blocks:
        funcs = list(_XML_FUNC.finditer(block))
        if funcs:
            for f in funcs:
                name = f.group(1)
                if name not in schemas:
                    return [], text
                args = {k: _param_value(v, schemas[name].get(k, {}))
                        for k, v in _XML_PARAM.findall(f.group(2))}
                calls.append({"name": name, "arguments": args})
            continue
        try:
            obj = json.loads(block)
        except ValueError:
            return [], text
        if not isinstance(obj, dict) or obj.get("name") not in schemas:
            return [], text
        args = obj.get("arguments", obj.get("parameters", {}))
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return [], text
        calls.append({"name": obj["name"], "arguments": args})
    if not calls:
        return [], text
    rest = _TOOL_BLOCK.sub("", text) if "<tool_call>" in text else ""
    tool_calls = [{"id": "call_" + secrets.token_hex(12), "type": "function",
                   "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                  for c in calls]
    return tool_calls, rest.strip()


def _fix_message(data: dict, body: dict) -> bool:
    """Turn text tool calls in a completion into ``tool_calls``. True when changed."""
    changed = False
    for ch in data.get("choices") or []:
        msg = (ch or {}).get("message") or {}
        if msg.get("tool_calls"):
            continue
        calls, rest = extract_text_tool_calls(msg.get("content"), body)
        if calls:
            msg["tool_calls"], msg["content"] = calls, (rest or None)
            ch["finish_reason"] = "tool_calls"
            changed = True
    return changed


# --- Replay -----------------------------------------------------------------------

def replay_body(body: dict, backend, first: "Optional[_Empty]" = None) -> dict:
    """The request sent on replay: non-streaming, fresh cache salt, some temperature.

    When the first attempt reported how many tokens it generated, the replay's token
    budget is capped near that (at least ``REPLAY_MIN_MAX_TOKENS``), so a model that
    rambles on the second try cannot double the wait.
    """
    rb = dict(body)
    n = getattr(first, "completion_tokens", None)
    if isinstance(n, int) and n > 0:
        cap = max(REPLAY_MIN_MAX_TOKENS, 2 * n)
        key = "max_completion_tokens" if "max_completion_tokens" in rb else "max_tokens"
        cur = rb.get(key)
        rb[key] = min(cur, cap) if isinstance(cur, int) and cur > 0 else cap
    rb["stream"] = False
    rb.pop("stream_options", None)
    btype = getattr(getattr(backend, "backend_type", None), "value", getattr(backend, "backend_type", None))
    if str(btype or "").lower() == "vllm":
        rb["cache_salt"] = secrets.token_hex(16)
        if (
            first is not None
            and (bool((first.reasoning or "").strip()) or (first.reasoning_tokens or 0) > 0)
            and "chat_template_kwargs" not in rb
        ):
            rb["chat_template_kwargs"] = {"enable_thinking": False}
    t = rb.get("temperature")
    if not isinstance(t, (int, float)) or t < REPLAY_MIN_TEMPERATURE:
        rb["temperature"] = REPLAY_MIN_TEMPERATURE
    return rb


def _sse_event(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj, separators=(",", ":")).encode() + b"\n\n"


def completion_to_sse(data: dict, body: dict) -> bytes:
    """A whole chat completion as the SSE stream a streaming client expects."""
    base = {"id": data.get("id") or "chatcmpl-" + secrets.token_hex(12),
            "object": "chat.completion.chunk",
            "created": data.get("created") or int(time.time()),
            "model": data.get("model") or body.get("model")}
    out = []
    for ch in data.get("choices") or []:
        idx = ch.get("index", 0)
        msg = ch.get("message") or {}
        out.append(_sse_event({**base, "choices": [{"index": idx, "delta": {"role": "assistant"},
                                                     "finish_reason": None}]}))
        for k in ("reasoning_content", "reasoning"):
            if isinstance(msg.get(k), str) and msg[k]:
                out.append(_sse_event({**base, "choices": [{"index": idx, "delta": {k: msg[k]},
                                                             "finish_reason": None}]}))
                break
        if _has_text(msg.get("content")):
            out.append(_sse_event({**base, "choices": [{"index": idx, "delta": {"content": msg["content"]},
                                                         "finish_reason": None}]}))
        for i, tc in enumerate(msg.get("tool_calls") or []):
            out.append(_sse_event({**base, "choices": [{"index": idx, "delta": {"tool_calls": [
                {"index": i, **tc}]}, "finish_reason": None}]}))
        out.append(_sse_event({**base, "choices": [{"index": idx, "delta": {},
                                                     "finish_reason": ch.get("finish_reason") or "stop"}]}))
    if (body.get("stream_options") or {}).get("include_usage") and data.get("usage"):
        out.append(_sse_event({**base, "choices": [], "usage": data["usage"]}))
    out.append(b"data: [DONE]\n\n")
    return b"".join(out)


def _serve(data: dict, body: dict, streaming: bool, request) -> httpx.Response:
    if streaming:
        return httpx.Response(200, headers={"content-type": "text/event-stream",
                                            "cache-control": "no-cache"},
                              stream=_BufferedStream(completion_to_sse(data, body)), request=request)
    return httpx.Response(200, headers={"content-type": "application/json"},
                          stream=_BufferedStream(json.dumps(data).encode()), request=request)


def _from_reasoning(info: _Empty, body: dict) -> Optional[dict]:
    """A completion built from reasoning the model wrote instead of an answer."""
    text = (info.reasoning or "").strip()
    if not text or info.finish_reason == "length":
        return None
    calls, rest = extract_text_tool_calls(text, body)
    msg: dict = {"role": "assistant", "content": (rest or None) if calls else text}
    if calls:
        msg["tool_calls"] = calls
    return {"id": info.id, "object": "chat.completion", "created": info.created,
            "model": info.model or body.get("model"),
            "choices": [{"index": 0, "message": msg,
                         "finish_reason": "tool_calls" if calls else "stop"}]}


def _error_response(model: Optional[str], first: Optional[_Empty] = None,
                    second: Optional[_Empty] = None) -> httpx.Response:
    seen = "; ".join(f"attempt {n}: {i.describe()}" for n, i in ((1, first), (2, second)) if i)
    hint = (" If using a thinking/reasoning model, raise max_tokens above the thinking budget or disable thinking."
            if any(getattr(i, "finish_reason", None) == "length" for i in (first, second) if i) else "")
    msg = (f"The model '{model or 'unknown'}' returned an empty reply (no text and no tool calls) "
           "twice. This usually means its tool-call or reasoning parser dropped the output. "
           "Try again, shorten the conversation, or use another model."
           + hint
           + (f" Upstream sent: {seen}." if seen else ""))
    content = json.dumps({"error": {"message": msg, "type": "upstream_error",
                                    "code": ERROR_CODE}}).encode()
    return httpx.Response(status_code=502, headers={"content-type": "application/json"},
                          stream=_BufferedStream(content))


async def retry_if_empty(*, client, r: httpx.Response, used_url: str = "", body=None,
                         path: str, model: Optional[str], backend, headers: dict):
    """Same contract as ``context_recovery_dispatch.retry_with_compressed_body``."""
    if not applies(path, body, r.status_code):
        return None
    streaming = bool(body.get("stream"))
    try:
        empty, r, first = await _inspect(r, streaming)
    except Exception as exc:  # noqa: BLE001 - never break a working reply
        logger.debug("Empty-reply check skipped for '%s': %s", model, exc)
        return None
    if isinstance(r, _Pending):
        # Undecided after HOLD_S: start the response now and keep judging inside it.
        return RetryResult(response=r.response(client=client, used_url=used_url, body=body,
                                               path=path, model=model, backend=backend,
                                               headers=headers),
                           used_url=used_url, client=client)
    if not empty:
        return RetryResult(response=r, used_url=used_url, client=client)
    if first is not None and first.truncated_in_reasoning:
        # Caller's max_tokens ran out inside thinking: pass the valid upstream 200
        # (finish_reason=length + reasoning_content) straight back without wasting a replay.
        logger.info("Model '%s' hit finish_reason=length inside reasoning; skipping replay", model)
        return RetryResult(response=r, used_url=used_url, client=client,
                           headers={RESPONSE_HEADER: "truncated-reasoning"})
    return await _replay(first, client=client, used_url=used_url, body=body, path=path,
                         model=model, backend=backend, headers=headers, streaming=streaming)


async def _replay(first: Optional[_Empty], *, client, used_url: str, body: dict, path: str,
                  model: Optional[str], backend, headers: dict, streaming: bool) -> RetryResult:
    server = getattr(backend, "name", None)
    logger.warning("Model '%s' on '%s' returned an empty reply (%s); replaying once",
                   model, server, first.describe() if first else "no detail")
    rb = replay_body(body, backend, first)
    content = json.dumps(rb).encode("utf-8")
    from ..proxy_helpers import try_backend_with_fallback

    t0 = time.perf_counter()
    try:
        r2, used2, client2 = await try_backend_with_fallback(
            backend, path, "POST", _forward_headers(headers, content), None, content,
            enable_retry=False,
        )
    except Exception as exc:  # noqa: BLE001 - keep serving what we have
        record_internal_llm_call(
            component="empty_reply_recovery", model=model or "unknown", server=server,
            duration_ms=(time.perf_counter() - t0) * 1000.0, error_type=type(exc).__name__)
        logger.warning("Empty-reply retry failed for model '%s': %s", model, exc)
        salvaged = _from_reasoning(first, body) if first else None
        if salvaged:
            return RetryResult(response=_serve(salvaged, body, streaming, None), used_url=used_url,
                               client=client, headers={RESPONSE_HEADER: "salvaged"}, recovered=True)
        return RetryResult(response=_error_response(model, first), used_url=used_url, client=client,
                           headers={RESPONSE_HEADER: "failed"}, recovered=True)
    if r2.status_code != 200:
        return RetryResult(response=r2, used_url=used2, client=client2,
                           headers={RESPONSE_HEADER: "1"}, recovered=True)
    raw = b""
    try:
        raw = await r2.aread()
        data = json.loads(raw)
    except Exception:  # noqa: BLE001 - not JSON: pass it on as it came
        data = None
    finally:
        await r2.aclose()
    record_internal_llm_call(
        component="empty_reply_recovery", model=model or "unknown", server=server,
        status_code=r2.status_code, response=data if isinstance(data, dict) else None,
        duration_ms=(time.perf_counter() - t0) * 1000.0)
    if not isinstance(data, dict):  # not a completion we can read: pass it on as it came
        passed = httpx.Response(200, headers={k: v for k, v in r2.headers.items()
                                              if k.lower() not in ("content-length", "content-encoding")},
                                stream=_BufferedStream(raw or b""), request=_request_of(r2))
        return RetryResult(response=passed, used_url=used2, client=client2,
                           headers={RESPONSE_HEADER: "1"}, recovered=True)

    fixed = _fix_message(data, body)
    if not message_is_empty(data):
        if fixed:
            logger.warning("Model '%s' on '%s' wrote its tool call as text; converted", model, server)
        return RetryResult(response=_serve(data, body, streaming, _request_of(r2)), used_url=used2,
                           client=client2, headers={RESPONSE_HEADER: "1"}, recovered=True)

    second = _Empty.from_json(data)
    salvaged = _from_reasoning(second, body) or (_from_reasoning(first, body) if first else None)
    if salvaged:
        logger.warning("Model '%s' on '%s' answered only in reasoning; served it as the reply",
                       model, server)
        return RetryResult(response=_serve(salvaged, body, streaming, _request_of(r2)),
                           used_url=used2, client=client2,
                           headers={RESPONSE_HEADER: "salvaged"}, recovered=True)
    logger.warning("Model '%s' on '%s' returned an empty reply twice (%s)", model, server,
                   second.describe())
    return RetryResult(response=_error_response(model, first, second), used_url=used2, client=client2,
                       headers={RESPONSE_HEADER: "empty"}, recovered=True)
