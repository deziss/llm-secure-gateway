"""Tool-call name validator and safe auto-aliasing guard.

Open-weight coding models occasionally emit drifted or hallucinated tool names
(e.g. ``readFile``, ``read-file``, ``Read``, or ``read_file`` when Copilot only
declared ``run_in_terminal``). This module validates emitted ``tool_calls`` /
``tool_use`` names against ``body['tools']`` on non-streaming JSON responses:

- Unambiguous case/separator matches (unique after stripping non-alphanumerics)
  are rewritten to the exact declared name (``outcome='aliased'``).
- Remaining unknown tool names are counted in Prometheus + logs and reported in
  ``X-Gateway-Tool-Guard`` so operators can spot model/client drift immediately.
- Never guesses when two tools normalize to the same key, and always fails open.
"""
from __future__ import annotations

import codecs
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional

import httpx

logger = logging.getLogger(__name__)

RESPONSE_HEADER = "X-Gateway-Tool-Guard"
_NORM_RE = re.compile(r"[^a-z0-9]")

try:
    from prometheus_client import Counter

    _INVALID_COUNTER = Counter(
        "gateway_invalid_tool_calls_total",
        "Tool calls emitted by a model whose name was not declared verbatim in tools[]",
        ["model", "tool", "outcome"],
    )
    _HAS_PROM = True
except Exception:  # pragma: no cover
    _HAS_PROM = False


def _norm(name: str) -> str:
    return _NORM_RE.sub("", (name or "").lower())


@dataclass
class ToolGuardReport:
    aliased: list[tuple[str, str]] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)

    @property
    def modified(self) -> bool:
        return bool(self.aliased)

    def headers(self) -> dict[str, str]:
        if not self.aliased and not self.invalid:
            return {}
        parts: list[str] = []
        if self.aliased:
            parts.append(f"aliased:{len(self.aliased)}")
        if self.invalid:
            sample = ",".join(self.invalid[:3])
            parts.append(f"invalid:{sample}")
        return {RESPONSE_HEADER: ";".join(parts)}


def allowed_tool_names(body: Any) -> list[str]:
    """Extract declared tool names from an OpenAI or Anthropic request body."""
    if not isinstance(body, dict):
        return []
    raw = body.get("tools")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        fn = entry.get("function")
        name = fn.get("name") if isinstance(fn, dict) else entry.get("name")
        if isinstance(name, str) and name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def match_tool_name(name: str, allowed: list[str]) -> Optional[str]:
    """Return canonical tool name if exact or uniquely matching after normalization."""
    if not name or not allowed:
        return None
    if name in allowed:
        return name
    target = _norm(name)
    if not target:
        return None
    matches = [cand for cand in allowed if _norm(cand) == target]
    return matches[0] if len(matches) == 1 else None


def _record(model: str, tool: str, outcome: str) -> None:
    if _HAS_PROM:
        _INVALID_COUNTER.labels(model=(model or "unknown")[:64], tool=(tool or "unknown")[:64], outcome=outcome).inc()


def repair_tool_calls_in_payload(
    data: Any,
    body: Any,
    *,
    model: str = "unknown",
) -> ToolGuardReport:
    """Validate and safely auto-alias tool names in-place inside a JSON response dict."""
    report = ToolGuardReport()
    if not isinstance(data, dict):
        return report
    allowed = allowed_tool_names(body)
    if not allowed:
        return report

    def _check(raw_name: Any) -> Optional[str]:
        if not isinstance(raw_name, str) or not raw_name:
            return None
        if raw_name in allowed:
            return None
        canon = match_tool_name(raw_name, allowed)
        if canon is not None:
            report.aliased.append((raw_name, canon))
            _record(model, raw_name, "aliased")
            logger.info("tool_name_guard: aliased %r -> %r (model=%s)", raw_name, canon, model)
            return canon
        report.invalid.append(raw_name)
        _record(model, raw_name, "invalid")
        logger.warning(
            "tool_name_guard: unknown tool %r not in declared tools=%s (model=%s)",
            raw_name,
            allowed[:16],
            model,
        )
        return None

    # OpenAI chat/completions shape
    for ch in data.get("choices") or []:
        if not isinstance(ch, dict):
            continue
        msg = ch.get("message")
        if not isinstance(msg, dict):
            continue
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function")
            if isinstance(fn, dict):
                replacement = _check(fn.get("name"))
                if replacement is not None:
                    fn["name"] = replacement

    # Anthropic messages shape
    for part in data.get("content") or []:
        if isinstance(part, dict) and part.get("type") == "tool_use":
            replacement = _check(part.get("name"))
            if replacement is not None:
                part["name"] = replacement

    return report


