"""Hybrid Redis 8 + PostgreSQL store for the Redis Context Manager (RCM).

Design invariants:
1. Every Redis key and every DB query is scoped by ``owner_id`` / ``tenant_hash``
   so tenants can never read, overwrite, or search each other's memory.
2. Redis is a hot state / Stream / search layer; PostgreSQL is the durable
   source of truth for ``context_sessions``, ``context_blobs``, and
   ``context_events``. If Redis is unreachable, every operation fails open
   (degrading to Postgres or pass-through).
3. Compaction epoch promotions use a Redis Lua compare-and-swap (CAS) script
   on ``memory_version`` so concurrent workers cannot clobber a newer epoch.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ContextBlob, ContextEvent, ContextSession
from .session import tenant_hash

logger = logging.getLogger(__name__)

# Atomic epoch promotion: only advances if current memory_version matches expected.
_CAS_EPOCH_LUA = """
local cur = redis.call('HGET', KEYS[1], 'memory_version')
if not cur or tonumber(cur) == tonumber(ARGV[1]) then
    redis.call('HSET', KEYS[1],
        'epoch', ARGV[2],
        'memory_version', ARGV[3],
        'current_tokens', ARGV[4],
        'compaction_count', ARGV[5],
        'last_compaction_at', ARGV[6],
        'updated_at', ARGV[6]
    )
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[7]))
    redis.call('SET', KEYS[2], ARGV[8], 'EX', tonumber(ARGV[7]))
    return 1
