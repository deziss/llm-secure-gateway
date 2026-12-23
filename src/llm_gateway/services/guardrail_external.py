"""Optional external ML guardrail sidecar adapter.

Zero-dependency (uses ``httpx``, already required by the gateway). Disabled
when ``GUARDRAIL_EXTERNAL_URL`` is empty or unset.

Environment variables:
    GUARDRAIL_EXTERNAL_URL: Sidecar HTTP endpoint. Empty disables the check.
    GUARDRAIL_EXTERNAL_API_KEY: Optional Bearer token for the sidecar.
    GUARDRAIL_EXTERNAL_TIMEOUT_S: Request timeout in seconds (default ``1.5``).
    GUARDRAIL_EXTERNAL_FAIL_MODE: ``open`` (default) or ``closed``.
    GUARDRAIL_EXTERNAL_THRESHOLD: Score threshold for blocking (default ``0.7``).
    GUARDRAIL_EXTERNAL_ALLOW_PRIVATE: Set ``true`` to permit private/loopback
        or plain ``http`` sidecar URLs (default ``false``).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import httpx

from ..mcp.ssrf import SSRFError, validate_url
from .guardrails_service import GuardrailAction, GuardrailDecision, GuardrailPhase

logger = logging.getLogger(__name__)

MAX_TEXT_BYTES = 32 * 1024  # 32 KB payload cap
DEFAULT_TIMEOUT_S = 1.5
DEFAULT_FAIL_MODE = "open"
DEFAULT_THRESHOLD = 0.7


def _truncate_utf8(text: str, max_bytes: int = MAX_TEXT_BYTES) -> str:
    """Truncate ``text`` to at most ``max_bytes`` UTF-8 bytes without splitting codepoints."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_float_env(name: str, default: float, *, min_value: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        logger.warning("Invalid float for %s=%r; using default %s", name, raw, default)
        return default
    if value <= min_value:
        return default
    return value


def _get_config() -> tuple[str, str, float, str, float, bool]:
    url = os.getenv("GUARDRAIL_EXTERNAL_URL", "").strip()
    api_key = os.getenv("GUARDRAIL_EXTERNAL_API_KEY", "").strip()
    timeout_s = _parse_float_env("GUARDRAIL_EXTERNAL_TIMEOUT_S", DEFAULT_TIMEOUT_S, min_value=0.0)
    fail_mode = os.getenv("GUARDRAIL_EXTERNAL_FAIL_MODE", DEFAULT_FAIL_MODE).strip().lower()
    if fail_mode not in ("open", "closed"):
        fail_mode = DEFAULT_FAIL_MODE
    threshold = _parse_float_env("GUARDRAIL_EXTERNAL_THRESHOLD", DEFAULT_THRESHOLD, min_value=0.0)
    allow_private = _parse_bool_env("GUARDRAIL_EXTERNAL_ALLOW_PRIVATE", default=False)
    return url, api_key, timeout_s, fail_mode, threshold, allow_private


def _fail_decision(fail_mode: str, reason: str, error_kind: str) -> GuardrailDecision:
    match = {"source": "external_guardrail", "error": error_kind}
    if fail_mode == "closed":
        return GuardrailDecision(
            action=GuardrailAction.BLOCK,
            reason=f"external guardrail fail-closed: {reason}",
            matches=[match],
        )
    return GuardrailDecision(
        action=GuardrailAction.ALLOW,
        reason=f"external guardrail fail-open: {reason}",
        matches=[{**match, "fail_open": True}],
    )