class _BufferedStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def __aiter__(self):
        yield self._payload


async def guard_response(
    *,
    r: httpx.Response,
    body: Any,
    model: str = "unknown",
) -> tuple[httpx.Response, ToolGuardReport]:
    """Inspect a non-streaming 200 JSON response and auto-alias unambiguous tool names."""
    empty = ToolGuardReport()
    if r.status_code != 200 or not isinstance(body, dict):
        return r, empty
    if body.get("stream"):
        return r, empty
    if not allowed_tool_names(body):
        return r, empty
    ctype = (r.headers.get("content-type") or "").lower()
    if "json" not in ctype:
        return r, empty

    try:
        raw = await r.aread()
        await r.aclose()
    except Exception as exc:
        logger.debug("tool_name_guard: response read skipped (%s)", exc)
        return r, empty

    data: Any = None
    try:
        data = json.loads(raw)
    except ValueError:
        pass

    report = repair_tool_calls_in_payload(data, body, model=model) if isinstance(data, dict) else empty
    out_bytes = json.dumps(data, ensure_ascii=False).encode("utf-8") if report.modified else raw
    headers = {
        k: v
        for k, v in r.headers.items()
        if k.lower() not in ("content-length", "content-encoding")
    }
    headers["content-length"] = str(len(out_bytes))
    rebuilt = httpx.Response(
        status_code=r.status_code,
        headers=headers,
        stream=_BufferedStream(out_bytes),
        request=r.request,
    )
    return rebuilt, report


# ---------------------------------------------------------------------------
# Streaming SSE support (OpenAI-compatible chat/completions)
# ---------------------------------------------------------------------------

_ENVELOPE_KEYS = ("id", "object", "created", "model", "system_fingerprint")


@dataclass
class _PendingToolCall:
    name_parts: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    envelope: dict[str, Any] = field(default_factory=dict)
    role: Optional[str] = None