end
return 0
"""

_redis_client: Any = None
_redis_url_used: str = ""
_redis_disabled_until: float = 0.0
_BLOB_CACHE_TTL_S = 86400  # 24h hot cache in Redis; durable copy stays in Postgres


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(dt: Optional[datetime]) -> str:
    return (dt or _utcnow()).isoformat()


def get_redis_url(override: str = "") -> str:
    return (override or os.getenv("CONTEXT_REDIS_URL") or os.getenv("REDIS_URL") or "").strip()


def _get_redis_client(redis_url: str = "", injected: Any = None) -> Any:
    if injected is not None:
        return injected
    import time
    global _redis_client, _redis_url_used, _redis_disabled_until
    url = get_redis_url(redis_url)
    if not url:
        return None
    if _redis_disabled_until > time.monotonic() and _redis_url_used == url:
        return None
    if _redis_client is not None and _redis_url_used == url:
        return _redis_client
    try:
        from redis.asyncio import from_url as redis_from_url

        _redis_client = redis_from_url(url, decode_responses=True, socket_timeout=2.0, socket_connect_timeout=2.0)
        _redis_url_used = url
        _redis_disabled_until = 0.0
        return _redis_client
    except Exception as exc:
        logger.warning("context store: Redis init failed (%s); degrading to DB/pass-through", exc)
        _redis_url_used = url
        _redis_disabled_until = time.monotonic() + 30.0
        return None


def _mark_redis_failure(exc: Exception) -> None:
    import time
    global _redis_disabled_until
    logger.warning("context store: Redis op failed (%s); backing off 30s", exc)
    _redis_disabled_until = time.monotonic() + 30.0


def _keys(owner_id: str, session_id: str) -> dict[str, str]:
    t = tenant_hash(owner_id)
    return {
        "tenant": t,
        "sess": f"ctx:{t}:sess:{session_id}",
        "ev": f"ctx:{t}:ev:{session_id}",
        "epoch_prefix": f"ctx:{t}:epoch:{session_id}",
        "lock": f"ctx:{t}:lock:{session_id}",
        "mem_prefix": f"ctx:{t}:mem:{session_id}",
    }


def _ref_key(owner_id: str, ref_id: str) -> str:
    return f"ctx:{tenant_hash(owner_id)}:ref:{ref_id}"


class ContextStore:
    """Hybrid Redis 8 + DB persistence helper for context sessions, blobs, and memories."""

    def __init__(self, *, redis_client: Any = None, redis_url: str = "", ttl_days: int = 7) -> None:
        self._injected_redis = redis_client
        self._redis_url = redis_url
        self._ttl_s = max(3600, int(ttl_days) * 86400)

    def _redis(self) -> Any:
        return _get_redis_client(self._redis_url, self._injected_redis)

    # ------------------------------------------------------------------ #
    # Session state
    # ------------------------------------------------------------------ #
    async def get_session_state(
        self,
        owner_id: str,
        session_id: str,
        db: Optional[AsyncSession] = None,
    ) -> Optional[dict[str, Any]]:
        k = _keys(owner_id, session_id)
        r = self._redis()
        if r is not None:
            try:
                data = await r.hgetall(k["sess"])
                if data:
                    epoch = int(data.get("epoch") or 0)
                    summary = None
                    if epoch > 0:
                        raw_ep = await r.get(f"{k['epoch_prefix']}:{epoch}")
                        if raw_ep:
                            try:
                                summary = json.loads(raw_ep)
                            except ValueError:
                                summary = None
                    return {
                        "owner_id": owner_id,
                        "tenant_hash": k["tenant"],
                        "session_id": session_id,
                        "model": data.get("model", ""),
                        "max_context_tokens": int(data["max_context_tokens"]) if data.get("max_context_tokens") else None,
                        "current_tokens": int(data.get("current_tokens") or 0),
                        "epoch": epoch,
                        "memory_version": int(data.get("memory_version") or 1),
                        "prefix_hash": data.get("prefix_hash") or None,
                        "prefix_len": int(data.get("prefix_len") or 0),
                        "compaction_count": int(data.get("compaction_count") or 0),
                        "tokens_saved_total": int(data.get("tokens_saved_total") or 0),
                        "active_task": data.get("active_task") or None,
                        "summary_json": summary,
                        "last_compaction_at": data.get("last_compaction_at") or None,
                        "updated_at": data.get("updated_at") or None,
                    }
            except Exception as exc:
                _mark_redis_failure(exc)

        if db is not None:
            row = (
                await db.execute(
                    select(ContextSession).where(
                        ContextSession.owner_id == owner_id,
                        ContextSession.session_id == session_id,
                    )
                )
            ).scalar_one_or_none()
            if row is not None:
                return {
                    "owner_id": row.owner_id,
                    "tenant_hash": row.tenant_hash,
                    "session_id": row.session_id,
                    "model": row.model,
                    "max_context_tokens": row.max_context_tokens,
                    "current_tokens": row.current_tokens,
                    "epoch": row.epoch,
                    "memory_version": row.memory_version,
                    "prefix_hash": row.prefix_hash,
                    "prefix_len": 0,
                    "compaction_count": row.compaction_count,
                    "tokens_saved_total": row.tokens_saved_total,
                    "active_task": row.active_task,
                    "summary_json": row.summary_json,
                    "last_compaction_at": row.last_compaction_at.isoformat() if row.last_compaction_at else None,
                    "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                }
        return None

    async def upsert_session_state(
        self,
        owner_id: str,
        session_id: str,
        *,
        model: str = "",
        max_context_tokens: Optional[int] = None,
        current_tokens: int = 0,
        prefix_hash: Optional[str] = None,
        prefix_len: int = 0,
        tokens_saved_delta: int = 0,
        active_task: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> dict[str, Any]:
        now = _utcnow()
        now_s = _iso(now)
        k = _keys(owner_id, session_id)
        existing = await self.get_session_state(owner_id, session_id, db=db)
        epoch = int((existing or {}).get("epoch") or 0)
        version = int((existing or {}).get("memory_version") or 1)
        compactions = int((existing or {}).get("compaction_count") or 0)
        saved_total = int((existing or {}).get("tokens_saved_total") or 0) + max(0, int(tokens_saved_delta))

        r = self._redis()
        if r is not None:
            try:
                mapping = {
                    "model": model or "",
                    "max_context_tokens": str(max_context_tokens or ""),
                    "current_tokens": str(max(0, int(current_tokens))),
                    "epoch": str(epoch),
                    "memory_version": str(version),
                    "prefix_hash": prefix_hash or "",
                    "prefix_len": str(max(0, int(prefix_len))),
                    "compaction_count": str(compactions),
                    "tokens_saved_total": str(saved_total),
                    "active_task": (active_task or "")[:500],
                    "updated_at": now_s,
                }
                await r.hset(k["sess"], mapping=mapping)
                await r.expire(k["sess"], self._ttl_s)
            except Exception as exc:
                _mark_redis_failure(exc)

        if db is not None:
            try:
                row = (
                    await db.execute(
                        select(ContextSession).where(
                            ContextSession.owner_id == owner_id,
                            ContextSession.session_id == session_id,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    row = ContextSession(
                        tenant_hash=k["tenant"],
                        owner_id=owner_id,
                        session_id=session_id,
                        model=model[:128],
                        max_context_tokens=max_context_tokens,
                        current_tokens=max(0, int(current_tokens)),
                        epoch=epoch,
                        memory_version=version,
                        prefix_hash=prefix_hash,
                        compaction_count=compactions,
                        tokens_saved_total=saved_total,
                        active_task=(active_task or None)[:500] if active_task else None,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(row)
                else:
                    row.model = model[:128] or row.model
                    if max_context_tokens is not None:
                        row.max_context_tokens = max_context_tokens
                    row.current_tokens = max(0, int(current_tokens))
                    row.prefix_hash = prefix_hash or row.prefix_hash
                    row.tokens_saved_total = int(row.tokens_saved_total or 0) + max(0, int(tokens_saved_delta))
                    if active_task:
                        row.active_task = active_task[:500]
                    row.updated_at = now
                await db.commit()
            except Exception as exc:
                logger.debug("context store: session DB upsert failed (%s)", exc)
                try:
                    await db.rollback()
                except Exception:
                    pass

        return {
            "owner_id": owner_id,
            "tenant_hash": k["tenant"],
            "session_id": session_id,
            "epoch": epoch,
            "memory_version": version,
            "current_tokens": max(0, int(current_tokens)),
            "compaction_count": compactions,
            "tokens_saved_total": saved_total,
            "summary_json": (existing or {}).get("summary_json"),
        }

    # ------------------------------------------------------------------ #
    # Atomic epoch promotion (CAS)
    # ------------------------------------------------------------------ #
    async def promote_epoch_cas(
        self,
        owner_id: str,
        session_id: str,
        *,
        expected_version: int,
        new_epoch: int,
        new_tokens: int,
        summary: dict[str, Any],
        db: Optional[AsyncSession] = None,
    ) -> bool:
        """Atomically publish a new compaction epoch if ``memory_version`` still matches."""
        now = _utcnow()
        now_s = _iso(now)
        new_version = int(expected_version) + 1
        k = _keys(owner_id, session_id)
        summary_json = json.dumps(summary, ensure_ascii=False, default=str)
        promoted = False

        existing = await self.get_session_state(owner_id, session_id, db=db)
        new_compactions = int((existing or {}).get("compaction_count") or 0) + 1

        r = self._redis()
        if r is not None:
            try:
                res = await r.eval(
                    _CAS_EPOCH_LUA,
                    2,
                    k["sess"],
                    f"{k['epoch_prefix']}:{new_epoch}",
                    str(expected_version),
                    str(new_epoch),
                    str(new_version),
                    str(max(0, int(new_tokens))),
                    str(new_compactions),
                    now_s,
                    str(self._ttl_s),
                    summary_json,
                )
                promoted = bool(int(res or 0))
            except Exception as exc:
                _mark_redis_failure(exc)
                if db is None:
                    return False

        if db is not None and (promoted or r is None):
            try:
                row = (
                    await db.execute(
                        select(ContextSession).where(
                            ContextSession.owner_id == owner_id,
                            ContextSession.session_id == session_id,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    row = ContextSession(
                        tenant_hash=k["tenant"],
                        owner_id=owner_id,
                        session_id=session_id,
                        epoch=new_epoch,
                        memory_version=new_version,
                        current_tokens=max(0, int(new_tokens)),
                        compaction_count=1,
                        summary_json=summary,
                        last_compaction_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(row)
                    promoted = True
                elif int(row.memory_version or 1) == int(expected_version):
                    row.epoch = new_epoch
                    row.memory_version = new_version
                    row.current_tokens = max(0, int(new_tokens))
                    row.compaction_count = int(row.compaction_count or 0) + 1
                    row.summary_json = summary
                    row.last_compaction_at = now
                    row.updated_at = now
                    promoted = True
                else:
                    return False
                await db.commit()
            except Exception as exc:
                logger.warning("context store: epoch DB update failed (%s)", exc)
                try:
                    await db.rollback()
                except Exception:
                    pass
                return False
        return promoted

    # ------------------------------------------------------------------ #
    # Distributed lock for background compaction
    # ------------------------------------------------------------------ #
    async def acquire_compaction_lock(self, owner_id: str, session_id: str, ttl_s: int = 120) -> Optional[str]:
        r = self._redis()
        if r is None:
            return uuid.uuid4().hex
        token = uuid.uuid4().hex
        k = _keys(owner_id, session_id)
        try:
            ok = await r.set(k["lock"], token, ex=ttl_s, nx=True)
            return token if ok else None
        except Exception as exc:
            _mark_redis_failure(exc)
            return None

    async def release_compaction_lock(self, owner_id: str, session_id: str, token: Optional[str]) -> None:
        if not token:
            return
        r = self._redis()
        if r is None:
            return
        k = _keys(owner_id, session_id)
        try:
            cur = await r.get(k["lock"])
            if cur == token:
                await r.delete(k["lock"])
        except Exception as exc:
            _mark_redis_failure(exc)

    # ------------------------------------------------------------------ #
    # Immutable event stream & audit events
    # ------------------------------------------------------------------ #
    async def append_stream_event(
        self,
        owner_id: str,
        session_id: str,
        fields: dict[str, Any],
        *,
        maxlen: int = 2000,
    ) -> Optional[str]:
        r = self._redis()
        if r is None:
            return None
        k = _keys(owner_id, session_id)
        encoded = {
            str(key): (val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, default=str))
            for key, val in fields.items()
        }
        try:
            return await r.xadd(k["ev"], encoded, maxlen=maxlen, approximate=True)
        except Exception as exc:
            _mark_redis_failure(exc)
            return None

    async def record_event(
        self,
        owner_id: str,
        session_id: str,
        *,
        epoch: int,
        strategy: str,
        tokens_before: int,
        tokens_after: int,
        items_affected: int = 0,
        cache_hit_tokens: Optional[int] = None,
        duration_ms: float = 0.0,
        detail: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> None:
        await self.append_stream_event(owner_id, session_id, {
            "ts": _iso(_utcnow()),
            "epoch": str(epoch),
            "strategy": strategy,
            "tokens_before": str(tokens_before),
            "tokens_after": str(tokens_after),
            "items_affected": str(items_affected),
            "detail": (detail or "")[:200],
        })
        if db is not None:
            try:
                db.add(ContextEvent(
                    owner_id=owner_id,
                    session_id=session_id,
                    epoch=epoch,
                    strategy=strategy[:32],
                    tokens_before=max(0, int(tokens_before)),
                    tokens_after=max(0, int(tokens_after)),
                    items_affected=max(0, int(items_affected)),
                    cache_hit_tokens=cache_hit_tokens,
                    duration_ms=float(duration_ms),
                    detail=(detail or None)[:512] if detail else None,
                    created_at=_utcnow(),
                ))
                await db.commit()
            except Exception as exc:
                logger.debug("context store: event DB write failed (%s)", exc)
                try:
                    await db.rollback()
                except Exception:
                    pass

    # ------------------------------------------------------------------ #
    # Reversible blob archive (tool outputs / turns / memories)
    # ------------------------------------------------------------------ #
    async def put_blob(
        self,
        owner_id: str,
        session_id: str,
        *,
        ref_id: str,
        content: str,
        kind: str = "tool_output",
        tool_name: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        token_estimate: int = 0,
        summary_stub: str = "",
        meta: Optional[dict[str, Any]] = None,
        db: Optional[AsyncSession] = None,
    ) -> None:
        raw = content.encode("utf-8", errors="replace")
        compressed = zlib.compress(raw, level=6)
        r = self._redis()
        if r is not None:
            try:
                envelope = json.dumps({
                    "ref_id": ref_id,
                    "owner_id": owner_id,
                    "session_id": session_id,
                    "kind": kind,
                    "tool_name": tool_name,
                    "tool_call_id": tool_call_id,
                    "byte_size": len(raw),
                    "token_estimate": token_estimate,
                    "summary_stub": summary_stub[:512],
                    "meta": meta or {},
                    "content": content,
                }, ensure_ascii=False)
                await r.set(_ref_key(owner_id, ref_id), envelope, ex=_BLOB_CACHE_TTL_S)
            except Exception as exc:
                _mark_redis_failure(exc)

        if db is not None:
            try:
                existing = await db.get(ContextBlob, ref_id)
                if existing is None:
                    now = _utcnow()
                    db.add(ContextBlob(
                        ref_id=ref_id[:64],
                        owner_id=owner_id[:128],
                        session_id=session_id[:128],
                        kind=kind[:32],
                        tool_name=tool_name[:128] if tool_name else None,
                        tool_call_id=tool_call_id[:128] if tool_call_id else None,
                        content_type="text/plain",
                        byte_size=len(raw),
                        token_estimate=max(0, int(token_estimate)),
                        summary_stub=summary_stub[:512],
                        content_compressed=compressed,
                        meta_json=meta or {},
                        created_at=now,
                        expires_at=now + timedelta(seconds=self._ttl_s),
                    ))
                    await db.commit()
            except Exception as exc:
                logger.debug("context store: blob DB write failed (%s)", exc)
                try:
                    await db.rollback()
                except Exception:
                    pass

    async def get_blob(
        self,
        owner_id: str,
        ref_id: str,
        *,
        db: Optional[AsyncSession] = None,
    ) -> Optional[dict[str, Any]]:
        """Retrieve an archived blob enforcing strict ``owner_id`` tenant isolation."""
        r = self._redis()
        if r is not None:
            try:
                raw = await r.get(_ref_key(owner_id, ref_id))
                if raw:
                    doc = json.loads(raw)
                    if doc.get("owner_id") == owner_id:
                        return doc
                    return None
            except Exception as exc:
                _mark_redis_failure(exc)

        if db is not None:
            row = await db.get(ContextBlob, ref_id)
            if row is None or row.owner_id != owner_id:
                return None
            content = ""
            if row.content_compressed:
                try:
                    content = zlib.decompress(row.content_compressed).decode("utf-8", errors="replace")
                except zlib.error:
                    content = ""
            return {
                "ref_id": row.ref_id,
                "owner_id": row.owner_id,
                "session_id": row.session_id,
                "kind": row.kind,
                "tool_name": row.tool_name,
                "tool_call_id": row.tool_call_id,
                "byte_size": row.byte_size,
                "token_estimate": row.token_estimate,
                "summary_stub": row.summary_stub,
                "meta": row.meta_json or {},
                "content": content,
            }
        return None

    async def list_blobs(
        self,
        owner_id: str,
        session_id: str,
        *,
        limit: int = 100,
        db: Optional[AsyncSession] = None,
    ) -> list[dict[str, Any]]:
        if db is None:
            return []
        rows = (
            await db.execute(
                select(ContextBlob)
                .where(ContextBlob.owner_id == owner_id, ContextBlob.session_id == session_id)
                .order_by(desc(ContextBlob.created_at))
                .limit(limit)
            )
        ).scalars().all()
        out = []
        for row in rows:
            content = ""
            if row.content_compressed:
                try:
                    content = zlib.decompress(row.content_compressed).decode("utf-8", errors="replace")
                except zlib.error:
                    content = ""
            out.append({
                "ref_id": row.ref_id,
                "session_id": row.session_id,
                "kind": row.kind,
                "tool_name": row.tool_name,
                "byte_size": row.byte_size,
                "token_estimate": row.token_estimate,
                "summary_stub": row.summary_stub,
                "meta": row.meta_json or {},
                "content": content,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            })
        return out

    # ------------------------------------------------------------------ #
    # Admin listing & deletion
    # ------------------------------------------------------------------ #
    async def list_sessions(
        self,
        db: AsyncSession,
        *,
        owner_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        stmt = select(ContextSession).order_by(desc(ContextSession.updated_at)).limit(max(1, min(200, limit)))
        if owner_id:
            stmt = stmt.where(ContextSession.owner_id == owner_id)
        rows = (await db.execute(stmt)).scalars().all()
        return [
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

    async def list_events(
        self,
        db: AsyncSession,
        *,
        owner_id: str,
        session_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        rows = (
            await db.execute(
                select(ContextEvent)
                .where(ContextEvent.owner_id == owner_id, ContextEvent.session_id == session_id)
                .order_by(desc(ContextEvent.created_at))
                .limit(max(1, min(200, limit)))
            )
        ).scalars().all()
        return [
            {
                "id": e.id,
                "epoch": e.epoch,
                "strategy": e.strategy,
                "tokens_before": e.tokens_before,
                "tokens_after": e.tokens_after,
                "items_affected": e.items_affected,
                "cache_hit_tokens": e.cache_hit_tokens,
                "duration_ms": round(e.duration_ms, 2),
                "detail": e.detail,
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in rows
        ]

    async def delete_session(
        self,
        owner_id: str,
        session_id: str,
        *,
        db: Optional[AsyncSession] = None,
    ) -> dict[str, int]:
        k = _keys(owner_id, session_id)
        r = self._redis()
        redis_deleted = 0
        if r is not None:
            try:
                to_del = [k["sess"], k["ev"], k["lock"]]
                cur = await r.hget(k["sess"], "epoch")
                if cur:
                    for ep in range(1, int(cur) + 2):
                        to_del.append(f"{k['epoch_prefix']}:{ep}")
                redis_deleted = int(await r.delete(*to_del) or 0)
            except Exception as exc:
                _mark_redis_failure(exc)

        db_deleted = 0
        if db is not None:
            for model in (ContextEvent, ContextBlob, ContextSession):
                res = await db.execute(
                    delete(model).where(model.owner_id == owner_id, model.session_id == session_id)
                )
                db_deleted += int(res.rowcount or 0)
            await db.commit()
        return {"redis_deleted": redis_deleted, "db_deleted": db_deleted}
