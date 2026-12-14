"""Tool-call loop circuit breaker.

Coding agents on weaker models sometimes repeat one tool call with the same
arguments for many minutes: "Find files matching **/governor.rs" forty times, or
"Read Terminal" on the same shell id until the client gives up. Every repeat is a
full round trip with a growing prompt, so the loop burns tokens and GPU time and
never ends by itself.

The gateway sees the whole conversation on every request, so it can notice the
loop without help from the client. On each chat request that continues an agent
loop (the last message is a tool result), it looks at the tool calls made since
the last human message:

* every call is fingerprinted by tool name + canonical JSON arguments, and its
  result by a hash of the result text;
* for the newest call(s) it counts earlier identical calls in a sliding window.
  A repeat that got the same result counts 1; a repeat whose result changed
  (polling a running command) counts 1/2, so polling is given twice the room;
* at ``warn_at`` the gateway appends a short note to the last tool result telling
  the model it is repeating itself and what to do instead;
* at ``break_at`` the gateway does not call the model. It answers with a final
  assistant message (no tool calls, ``finish_reason: stop``) that says why the
  run was stopped, so the agent ends the step instead of spinning.

This follows the escalation most agent runtimes use (warn, then block), with
thresholds close to OpenRouter's doom-loop detection (block on the 3rd identical
call) but more forgiving, because the gateway cannot tell an idempotent call
from one the client legitimately retries.

Settings (Settings → Routing, or the ``LOOP_GUARD_*`` environment variables):
``LOOP_GUARD_ENABLED`` (default on), ``LOOP_GUARD_WARN_AT`` (3),
``LOOP_GUARD_BREAK_AT`` (6), ``LOOP_GUARD_WINDOW`` (20 tool calls).
A client can opt out per request with ``X-Gateway-Loop-Guard: off``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

HEADER = "X-Gateway-Loop-Guard"
NOTE_PREFIX = "[gateway loop guard]"

DEFAULT_WARN_AT = 3
DEFAULT_BREAK_AT = 6
DEFAULT_WINDOW = 20


@dataclass(frozen=True)
class LoopConfig:
    enabled: bool = True
    warn_at: int = DEFAULT_WARN_AT
    break_at: int = DEFAULT_BREAK_AT
    window: int = DEFAULT_WINDOW


@dataclass
class Step:
    name: str
    call_fp: str
    result_fp: Optional[str]
    args_preview: str


@dataclass
class Verdict:
    action: str = "none"  # none | warn | break
    tool: str = ""
    args_preview: str = ""
    repeats: float = 0.0
    same_result: bool = True
    headers: dict = field(default_factory=dict)

    @property
    def tripped(self) -> bool:
        return self.action != "none"


# ---------------------------------------------------------------- config

def _int(value: Any, default: int, lo: int = 2) -> int:
    try:
        return max(lo, int(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _on(value: Any, default: bool) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() not in {"0", "false", "no", "off"}


async def load_config(session, config_service) -> LoopConfig:
    """Settings table first, then environment, then defaults."""
    async def get(key: str) -> Optional[str]:
        try:
            v = await config_service.get_setting(session, key, "")
        except Exception:  # noqa: BLE001 - a settings outage must not fail requests
            v = ""
        return v if str(v).strip() else os.getenv(key)

    warn_at = _int(await get("LOOP_GUARD_WARN_AT"), DEFAULT_WARN_AT)
    break_at = _int(await get("LOOP_GUARD_BREAK_AT"), DEFAULT_BREAK_AT)
    return LoopConfig(
        enabled=_on(await get("LOOP_GUARD_ENABLED"), True),
        warn_at=warn_at,
        break_at=max(break_at, warn_at + 1),
        window=_int(await get("LOOP_GUARD_WINDOW"), DEFAULT_WINDOW, lo=4),
    )


def opted_out(headers) -> bool:
    try:
        v = headers.get(HEADER) or headers.get(HEADER.lower())
    except Exception:  # noqa: BLE001
        return False
    return str(v or "").strip().lower() in {"off", "0", "false", "disable", "disabled"}


# ---------------------------------------------------------------- fingerprints

def _canonical(value: Any) -> str:
    if isinstance(value, str):
        s = value.strip()
        try:
            value = json.loads(s) if s[:1] in "{[" else s
        except ValueError:
            value = s
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _h(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:24]


def _text_of(content: Any) -> str:
    """Flatten tool-result content (string, parts list, or Anthropic blocks)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict):
                if isinstance(part.get("text"), str):
                    out.append(part["text"])
                elif part.get("type") in ("image", "image_url", "input_image"):
                    out.append("<image>")
                else:
                    out.append(_canonical(part))
            else:
                out.append(str(part))
        return "\n".join(out)
    return _canonical(content)


def _strip_note(text: str) -> str:
    i = text.find(NOTE_PREFIX)
    return text[:i].rstrip() if i >= 0 else text


def _step(name: str, args: Any, result: Optional[str]) -> Step:
    canon = _canonical(args)
    return Step(
        name=name or "?",
        call_fp=_h(f"{name}\x00{canon}"),
        result_fp=None if result is None else _h(_strip_note(result)),
        args_preview=canon[:160],
    )


