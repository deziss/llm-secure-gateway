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
from ..context.settings import (
    VALID_MODES,
    load_context_config,
    resolve_effective_context_config,
    validate_context_override,
)
from ..database import get_session
from ..models import APIKey, ContextSession, Owner, _utcnow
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


async def _owner_meta_map(session: AsyncSession, owner_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Batch-load owner metadata (project_name, owner_type) in a single IN query."""
    if not owner_ids:
        return {}
    stmt = select(Owner.id, Owner.name, Owner.type).where(Owner.id.in_(owner_ids))
    rows = (await session.execute(stmt)).all()
    out: dict[str, dict[str, Any]] = {}
    for oid, name, otype in rows:
        type_val = otype.value if hasattr(otype, "value") else (str(otype) if otype is not None else None)
        out[oid] = {"project_name": name, "owner_type": type_val}
    return out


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


class ContextOverrideIn(BaseModel):
    config: Optional[dict[str, Any]] = None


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
    from ..models import SystemSetting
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
    else:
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
                    "api_key_prefix": r.api_key_prefix,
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

    if items:
        owner_ids = {str(it["owner_id"]) for it in items if it.get("owner_id")}
        meta_map = await _owner_meta_map(session, owner_ids)
        for it in items:
            meta = meta_map.get(str(it.get("owner_id") or ""))
            it["project_name"] = meta["project_name"] if meta else None
            it["owner_type"] = meta["owner_type"] if meta else None
            it.setdefault("api_key_prefix", None)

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
    meta = (await _owner_meta_map(session, {owner_id})).get(owner_id)
    state["project_name"] = meta["project_name"] if meta else None
    state["owner_type"] = meta["owner_type"] if meta else None
    state.setdefault("api_key_prefix", None)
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


@router.get("/overrides")
async def list_context_overrides(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """List all projects and API keys with explicit context_config overrides."""
    allowed = await _allowed_owner_ids(session, user)
    if allowed is not None and not allowed:
        return {"projects": [], "keys": []}

    owner_stmt = select(Owner).where(Owner.context_config.is_not(None))
    key_stmt = select(APIKey).where(APIKey.context_config.is_not(None))
    if allowed is not None:
        owner_stmt = owner_stmt.where(Owner.id.in_(allowed))
        key_stmt = key_stmt.where(APIKey.owner_id.in_(allowed))

    owners = (await session.execute(owner_stmt)).scalars().all()
    keys = (await session.execute(key_stmt)).scalars().all()

    meta_map: dict[str, dict[str, Any]] = {
        o.id: {
            "project_name": o.name,
            "owner_type": o.type.value if hasattr(o.type, "value") else (str(o.type) if o.type is not None else None),
        }
        for o in owners
    }
    missing_owner_ids = {k.owner_id for k in keys} - meta_map.keys()
    if missing_owner_ids:
        meta_map.update(await _owner_meta_map(session, missing_owner_ids))

    projects = [
        {
            "owner_id": o.id,
            "project_name": o.name,
            "owner_type": meta_map[o.id]["owner_type"],
            "config": o.context_config,
        }
        for o in owners
        if isinstance(o.context_config, dict) and bool(o.context_config)
    ]
    key_entries = [
        {
            "prefix": k.prefix,
            "owner_id": k.owner_id,
            "project_name": (meta_map.get(k.owner_id) or {}).get("project_name"),
            "is_active": k.is_active,
            "config": k.context_config,
        }
        for k in keys
        if isinstance(k.context_config, dict) and bool(k.context_config)
    ]
    return {"projects": projects, "keys": key_entries}


@router.get("/projects/{owner_id}/config")
async def get_project_context_config(
    owner_id: str,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return effective resolved context config for a project/owner."""
    from ..services.config_service import get_config_service

    owner = (await session.execute(select(Owner).where(Owner.id == owner_id))).scalars().first()
    if owner is None:
        raise HTTPException(status_code=404, detail="Owner not found")
    await _ensure_owner_access(session, user, owner_id)

    resolved = await resolve_effective_context_config(
        get_config_service(), session, owner_id=owner_id
    )
    return {
        **resolved,
        "owner_id": owner.id,
        "project_name": owner.name,
    }


@router.put("/projects/{owner_id}/config")
async def put_project_context_config(
    owner_id: str,
    body: ContextOverrideIn,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Set or clear a project/owner context config override."""
    from ..services.config_service import get_config_service

    owner = (await session.execute(select(Owner).where(Owner.id == owner_id))).scalars().first()
    if owner is None:
        raise HTTPException(status_code=404, detail="Owner not found")
    await _ensure_owner_access(session, user, owner_id)

    try:
        cleaned = validate_context_override(body.config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    owner_id_val = owner.id
    project_name = owner.name
    owner.context_config = cleaned
    owner.updated_at = _utcnow()
    session.add(owner)
    await session.commit()
    from ..context.settings import invalidate_project_override

    invalidate_project_override(owner_id_val)

    _audit(
        user,
        "context_project_config_updated",
        f"context_project:{owner_id_val}",
        owner_id=owner_id_val,
        cleared=cleaned is None,
        override_keys=sorted(cleaned.keys()) if isinstance(cleaned, dict) else [],
    )

    resolved = await resolve_effective_context_config(
        get_config_service(), session, owner_id=owner_id_val
    )
    return {
        **resolved,
        "owner_id": owner_id_val,
        "project_name": project_name,
    }


@router.get("/keys/{prefix}/config")
async def get_key_context_config(
    prefix: str,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return effective resolved context config for an API key."""
    from ..services.config_service import get_config_service

    key = (await session.execute(select(APIKey).where(APIKey.prefix == prefix))).scalars().first()
    if key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    await _ensure_owner_access(session, user, key.owner_id)

    resolved = await resolve_effective_context_config(
        get_config_service(), session, owner_id=key.owner_id, key_hash=key.key_hash
    )
    meta = (await _owner_meta_map(session, {key.owner_id})).get(key.owner_id)
    return {
        **resolved,
        "prefix": key.prefix,
        "owner_id": key.owner_id,
        "project_name": meta["project_name"] if meta else None,
    }


@router.put("/keys/{prefix}/config")
async def put_key_context_config(
    prefix: str,
    body: ContextOverrideIn,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Set or clear an API key context config override."""
    from ..services.config_service import get_config_service

    key = (await session.execute(select(APIKey).where(APIKey.prefix == prefix))).scalars().first()
    if key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    await _ensure_owner_access(session, user, key.owner_id)

    try:
        cleaned = validate_context_override(body.config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    key_prefix = key.prefix
    key_owner_id = key.owner_id
    key_hash = key.key_hash
    key.context_config = cleaned
    key.updated_at = _utcnow()
    session.add(key)
    await session.commit()
    from ..context.settings import invalidate_key_override

    invalidate_key_override(key_hash)

    _audit(
        user,
        "context_key_config_updated",
        f"context_key:{key_prefix}",
        owner_id=key_owner_id,
        prefix=key_prefix,
        cleared=cleaned is None,
        override_keys=sorted(cleaned.keys()) if isinstance(cleaned, dict) else [],
    )

    resolved = await resolve_effective_context_config(
        get_config_service(), session, owner_id=key_owner_id, key_hash=key_hash
    )
    meta = (await _owner_meta_map(session, {key_owner_id})).get(key_owner_id)
    return {
        **resolved,
        "prefix": key_prefix,
        "owner_id": key_owner_id,
        "project_name": meta["project_name"] if meta else None,
    }
