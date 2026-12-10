"""Per-client-agent output profiles.

Coding agents and chat clients (Claude Code, Codex, Gemini CLI, Antigravity,
Copilot, ChatGPT, OpenCode, OpenClaw, Cursor, Cline, Aider, Continue, plain
OpenAI-SDK callers) each parse model output a little differently. A profile
says, per detected client:

Compatibility (never changes what the model answers)
    ``thinking``      ``passthrough`` | ``reasoning_field`` (move ``<think>``
                      text into ``reasoning_content``) | ``strip`` (drop
                      reasoning from streamed OpenAI-style responses).
    ``stream_usage``  ask OpenAI-compatible upstreams for the final usage chunk.
    ``drop_params``   request fields removed before the upstream sees them
                      (OpenAI-platform-only fields many self-hosted engines reject).

Token saving (changes what the model writes)
    ``concise``            add a short "answer concisely" system instruction.
    ``max_output_tokens``  cap the output-token budget (``null`` = no cap).

Profiles are off until enabled. The global set lives in the ``CLIENT_PROFILES``
system setting (Settings > Routing); a project can override any field for any
client (``policy_profiles.client_profiles``). The client is detected from the
User-Agent / ``x-client-name``, or named explicitly with the
``x-llm-gateway-client`` header.
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

SETTING_KEY = "CLIENT_PROFILES"
THINKING_MODES = ("passthrough", "reasoning_field", "strip")
MAX_DROP_PARAMS = 32
MAX_OUTPUT_TOKENS_LIMIT = 1_000_000

CONCISE_INSTRUCTION = (
    "Be concise. Answer directly without preamble, recap or filler. "
    "Keep code, commands and exact technical details complete."
)

# OpenAI-platform request fields that self-hosted engines often reject.
_OPENAI_PLATFORM_FIELDS = ["store", "service_tier", "prompt_cache_key", "safety_identifier", "metadata"]

# id, label, recommended compatibility defaults. Order = UI order.
AGENTS: list[dict[str, Any]] = [
    {"id": "claude-code", "label": "Claude Code",
     "recommended": {"thinking": "passthrough", "stream_usage": False, "drop_params": []}},
    {"id": "codex", "label": "Codex",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": _OPENAI_PLATFORM_FIELDS}},
    {"id": "gemini-cli", "label": "Gemini CLI",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": []}},
    {"id": "antigravity", "label": "Antigravity",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": []}},
    {"id": "copilot", "label": "GitHub Copilot",
     "recommended": {"thinking": "strip", "stream_usage": True, "drop_params": _OPENAI_PLATFORM_FIELDS}},
    {"id": "chatgpt", "label": "ChatGPT",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": []}},
    {"id": "opencode", "label": "OpenCode",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": []}},
    {"id": "openclaw", "label": "OpenClaw",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": []}},
    {"id": "cursor", "label": "Cursor",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": _OPENAI_PLATFORM_FIELDS}},
    {"id": "cline", "label": "Cline / Roo",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": []}},
    {"id": "aider", "label": "Aider",
     "recommended": {"thinking": "strip", "stream_usage": True, "drop_params": []}},
    {"id": "continue", "label": "Continue",
     "recommended": {"thinking": "reasoning_field", "stream_usage": True, "drop_params": []}},
    {"id": "openai-sdk", "label": "OpenAI SDK / API clients",
     "recommended": {"thinking": "passthrough", "stream_usage": True, "drop_params": []}},
    {"id": "generic", "label": "Other clients",
     "recommended": {"thinking": "passthrough", "stream_usage": False, "drop_params": []}},
]
AGENT_IDS = [a["id"] for a in AGENTS]

_BASE = {
    "enabled": False,
    "thinking": "passthrough",
    "stream_usage": False,
    "drop_params": [],
    "concise": False,
    "max_output_tokens": None,
}


def default_profile(agent: str) -> dict:
    """Disabled profile pre-filled with the recommended compatibility values."""
    rec = next((a["recommended"] for a in AGENTS if a["id"] == agent), {})
    return {**copy.deepcopy(_BASE), **copy.deepcopy(rec)}


def _clean_field(key: str, value: Any) -> Any:
    """Validated value for one profile field; raises ValueError when invalid."""
    if key in ("enabled", "stream_usage", "concise"):
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    if key == "thinking":
        if value not in THINKING_MODES:
            raise ValueError(f"thinking must be one of {', '.join(THINKING_MODES)}")
        return value
    if key == "drop_params":
        if not isinstance(value, list) or not all(isinstance(p, str) and p.strip() for p in value):
            raise ValueError("drop_params must be a list of field names")
        if len(value) > MAX_DROP_PARAMS:
            raise ValueError(f"drop_params takes at most {MAX_DROP_PARAMS} names")
        cleaned = [p.strip() for p in value]
        protected = {"model", "messages", "stream", "prompt", "input", "system"}
        if protected.intersection(cleaned):
            raise ValueError(f"drop_params cannot remove {', '.join(sorted(protected.intersection(cleaned)))}")
        return list(dict.fromkeys(cleaned))
    if key == "max_output_tokens":
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_OUTPUT_TOKENS_LIMIT:
            raise ValueError(f"max_output_tokens must be 1..{MAX_OUTPUT_TOKENS_LIMIT} or null")
        return value
    raise ValueError(f"unknown field '{key}'")


def validate(profiles: Any, *, partial: bool) -> dict:
    """Validate a ``{agent: profile}`` map. ``partial`` allows missing fields (overrides)."""
    if not isinstance(profiles, dict):
        raise ValueError("client profiles must be an object keyed by client id")
    out: dict[str, dict] = {}
    for agent, prof in profiles.items():
        if agent not in AGENT_IDS:
            raise ValueError(f"unknown client '{agent}'")
        if prof is None and partial:
            continue
        if not isinstance(prof, dict):
            raise ValueError(f"profile for '{agent}' must be an object")
        cleaned = {k: _clean_field(k, v) for k, v in prof.items()}
        if not partial:
            cleaned = {**default_profile(agent), **cleaned}
        if cleaned:
            out[agent] = cleaned
    return out


def parse_setting(raw: Optional[str]) -> dict:
    """The stored global set, validated; bad JSON or values fall back to defaults."""
    if not raw:
        return {}
    try:
        return validate(json.loads(raw), partial=True)
    except (ValueError, TypeError) as exc:
        logger.warning("CLIENT_PROFILES setting ignored: %s", exc)
        return {}


def effective(agent: str, global_set: dict, project_set: Optional[dict] = None) -> dict:
    """Default <- global <- project, field by field."""
    prof = default_profile(agent if agent in AGENT_IDS else "generic")
    prof.update(global_set.get(agent) or {})
    if project_set:
        prof.update(project_set.get(agent) or {})
    return prof


async def resolve(session, config_service, agent: str, owner_id: Optional[str]) -> dict:
    """Effective profile for this request. Never raises; disabled profile on error."""
    try:
        raw = await config_service.get_setting(session, SETTING_KEY, "")
        global_set = parse_setting(raw)
        project_set = None
        if owner_id and owner_id != "anonymous":
            from .policy_profiles import get_profile

            pp = await get_profile(session, owner_id)
            cp = (pp or {}).get("client_profiles") if isinstance(pp, dict) else getattr(pp, "client_profiles", None)
            if cp:
                try:
                    project_set = validate(cp, partial=True)
                except ValueError:
                    project_set = None
        return effective(agent, global_set, project_set)
    except Exception:  # pragma: no cover - a profile must never break a request
        logger.debug("client profile resolution failed", exc_info=True)
        return default_profile("generic")


# --------------------------------------------------------------------------- #
# Applying a profile
# --------------------------------------------------------------------------- #
def _add_concise_openai(body: dict) -> None:
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return
    first = msgs[0] if msgs else None
    if isinstance(first, dict) and first.get("role") in ("system", "developer"):
        content = first.get("content")
        if isinstance(content, str):
            if CONCISE_INSTRUCTION not in content:
                first["content"] = f"{content}\n\n{CONCISE_INSTRUCTION}"
            return
        if isinstance(content, list):
            if not any(isinstance(p, dict) and p.get("text") == CONCISE_INSTRUCTION for p in content):
                content.append({"type": "text", "text": CONCISE_INSTRUCTION})
            return
    msgs.insert(0, {"role": "system", "content": CONCISE_INSTRUCTION})


def _add_concise_anthropic(body: dict) -> None:
    system = body.get("system")
    if system is None or system == "":
        body["system"] = CONCISE_INSTRUCTION
    elif isinstance(system, str):
        if CONCISE_INSTRUCTION not in system:
            body["system"] = f"{system}\n\n{CONCISE_INSTRUCTION}"
    elif isinstance(system, list):
        if not any(isinstance(p, dict) and p.get("text") == CONCISE_INSTRUCTION for p in system):
            system.append({"type": "text", "text": CONCISE_INSTRUCTION})


def _cap_tokens(body: dict, cap: int, style: str) -> None:
    keys = ("max_tokens",) if style == "anthropic" else ("max_tokens", "max_completion_tokens", "max_output_tokens")
    present = [k for k in keys if isinstance(body.get(k), int) and not isinstance(body.get(k), bool)]
    if present:
        for k in present:
            body[k] = min(body[k], cap)
    else:
        body["max_tokens"] = cap


def apply_request(body: Any, profile: dict, *, style: str = "openai") -> tuple[Any, list[str]]:
    """Shaped copy of a chat request body, plus a list of what was applied.

    ``style`` is the wire format sent upstream: ``openai`` or ``anthropic``.
    """
    if not isinstance(body, dict) or not profile.get("enabled"):
        return body, []
    out = copy.deepcopy(body)
    applied: list[str] = []
    is_chat = isinstance(out.get("messages"), list)

    dropped = [p for p in profile.get("drop_params") or [] if p in out]
    for p in dropped:
        out.pop(p, None)
    if dropped:
        applied.append("drop:" + ",".join(dropped))

    if style == "openai" and profile.get("stream_usage") and out.get("stream") is True:
        opts = out.get("stream_options") if isinstance(out.get("stream_options"), dict) else {}
        if not opts.get("include_usage"):
            out["stream_options"] = {**opts, "include_usage": True}
            applied.append("stream_usage")

    if profile.get("concise") and is_chat:
        (_add_concise_anthropic if style == "anthropic" else _add_concise_openai)(out)
        applied.append("concise")

    cap = profile.get("max_output_tokens")
    if cap and is_chat:
        _cap_tokens(out, int(cap), style)
        applied.append(f"max_tokens<={cap}")
    return out, applied


def stream_flags(profile: dict, normalize_thinking: bool) -> tuple[bool, bool]:
    """``(normalize_thinking, strip_thinking)`` for the streaming wrapper."""
    if not profile.get("enabled"):
        return normalize_thinking, False
    mode = profile.get("thinking") or "passthrough"
    if mode == "reasoning_field":
        return True, False
    if mode == "strip":
        return True, True
    return normalize_thinking, False


def catalog() -> list[dict]:
    """Client list for the UI: id, label and the recommended profile."""
    return [{"id": a["id"], "label": a["label"], "recommended": default_profile(a["id"])} for a in AGENTS]
