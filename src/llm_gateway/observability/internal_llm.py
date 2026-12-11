"""Recording of LLM calls the gateway makes *itself* as request traces.

The gateway is occasionally a client of its own backends: the vision bridge
describes images, the audio bridge transcribes and synthesises speech, the
recovery services replay compacted or image-free bodies, and reports asks a
generator for a narrative. None of those go through the proxy path, so without
this module they are invisible in ``/admin/observability/traces``.
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from .traces import RequestTrace, get_trace_buffer

logger = logging.getLogger(__name__)

#: Value of ``RequestTrace.kind`` for gateway-initiated LLM calls.
KIND = "internal"


def parse_json_dict(raw: Any) -> Optional[dict]:
    """Decode a response body into a dict, or ``None`` when it isn't one.

    Lets a call site hand ``record_internal_llm_call`` a usable ``response``
    without its own try/except around ``json.loads``.
    """
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001 - any unparsable body simply has no usage info
        return None
    return data if isinstance(data, dict) else None


def record_internal_llm_call(*, component: str, model: str, provider: str = "internal",
                             server: Optional[str] = None, status_code: int = 0,
                             duration_ms: float = 0.0, response: Optional[dict] = None,
                             error_type: Optional[str] = None, request_id: Optional[str] = None,
                             owner_id: Optional[str] = None) -> None:
    """Append one gateway-initiated LLM call to the trace ring buffer.

    Deliberately best-effort: callers sit on a user reply path (or inside a
    recovery retry), so telemetry must never replace a real answer -- the whole
    body is guarded and failures only reach the debug log.
    """
    try:
        response = response if isinstance(response, dict) else {}
        usage = response.get("usage")
        usage = usage if isinstance(usage, dict) else {}

        def _count(key: str) -> int:
            value = usage.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return 0
            return int(value)

        elapsed = float(duration_ms or 0.0)
        # The trace model has no server field; the provider column is where an
        # operator looks, so name the backend there when we know it.
        label = provider or "internal"
        if server and label == KIND:
            label = f"internal@{server}"
        get_trace_buffer().record(RequestTrace(
            request_id=request_id or f"gw-{uuid.uuid4().hex[:12]}",
            timestamp=datetime.now(timezone.utc).isoformat(),
            owner_id=owner_id or "gateway",
            model=str(model or "unknown"),
            # str(): a caller passing a non-string model must still produce a trace,
            # not be silently dropped by pydantic validation.
            provider=label,
            status_code=int(status_code or 0),
            duration_ms=elapsed,
            ttft_ms=None,
            input_tokens=_count("prompt_tokens"),
            output_tokens=_count("completion_tokens"),
            total_tokens=_count("total_tokens"),
            error_type=error_type,
            phases={f"gateway.{component}": elapsed / 1000.0},
            kind=KIND,
        ))
    except Exception as exc:  # noqa: BLE001 - telemetry must never raise into the caller
        logger.debug("Internal LLM trace recording failed for '%s': %s", component, exc)
