"""Tier 2: Epoch-pinned structured compaction & APC-safe prompt assembly.

vLLM Automatic Prefix Caching (APC) chains block hashes from token 0 forward.
Editing a summary before conversation history on every turn creates a "cache
cliff" that kills KV reuse. Therefore:
- Static ``system`` / ``developer`` messages always stay first and untouched.
- Dynamic working summaries live in versioned **epochs** (``epoch N``) that
  only change when compaction crosses the trigger threshold — never per turn.
- Retrieved memories (Tier 3) are tail-appended immediately before the latest
  user message so the preceding prefix remains byte-identical across turns.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from ..services.body_budget import content_to_text
from .retrieval import RetrievedMemory, format_retrieved_block
from .session import extract_active_task
from .tokens import estimate_messages_tokens

logger = logging.getLogger(__name__)

_INSTRUCTION_ROLES = ("system", "developer")
_PATH_RE = re.compile(r"(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]+\.[A-Za-z0-9]+")
_ERR_RE = re.compile(r"\b(traceback|error|exception|failed|failure|panic)\b", re.I)

STRUCTURED_SUMMARY_SYSTEM = (
    "You compact coding-agent conversation history into a concise structured JSON object. "
    "Return ONLY valid JSON with keys: "
    '{"objective": str, "decisions": [str], "files_modified": [str], '
    '"commands_and_tests": [str], "errors_and_resolutions": [str], '
    '"unresolved": [str], "notes": str}. '
    "Keep exact file paths, symbols, git URLs, test outcomes, and constraints. "
    "Never invent details and never answer the user."
)

SummarizeFn = Callable[[str, Optional[dict[str, Any]]], Awaitable[Optional[dict[str, Any]]]]


@dataclass
class SplitResult:
    system_prefix: list[dict[str, Any]]
    middle: list[dict[str, Any]]
    tail: list[dict[str, Any]]


@dataclass
class CompactionResult:
    epoch: int
    summary: dict[str, Any]
    messages: list[dict[str, Any]]
    tokens_before: int
    tokens_after: int
    used_llm: bool = False
    preserved_previous: bool = False
    detail: str = ""


def split_prompt_sections(
    messages: list[dict[str, Any]],
    *,
    keep_recent_turns: int = 8,
) -> SplitResult:
    """Split messages into immutable system prefix, compactable middle, and preserved tail.

    Ensures a tool message is never separated from its preceding assistant
    ``tool_calls`` message at the middle/tail boundary.
    """
    sys_end = 0
    while sys_end < len(messages) and isinstance(messages[sys_end], dict) and messages[sys_end].get("role") in _INSTRUCTION_ROLES:
        sys_end += 1

    system_prefix = list(messages[:sys_end])
    rest = list(messages[sys_end:])
    if len(rest) <= keep_recent_turns:
        return SplitResult(system_prefix=system_prefix, middle=[], tail=rest)

    cut = max(0, len(rest) - keep_recent_turns)
    # Never start tail on an orphaned tool result message.
    while cut > 0 and isinstance(rest[cut], dict) and rest[cut].get("role") == "tool":
        cut -= 1
    # Also avoid starting tail on Anthropic tool_result-only user message.
    while cut > 0 and isinstance(rest[cut], dict) and rest[cut].get("role") == "user":
        c = rest[cut].get("content")
        if isinstance(c, list) and c and all(isinstance(p, dict) and p.get("type") == "tool_result" for p in c):
            cut -= 1
        else:
            break

    return SplitResult(system_prefix=system_prefix, middle=rest[:cut], tail=rest[cut:])


def extractive_summary(
    middle: list[dict[str, Any]],
    *,
    previous: Optional[dict[str, Any]] = None,
    ref_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Deterministic fallback summary when no helper LLM is configured or available."""
    prev = dict(previous or {})
    paths: set[str] = set(prev.get("files_modified") or [])
    decisions: list[str] = list(prev.get("decisions") or [])
    errors: list[str] = list(prev.get("errors_and_resolutions") or [])
    notes: list[str] = []

    for msg in middle:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "unknown")
        text = " ".join(content_to_text(msg.get("content")).split())
        if not text:
            continue
        for p in _PATH_RE.findall(text):
            paths.add(p)
        if role == "user" and len(decisions) < 12:
            decisions.append(text[:180])
        elif _ERR_RE.search(text[:1000]) and len(errors) < 8:
            errors.append(text[:220])
        elif role == "assistant" and len(notes) < 8:
            notes.append(text[:200])

    all_refs = list(dict.fromkeys(list(prev.get("ref_ids") or []) + list(ref_ids or [])))[:32]
    objective = prev.get("objective") or extract_active_task(middle) or ""
    return {
        "objective": objective[:400],
        "decisions": decisions[-12:],
        "files_modified": sorted(paths)[:32],
        "commands_and_tests": list(prev.get("commands_and_tests") or [])[-10:],
        "errors_and_resolutions": errors[-8:],
        "unresolved": list(prev.get("unresolved") or [])[-8:],
        "notes": " | ".join(notes)[:800],
        "ref_ids": all_refs,
    }