def _parse_sidecar_response(data: Any, threshold: float) -> GuardrailDecision:
    """Normalize standard sidecar, boolean ``blocked``, and Lakera-style ``flagged`` JSON."""
    if not isinstance(data, dict):
        raise ValueError("sidecar response must be a JSON object")

    reason = data.get("reason")
    reason_str = str(reason) if reason is not None else None

    score_raw = data.get("score")
    score: Optional[float] = None
    if isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool):
        score = float(score_raw)

    match: dict[str, Any] = {"source": "external_guardrail"}
    if score is not None:
        match["score"] = score
    if reason_str:
        match["reason"] = reason_str

    # 1. Explicit Lakera-like {"flagged": bool}
    if data.get("flagged") is True:
        return GuardrailDecision(
            action=GuardrailAction.BLOCK,
            reason=reason_str or "external guardrail flagged content",
            matches=[{**match, "flagged": True}],
        )

    # 2. Explicit {"blocked": bool}
    if data.get("blocked") is True:
        return GuardrailDecision(
            action=GuardrailAction.BLOCK,
            reason=reason_str or "external guardrail blocked content",
            matches=[{**match, "blocked": True}],
        )

    # 3. Standard {"action": "allow"|"warn"|"block"|"redact", "score": float, "reason": str}
    action_raw = data.get("action")
    action_str = str(action_raw).strip().lower() if isinstance(action_raw, str) else ""

    if action_str == GuardrailAction.BLOCK.value:
        return GuardrailDecision(
            action=GuardrailAction.BLOCK,
            reason=reason_str or "external guardrail blocked content",
            matches=[match],
        )
    if action_str == GuardrailAction.REDACT.value:
        return GuardrailDecision(
            action=GuardrailAction.REDACT,
            reason=reason_str or "external guardrail requested redaction",
            matches=[match],
        )
    if action_str == GuardrailAction.WARN.value:
        if score is not None and score >= threshold:
            return GuardrailDecision(
                action=GuardrailAction.BLOCK,
                reason=reason_str or f"external guardrail score {score:.2f} >= threshold {threshold:.2f}",
                matches=[match],
            )
        return GuardrailDecision(
            action=GuardrailAction.WARN,
            reason=reason_str or "external guardrail warning",
            matches=[match],
        )

    # 4. Score-only or allow-with-high-score threshold check
    if score is not None and score >= threshold:
        return GuardrailDecision(
            action=GuardrailAction.BLOCK,
            reason=reason_str or f"external guardrail score {score:.2f} >= threshold {threshold:.2f}",
            matches=[match],
        )

    return GuardrailDecision(
        action=GuardrailAction.ALLOW,
        reason=reason_str,
        matches=[match] if (score is not None or reason_str) else [],
    )


def is_external_guardrail_enabled() -> bool:
    """Fast check so proxy hot paths skip text extraction when unconfigured."""
    return bool(os.getenv("GUARDRAIL_EXTERNAL_URL", "").strip())


async def evaluate_external_guardrail(
    phase: GuardrailPhase | str,
    text: str,
    *,
    model: str = "",
    owner_id: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> GuardrailDecision:
    """Evaluate text against an optional external ML guardrail sidecar.

    Never raises: SSRF violations block immediately without making an outbound
    request, while network/timeout/protocol errors follow
    ``GUARDRAIL_EXTERNAL_FAIL_MODE`` (``open`` by default, or ``closed``).
    """
    url, api_key, timeout_s, fail_mode, threshold, allow_private = _get_config()
    if not url:
        return GuardrailDecision(action=GuardrailAction.ALLOW)

    try:
        validate_url(url, allow_private=allow_private)
    except SSRFError as exc:
        logger.warning("External guardrail URL rejected by SSRF guard: %s", exc)
        return GuardrailDecision(
            action=GuardrailAction.BLOCK,
            reason=f"external guardrail blocked by SSRF check: {exc}",
            matches=[{"source": "external_guardrail", "error": "ssrf", "detail": str(exc)}],
        )

    phase_str = phase.value if isinstance(phase, GuardrailPhase) else str(phase)
    payload = {
        "phase": phase_str,
        "text": _truncate_utf8(text if isinstance(text, str) else str(text)),
        "model": model,
        "owner_id": owner_id,
    }
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        if client is not None:
            response = await client.post(url, json=payload, headers=headers, timeout=timeout_s)
        else:
            async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=False) as owned_client:
                response = await owned_client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        data = response.json()
        return _parse_sidecar_response(data, threshold)
    except httpx.TimeoutException as exc:
        logger.warning("External guardrail timed out after %.2fs: %s", timeout_s, exc)
        return _fail_decision(fail_mode, "timeout", "timeout")
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        logger.warning("External guardrail returned HTTP %s", status)
        return _fail_decision(fail_mode, f"http_{status}", "http_status")
    except httpx.HTTPError as exc:
        logger.warning("External guardrail HTTP error: %s", exc)
        return _fail_decision(fail_mode, "http_error", "http_error")
    except Exception as exc:
        logger.warning("External guardrail evaluation failed: %s", exc)
        return _fail_decision(fail_mode, "unexpected_error", type(exc).__name__)
