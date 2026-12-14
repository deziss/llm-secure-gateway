"""Context-window handling: know the limit, estimate the prompt, read the error.

Pieces (the strategy chain itself lives in ``context_recovery_dispatch``):

* :func:`context_limit` -- the window of ``(backend, model)``: an explicit
  ``model_options[model].max_context``, else the ``max_model_len`` the upstream
  reports on ``GET /v1/models``, else a limit learned from an earlier
  context-length 400. ``None`` means unknown, and nothing is pre-empted then.
* :func:`estimate_prompt_tokens` -- chars/4 estimate of the input plus the
  requested ``max_tokens``. A budget check, never a billing number.
* :func:`is_context_length_error` -- recognises the "prompt too long" 400s of
  vLLM, OpenAI, llama.cpp, Ollama and Anthropic, and parses the limit out.
* :func:`middle_trim` -- drops the oldest middle turns so the request fits,
  keeping system/developer messages, the first user turn and the newest turns.
  Assistant tool calls and their tool results are dropped as one unit.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

from ..cache import TTLCache
from .body_budget import approx_tokens, content_to_text

logger = logging.getLogger(__name__)

CONTEXT_HEADER = "X-Gateway-Context"
STRATEGY_HEADER = "X-Gateway-Context-Strategy"
TRIM_ENV = "CONTEXT_TRIM_ENABLED"

# Share of the window kept free: chars/4 is an estimate and tokenisers differ.
SAFETY_MARGIN = 0.03
# Tokens reserved for the "earlier messages omitted" note that trimming inserts.
_NOTE_RESERVE_TOKENS = 48
_INSTRUCTION_ROLES = ("system", "developer")
# Backend types whose /v1/models is never a source of context lengths.
_NO_MODEL_PROBE = frozenset({"anthropic", "google", "bedrock", "vertex", "azure-openai"})

_models_cache = TTLCache(ttl_seconds=300.0, max_size=256)   # per server: served model lengths
_learned_cache = TTLCache(ttl_seconds=1800.0, max_size=1024)  # per (server, model): from 400s

_CONTEXT_ERROR_RE = re.compile(
    r"maximum context length|maximum model length|max_model_len|context[_ ]length[_ ]exceeded"
    r"|context (?:length|window)|available context size|exceeds? the (?:available )?context"
    r"|prompt is too long|input is too long|input length|too many tokens|reduce the length"
    r"|longer than the maximum|\bn_ctx\b|max_(?:completion_)?tokens[^.]{0,80}too large"
    r"|token limit",
    re.IGNORECASE,
)
_LIMIT_RES = (
    re.compile(r"maximum (?:context|model) length(?: is| of|:)?\s*(\d[\d,]*)", re.IGNORECASE),
    re.compile(r"context (?:window|length) (?:of|is|size is)\s*(\d[\d,]*)", re.IGNORECASE),
    re.compile(r"available context size[^\d]{0,40}(\d[\d,]*)", re.IGNORECASE),
    re.compile(r"\"?n_ctx\"?\s*[:=]\s*(\d[\d,]*)", re.IGNORECASE),
    re.compile(r"prompt is too long[:\s]*\d[\d,]*\s*tokens?\s*>\s*(\d[\d,]*)", re.IGNORECASE),
)
_REQUESTED_RES = (
    re.compile(r"you requested (\d[\d,]*)\s*tokens", re.IGNORECASE),
    re.compile(r"your messages resulted in (\d[\d,]*)\s*tokens", re.IGNORECASE),
    re.compile(r"prompt is too long[:\s]*(\d[\d,]*)\s*tokens", re.IGNORECASE),
    re.compile(r"n_prompt_tokens\"?\s*[:=]\s*(\d[\d,]*)", re.IGNORECASE),
)


@dataclass(frozen=True)
class ContextLengthError:
    """A parsed "the prompt does not fit" upstream answer."""

    limit: Optional[int]
    requested: Optional[int]


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().replace(",", "").isdigit():
        n = int(value.strip().replace(",", ""))
        return n if n > 0 else None
    return None


def _first_int(patterns, text: str) -> Optional[int]:
    for pat in patterns:
        m = pat.search(text)
        if m:
            n = _as_int(m.group(1))
            if n:
                return n
    return None


def is_context_length_error(status: int, text: str) -> Optional[ContextLengthError]:
    """Return the parsed error when ``status``/``text`` mean "prompt too long".

    Only 400/413/422 qualify. ``limit`` is ``None`` when the wording names no
    number (the caller then treats the window as unknown).
    """
    if status not in (400, 413, 422) or not text:
        return None
    if not _CONTEXT_ERROR_RE.search(text):
        return None
    return ContextLengthError(limit=_first_int(_LIMIT_RES, text),
                              requested=_first_int(_REQUESTED_RES, text))


def _server_key(backend: Any) -> str:
    return str(getattr(backend, "name", "") or getattr(backend, "base_url", "") or "")


def _backend_type(backend: Any) -> str:
    bt = getattr(backend, "backend_type", "")
    return str(getattr(bt, "value", bt) or "").lower()


def configured_options(backend: Any, model: str) -> dict:
    """``model_options[model]`` for this backend, or ``{}``."""
    opts = getattr(backend, "model_options", None)
    if not isinstance(opts, dict):
        return {}
    entry = opts.get(model)
    return entry if isinstance(entry, dict) else {}


def configured_fallback(backend: Any, model: str) -> Optional[str]:
    """``model_options[model].context_fallback`` (a model name or alias), if set."""
    value = configured_options(backend, model).get("context_fallback")
    return value.strip() if isinstance(value, str) and value.strip() else None


async def _served_lengths(backend: Any) -> dict:
    key = _server_key(backend)
    hit, cached = _models_cache.get(key)
    if hit:
        return cached
    if _backend_type(backend) in _NO_MODEL_PROBE:
        lengths: dict = {}
    else:
        from .model_metadata_service import fetch_served_context_lengths
        api_key = getattr(backend, "api_key", None)
        lengths = await fetch_served_context_lengths(
            getattr(backend, "base_url", "") or "", api_key if isinstance(api_key, str) else None)
    _models_cache.set(key, lengths)
    return lengths


def remember_limit(backend: Any, model: str, limit: Optional[int]) -> None:
    """Remember a window learned from an upstream context-length error."""
    if limit:
        _learned_cache.set(f"{_server_key(backend)}|{model}", limit)


async def context_limit(backend: Any, model: str) -> Optional[int]:
    """Context window of ``model`` on ``backend``, or ``None`` when unknown."""
    explicit = _as_int(configured_options(backend, model).get("max_context"))
    if explicit:
        return explicit
    try:
        served = (await _served_lengths(backend)).get(model)
    except Exception as exc:  # never let the probe block a request
        logger.debug("Served-length probe failed for %s: %s", _server_key(backend), exc)
        served = None
    if served:
        return served
    hit, learned = _learned_cache.get(f"{_server_key(backend)}|{model}")
    return learned if hit else None


def _text_of_message(msg: Any) -> int:
    if not isinstance(msg, dict):
        return approx_tokens(str(msg))
    total = 4 + approx_tokens(content_to_text(msg.get("content")))
    if msg.get("tool_calls"):
        total += approx_tokens(json.dumps(msg["tool_calls"], default=str))
    return total


def _fixed_tokens(body: dict) -> int:
    """Input tokens outside ``messages``: Anthropic ``system`` and tool schemas."""
    total = 0
    if body.get("system"):
        total += approx_tokens(content_to_text(body.get("system")))
    for key in ("tools", "functions"):
        if body.get(key):
            total += approx_tokens(json.dumps(body[key], default=str))
    return total


def input_tokens(body: dict) -> int:
    """Chars/4 estimate of everything the upstream will tokenise as input."""
    if not isinstance(body, dict):
        return 0
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    return _fixed_tokens(body) + sum(_text_of_message(m) for m in messages)


def requested_output_tokens(body: dict) -> int:
    if not isinstance(body, dict):
        return 0
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        n = _as_int(body.get(key))
        if n:
            return n
    return 0


def estimate_prompt_tokens(body: dict) -> int:
    """Input estimate plus the requested output budget (what must fit the window)."""
    return input_tokens(body) + requested_output_tokens(body)


def over_limit(estimate: int, limit: Optional[int]) -> bool:
    """True when ``estimate`` leaves less than the safety margin of ``limit``."""
    return bool(limit) and estimate > int(limit * (1 - SAFETY_MARGIN))


def _part_type(part: Any) -> str:
    return str(part.get("type") or "") if isinstance(part, dict) else ""


def _is_tool_call(msg: dict) -> bool:
    if msg.get("role") != "assistant":
        return False
    if msg.get("tool_calls"):
        return True
    content = msg.get("content")
    return isinstance(content, list) and any(_part_type(p) == "tool_use" for p in content)


def _is_tool_result(msg: dict) -> bool:
    if msg.get("role") == "tool":
        return True
    content = msg.get("content")
    return (msg.get("role") == "user" and isinstance(content, list)
            and any(_part_type(p) == "tool_result" for p in content))


def _groups(messages: list) -> list[list[int]]:
    """Index groups that must be kept or dropped together.

    An assistant turn with tool calls is one group with the tool-result
    messages that follow it, so a call is never separated from its results.
    """
    groups: list[list[int]] = []
    i = 0
    while i < len(messages):
        group = [i]
        msg = messages[i]
        i += 1
        if isinstance(msg, dict) and _is_tool_call(msg):
            while i < len(messages) and isinstance(messages[i], dict) and _is_tool_result(messages[i]):
                group.append(i)
                i += 1
        groups.append(group)
    return groups


@dataclass
class TrimResult:
    body: dict
    dropped: int      # messages removed from the middle (0 = nothing trimmed)
    fits: bool        # whether the returned body is inside the limit (with margin)


def middle_trim(body: dict, limit: int, *, margin: float = SAFETY_MARGIN) -> TrimResult:
    """Drop the oldest middle turns until ``body`` fits ``limit`` with headroom.

    Kept: every system/developer message, the first user turn, and the newest
    turns as far as the budget allows (the newest turn is always kept). Tool
    calls and their results are dropped as a unit. One short user note replaces
    the dropped run, placed before the first kept turn after the head.
    """
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list) or not limit:
        return TrimResult(body, 0, False)
    messages = body["messages"]
    target = int(limit * (1 - margin))
    groups = _groups(messages)

    def gtok(g: list[int]) -> int:
        return sum(_text_of_message(messages[i]) for i in g)

    head: set[int] = set()
    first_user: Optional[int] = None
    for gi, g in enumerate(groups):
        role = messages[g[0]].get("role") if isinstance(messages[g[0]], dict) else None
        if role in _INSTRUCTION_ROLES:
            head.add(gi)
        elif first_user is None and role == "user":
            first_user = gi
    if first_user is not None:
        head.add(first_user)

    fixed = _fixed_tokens(body) + requested_output_tokens(body) + _NOTE_RESERVE_TOKENS
    budget = target - fixed - sum(gtok(groups[gi]) for gi in head)
    selected: set[int] = set()
    for gi in reversed(range(len(groups))):
        if gi in head:
            continue
        cost = gtok(groups[gi])
        if selected and cost > budget:
            break  # contiguous from the newest turn: stop at the first that does not fit
        selected.add(gi)
        budget -= cost

    dropped_groups = [gi for gi in range(len(groups)) if gi not in head and gi not in selected]
    if not dropped_groups:
        return TrimResult(body, 0, estimate_prompt_tokens(body) <= target)
    dropped_msgs = sum(len(groups[gi]) for gi in dropped_groups)

    new_messages: list[Any] = []
    note_placed = False
    for gi, g in enumerate(groups):
        if gi in selected and not note_placed:
            new_messages.append({"role": "user",
                                 "content": f"[gateway: {dropped_msgs} earlier messages omitted "
                                            "to fit the context window]"})
            note_placed = True
        if gi in head or gi in selected:
            new_messages.extend(messages[i] for i in g)
    trimmed = {**body, "messages": new_messages}
    fits = estimate_prompt_tokens(trimmed) <= target
    return TrimResult(trimmed, dropped_msgs, fits)


def clear_error_body(*, limit: Optional[int], prompt_tokens: int, model: str,
                     anthropic: bool = False, upstream: Optional[str] = None) -> dict:
    """The explanatory 400 for a request that cannot fit, in the caller's dialect."""
    if limit:
        detail = (f"This request's prompt is ~{prompt_tokens} tokens, which exceeds the "
                  f"context window of {limit} for model '{model}'.")
    else:
        detail = (f"The prompt for model '{model}' is longer than the model's context window "
                  "(the upstream reported no exact limit).")
    message = (f"{detail} The gateway tried the configured fallback and trimming where enabled "
               "and none could fit it. Compact or summarise the earlier conversation, or use a "
               "model with a larger context window.")
    if upstream:
        message += f" Upstream said: {upstream[:300]}"
    if anthropic:
        return {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return {"error": {"message": message, "type": "invalid_request_error",
                      "param": "messages", "code": "context_length_exceeded"}}