class StreamToolNameGuard:
    """Incremental SSE guard that validates/auto-aliases streamed tool_call names.

    Buffers only the minimal per-tool-call name fragments for
    ``choices[i].delta.tool_calls[j].function.name`` until the name completes
    (arguments start, finish_reason arrives, a chunk without a name fragment
    arrives for that tool call, or ``[DONE]``/EOF). Normal text/content deltas
    are yielded immediately with zero buffering.
    """

    def __init__(self, body: Any, *, model: str = "unknown") -> None:
        self.allowed: list[str] = allowed_tool_names(body)
        self.model: str = model
        self.report: ToolGuardReport = ToolGuardReport()
        self._pending: dict[tuple[int, int], _PendingToolCall] = {}
        self._line_buf: str = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._skip_next_blank: bool = False

    def _check_name(self, raw_name: str) -> str:
        if not raw_name or not self.allowed or raw_name in self.allowed:
            return raw_name
        canon = match_tool_name(raw_name, self.allowed)
        if canon is not None:
            self.report.aliased.append((raw_name, canon))
            _record(self.model, raw_name, "aliased")
            logger.info("tool_name_guard: aliased %r -> %r (model=%s)", raw_name, canon, self.model)
            return canon
        self.report.invalid.append(raw_name)
        _record(self.model, raw_name, "invalid")
        logger.warning(
            "tool_name_guard: unknown tool %r not in declared tools=%s (model=%s)",
            raw_name,
            self.allowed[:16],
            self.model,
        )
        return raw_name

    def _build_flushed_event(self, key: tuple[int, int]) -> Optional[dict[str, Any]]:
        pending = self._pending.pop(key, None)
        if pending is None:
            return None
        ch_idx, tc_idx = key
        full_name = "".join(pending.name_parts)
        resolved = self._check_name(full_name)
        tc_delta: dict[str, Any] = {**pending.meta, "index": tc_idx, "function": {"name": resolved}}
        delta: dict[str, Any] = {"tool_calls": [tc_delta]}
        if pending.role:
            delta["role"] = pending.role
        event: dict[str, Any] = dict(pending.envelope)
        event["choices"] = [
            {
                "index": ch_idx,
                "delta": delta,
                "finish_reason": None,
            }
        ]
        return event

    def _flush_choice(self, ch_idx: int) -> list[dict[str, Any]]:
        keys = [k for k in list(self._pending.keys()) if k[0] == ch_idx]
        events: list[dict[str, Any]] = []
        for k in keys:
            ev = self._build_flushed_event(k)
            if ev is not None:
                events.append(ev)
        return events

    def _flush_all(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for k in list(self._pending.keys()):
            ev = self._build_flushed_event(k)
            if ev is not None:
                events.append(ev)
        return events

    @staticmethod
    def _format_sse(payload: dict[str, Any]) -> str:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def process_sse_data(self, data_str: str) -> list[str]:
        """Process the payload string of a single SSE ``data:`` line."""
        if not self.allowed:
            return [f"data: {data_str}\n\n"]

        stripped = data_str.strip()
        if stripped == "[DONE]":
            out = [self._format_sse(ev) for ev in self._flush_all()]
            out.append(f"data: {data_str}\n\n")
            return out

        try:
            payload = json.loads(data_str)
        except ValueError:
            return [f"data: {data_str}\n\n"]

        if not isinstance(payload, dict):
            return [f"data: {data_str}\n\n"]
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return [f"data: {data_str}\n\n"]

        envelope = {k: payload[k] for k in _ENVELOPE_KEYS if k in payload}
        flushed_events: list[dict[str, Any]] = []
        modified = False
        new_choices: list[Any] = []

        for pos, ch in enumerate(choices):
            if not isinstance(ch, dict):
                new_choices.append(ch)
                continue
            ch_idx = ch.get("index", pos)
            if not isinstance(ch_idx, int):
                ch_idx = pos
            delta = ch.get("delta")
            if not isinstance(delta, dict):
                delta = {}
            finish_reason = ch.get("finish_reason")
            tool_calls = delta.get("tool_calls")

            if not isinstance(tool_calls, list) or not tool_calls:
                if finish_reason is not None:
                    evs = self._flush_choice(ch_idx)
                    if evs:
                        flushed_events.extend(evs)
                        modified = True
                new_choices.append(ch)
                continue

            new_tcs: list[Any] = []
            ch_modified = False
            for j, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    new_tcs.append(tc)
                    continue
                fn = tc.get("function")
                if not isinstance(fn, dict):
                    new_tcs.append(tc)
                    continue

                tc_idx = tc.get("index", j)
                if not isinstance(tc_idx, int):
                    tc_idx = j
                key = (ch_idx, tc_idx)

                name_frag = fn.get("name") if isinstance(fn.get("name"), str) else None
                args = fn.get("arguments")
                args_started = isinstance(args, str) and len(args) > 0

                if name_frag is not None and not args_started and finish_reason is None:
                    # Buffer only the name fragment until the name completes.
                    pending = self._pending.get(key)
                    if pending is None:
                        pending = _PendingToolCall(envelope=envelope, role=delta.get("role"))
                        self._pending[key] = pending
                    pending.name_parts.append(name_frag)
                    for mk in ("id", "type"):
                        if mk in tc and tc[mk] is not None and mk not in pending.meta:
                            pending.meta[mk] = tc[mk]
                    ch_modified = True
                    continue

                if name_frag is not None and (args_started or finish_reason is not None):
                    pending = self._pending.pop(key, None)
                    if pending is not None:
                        full_name = "".join(pending.name_parts) + name_frag
                        for mk, mv in pending.meta.items():
                            tc.setdefault(mk, mv)
                        ch_modified = True
                    else:
                        full_name = name_frag
                    resolved = self._check_name(full_name)
                    if resolved != fn.get("name"):
                        fn["name"] = resolved
                        ch_modified = True
                    new_tcs.append(tc)
                    continue

                # name_frag is None: if this tool call had buffered name parts, flush it now
                if key in self._pending:
                    ev = self._build_flushed_event(key)
                    if ev is not None:
                        flushed_events.append(ev)
                        ch_modified = True
                new_tcs.append(tc)

            if finish_reason is not None:
                evs = self._flush_choice(ch_idx)
                if evs:
                    flushed_events.extend(evs)
                    ch_modified = True

            if ch_modified:
                modified = True
                new_delta = dict(delta)
                if new_tcs:
                    new_delta["tool_calls"] = new_tcs
                else:
                    new_delta.pop("tool_calls", None)
                    # If this choice only carried buffered tool_call metadata, omit it.
                    has_content = bool(
                        new_delta.get("content")
                        or new_delta.get("reasoning_content")
                        or new_delta.get("reasoning")
                        or new_delta.get("function_call")
                    )
                    if not has_content and finish_reason is None:
                        continue
                new_ch = dict(ch)
                new_ch["delta"] = new_delta
                new_choices.append(new_ch)
            else:
                new_choices.append(ch)

        if not modified:
            return [f"data: {data_str}\n\n"]

        out = [self._format_sse(ev) for ev in flushed_events]
        if new_choices or payload.get("usage") is not None:
            new_payload = dict(payload)
            new_payload["choices"] = new_choices
            out.append(self._format_sse(new_payload))
        return out

    def feed(self, chunk: bytes) -> list[bytes]:
        """Feed a raw SSE byte chunk and return zero or more output byte chunks."""
        if not chunk:
            return []
        text = self._decoder.decode(chunk, final=False)
        self._line_buf += text
        out: list[bytes] = []

        while "\n" in self._line_buf:
            line, self._line_buf = self._line_buf.split("\n", 1)
            raw_line = line[:-1] if line.endswith("\r") else line
            if raw_line.startswith("data:"):
                payload_str = raw_line[5:].lstrip(" ") if raw_line.startswith("data: ") else raw_line[5:]
                for sse_event in self.process_sse_data(payload_str):
                    out.append(sse_event.encode("utf-8"))
                self._skip_next_blank = True
            elif raw_line == "" and self._skip_next_blank:
                self._skip_next_blank = False
            else:
                self._skip_next_blank = False
                out.append((line + "\n").encode("utf-8"))
        return out

    def flush(self) -> list[bytes]:
        """Flush any trailing buffered line or pending tool_call names on EOF."""
        out: list[bytes] = []
        tail = self._decoder.decode(b"", final=True)
        self._line_buf += tail
        if self._line_buf:
            raw_line = self._line_buf[:-1] if self._line_buf.endswith("\r") else self._line_buf
            self._line_buf = ""
            if raw_line.startswith("data:"):
                payload_str = raw_line[5:].lstrip(" ") if raw_line.startswith("data: ") else raw_line[5:]
                for sse_event in self.process_sse_data(payload_str):
                    out.append(sse_event.encode("utf-8"))
            else:
                out.append(raw_line.encode("utf-8"))
        for ev in self._flush_all():
            out.append(self._format_sse(ev).encode("utf-8"))
        return out


async def guard_sse_stream(
    stream: AsyncIterator[bytes],
    *,
    body: Any,
    model: str = "unknown",
) -> AsyncIterator[bytes]:
    """Wrap an OpenAI-compatible SSE byte stream to guard streamed tool_call names."""
    if not allowed_tool_names(body):
        async for chunk in stream:
            yield chunk
        return

    guard = StreamToolNameGuard(body, model=model)
    try:
        async for chunk in stream:
            for out_chunk in guard.feed(chunk):
                yield out_chunk
    finally:
        for out_chunk in guard.flush():
            yield out_chunk
