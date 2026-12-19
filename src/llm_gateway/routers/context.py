"""Admin API for inspecting and controlling the Redis Context Manager (RCM)."""
from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.models import Role
from ..context import ContextStore, compact_messages, default_config, metrics_snapshot, rank_memories
from ..context.settings import VALID_MODES, load_context_config
from ..database import get_session
from ..models import ContextSession, Owner
from .admin import require_admin, require_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/context", tags=["context-manager"])


def _is_admin(user: Any) -> bool:
    role_val = user.role.value if hasattr(user.role, "value") else str(getattr(user, "role", ""))
    return bool(getattr(user, "is_superuser", False)) or str(role_val).upper() == Role.ADMIN.value


async def _allowed_owner_ids(session: AsyncSession, user: Any) -> Optional[set[str]]:
    """Return None for admins (all owners) or the set of owner IDs assigned to the user."""
    if _is_admin(user):
        return None
    res = await session.execute(select(Owner.id).where(Owner.user_id == str(user.id)))
    return set(res.scalars().all())


async def _ensure_owner_access(session: AsyncSession, user: Any, owner_id: str) -> None:
    """Enforce owner-level RBAC: admins access all owners; managers only their own owners."""
    if _is_admin(user):
        return
    res = await session.execute(select(Owner).where(Owner.id == owner_id))
    owner_obj = res.scalars().first()
    if not owner_obj or owner_obj.user_id != str(user.id):
        raise HTTPException(status_code=403, detail="Not authorized for this owner")


def _audit(user: Any, event: str, resource: str, *, decision: str = "allow", **meta: Any) -> None:
    """Emit a structured audit event without failing the request path."""
    try:
        from ..audit import get_audit_logger

        role_val = user.role.value if hasattr(user.role, "value") else str(getattr(user, "role", ""))
        get_audit_logger().log(
            event,
            getattr(user, "email", None),
            resource,
            decision,
            metadata={"by": getattr(user, "email", None), "role": str(role_val), **meta},
        )
    except Exception:  # pragma: no cover - audit must never break the endpoint
        logger.debug("context admin audit failed", exc_info=True)


class ContextSettingsIn(BaseModel):
    mode: Optional[str] = None
    blob_min_bytes: Optional[int] = None
    keep_recent_tool_pairs: Optional[int] = None
    keep_recent_turns: Optional[int] = None
    bg_summary_pct: Optional[int] = None
    compact_trigger_pct: Optional[int] = None
    target_pct: Optional[int] = None
    summary_model: Optional[str] = None
    embedding_model: Optional[str] = None
    tokenize_enabled: Optional[bool] = None


class CompactIn(BaseModel):
    owner_id: str
    messages: list[dict[str, Any]]
    keep_recent_turns: Optional[int] = None


class RetrieveIn(BaseModel):
    owner_id: str
    query: str = ""
    ref_id: Optional[str] = None
    top_k: int = 5
    token_budget: int = 2000


