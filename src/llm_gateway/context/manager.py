"""Main orchestration entry points for the Redis Context Manager (RCM).

Called from ``routers/proxy.py`` and ``routers/v2_proxy.py`` before
``preflight_context`` (and optionally after response for cache-hit tracking).
Always fail-open: any unexpected error returns the original request unchanged.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from ..services.context_window import context_limit
from .compactor import (
    SummarizeFn,
    build_epoch_prompt,
    compact_messages,
    enqueue_compaction,
    split_prompt_sections,
)
from .metrics import record_cache_hit, record_observation
from .retrieval import rank_memories
from .session import (
    classify_relation,
    compute_prefix_hashes,
    extract_active_task,
    resolve_session_id,
)
from .settings import ContextConfig, load_context_config
from .store import ContextStore
from .tool_clear import clear_stale_tool_results, has_context_retrieve_tool
from .tokens import count_tokens, estimate_messages_tokens

logger = logging.getLogger(__name__)

CTX_SESSION_HEADER = "X-Gateway-Context-Session"
CTX_MODE_HEADER = "X-Gateway-Context-Mode"
CTX_UTIL_HEADER = "X-Gateway-Context-Utilization"
CTX_EPOCH_HEADER = "X-Gateway-Context-Epoch"
CTX_SAVED_HEADER = "X-Gateway-Context-Tokens-Saved"


@dataclass
class ContextPlan:
    mode: str = "off"
    session_id: Optional[str] = None
    body: Any = None
    action: str = "none"  # "none" | "observe" | "clear_tools" | "compact" | "hybrid"
    mutated: bool = False
    epoch: int = 0
    tokens_before: int = 0
    tokens_after: int = 0
    items_affected: int = 0
    util_pct: Optional[float] = None
    is_fork: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    detail: str = ""


def _requested_output_tokens(body: dict[str, Any]) -> int:
    """Extract positive output token reservation from max_completion_tokens or max_tokens."""
    for key in ("max_completion_tokens", "max_tokens"):
        val = body.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return 0


def _effective_context_limit(limit: Optional[int], reserved: int) -> Optional[int]:
    """Subtract requested output tokens from context limit, keeping available budget > 0."""
    if not limit or limit <= 0 or reserved <= 0:
        return limit
    max_reserve = max(0, limit - max(1, limit // 2))
    return max(1, limit - min(reserved, max_reserve))


async def prepare_context(
    *,
    request: Any,
    body: Any,
    model: str,
    backend: Any,
    headers: Optional[dict[str, str]] = None,
    session: Any = None,
    owner_id: str = "anonymous",
    config_service: Any = None,
    client_id: Optional[str] = None,
    key_hash: Optional[str] = None,
    api_key_prefix: Optional[str] = None,
    cfg: Optional[ContextConfig] = None,
    store: Optional[ContextStore] = None,
    summarize_fn: Optional[SummarizeFn] = None,
    max_context_override: Optional[int] = None,
) -> ContextPlan:
    """Inspect and (when enabled) optimize a chat/messages body before dispatch."""
    plan = ContextPlan(body=body)
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return plan

    try:
        req_user = getattr(getattr(request, "state", None), "user", None)
        eff_key_hash = key_hash if key_hash is not None else getattr(req_user, "key_hash", None)
        eff_key_prefix = api_key_prefix if api_key_prefix is not None else getattr(req_user, "prefix", None)
        eff_key_hash = eff_key_hash if isinstance(eff_key_hash, str) and eff_key_hash else None
        eff_key_prefix = eff_key_prefix if isinstance(eff_key_prefix, str) and eff_key_prefix else None

        effective = cfg or await load_context_config(
            config_service,
            session,
            owner_id=owner_id,
            client_id=client_id,
            key_hash=eff_key_hash,
        )
        plan.mode = effective.mode
        if not effective.enabled:
            return plan

        t0 = time.perf_counter()
        messages = body["messages"]
        tools = body.get("tools")
        system = body.get("system")
        req_headers = getattr(request, "headers", None) or headers or {}
        sid = resolve_session_id(
            req_headers,
            body,
            owner_id=owner_id,
            model=model or "",
            isolate_agents=effective.isolate_agents,
        )
        plan.session_id = sid

        limit = max_context_override if max_context_override is not None else await context_limit(backend, model)
        reserved_output = _requested_output_tokens(body)
        effective_limit = _effective_context_limit(limit, reserved_output)
        tokens_before = await count_tokens(
            messages,
            tools=tools,
            system=system,
            backend=backend,
            model=model or "",
            headers=headers,
            use_upstream=effective.tokenize_enabled,
        )
        tokens_after = tokens_before
        util_pct = (tokens_before / effective_limit * 100.0) if (effective_limit and effective_limit > 0) else None
        plan.tokens_before = tokens_before
        plan.tokens_after = tokens_after
        plan.util_pct = round(util_pct, 1) if util_pct is not None else None

        active_store = store or ContextStore(
            redis_url=effective.redis_url,
            ttl_days=effective.session_ttl_days,
        )
        prev_state = (
            await active_store.get_session_state(owner_id, sid, db=session)
            if sid
            else None
        )
        hashes = compute_prefix_hashes(messages, model=model or "", owner_id=owner_id)
        rel = classify_relation(
            (prev_state or {}).get("prefix_hash"),
            int((prev_state or {}).get("prefix_len") or 0),
            hashes,
        )
        plan.is_fork = rel.kind == "fork"
        current_epoch = int((prev_state or {}).get("epoch") or 0)
        plan.epoch = current_epoch
        active_task = extract_active_task(messages)

        out_messages = messages
        archived_refs: list[str] = []
        action = "observe"
        items_affected = 0
        detail = rel.kind

        allow_retrieve_tool = has_context_retrieve_tool(tools)
        # Tier 1: Reversible tool-result clearing (zero LLM call, APC-safe stub replacement).
        # In compact / hybrid modes, wait until utilization reaches bg_summary_pct before
        # rewriting historical tool outputs so vLLM's Automatic Prefix Cache (APC) stays
        # intact across normal turns and coding agents do not re-read cleared files in loops.
        should_clear = effective.mode == "clear_tools" or (
            effective.mode in ("compact", "hybrid")
            and util_pct is not None
            and util_pct >= effective.bg_summary_pct
        )
        if should_clear and sid:
            clear_res = clear_stale_tool_results(
                out_messages,
                owner_id=owner_id,
                session_id=sid,
                min_bytes=effective.blob_min_bytes,
                keep_recent_pairs=effective.keep_recent_tool_pairs,
                preserve_recent_errors=effective.preserve_recent_errors,
                allow_retrieve_tool=allow_retrieve_tool,
            )
            if clear_res.cleared_count > 0:
                for blob in clear_res.blobs:
                    await active_store.put_blob(
                        owner_id,
                        sid,
                        ref_id=blob.ref_id,
                        content=blob.content,
                        kind="tool_output",
                        tool_name=blob.tool_name,
                        tool_call_id=blob.tool_call_id,
                        token_estimate=blob.token_estimate,
                        summary_stub=blob.summary_stub,
                        meta=blob.meta,
                        db=session,
                    )
                    archived_refs.append(blob.ref_id)
                out_messages = clear_res.messages
                tokens_after = estimate_messages_tokens(out_messages, tools=tools, system=system)
                items_affected += clear_res.cleared_count
                action = "clear_tools"
                detail = f"cleared={clear_res.cleared_count}"
                util_pct = (tokens_after / effective_limit * 100.0) if (effective_limit and effective_limit > 0) else util_pct

        # Tier 2: Epoch-pinned compaction (compact / hybrid)
        if effective.mode in ("compact", "hybrid") and sid and util_pct is not None:
            prev_summary = (prev_state or {}).get("summary_json")
            if util_pct >= effective.compact_trigger_pct:
                comp = await compact_messages(
                    out_messages,
                    current_epoch=current_epoch,
                    previous_summary=prev_summary,
                    keep_recent_turns=effective.keep_recent_turns,
                    ref_ids=archived_refs,
                    summarize_fn=summarize_fn,
                    tools=tools,
                )
                if not comp.preserved_previous:
                    promoted = await active_store.promote_epoch_cas(
                        owner_id,
                        sid,
                        expected_version=int((prev_state or {}).get("memory_version") or 1),
                        new_epoch=comp.epoch,
                        new_tokens=comp.tokens_after,
                        summary=comp.summary,
                        db=session,
                    )
                    if promoted:
                        out_messages = comp.messages
                        current_epoch = comp.epoch
                        plan.epoch = comp.epoch
                        tokens_after = comp.tokens_after
                        action = "compact"
                        detail = f"{detail};compact={comp.detail}" if detail else f"compact={comp.detail}"
            elif util_pct >= effective.bg_summary_pct and store is None:
                enqueue_compaction(
                    owner_id=owner_id,
                    session_id=sid,
                    model=model or "",
                    messages=out_messages,
                    expected_version=int((prev_state or {}).get("memory_version") or 1),
                    current_epoch=current_epoch,
                    previous_summary=prev_summary,
                    keep_recent_turns=effective.keep_recent_turns,
                    summary_model=effective.summary_model,
                )

        # Tier 3: Hybrid tail-appended retrieval (only when memories exist and task is active)
        if effective.mode == "hybrid" and sid and active_task and (archived_refs or (prev_state or {}).get("epoch", 0) > 0):
            candidates = await active_store.list_blobs(owner_id, sid, limit=50, db=session)
            if candidates:
                retrieved = rank_memories(active_task, candidates, top_k=3, token_budget=1500)
                if retrieved:
                    split = split_prompt_sections(out_messages, keep_recent_turns=len(out_messages))
                    # Insert retrieved block right before final message (tail-appended, APC-safe).
                    out_messages = build_epoch_prompt(
                        system_prefix=split.system_prefix,
                        epoch=0,
                        summary=None,
                        tail=split.tail,
                        retrieved=retrieved,
                    )
                    tokens_after = estimate_messages_tokens(out_messages, tools=tools, system=system)
                    action = "hybrid"
                    items_affected += len(retrieved)
                    detail = f"{detail};retrieved={len(retrieved)}"

        saved = max(0, tokens_before - tokens_after)
        mutated = out_messages is not messages
        plan.body = {**body, "messages": out_messages} if mutated else body
        plan.mutated = mutated
        plan.action = action
        plan.tokens_after = tokens_after
        plan.items_affected = items_affected
        plan.util_pct = round((tokens_after / effective_limit * 100.0), 1) if (effective_limit and effective_limit > 0) else plan.util_pct
        plan.detail = detail

        if sid:
            upsert_kwargs: dict[str, Any] = {
                "model": model or "",
                "max_context_tokens": limit,
                "current_tokens": tokens_after,
                "prefix_hash": hashes[-1] if hashes else None,
                "prefix_len": len(hashes),
                "tokens_saved_delta": saved,
                "active_task": active_task,
                "db": session,
            }
            if eff_key_prefix:
                upsert_kwargs["api_key_prefix"] = eff_key_prefix
            await active_store.upsert_session_state(owner_id, sid, **upsert_kwargs)
            if action != "observe" or plan.is_fork:
                await active_store.record_event(
                    owner_id,
                    sid,
                    epoch=current_epoch,
                    strategy="fork" if (action == "observe" and plan.is_fork) else action,
                    tokens_before=tokens_before,
                    tokens_after=tokens_after,
                    items_affected=items_affected,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    detail=detail,
                    db=session,
                )

        record_observation(
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            max_context=limit,
            strategy=action,
            outcome="applied" if mutated else "noop",
            is_fork=plan.is_fork,
        )

        hdrs: dict[str, str] = {CTX_MODE_HEADER: effective.mode}
        if sid:
            hdrs[CTX_SESSION_HEADER] = sid
        if plan.util_pct is not None:
            hdrs[CTX_UTIL_HEADER] = f"{plan.util_pct:.1f}"
        if current_epoch > 0:
            hdrs[CTX_EPOCH_HEADER] = str(current_epoch)
        if saved > 0:
            hdrs[CTX_SAVED_HEADER] = str(saved)
        plan.headers = hdrs
        return plan
    except Exception as exc:
        logger.warning("context manager failed open (%s); forwarding original prompt", exc)
        return ContextPlan(body=body)


def record_upstream_cache_usage(usage: Optional[dict[str, Any]]) -> None:
    """Record upstream APC hit ratio from OpenAI/vLLM or Anthropic usage dicts."""
    if not isinstance(usage, dict):
        return
    prompt_tokens = usage.get("prompt_tokens")
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if (
        isinstance(prompt_tokens, int)
        and not isinstance(prompt_tokens, bool)
        and isinstance(cached, int)
        and not isinstance(cached, bool)
        and prompt_tokens > 0
        and cached >= 0
    ):
        record_cache_hit(cached, prompt_tokens)
        return

    anth_cached = usage.get("cache_read_input_tokens")
    if isinstance(anth_cached, int) and not isinstance(anth_cached, bool) and anth_cached >= 0:
        anth_input = usage.get("input_tokens")
        anth_create = usage.get("cache_creation_input_tokens")
        in_tok = (
            anth_input
            if (isinstance(anth_input, int) and not isinstance(anth_input, bool) and anth_input > 0)
            else 0
        )
        cr_tok = (
            anth_create
            if (isinstance(anth_create, int) and not isinstance(anth_create, bool) and anth_create > 0)
            else 0
        )
        total_input = in_tok + cr_tok + anth_cached
        if total_input > 0:
            record_cache_hit(anth_cached, total_input)
