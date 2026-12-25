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

from sqlalchemy import delete, desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .. import config
from ..models import ContextBlob, ContextEvent, ContextSession
from ..services import secret_crypto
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

# Atomic lock release: only deletes the lock if the caller still owns the token.
_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""

_redis_client: Any = None
_redis_url_used: str = ""
_redis_disabled_until: float = 0.0
_BLOB_CACHE_TTL_S = 86400  # 24h hot cache in Redis; durable copy stays in Postgres
_BLOB_ENC_PREFIX = b"enc1:"


def _should_redact_blob_pii() -> bool:
    return bool(getattr(config, "CONTEXT_BLOB_REDACT_PII", False))


def _redact_blob_text(text: str) -> str:
    if not text or not _should_redact_blob_pii():
        return text
    try:
        from ..services.pii_service import get_pii_scanner

        redacted, _findings = get_pii_scanner().redact(text)
        return redacted
    except Exception as exc:
        logger.warning("context store: PII redaction unavailable (%s); storing unredacted", exc)
        return text


def _encode_blob_bytes(raw: bytes) -> bytes:
    compressed = zlib.compress(raw, level=6)
    try:
        token = secret_crypto._get_fernet().encrypt(compressed)
        return _BLOB_ENC_PREFIX + token
    except Exception as exc:
        logger.warning("context store: blob encryption failed (%s); storing compressed plaintext", exc)
        return compressed


def _decode_blob_bytes(stored: Optional[bytes]) -> str:
    if not stored:
        return ""
    payload = stored
    if stored.startswith(_BLOB_ENC_PREFIX):
        try:
            payload = secret_crypto._get_fernet().decrypt(stored[len(_BLOB_ENC_PREFIX):])
        except Exception as exc:
            logger.error("context store: failed to decrypt archived blob (%s)", exc)
            return ""
    try:
        return zlib.decompress(payload).decode("utf-8", errors="replace")
    except zlib.error:
        return ""


def _encode_redis_blob(envelope: str) -> str:
    try:
        return secret_crypto.encrypt_secret(envelope)
    except Exception as exc:
        logger.warning("context store: Redis blob encryption failed (%s); storing plaintext", exc)
        return envelope


def _decode_redis_blob(raw: str) -> Optional[str]:
    if not raw:
        return None
    if raw.startswith(secret_crypto.ENC_PREFIX):
        try:
            return secret_crypto.decrypt_secret(raw)
        except ValueError as exc:
            logger.error("context store: failed to decrypt Redis blob (%s)", exc)
            return None
    return raw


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


async def close_redis_client() -> None:
    """Close and reset the module-level Redis client."""
    global _redis_client, _redis_url_used, _redis_disabled_until
    client = _redis_client
    _redis_client = None
    _redis_url_used = ""
    _redis_disabled_until = 0.0
    if client is None:
        return
    try:
        aclose = getattr(client, "aclose", None)
        if callable(aclose):
            await aclose()
        else:
            await client.close()
    except Exception as exc:
        logger.debug("context store: Redis close failed (%s)", exc)


