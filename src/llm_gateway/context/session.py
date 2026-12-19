"""Tenant-scoped session resolution, message prefix hashing, and fork detection.

Reuses ``observability.agents.extract_run_context`` and
``routing.prefix_aware.session_from_headers`` so context sessions share the same
identity semantics as Agent Intelligence and prefix-aware sticky routing.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from ..observability.agents import extract_run_context
from ..routing.prefix_aware import session_from_headers
from ..services.body_budget import content_to_text

_INSTRUCTION_ROLES = ("system", "developer")
_SCOPE_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_.\-]")


def _clean_scope(value: Any, maxlen: int = 24) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = _SCOPE_CLEAN_RE.sub("_", value.strip()).strip("_")
    if not cleaned or cleaned.lower() in ("unknown", "generic"):
        return None
    return cleaned[:maxlen]


def _cap_session_id(sid: str, maxlen: int = 128) -> str:
    if len(sid) <= maxlen:
        return sid
    digest = hashlib.blake2b(sid.encode("utf-8"), digest_size=8).hexdigest()
    return f"{sid[: maxlen - len(digest) - 2]}::{digest}"


def scope_session_id(
    base_sid: str,
    *,
    agent: Optional[str] = None,
    parent_agent: Optional[str] = None,
    run_id: Optional[str] = None,
) -> str:
    """Namespace a session id by parent_agent, agent, and distinct subagent run_id.

    Guarantees that a parent coding agent and its subagents (even when sharing
    the same ``x-llm-gateway-session-id``) never share or pollute each other's
    Redis keys, epoch summaries, archived tool blobs, or retrieval scope.
    """
    parts = [base_sid.strip()]
    p = _clean_scope(parent_agent)
    a = _clean_scope(agent)
    r = _clean_scope(run_id, maxlen=32)
    if p:
        parts.append(f"p:{p}")
    if a:
        parts.append(f"a:{a}")
    if r and r != base_sid.strip():
        parts.append(f"r:{r}")
    return _cap_session_id("::".join(parts))


def tenant_hash(owner_id: Optional[str]) -> str:
    """Short deterministic tenant key segment used in all Redis keys."""
    raw = (owner_id or "anonymous").strip() or "anonymous"
    return hashlib.blake2b(f"ctx-tenant:{raw}".encode("utf-8"), digest_size=8).hexdigest()


def _canon_msg(msg: Any) -> bytes:
    """Deterministic serialization of one message (dropping cache_control markers)."""
    def _strip(val: Any) -> Any:
        if isinstance(val, dict):
            return {k: _strip(v) for k, v in val.items() if k != "cache_control"}
        if isinstance(val, list):
            return [_strip(v) for v in val]
        return val

    try:
        return json.dumps(_strip(msg), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    except (TypeError, ValueError):
        return repr(msg).encode("utf-8", errors="replace")


def compute_prefix_hashes(
    messages: list[dict[str, Any]],
    *,
    model: str = "",
    owner_id: str = "anonymous",
) -> list[str]:
    """Chained blake2b-128 hex hashes over ``messages`` (scoped by tenant + model)."""
    t = tenant_hash(owner_id)
    h = hashlib.blake2b(f"ctx-p1|{t}|{model}".encode("utf-8"), digest_size=16)
    out: list[str] = []
    for msg in messages:
        data = _canon_msg(msg)
        h = h.copy()
        h.update(len(data).to_bytes(4, "big"))
        h.update(data)
        out.append(h.hexdigest())
    return out


def stable_prefix_hash(
    messages: list[dict[str, Any]],
    *,
    tools: Any = None,
    model: str = "",
    owner_id: str = "anonymous",
) -> str:
    """Hash of the immutable prefix (system/developer messages + tool definitions)."""
    t = tenant_hash(owner_id)
    h = hashlib.blake2b(f"ctx-sys|{t}|{model}".encode("utf-8"), digest_size=16)
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") in _INSTRUCTION_ROLES:
            data = _canon_msg(msg)
            h.update(len(data).to_bytes(4, "big"))
            h.update(data)
        else:
            break
    if tools is not None:
        tdata = _canon_msg(tools)
        h.update(len(tdata).to_bytes(4, "big"))
        h.update(tdata)
    return h.hexdigest()


@dataclass(frozen=True)
class Relation:
    """How the incoming message list relates to the last stored prefix."""

    kind: str  # "new" | "append" | "retry" | "fork"
    matched_len: int = 0


def classify_relation(
    prev_prefix_hash: Optional[str],
    prev_len: int,
    new_hashes: list[str],
) -> Relation:
    """Compare incoming message prefix hashes against the last persisted session state."""
    if not prev_prefix_hash or not new_hashes:
        return Relation(kind="new", matched_len=0)
    if len(new_hashes) == prev_len and new_hashes[-1] == prev_prefix_hash:
        return Relation(kind="retry", matched_len=prev_len)
    if len(new_hashes) > prev_len and prev_len > 0 and new_hashes[prev_len - 1] == prev_prefix_hash:
        return Relation(kind="append", matched_len=prev_len)
    if prev_prefix_hash in new_hashes:
        idx = new_hashes.index(prev_prefix_hash) + 1
        return Relation(kind="append", matched_len=idx)
    return Relation(kind="fork", matched_len=0)


def resolve_session_id(
    headers: Any,
    body: Optional[dict[str, Any]],
    *,
    owner_id: Optional[str] = None,
    model: str = "",
    isolate_agents: bool = True,
) -> Optional[str]:
    """Derive a stable, agent- and subagent-isolated conversation/session id.

    Priority:
    1. Explicit headers (``x-llm-gateway-session-id`` / ``x-llm-gateway-run-id`` / ``x-deziss-*``)
    2. Body session signals via ``observability.agents.extract_run_context``
    3. Deterministic conversation root hash over system prompt + first user message
       (only when >= 2 messages exist so stateless one-shots don't pollute sessions).

    When ``isolate_agents=True`` (default), appends ``parent_agent``, ``agent``,
    and distinct ``run_id`` segments so every coding agent and subagent keeps
    strictly separate context memory even when sharing one parent session header.
    """
    detected_agent: Optional[str] = None
    if isolate_agents and headers:
        try:
            from ..services.agent_detector import detect_client

            name, _ = detect_client(headers)
            if isinstance(name, str) and name.strip() and name.strip().lower() not in ("unknown", "generic"):
                detected_agent = name.strip()
        except Exception:
            detected_agent = None

    ctx = (
        extract_run_context(headers or {}, body or {}, agent_name=detected_agent, owner_id=owner_id)
        if (headers is not None or isinstance(body, dict))
        else None
    )
    agent = (ctx or {}).get("agent") if isolate_agents else None
    parent_agent = (ctx or {}).get("parent_agent") if isolate_agents else None
    explicit_run_id = None
    if isolate_agents and headers:
        for hname in ("x-llm-gateway-run-id", "x-deziss-run-id"):
            val = headers.get(hname)
            if isinstance(val, str) and val.strip():
                explicit_run_id = val.strip()
                break
    run_id = explicit_run_id

    hdr_sid = session_from_headers(headers)
    if hdr_sid:
        if isolate_agents:
            return scope_session_id(hdr_sid, agent=agent, parent_agent=parent_agent, run_id=run_id)
        return _cap_session_id(hdr_sid)

    if ctx:
        sid = ctx.get("session_key") or ctx.get("run_id")
        if isinstance(sid, str) and sid.strip():
            base = sid.strip()[:128]
            if isolate_agents:
                return scope_session_id(base, agent=agent, parent_agent=parent_agent, run_id=run_id)
            return base

    if isinstance(body, dict):
        msgs = body.get("messages")
        if isinstance(msgs, list) and len(msgs) >= 2:
            # Anchor on system prompt + first non-system message so multi-turn
            # stateless clients that resend full history resolve to one session.
            sys_parts = [m for m in msgs if isinstance(m, dict) and m.get("role") in _INSTRUCTION_ROLES]
            first_user = next(
                (m for m in msgs if isinstance(m, dict) and m.get("role") not in _INSTRUCTION_ROLES),
                None,
            )
            if first_user is not None:
                h = hashlib.blake2b(
                    f"auto|{tenant_hash(owner_id)}|{model}".encode("utf-8"),
                    digest_size=12,
                )
                for p in sys_parts:
                    h.update(_canon_msg(p))
                h.update(_canon_msg(first_user))
                base = f"auto:{h.hexdigest()}"
                if isolate_agents:
                    return scope_session_id(base, agent=agent, parent_agent=parent_agent, run_id=run_id)
                return base
    return None


def extract_active_task(messages: list[dict[str, Any]], max_chars: int = 500) -> Optional[str]:
    """Short label describing the active user objective (latest non-tool user text)."""
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        raw = msg.get("content")
        # Skip Anthropic user envelopes that only hold tool_result blocks.
        if isinstance(raw, list) and all(
            isinstance(p, dict) and p.get("type") == "tool_result" for p in raw
        ):
            continue
        text = " ".join(content_to_text(raw).split())
        if text:
            return text[:max_chars]
    return None