def format_epoch_message(epoch: int, summary: dict[str, Any]) -> dict[str, Any]:
    """Render a compact, stable epoch summary message."""
    lines = [f"[Compacted context — epoch {epoch}]"]
    if summary.get("objective"):
        lines.append(f"Objective: {summary['objective']}")
    if summary.get("decisions"):
        lines.append("Decisions / user requirements:\n- " + "\n- ".join(str(x) for x in summary["decisions"][:12]))
    if summary.get("files_modified"):
        lines.append("Files referenced/modified: " + ", ".join(str(x) for x in summary["files_modified"][:32]))
    if summary.get("commands_and_tests"):
        lines.append("Commands/tests:\n- " + "\n- ".join(str(x) for x in summary["commands_and_tests"][:10]))
    if summary.get("errors_and_resolutions"):
        lines.append("Errors:\n- " + "\n- ".join(str(x) for x in summary["errors_and_resolutions"][:8]))
    if summary.get("unresolved"):
        lines.append("Unresolved:\n- " + "\n- ".join(str(x) for x in summary["unresolved"][:8]))
    if summary.get("notes"):
        lines.append(f"Notes: {summary['notes']}")
    if summary.get("ref_ids"):
        lines.append("Archived refs (retrievable via gateway_context_retrieve): " + ", ".join(str(x) for x in summary["ref_ids"][:20]))
    return {"role": "user", "content": "\n".join(lines)}


def build_epoch_prompt(
    *,
    system_prefix: list[dict[str, Any]],
    epoch: int,
    summary: Optional[dict[str, Any]],
    tail: list[dict[str, Any]],
    retrieved: Optional[list[RetrievedMemory]] = None,
) -> list[dict[str, Any]]:
    """Assemble prompt in APC-safe order.

    1. ``system_prefix`` (byte-identical immutable prefix)
    2. ``epoch`` block (changes ONLY when compaction epoch flips)
    3. ``tail`` turns (except final message when retrieved memories are injected)
    4. optional ``retrieved`` block (tail-appended right before final user message)
    5. final message
    """
    out: list[dict[str, Any]] = list(system_prefix)
    if epoch > 0 and summary:
        out.append(format_epoch_message(epoch, summary))
    if retrieved and tail:
        mem_block = format_retrieved_block(retrieved)
        if mem_block:
            out.extend(tail[:-1])
            out.append({"role": "user", "content": mem_block})
            out.append(tail[-1])
            return out
    out.extend(tail)
    return out


def parse_summary_json(raw: str) -> Optional[dict[str, Any]]:
    """Best-effort parse of a JSON object returned by a summarization model."""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start: end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _render_middle_transcript(middle: list[dict[str, Any]], max_chars: int = 40_000) -> str:
    parts: list[str] = []
    used = 0
    for msg in middle:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "unknown")
        content = content_to_text(msg.get("content"))
        line = f"[{role}] {content}"
        if used + len(line) > max_chars:
            remain = max(0, max_chars - used)
            if remain > 64:
                parts.append(line[:remain] + "…")
            break
        parts.append(line)
        used += len(line)
    return "\n\n".join(parts)