# ---------------------------------------------------------------- transcripts

def _is_human_openai(msg: dict) -> bool:
    return msg.get("role") == "user"


def _is_human_anthropic(msg: dict) -> bool:
    if msg.get("role") != "user":
        return False
    c = msg.get("content")
    if isinstance(c, list) and c and all(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
        return False
    return True


def steps_openai(messages: list) -> list[Step]:
    """Tool calls since the last user message, oldest first, with their results."""
    start = 0
    for i, m in enumerate(messages):
        if isinstance(m, dict) and _is_human_openai(m):
            start = i + 1
    results: dict[str, str] = {}
    for m in messages[start:]:
        if isinstance(m, dict) and m.get("role") == "tool" and m.get("tool_call_id"):
            results[str(m["tool_call_id"])] = _text_of(m.get("content"))
    steps: list[Step] = []
    for m in messages[start:]:
        if not (isinstance(m, dict) and m.get("role") == "assistant"):
            continue
        for tc in m.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            steps.append(_step(str(fn.get("name") or ""), fn.get("arguments"),
                               results.get(str(tc.get("id")))))
    return steps


def steps_anthropic(messages: list) -> list[Step]:
    start = 0
    for i, m in enumerate(messages):
        if isinstance(m, dict) and _is_human_anthropic(m):
            start = i + 1
    results: dict[str, str] = {}
    for m in messages[start:]:
        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id"):
                    results[str(b["tool_use_id"])] = _text_of(b.get("content"))
    steps: list[Step] = []
    for m in messages[start:]:
        if not (isinstance(m, dict) and m.get("role") == "assistant" and isinstance(m.get("content"), list)):
            continue
        for b in m["content"]:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                steps.append(_step(str(b.get("name") or ""), b.get("input"),
                                   results.get(str(b.get("id")))))
    return steps


def _continues_loop_openai(messages: list) -> bool:
    return bool(messages) and isinstance(messages[-1], dict) and messages[-1].get("role") == "tool"


def _continues_loop_anthropic(messages: list) -> bool:
    if not messages or not isinstance(messages[-1], dict):
        return False
    last = messages[-1]
    c = last.get("content")
    return last.get("role") == "user" and isinstance(c, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in c)


def _newest_batch(messages: list, anthropic: bool) -> int:
    """How many tool calls the newest assistant turn made (parallel calls)."""
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "assistant":
            if anthropic:
                c = m.get("content")
                return sum(1 for b in c if isinstance(b, dict) and b.get("type") == "tool_use") \
                    if isinstance(c, list) else 0
            return len([tc for tc in (m.get("tool_calls") or []) if isinstance(tc, dict)])
    return 0


# ---------------------------------------------------------------- detection

def score(steps: list[Step], batch: int, window: int) -> tuple[float, Optional[Step], bool]:
    """Highest repeat score among the newest batch of calls.

    Score = occurrences of the same call with the same result, plus half the
    occurrences of the same call whose result differed, counted in the last
    ``window`` calls (the newest call included). Pure polling (every result
    different) therefore warns at 2 x ``warn_at`` calls and breaks at 2 x ``break_at``.
    """
    if not steps or batch <= 0:
        return 0.0, None, True
    recent = steps[-window:]
    best, best_step, best_same = 0.0, None, True
    for s in steps[-batch:]:
        same = sum(1 for o in recent if o.call_fp == s.call_fp and o.result_fp == s.result_fp)
        diff = sum(1 for o in recent if o.call_fp == s.call_fp and o.result_fp != s.result_fp)
        # While the result keeps changing the newest call itself counts 1/2 too.
        val = same + diff / 2 - (0.5 if diff else 0)
        if val > best:
            best, best_step, best_same = val, s, diff == 0
    return best, best_step, best_same


def inspect(body: Any, cfg: LoopConfig, *, anthropic: bool = False) -> Verdict:
    if not cfg.enabled or not isinstance(body, dict):
        return Verdict()
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return Verdict()
    if not (_continues_loop_anthropic(messages) if anthropic else _continues_loop_openai(messages)):
        return Verdict()
    steps = steps_anthropic(messages) if anthropic else steps_openai(messages)
    val, step, same = score(steps, _newest_batch(messages, anthropic), cfg.window)
    if step is None or val < cfg.warn_at:
        return Verdict()
    action = "break" if val >= cfg.break_at else "warn"
    reps = int(val) if val == int(val) else val
    return Verdict(action=action, tool=step.name, args_preview=step.args_preview, repeats=val,
                   same_result=same,
                   headers={HEADER: f"{'broken' if action == 'break' else 'warned'}; tool={step.name}; repeats={reps}"})


# ---------------------------------------------------------------- warn

def warning_text(v: Verdict) -> str:
    times = int(v.repeats) if v.repeats == int(v.repeats) else v.repeats
    result = ("returned the same result every time" if v.same_result
              else "has been polled repeatedly")
    return (f"{NOTE_PREFIX} You have called `{v.tool}` with identical arguments {times} times "
            f"and it {result}. Repeating it will not change the outcome. Use the result you "
            "already have, try a different tool or different arguments, or stop and answer with "
            "what you know. If a command is still running, say so instead of polling again.")


def _append_note(content: Any, note: str) -> Any:
    if isinstance(content, str) or content is None:
        return f"{content or ''}\n\n{note}".lstrip()
    if isinstance(content, list):
        return [*content, {"type": "text", "text": note}]
    return content


def apply_warning(body: dict, v: Verdict, *, anthropic: bool = False) -> dict:
    """Return a copy of the body with the note added to the last tool result.

    A note at the end of the tail keeps the prompt prefix (and the server's prefix
    cache) intact, and works with chat templates that reject a system message
    anywhere but first.
    """
    messages = list(body.get("messages") or [])
    note = warning_text(v)
    last = dict(messages[-1])
    if anthropic:
        blocks = list(last.get("content") or [])
        for i in range(len(blocks) - 1, -1, -1):
            b = blocks[i]
            if isinstance(b, dict) and b.get("type") == "tool_result":
                blocks[i] = {**b, "content": _append_note(b.get("content"), note)}
                break
        last["content"] = blocks
    else:
        last["content"] = _append_note(last.get("content"), note)
    messages[-1] = last
    return {**body, "messages": messages}


# ---------------------------------------------------------------- break

def stop_text(v: Verdict) -> str:
    times = int(v.repeats) if v.repeats == int(v.repeats) else v.repeats
    what = "got the same result each time" if v.same_result else "kept polling it"
    return (f"Stopped by the gateway loop guard: the tool `{v.tool}` was called {times} times with "
            f"identical arguments ({v.args_preview}) and {what}, so the run was not making "
            "progress. No further model call was made for this step. Retry with a narrower task, "
            "a different approach, or a stronger model.")


def openai_reply(model: str, v: Verdict) -> dict:
    return {
        "id": f"chatcmpl-loopguard-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": stop_text(v)}}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def openai_sse(model: str, v: Verdict) -> Iterable[bytes]:
    rid = f"chatcmpl-loopguard-{uuid.uuid4().hex[:16]}"
    created = int(time.time())

    def chunk(delta: dict, finish: Optional[str]) -> bytes:
        ev = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model,
              "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return f"data: {json.dumps(ev)}\n\n".encode()

    yield chunk({"role": "assistant", "content": ""}, None)
    yield chunk({"content": stop_text(v)}, None)
    yield chunk({}, "stop")
    yield b"data: [DONE]\n\n"