async def check_redis_policy(redis_client: Any = None, redis_url: str = "") -> Optional[str]:
    """Check Redis ``maxmemory-policy`` and warn if keys may be evicted."""
    r = redis_client if redis_client is not None else _get_redis_client(redis_url)
    if r is None:
        return None
    try:
        res = await r.config_get("maxmemory-policy")
    except Exception as exc:
        logger.debug("context store: CONFIG GET maxmemory-policy unavailable (%s)", exc)
        return None
    policy: Optional[str] = None
    if isinstance(res, dict):
        val = res.get("maxmemory-policy")
        policy = str(val).strip().lower() if val is not None else None
    elif isinstance(res, str):
        policy = res.strip().lower()
    if policy and (policy.startswith("allkeys-") or policy.startswith("volatile-")):
        logger.warning(
            "context store: Redis maxmemory-policy is %r; eviction can drop context "
            "locks, sessions, or epochs. Recommend 'noeviction'.",
            policy,
        )
    return policy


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

    def _fail_redis(self, exc: Exception) -> None:
        if self._injected_redis is None:
            _mark_redis_failure(exc)
        else:
            logger.debug("context store: injected Redis op failed (%s)", exc)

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
                        "api_key_prefix": data.get("api_key_prefix") or None,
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
                self._fail_redis(exc)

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
                    "api_key_prefix": getattr(row, "api_key_prefix", None) or None,
                    "model": row.model,
                    "max_context_tokens": row.max_context_tokens,
                    "current_tokens": row.current_tokens,
                    "epoch": row.epoch,
                    "memory_version": row.memory_version,
                    "prefix_hash": row.prefix_hash,
                    "prefix_len": int(getattr(row, "prefix_len", 0) or 0),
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
        api_key_prefix: Optional[str] = None,
        db: Optional[AsyncSession] = None,
    ) -> dict[str, Any]:
        now = _utcnow()
        now_s = _iso(now)
        k = _keys(owner_id, session_id)
        delta = max(0, int(tokens_saved_delta))
        existing = await self.get_session_state(owner_id, session_id, db=db)
        epoch = int((existing or {}).get("epoch") or 0)
        version = int((existing or {}).get("memory_version") or 1)
        compactions = int((existing or {}).get("compaction_count") or 0)
        eff_prefix_len = max(0, int(prefix_len)) if prefix_len else int((existing or {}).get("prefix_len") or 0)
        norm_api_key_prefix = (api_key_prefix or "").strip()[:64] or None
        eff_api_key_prefix = norm_api_key_prefix or (existing or {}).get("api_key_prefix") or None
        saved_total = int((existing or {}).get("tokens_saved_total") or 0) + delta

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
                    "prefix_len": str(eff_prefix_len),
                    "compaction_count": str(compactions),
                    "active_task": (active_task or "")[:500],
                    "updated_at": now_s,
                }
                if existing is None or eff_api_key_prefix:
                    mapping["api_key_prefix"] = eff_api_key_prefix or ""
                if existing is None:
                    mapping["tokens_saved_total"] = str(delta)
                await r.hset(k["sess"], mapping=mapping)
                if existing is not None and delta > 0:
                    saved_total = int(await r.hincrby(k["sess"], "tokens_saved_total", delta) or saved_total)
                await r.expire(k["sess"], self._ttl_s)
            except Exception as exc:
                self._fail_redis(exc)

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
                        api_key_prefix=eff_api_key_prefix,
                        model=model[:128],
                        max_context_tokens=max_context_tokens,
                        current_tokens=max(0, int(current_tokens)),
                        epoch=epoch,
                        memory_version=version,
                        prefix_hash=prefix_hash,
                        prefix_len=eff_prefix_len,
                        compaction_count=compactions,
                        tokens_saved_total=saved_total,
                        active_task=(active_task or None)[:500] if active_task else None,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(row)
                else:
                    values: dict[str, Any] = {
                        "model": model[:128] or row.model,
                        "current_tokens": max(0, int(current_tokens)),
                        "prefix_hash": prefix_hash or row.prefix_hash,
                        "prefix_len": eff_prefix_len,
                        "updated_at": now,
                    }
                    if max_context_tokens is not None:
                        values["max_context_tokens"] = max_context_tokens
                    if active_task:
                        values["active_task"] = active_task[:500]
                    if norm_api_key_prefix:
                        values["api_key_prefix"] = norm_api_key_prefix
                    if delta > 0:
                        values["tokens_saved_total"] = ContextSession.tokens_saved_total + delta
                    await db.execute(
                        update(ContextSession)
                        .where(
                            ContextSession.owner_id == owner_id,
                            ContextSession.session_id == session_id,
                        )
                        .values(**values)
                    )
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
            "api_key_prefix": eff_api_key_prefix,
            "epoch": epoch,
            "memory_version": version,
            "current_tokens": max(0, int(current_tokens)),
            "prefix_len": eff_prefix_len,
            "compaction_count": compactions,
            "tokens_saved_total": saved_total,
            "summary_json": (existing or {}).get("summary_json"),
        }

    async def increment_tokens_saved(
        self,
        owner_id: str,
        session_id: str,
        delta: int,
        *,
        db: Optional[AsyncSession] = None,
    ) -> int:
        """Atomically increment ``tokens_saved_total`` in Redis and Postgres/SQLite."""
        inc = max(0, int(delta))
        k = _keys(owner_id, session_id)
        new_total: Optional[int] = None
        r = self._redis()
        if r is not None and inc > 0:
            try:
                new_total = int(await r.hincrby(k["sess"], "tokens_saved_total", inc) or 0)
                await r.expire(k["sess"], self._ttl_s)
            except Exception as exc:
                self._fail_redis(exc)

        if db is not None and inc > 0:
            try:
                now = _utcnow()
                await db.execute(
                    update(ContextSession)
                    .where(
                        ContextSession.owner_id == owner_id,
                        ContextSession.session_id == session_id,
                    )
                    .values(
                        tokens_saved_total=ContextSession.tokens_saved_total + inc,
                        updated_at=now,
                    )
                )
                await db.commit()
                if new_total is None:
                    row_total = (
                        await db.execute(
                            select(ContextSession.tokens_saved_total).where(
                                ContextSession.owner_id == owner_id,
                                ContextSession.session_id == session_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if row_total is not None:
                        new_total = int(row_total)
            except Exception as exc:
                logger.debug("context store: tokens_saved_total DB increment failed (%s)", exc)
                try:
                    await db.rollback()
                except Exception:
                    pass

        return int(new_total or 0)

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
                self._fail_redis(exc)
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
            self._fail_redis(exc)
            return None

    async def release_compaction_lock(self, owner_id: str, session_id: str, token: Optional[str]) -> None:
        if not token:
            return
        r = self._redis()
        if r is None:
            return
        k = _keys(owner_id, session_id)
        try:
            try:
                await r.eval(_RELEASE_LOCK_LUA, 1, k["lock"], token)
            except (AttributeError, NotImplementedError):
                cur = await r.get(k["lock"])
                if cur == token:
                    await r.delete(k["lock"])
        except Exception as exc:
            self._fail_redis(exc)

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
            self._fail_redis(exc)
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
        if _should_redact_blob_pii():
            content = _redact_blob_text(content)
            summary_stub = _redact_blob_text(summary_stub)
        raw = content.encode("utf-8", errors="replace")
        stored_blob = _encode_blob_bytes(raw)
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
                await r.set(_ref_key(owner_id, ref_id), _encode_redis_blob(envelope), ex=_BLOB_CACHE_TTL_S)
            except Exception as exc:
                self._fail_redis(exc)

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
                        content_compressed=stored_blob,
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
                    decoded = _decode_redis_blob(raw)
                    if decoded is not None:
                        doc = json.loads(decoded)
                        if doc.get("owner_id") == owner_id:
                            return doc
                        return None
            except Exception as exc:
                self._fail_redis(exc)

        if db is not None:
            row = await db.get(ContextBlob, ref_id)
            if row is None or row.owner_id != owner_id:
                return None
            content = _decode_blob_bytes(row.content_compressed)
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
            content = _decode_blob_bytes(row.content_compressed)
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
                "api_key_prefix": getattr(r, "api_key_prefix", None) or None,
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
                self._fail_redis(exc)

        db_deleted = 0
        if db is not None:
            for model in (ContextEvent, ContextBlob, ContextSession):
                res = await db.execute(
                    delete(model).where(model.owner_id == owner_id, model.session_id == session_id)
                )
                db_deleted += int(res.rowcount or 0)
            await db.commit()
        return {"redis_deleted": redis_deleted, "db_deleted": db_deleted}

    # ------------------------------------------------------------------ #
    # Per-tenant quotas & GDPR purge
    # ------------------------------------------------------------------ #
    async def check_session_quota(
        self,
        owner_id: str,
        db: Optional[AsyncSession] = None,
        *,
        max_sessions: Optional[int] = None,
    ) -> bool:
        """Return True if ``owner_id`` is within the session quota (0 = unlimited)."""
        limit = int(
            getattr(config, "CONTEXT_MAX_SESSIONS_PER_OWNER", 500)
            if max_sessions is None
            else max_sessions
        )
        if limit <= 0 or db is None:
            return True
        count = (
            await db.execute(
                select(func.count()).select_from(ContextSession).where(
                    ContextSession.owner_id == owner_id
                )
            )
        ).scalar_one()
        return int(count or 0) < limit

    async def check_blob_quota(
        self,
        owner_id: str,
        session_id: str,
        db: Optional[AsyncSession] = None,
        *,
        max_blobs: Optional[int] = None,
    ) -> bool:
        """Return True if ``(owner_id, session_id)`` is within the blob quota (0 = unlimited)."""
        limit = int(
            getattr(config, "CONTEXT_MAX_BLOBS_PER_SESSION", 200)
            if max_blobs is None
            else max_blobs
        )
        if limit <= 0 or db is None:
            return True
        count = (
            await db.execute(
                select(func.count()).select_from(ContextBlob).where(
                    ContextBlob.owner_id == owner_id,
                    ContextBlob.session_id == session_id,
                )
            )
        ).scalar_one()
        return int(count or 0) < limit

    async def delete_tenant(
        self,
        owner_id: str,
        db: Optional[AsyncSession] = None,
    ) -> dict[str, int]:
        """GDPR purge: delete all Redis keys and DB rows belonging to ``owner_id``."""
        t = tenant_hash(owner_id)
        pattern = f"ctx:{t}:*"
        redis_deleted = 0
        r = self._redis()
        if r is not None:
            try:
                keys_to_delete: list[str] = []
                if hasattr(r, "scan_iter"):
                    async for key in r.scan_iter(match=pattern):
                        keys_to_delete.append(key)
                elif hasattr(r, "keys"):
                    keys_to_delete = list(await r.keys(pattern) or [])
                if keys_to_delete:
                    redis_deleted = int(await r.delete(*keys_to_delete) or 0)
            except Exception as exc:
                self._fail_redis(exc)

        counts = {
            "events_deleted": 0,
            "blobs_deleted": 0,
            "sessions_deleted": 0,
        }
        db_deleted = 0
        if db is not None:
            for key_name, model in (
                ("events_deleted", ContextEvent),
                ("blobs_deleted", ContextBlob),
                ("sessions_deleted", ContextSession),
            ):
                res = await db.execute(delete(model).where(model.owner_id == owner_id))
                n = int(res.rowcount or 0)
                counts[key_name] = n
                db_deleted += n
            await db.commit()
        return {
            "redis_deleted": redis_deleted,
            "db_deleted": db_deleted,
            **counts,
        }


async def delete_tenant(
    owner_id: str,
    db: Optional[AsyncSession] = None,
) -> dict[str, int]:
    """Module-level convenience wrapper for GDPR tenant purge."""
    return await ContextStore().delete_tenant(owner_id, db=db)