async def compact_messages(
    messages: list[dict[str, Any]],
    *,
    current_epoch: int,
    previous_summary: Optional[dict[str, Any]] = None,
    keep_recent_turns: int = 8,
    ref_ids: Optional[list[str]] = None,
    summarize_fn: Optional[SummarizeFn] = None,
    tools: Any = None,
) -> CompactionResult:
    """Compact older middle turns into the next epoch summary.

    Never throws and never clobbers ``previous_summary`` if summarization fails
    without producing a smaller prompt.
    """
    tokens_before = estimate_messages_tokens(messages, tools=tools)
    split = split_prompt_sections(messages, keep_recent_turns=keep_recent_turns)
    if not split.middle:
        return CompactionResult(
            epoch=current_epoch,
            summary=previous_summary or {},
            messages=messages,
            tokens_before=tokens_before,
            tokens_after=tokens_before,
            preserved_previous=True,
            detail="no_compactable_middle",
        )

    used_llm = False
    summary: Optional[dict[str, Any]] = None
    if summarize_fn is not None:
        transcript = _render_middle_transcript(split.middle)
        try:
            summary = await summarize_fn(transcript, previous_summary)
            if isinstance(summary, dict) and summary:
                used_llm = True
        except Exception as exc:
            logger.warning("context compaction LLM call failed (%s); falling back to extractive summary", exc)
            summary = None

    if not summary:
        summary = extractive_summary(split.middle, previous=previous_summary, ref_ids=ref_ids)
    elif ref_ids:
        summary["ref_ids"] = list(dict.fromkeys(list(summary.get("ref_ids") or []) + list(ref_ids)))[:32]

    next_epoch = current_epoch + 1
    rebuilt = build_epoch_prompt(
        system_prefix=split.system_prefix,
        epoch=next_epoch,
        summary=summary,
        tail=split.tail,
    )
    tokens_after = estimate_messages_tokens(rebuilt, tools=tools)
    if tokens_after >= tokens_before:
        return CompactionResult(
            epoch=current_epoch,
            summary=previous_summary or {},
            messages=messages,
            tokens_before=tokens_before,
            tokens_after=tokens_before,
            preserved_previous=True,
            detail="no_reduction",
        )

    return CompactionResult(
        epoch=next_epoch,
        summary=summary,
        messages=rebuilt,
        tokens_before=tokens_before,
        tokens_after=tokens_after,
        used_llm=used_llm,
        detail="llm_summary" if used_llm else "extractive_summary",
    )


# --------------------------------------------------------------------------- #
# Background leader-only compaction queue
# --------------------------------------------------------------------------- #
_BG_QUEUE: "asyncio.Queue[dict[str, Any]]" = asyncio.Queue(maxsize=256)
_PENDING_KEYS: set[tuple[str, str]] = set()


def enqueue_compaction(
    *,
    owner_id: str,
    session_id: str,
    model: str,
    messages: list[dict[str, Any]],
    expected_version: int,
    current_epoch: int,
    previous_summary: Optional[dict[str, Any]],
    keep_recent_turns: int,
    summary_model: str = "",
) -> bool:
    """Queue a non-blocking background compaction job (deduplicated per session)."""
    key = (owner_id, session_id)
    if key in _PENDING_KEYS:
        return False
    try:
        _BG_QUEUE.put_nowait({
            "owner_id": owner_id,
            "session_id": session_id,
            "model": model,
            "messages": messages,
            "expected_version": expected_version,
            "current_epoch": current_epoch,
            "previous_summary": previous_summary,
            "keep_recent_turns": keep_recent_turns,
            "summary_model": summary_model,
        })
        _PENDING_KEYS.add(key)
        return True
    except asyncio.QueueFull:
        return False


async def _run_job(job: dict[str, Any]) -> None:
    from ..database import get_session_context
    from .store import ContextStore

    owner_id = job["owner_id"]
    session_id = job["session_id"]
    store = ContextStore()
    token = await store.acquire_compaction_lock(owner_id, session_id, ttl_s=120)
    if token is None:
        return
    t0 = time.perf_counter()
    try:
        res = await compact_messages(
            job["messages"],
            current_epoch=job["current_epoch"],
            previous_summary=job["previous_summary"],
            keep_recent_turns=job["keep_recent_turns"],
        )
        if res.preserved_previous:
            return
        async with get_session_context() as db:
            promoted = await store.promote_epoch_cas(
                owner_id,
                session_id,
                expected_version=job["expected_version"],
                new_epoch=res.epoch,
                new_tokens=res.tokens_after,
                summary=res.summary,
                db=db,
            )
            if promoted:
                await store.record_event(
                    owner_id,
                    session_id,
                    epoch=res.epoch,
                    strategy="compact",
                    tokens_before=res.tokens_before,
                    tokens_after=res.tokens_after,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    detail=f"bg:{res.detail}",
                    db=db,
                )
    finally:
        await store.release_compaction_lock(owner_id, session_id, token)


async def compaction_loop() -> None:
    """Background worker that consumes queued compaction jobs (leader-gated)."""
    from ..observability.leader import is_leader

    while True:
        job = await _BG_QUEUE.get()
        key = (job["owner_id"], job["session_id"])
        try:
            if await is_leader():
                await _run_job(job)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("background context compaction error: %s", exc)
        finally:
            _PENDING_KEYS.discard(key)
            _BG_QUEUE.task_done()
