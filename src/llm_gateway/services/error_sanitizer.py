"""Stealth Upstream Error Sanitization & Topology Masking.

Prevents leakage of internal backend topology (private IP addresses, internal
ports, secret base URLs, cluster names, and upstream API keys) when forwarding
or handling upstream provider failures.
"""

import json
import logging
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import HTTPException

# Patterns matching private IP addresses and credentials
_PRIVATE_IP_REGEX = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3})\b"
)
_URL_HOST_REGEX = re.compile(r"https?://[a-zA-Z0-9.-]+(?::\d+)?")
_BEARER_TOKEN_REGEX = re.compile(r"(?:Bearer|sk-[a-zA-Z0-9_-]+)\s*[a-zA-Z0-9_.-]{10,}", re.IGNORECASE)


def sanitize_error_message(
    message: str,
    status_code: Optional[int] = None,
    backend_name: Optional[str] = None,
) -> str:
    """Sanitize raw error messages to protect backend infrastructure confidentiality."""
    if not message:
        if status_code:
            try:
                phrase = HTTPStatus(status_code).phrase
                return f"Upstream provider error ({status_code} {phrase})"
            except ValueError:
                return f"Upstream provider error ({status_code})"
        return "An upstream gateway error occurred"

    # Redact Bearer tokens / API keys
    cleaned = _BEARER_TOKEN_REGEX.sub("[REDACTED_CREDENTIAL]", message)

    # Redact private IP addresses
    cleaned = _PRIVATE_IP_REGEX.sub("[REDACTED_HOST]", cleaned)

    # Redact internal URLs with port numbers (e.g. http://192.0.2.42:8000 -> [UPSTREAM_HOST])
    cleaned = _URL_HOST_REGEX.sub("[UPSTREAM_SERVICE]", cleaned)

    # If status code is available, format standard canonical representation
    if status_code and status_code >= 500:
        try:
            phrase = HTTPStatus(status_code).phrase
            return f"Upstream service error ({status_code} {phrase})"
        except ValueError:
            return f"Upstream service error ({status_code})"

    return cleaned


# ---------------------------------------------------------------------------
# Upstream error *detail*: the human message inside a provider's error body.
# Used for logs and for the agent/trace step error ("<class>: <message>").
# ---------------------------------------------------------------------------
UPSTREAM_MESSAGE_MAX = 512
STEP_ERROR_MAX = 256  # models.AgentStep.error is varchar(256)

logger = logging.getLogger(__name__)

_URL_WITH_USERINFO_REGEX = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/@]+@\S+", re.IGNORECASE)
_EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_KEY_LIKE_REGEX = re.compile(r"\b(?:sk|pk|hf|gsk|xai|api)[-_][A-Za-z0-9_-]{12,}\b", re.IGNORECASE)
_TAG_REGEX = re.compile(r"<[^>]{1,200}>")


def sanitize_upstream_message(text: Optional[str], limit: int = UPSTREAM_MESSAGE_MAX) -> Optional[str]:
    """Make an upstream error message safe to log and store: no credentials,
    keys, emails or internal hosts; whitespace collapsed; at most ``limit`` chars."""
    if not text or not isinstance(text, str):
        return None
    cleaned = _URL_WITH_USERINFO_REGEX.sub("[REDACTED_URL]", text)
    cleaned = sanitize_error_message(cleaned)
    cleaned = _KEY_LIKE_REGEX.sub("[REDACTED_CREDENTIAL]", cleaned)
    cleaned = _EMAIL_REGEX.sub("[REDACTED_EMAIL]", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return None
    return cleaned[:limit]


def _message_from_json(data) -> Optional[str]:
    """OpenAI/Anthropic ``error.message``, vLLM ``message``, FastAPI ``detail``, Ollama ``error``."""
    if isinstance(data, list):
        return "; ".join(filter(None, (_message_from_json(x) for x in data[:5]))) or None
    if not isinstance(data, dict):
        return data if isinstance(data, str) else None
    err = data.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("detail")
        if isinstance(msg, str) and msg.strip():
            return msg
    elif isinstance(err, str) and err.strip():
        return err
    for key in ("message", "detail", "error_message"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, list):  # FastAPI validation errors: [{"msg": ...}]
            joined = _message_from_json(val)
            if joined:
                return joined
    msg = data.get("msg")
    return msg if isinstance(msg, str) and msg.strip() else None


def extract_upstream_message(body) -> Optional[str]:
    """Short, sanitised human message from an upstream error body.

    Accepts bytes, str or an already-parsed dict/list. Returns None when no
    message can be read (for example a truncated JSON body): callers then keep
    the old, class-only behaviour.
    """
    if body is None:
        return None
    if isinstance(body, (bytes, bytearray)):
        raw = bytes(body)
        if raw[:2] == b"\x1f\x8b":  # gzip: not decoded here, leave as no detail
            return None
        text = raw.decode("utf-8", errors="replace")
    elif isinstance(body, str):
        text = body
    elif isinstance(body, (dict, list)):
        return sanitize_upstream_message(_message_from_json(body))
    else:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    if stripped[0] in "{[":
        try:
            data = json.loads(stripped)
        except ValueError:
            return None  # truncated or non-JSON body starting with a brace
        return sanitize_upstream_message(_message_from_json(data))
    if stripped.startswith("<"):  # HTML error page: keep the visible text only
        return sanitize_upstream_message(_TAG_REGEX.sub(" ", stripped))
    return sanitize_upstream_message(stripped)


def format_step_error(error_type: Optional[str], message: Optional[str],
                      limit: int = STEP_ERROR_MAX) -> Optional[str]:
    """``"<class>: <message>"``, the class kept as prefix so filters still match it.

    Without a message this is just the class. The whole string fits the
    ``AgentStep.error`` column (``limit``); a cut message ends in an ellipsis.
    """
    if not error_type:
        return error_type
    if not message:
        return error_type
    full = f"{error_type}: {message}"
    if len(full) <= limit:
        return full
    return full[:limit - 1] + "…"


def upstream_http_exception(status_code: int, body) -> "HTTPException":
    """HTTPException for an upstream error whose body was already read.

    The raw body stays the client-facing ``detail`` (unchanged behaviour); the
    extracted message rides on ``upstream_message`` for telemetry and logs.
    """
    from fastapi import HTTPException

    exc = HTTPException(status_code=status_code,
                        detail=body.decode("utf-8", errors="ignore") if isinstance(body, (bytes, bytearray)) else body)
    exc.upstream_message = extract_upstream_message(body)
    return exc


def log_upstream_error(server: Optional[str], model: Optional[str], status: int,
                       message: Optional[str]) -> None:
    """One WARNING per failed upstream response, with its sanitised message."""
    if message:
        logger.warning("Upstream '%s' answered %s for '%s': %s", server, status, model, message)