def anthropic_reply(model: str, v: Verdict) -> dict:
    return {
        "id": f"msg_loopguard_{uuid.uuid4().hex[:16]}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": stop_text(v)}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def anthropic_sse(model: str, v: Verdict) -> Iterable[bytes]:
    msg = anthropic_reply(model, v)
    text = msg["content"][0]["text"]

    def ev(name: str, data: dict) -> bytes:
        return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()

    yield ev("message_start", {"type": "message_start",
                               "message": {**msg, "content": [], "stop_reason": None}})
    yield ev("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}})
    yield ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": text}})
    yield ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    yield ev("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                               "usage": {"output_tokens": 0}})
    yield ev("message_stop", {"type": "message_stop"})


def break_response(model: str, v: Verdict, *, stream: bool, anthropic: bool = False):
    from fastapi.responses import JSONResponse, StreamingResponse
    headers = dict(v.headers)
    if stream:
        gen = anthropic_sse(model, v) if anthropic else openai_sse(model, v)
        return StreamingResponse(iter(list(gen)), media_type="text/event-stream",
                                 headers={**headers, "Cache-Control": "no-cache"})
    content = anthropic_reply(model, v) if anthropic else openai_reply(model, v)
    return JSONResponse(content=content, headers=headers)


# ---------------------------------------------------------------- telemetry

def record(v: Verdict, *, model: str, owner_id: str, span=None) -> None:
    if not v.tripped:
        return
    log = logger.warning if v.action == "break" else logger.info
    log("loop guard %s: owner=%s model=%s tool=%s repeats=%s same_result=%s",
        v.action, owner_id, model, v.tool, v.repeats, v.same_result)
    if span is not None:
        try:
            span.set_attribute("gateway.loop_guard.action", v.action)
            span.set_attribute("gateway.loop_guard.tool", v.tool)
            span.set_attribute("gateway.loop_guard.repeats", float(v.repeats))
        except Exception:  # noqa: BLE001
            pass


async def guard(body: Any, *, request, session, config_service, model: str, owner_id: str,
                anthropic: bool = False, span=None):
    """One call for the routers: returns ``(body, verdict, early_response)``.

    ``early_response`` is set only when the loop is broken; the caller returns it.
    """
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return body, Verdict(), None
    if opted_out(request.headers):
        return body, Verdict(), None
    cfg = await load_config(session, config_service)
    v = inspect(body, cfg, anthropic=anthropic)
    if not v.tripped:
        return body, v, None
    record(v, model=model, owner_id=owner_id, span=span)
    if v.action == "break":
        return body, v, break_response(model, v, stream=bool(body.get("stream")), anthropic=anthropic)
    return apply_warning(body, v, anthropic=anthropic), v, None
