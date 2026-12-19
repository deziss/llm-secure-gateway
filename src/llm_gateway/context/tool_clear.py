"""Tier 1: Reversible tool-result clearing (Anthropic context-editing pattern).

Replaces large, stale raw tool outputs deep in the conversation history with
compact provenance stubs holding a ``ref_id`` so the original output stays
recoverable via ``gateway_context_retrieve`` or the admin retrieve API.

Key invariants:
- Zero LLM calls (fast, deterministic, free).
- Never modifies ``system`` / ``developer`` messages (immutable prefix).
- Never removes any ``role="tool"`` message or ``tool_result`` block, so every
  ``tool_call_id`` / ``tool_use_id`` stays paired and valid.
- Preserves the newest ``keep_recent_pairs`` tool results verbatim.
- Idempotent: already-cleared stubs (``[archived ref=ctx_...]``) are skipped.
"""
from __future__ import annotations

import copy
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from ..services.body_budget import approx_tokens, content_to_text

STUB_PREFIX = "[archived ref="
_ERROR_RE = re.compile(r"\b(traceback|error|exception|failed|failure|exit[_ ]code[=:\s]+[1-9]|panic)\b", re.I)
_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]+\.[A-Za-z0-9]+")


@dataclass
class ArchivedBlob:
    ref_id: str
    content: str
    tool_name: Optional[str]
    tool_call_id: Optional[str]
    byte_size: int
    token_estimate: int
    summary_stub: str
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class ClearResult:
    messages: list[dict[str, Any]]
    cleared_count: int = 0
    tokens_saved: int = 0
    blobs: list[ArchivedBlob] = field(default_factory=list)


def _is_stub(text: str) -> bool:
    return text.lstrip().startswith(STUB_PREFIX)


def _ref_id(owner_id: str, session_id: str, call_id: str, content: str) -> str:
    h = hashlib.blake2b(
        f"{owner_id}|{session_id}|{call_id}|{len(content)}".encode("utf-8"),
        digest_size=8,
    )
    h.update(content[:256].encode("utf-8", errors="replace"))
    return f"ctx_{h.hexdigest()}"


def has_context_retrieve_tool(tools: Any) -> bool:
    """True when ``gateway_context_retrieve`` is actually declared in ``body['tools']``."""
    if not isinstance(tools, list):
        return False
    for entry in tools:
        if not isinstance(entry, dict):
            continue
        fn = entry.get("function")
        name = fn.get("name") if isinstance(fn, dict) else entry.get("name")
        if name == "gateway_context_retrieve":
            return True
    return False


def _make_stub(
    ref_id: str,
    tool_name: Optional[str],
    byte_size: int,
    tokens: int,
    text: str,
    *,
    allow_retrieve_tool: bool = False,
) -> str:
    first_line = " ".join(text.strip().splitlines()[0].split())[:100] if text.strip() else ""
    tpart = f" tool={tool_name};" if tool_name else ""
    ppart = f" preview={first_line!r};" if first_line else ""
    tail = (
        f'retrieve via gateway_context_retrieve(ref_id="{ref_id}")'
        if allow_retrieve_tool
        else "original output omitted to save context"
    )
    return f"[archived ref={ref_id}; {byte_size}B (~{tokens} tok);{tpart}{ppart} {tail}]"


def _tool_name_map(messages: list[dict[str, Any]]) -> dict[str, str]:
    """Map tool_call_id / tool_use id -> tool name from assistant messages."""
    names: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("id"):
                fn = tc.get("function") or {}
                if isinstance(fn, dict) and fn.get("name"):
                    names[str(tc["id"])] = str(fn["name"])
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("id") and part.get("name"):
                    names[str(part["id"])] = str(part["name"])
    return names


def _extract_meta(text: str, tool_name: Optional[str]) -> dict[str, Any]:
    paths = sorted(set(_PATH_RE.findall(text)))[:16]
    return {
        "paths": paths,
        "tool_name": tool_name,
        "has_error": bool(_ERROR_RE.search(text[:4000])),
    }


def clear_stale_tool_results(
    messages: list[dict[str, Any]],
    *,
    owner_id: str,
    session_id: str,
    min_bytes: int = 2048,
    keep_recent_pairs: int = 4,
    preserve_recent_errors: bool = True,
    allow_retrieve_tool: bool = False,
) -> ClearResult:
    """Return a copy of ``messages`` with stale large tool outputs replaced by ref stubs."""
    if not messages:
        return ClearResult(messages=[], cleared_count=0, tokens_saved=0)

    names = _tool_name_map(messages)

    # Locate every tool result slot in chronological order: (msg_idx, block_idx_or_None).
    slots: list[tuple[int, Optional[int]]] = []
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role in ("system", "developer"):
            continue
        if role == "tool":
            slots.append((i, None))
        elif role == "user" and isinstance(msg.get("content"), list):
            for j, part in enumerate(msg["content"]):
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    slots.append((i, j))

    if len(slots) <= keep_recent_pairs:
        return ClearResult(messages=messages, cleared_count=0, tokens_saved=0)

    cutoff = len(slots) - max(0, keep_recent_pairs)
    candidates = slots[:cutoff]
    out = copy.deepcopy(messages)
    blobs: list[ArchivedBlob] = []
    cleared = 0
    saved = 0

    for rank, (mi, bi) in enumerate(candidates):
        msg = out[mi]
        if bi is None:
            raw_text = content_to_text(msg.get("content"))
            call_id = str(msg.get("tool_call_id") or "")
            tname = str(msg.get("name") or names.get(call_id) or "") or None
        else:
            block = msg["content"][bi]
            raw_text = content_to_text(block.get("content"))
            call_id = str(block.get("tool_use_id") or "")
            tname = names.get(call_id) or None

        if not raw_text or _is_stub(raw_text):
            continue
        byte_size = len(raw_text.encode("utf-8", errors="replace"))
        if byte_size < min_bytes:
            continue
        # Optionally protect recent errors just outside the keep_recent window.
        if preserve_recent_errors and rank >= max(0, cutoff - 2) and _ERROR_RE.search(raw_text[:2000]):
            continue

        orig_tok = approx_tokens(raw_text)
        rid = _ref_id(owner_id, session_id, call_id or f"m{mi}", raw_text)
        stub = _make_stub(
            rid,
            tname,
            byte_size,
            orig_tok,
            raw_text,
            allow_retrieve_tool=allow_retrieve_tool,
        )
        stub_tok = approx_tokens(stub)
        if stub_tok >= orig_tok:
            continue

        if bi is None:
            msg["content"] = stub
        else:
            msg["content"][bi]["content"] = stub

        blobs.append(ArchivedBlob(
            ref_id=rid,
            content=raw_text,
            tool_name=tname,
            tool_call_id=call_id or None,
            byte_size=byte_size,
            token_estimate=orig_tok,
            summary_stub=stub,
            meta=_extract_meta(raw_text, tname),
        ))
        cleared += 1
        saved += orig_tok - stub_tok

    if cleared == 0:
        return ClearResult(messages=messages, cleared_count=0, tokens_saved=0)
    return ClearResult(messages=out, cleared_count=cleared, tokens_saved=saved, blobs=blobs)
