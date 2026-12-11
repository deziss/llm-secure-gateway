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

When the reply ends with nothing usable, the request is sent once more. When
the replay is empty as well, the client gets a ``502`` that says so, instead of
a silent empty answer. ``EMPTY_REPLY_RETRY=false`` turns this off.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, AsyncIterator, Optional

import httpx

from .context_recovery_dispatch import RetryResult, _BufferedStream, _forward_headers

logger = logging.getLogger(__name__)

RESPONSE_HEADER = "X-Gateway-Empty-Retry"
REASONING_PEEK_CHARS = 2000
MAX_PEEK_BYTES = 512 * 1024
ERROR_CODE = "empty_upstream_reply"


def enabled() -> bool:
    return os.getenv("EMPTY_REPLY_RETRY", "true").strip().lower() not in ("0", "false", "no", "off")


def applies(path: str, body: Any, status: int) -> bool:
    return (enabled() and status == 200 and isinstance(body, dict) and bool(body.get("messages"))
            and "chat/completions" in (path or "") and body.get("n", 1) in (1, None))


def _has_text(v: Any) -> bool:
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, list):  # content parts
        return any(_has_text(p.get("text") if isinstance(p, dict) else p) for p in v)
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
        if _has_text(msg.get("content")) or msg.get("tool_calls") or msg.get("function_call"):
            return False
    return True


class _Peek:
    """Tracks SSE deltas until something usable appears."""

    def __init__(self) -> None:
        self.buf = b""
        self.pending = b""
        self.usable = False
        self.reasoning = 0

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
                if _has_text(d.get("content")) or d.get("tool_calls") or d.get("function_call"):
                    self.usable = True
                    return
                for k in ("reasoning_content", "reasoning"):
                    if isinstance(d.get(k), str):
                        self.reasoning += len(d[k])

    @property
    def release(self) -> bool:
        return (self.usable or self.reasoning > REASONING_PEEK_CHARS
                or len(self.buf) > MAX_PEEK_BYTES)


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


async def inspect(r: httpx.Response, streaming: bool) -> tuple[bool, httpx.Response]:
    """``(empty, response_to_stream)``. The returned response is always iterable."""
    if r.headers.get("content-encoding", "identity").lower() not in ("", "identity"):
        return False, r
    if not streaming:
        content = await r.aread()
        try:
            empty = message_is_empty(json.loads(content))
        except ValueError:
            empty = False
        rebuilt = httpx.Response(status_code=r.status_code, headers=dict(r.headers),
                                 stream=_BufferedStream(content), request=_request_of(r))
        return empty, rebuilt

    peek = _Peek()
    it = r.aiter_raw()
    ended = True
    async for chunk in it:
        peek.feed(chunk)
        if peek.release:
            ended = False
            break
    if ended:
        await r.aclose()
        rebuilt = httpx.Response(status_code=r.status_code, headers=dict(r.headers),
                                 stream=_BufferedStream(peek.buf), request=_request_of(r))
        return not peek.usable, rebuilt
    rebuilt = httpx.Response(status_code=r.status_code, headers=dict(r.headers),
                             stream=_PrefixStream(peek.buf, it, r), request=_request_of(r))
    return False, rebuilt


def _error_response(model: Optional[str]) -> httpx.Response:
    msg = (f"The model '{model or 'unknown'}' returned an empty reply (no text and no tool calls) "
           "twice. This usually means its tool-call or reasoning parser dropped the output. "
           "Try again, shorten the conversation, or use another model.")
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
        empty, r = await inspect(r, streaming)
    except Exception as exc:  # noqa: BLE001 - never break a working reply
        logger.debug("Empty-reply check skipped for '%s': %s", model, exc)
        return None
    if not empty:
        return RetryResult(response=r, used_url=used_url, client=client)

    server = getattr(backend, "name", None)
    logger.warning("Model '%s' on '%s' returned an empty reply; replaying once", model, server)
    content = json.dumps(body).encode("utf-8")
    from ..proxy_helpers import try_backend_with_fallback

    try:
        r2, used2, client2 = await try_backend_with_fallback(
            backend, path, "POST", _forward_headers(headers, content), None, content,
            enable_retry=False,
        )
    except Exception as exc:  # noqa: BLE001 - keep serving what we have
        logger.warning("Empty-reply retry failed for model '%s': %s", model, exc)
        return RetryResult(response=_error_response(model), used_url=used_url, client=client,
                           headers={RESPONSE_HEADER: "failed"}, recovered=True)
    if r2.status_code != 200:
        return RetryResult(response=r2, used_url=used2, client=client2,
                           headers={RESPONSE_HEADER: "1"}, recovered=True)
    try:
        empty2, r2 = await inspect(r2, streaming)
    except Exception:  # noqa: BLE001
        empty2 = False
    if empty2:
        logger.warning("Model '%s' on '%s' returned an empty reply twice", model, server)
        await r2.aclose()
        return RetryResult(response=_error_response(model), used_url=used2, client=client2,
                           headers={RESPONSE_HEADER: "empty"}, recovered=True)
    return RetryResult(response=r2, used_url=used2, client=client2,
                       headers={RESPONSE_HEADER: "1"}, recovered=True)