@router.get("/metrics")
async def get_context_metrics(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    from ..services.config_service import get_config_service

    cfg = await load_context_config(get_config_service(), session)
    return {
        "mode": cfg.mode,
        "valid_modes": list(VALID_MODES),
        "config": {
            "blob_min_bytes": cfg.blob_min_bytes,
            "keep_recent_tool_pairs": cfg.keep_recent_tool_pairs,
            "keep_recent_turns": cfg.keep_recent_turns,
            "bg_summary_pct": cfg.bg_summary_pct,
            "compact_trigger_pct": cfg.compact_trigger_pct,
            "target_pct": cfg.target_pct,
            "summary_model": cfg.summary_model,
            "embedding_model": cfg.embedding_model,
            "tokenize_enabled": cfg.tokenize_enabled,
        },
        "metrics": metrics_snapshot(),
    }


@router.put("/settings")
async def put_context_settings(
    body: ContextSettingsIn,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict[str, Any]:
    from sqlmodel import select

    from .. import cache_bus
    from ..models import SystemSetting, _utcnow
    from ..services.config_service import _settings_cache, get_config_service

    updates: dict[str, str] = {}
    if body.mode is not None:
        m = body.mode.strip().lower()
        if m not in VALID_MODES:
            raise HTTPException(status_code=400, detail=f"Invalid mode {body.mode!r}; expected one of {VALID_MODES}")
        updates["CONTEXT_MEMORY_MODE"] = m
    pairs = {
        "CONTEXT_BLOB_MIN_BYTES": body.blob_min_bytes,
        "CONTEXT_KEEP_RECENT_TOOL_PAIRS": body.keep_recent_tool_pairs,
        "CONTEXT_KEEP_RECENT_TURNS": body.keep_recent_turns,
        "CONTEXT_BG_SUMMARY_PCT": body.bg_summary_pct,
        "CONTEXT_COMPACT_TRIGGER_PCT": body.compact_trigger_pct,
        "CONTEXT_TARGET_PCT": body.target_pct,
        "CONTEXT_SUMMARY_MODEL": body.summary_model,
        "CONTEXT_EMBEDDING_MODEL": body.embedding_model,
        "CONTEXT_TOKENIZE_ENABLED": body.tokenize_enabled,
    }
    for key, val in pairs.items():
        if val is not None:
            updates[key] = str(val).lower() if isinstance(val, bool) else str(val)

    for key, val in updates.items():
        row = (await session.execute(select(SystemSetting).where(SystemSetting.key == key))).scalar_one_or_none()
        if row is None:
            session.add(SystemSetting(key=key, value=val))
        else:
            row.value = val
            row.updated_at = _utcnow()
            session.add(row)
    if updates:
        await session.commit()
        for key in updates:
            _settings_cache.invalidate(key)
            cache_bus.publish_invalidation("config.settings", key)
        _audit(
            user,
            "context_settings_updated",
            "context_settings",
            changed_keys=sorted(updates.keys()),
        )

    cfg = await load_context_config(get_config_service(), session)
    return {"mode": cfg.mode, "updated": bool(updates)}


@router.get("/sessions")
async def list_context_sessions(
    owner_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    store = ContextStore()
    if owner_id is not None:
        await _ensure_owner_access(session, user, owner_id)
        items = await store.list_sessions(session, owner_id=owner_id, limit=limit)
        return {"sessions": items, "count": len(items)}

    allowed = await _allowed_owner_ids(session, user)
    if allowed is None:
        items = await store.list_sessions(session, owner_id=None, limit=limit)
    elif not allowed:
        items = []
    elif len(allowed) == 1:
        items = await store.list_sessions(session, owner_id=next(iter(allowed)), limit=limit)
    else:
        stmt = (
            select(ContextSession)
            .where(ContextSession.owner_id.in_(allowed))
            .order_by(desc(ContextSession.updated_at))
            .limit(max(1, min(200, limit)))
        )
        rows = (await session.execute(stmt)).scalars().all()
        items = [
            {
                "owner_id": r.owner_id,
                "session_id": r.session_id,
                "model": r.model,
                "max_context_tokens": r.max_context_tokens,
                "current_tokens": r.current_tokens,
                "epoch": r.epoch,
                "memory_version": r.memory_version,
                "compaction_count": r.compaction_count,
                "tokens_saved_total": r.tokens_saved_total,
                "active_task": r.active_task,
                "last_compaction_at": r.last_compaction_at.isoformat() if r.last_compaction_at else None,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rows
        ]
    return {"sessions": items, "count": len(items)}


@router.get("/sessions/{session_id}")
async def get_context_session(
    session_id: str,
    owner_id: str = Query(..., description="Tenant owner_id owning this session"),
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    await _ensure_owner_access(session, user, owner_id)
    store = ContextStore()
    state = await store.get_session_state(owner_id, session_id, db=session)
    if state is None:
        raise HTTPException(status_code=404, detail="Context session not found")
    events = await store.list_events(session, owner_id=owner_id, session_id=session_id, limit=50)
    return {"session": state, "events": events}


@router.post("/sessions/{session_id}/compact")
async def manual_compact_session(
    session_id: str,
    body: CompactIn,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    await _ensure_owner_access(session, user, body.owner_id)
    cfg = default_config()
    store = ContextStore(redis_url=cfg.redis_url, ttl_days=cfg.session_ttl_days)
    prev = await store.get_session_state(body.owner_id, session_id, db=session)
    summarize_fn = None
    try:
        from ..context.compactor import build_llm_summarize_fn

        summarize_fn = build_llm_summarize_fn()
    except Exception as exc:
        logger.debug("LLM summarize_fn unavailable; using extractive compaction: %s", exc)
        summarize_fn = None

    res = await compact_messages(
        body.messages,
        current_epoch=int((prev or {}).get("epoch") or 0),
        previous_summary=(prev or {}).get("summary_json"),
        keep_recent_turns=body.keep_recent_turns or cfg.keep_recent_turns,
        summarize_fn=summarize_fn,
    )
    promoted = False
    if not res.preserved_previous:
        promoted = await store.promote_epoch_cas(
            body.owner_id,
            session_id,
            expected_version=int((prev or {}).get("memory_version") or 1),
            new_epoch=res.epoch,
            new_tokens=res.tokens_after,
            summary=res.summary,
            db=session,
        )
        if promoted:
            await store.record_event(
                body.owner_id,
                session_id,
                epoch=res.epoch,
                strategy="manual_compact",
                tokens_before=res.tokens_before,
                tokens_after=res.tokens_after,
                detail=res.detail,
                db=session,
            )
    _audit(
        user,
        "context_session_compacted",
        f"context_session:{body.owner_id}:{session_id}",
        owner_id=body.owner_id,
        session_id=session_id,
        epoch=res.epoch,
        promoted=promoted,
        tokens_before=res.tokens_before,
        tokens_after=res.tokens_after,
        used_llm=res.used_llm,
        detail=res.detail,
        message_count=len(body.messages),
    )
    return {
        "session_id": session_id,
        "owner_id": body.owner_id,
        "epoch": res.epoch,
        "promoted": promoted,
        "tokens_before": res.tokens_before,
        "tokens_after": res.tokens_after,
        "detail": res.detail,
        "summary": res.summary,
    }


@router.post("/sessions/{session_id}/retrieve")
async def retrieve_session_context(
    session_id: str,
    body: RetrieveIn,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    await _ensure_owner_access(session, user, body.owner_id)
    store = ContextStore()
    if body.ref_id:
        blob = await store.get_blob(body.owner_id, body.ref_id, db=session)
        if blob is None or blob.get("session_id") != session_id:
            raise HTTPException(status_code=404, detail="Context ref not found")
        _audit(
            user,
            "context_session_retrieved",
            f"context_session:{body.owner_id}:{session_id}",
            owner_id=body.owner_id,
            session_id=session_id,
            mode="ref",
            ref_id=body.ref_id,
        )
        return {"mode": "ref", "blob": blob}
    candidates = await store.list_blobs(body.owner_id, session_id, limit=100, db=session)
    ranked = rank_memories(body.query, candidates, top_k=body.top_k, token_budget=body.token_budget)
    _audit(
        user,
        "context_session_retrieved",
        f"context_session:{body.owner_id}:{session_id}",
        owner_id=body.owner_id,
        session_id=session_id,
        mode="hybrid",
        query_len=len(body.query),
        top_k=body.top_k,
        token_budget=body.token_budget,
        result_count=len(ranked),
    )
    return {
        "mode": "hybrid",
        "results": [
            {
                "ref_id": r.ref_id,
                "score": r.score,
                "kind": r.kind,
                "tool_name": r.tool_name,
                "paths": r.paths,
                "captured_at": r.captured_at,
                "repo_rev": r.repo_rev,
                "snippet": r.snippet,
                "token_estimate": r.token_estimate,
            }
            for r in ranked
        ],
    }


@router.delete("/sessions/{session_id}")
async def delete_context_session(
    session_id: str,
    owner_id: str = Query(..., description="Tenant owner_id owning this session"),
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    await _ensure_owner_access(session, user, owner_id)
    store = ContextStore()
    deleted = await store.delete_session(owner_id, session_id, db=session)
    _audit(
        user,
        "context_session_deleted",
        f"context_session:{owner_id}:{session_id}",
        owner_id=owner_id,
        session_id=session_id,
        deleted=deleted,
    )
    return {"session_id": session_id, "owner_id": owner_id, **deleted}


@router.delete("/tenants/{owner_id}")
async def delete_context_tenant(
    owner_id: str,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict[str, Any]:
    """GDPR purge endpoint: delete all stored context data for a tenant (admin only)."""
    try:
        from ..context.store import delete_tenant
    except ImportError as exc:
        raise HTTPException(
            status_code=501,
            detail="Tenant purge helper (delete_tenant) is not available",
        ) from exc
    deleted = await delete_tenant(owner_id, db=session)
    _audit(
        user,
        "context_tenant_deleted",
        f"context_tenant:{owner_id}",
        owner_id=owner_id,
        deleted=deleted,
    )
    return {"owner_id": owner_id, "deleted": deleted}
