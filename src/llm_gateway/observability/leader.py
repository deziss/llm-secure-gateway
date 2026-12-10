"""Cluster leader lease for observability polling, rollups, and alerting.

Only one replica at a time holds the leader lease so N gateway replicas do not
scrape every model server/GPU host N times, fire duplicate alert notifications,
or race on 1h/1d rollup generation.

Resolution order:
1. Test hook ``_is_leader_override`` when not None.
2. Redis lease (``SET key instance_id EX ttl_s NX`` / Lua renew) when ``REDIS_URL``
   is configured and reachable (or when ``redis_client`` is injected).
3. PostgreSQL session advisory lock (``pg_try_advisory_lock(hashtext(lease_key))``)
   when running against Postgres without Redis, or after a sustained Redis outage.
   With Redis *and* Postgres, the Redis lease holder must also hold this lock:
   a replica whose own Redis link is cut and falls back to the lock then finds
   it taken, so there is never a second leader.
4. Single-process ``True`` on SQLite without Redis.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_LEASE_KEY = "obs:leader"
DEFAULT_TTL_S = 15

_INSTANCE_TOKEN = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
_redis_client: Any = None
_pg_lock_conn: Any = None
_last_leader: bool = False
_redis_fail_since: Optional[float] = None
_is_leader_override: Optional[bool] = None

_RENEW_OR_ACQUIRE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], tonumber(ARGV[2]))
end
if redis.call("set", KEYS[1], ARGV[1], "EX", tonumber(ARGV[2]), "NX") then
    return 1
end
return 0
"""

_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


def set_leader_override(value: Optional[bool]) -> None:
    """Test helper to force leader status on or off."""
    global _is_leader_override
    _is_leader_override = value


def is_leader() -> bool:
    """Last known leader state for this process."""
    if _is_leader_override is not None:
        return bool(_is_leader_override)
    return _last_leader


def instance_id() -> str:
    try:
        from . import instance_id as obs_instance_id

        return str(obs_instance_id())
    except Exception:
        return _INSTANCE_TOKEN


async def _get_redis():
    global _redis_client
    url = os.getenv("REDIS_URL")
    if not url:
        return None
    if _redis_client is None:
        try:
            import redis.asyncio as aioredis  # type: ignore[import-untyped]
        except ImportError:
            return None
        _redis_client = aioredis.from_url(
            url, decode_responses=True, socket_timeout=1.0, socket_connect_timeout=1.0
        )
    return _redis_client


async def _acquire_redis(client: Any, lease_key: str, holder: str, ttl_s: int) -> bool:
    try:
        res = await asyncio.wait_for(
            client.eval(_RENEW_OR_ACQUIRE_LUA, 1, lease_key, holder, str(ttl_s)),
            timeout=1.5,
        )
        return bool(int(res or 0))
    except (AttributeError, NotImplementedError):
        cur = await asyncio.wait_for(client.get(lease_key), timeout=1.5)
        if cur == holder:
            await asyncio.wait_for(client.expire(lease_key, ttl_s), timeout=1.5)
            return True
        ok = await asyncio.wait_for(client.set(lease_key, holder, ex=ttl_s, nx=True), timeout=1.5)
        return bool(ok)


async def _acquire_pg_advisory(lock_name: str = "obs_leader", *, raise_errors: bool = False) -> Optional[bool]:
    """Acquire a session-level PostgreSQL advisory lock on a pinned connection.

    Returns True/False on Postgres, or None when the active engine is not Postgres.
    With ``raise_errors`` a database error propagates instead of reading as False.
    """
    global _pg_lock_conn
    from sqlalchemy import text
    from ..database import lock_engine as engine

    if engine is None:
        # Postgres is configured but the direct lock engine could not be
        # built: no shared lock, so never claim leadership on our own.
        return False
    dialect_name = getattr(getattr(engine, "dialect", None), "name", "")
    if "postgresql" not in dialect_name:
        return None

    try:
        if _pg_lock_conn is not None:
            try:
                await _pg_lock_conn.execute(text("SELECT 1"))
                return True
            except Exception:
                try:
                    await _pg_lock_conn.close()
                except Exception:
                    pass
                _pg_lock_conn = None

        conn = await engine.connect()
        # AUTOCOMMIT: the lock is session-level, so no transaction is needed.
        # Without it SQLAlchemy autobegins and the pinned connection sits
        # "idle in transaction" forever, holding back VACUUM's xmin horizon
        # (and getting killed by idle_in_transaction_session_timeout).
        try:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            res = await conn.execute(
                text("SELECT pg_try_advisory_lock(hashtext(:name))"),
                {"name": lock_name},
            )
            acquired = bool(res.scalar())
        except BaseException:
            try:
                await conn.close()
            except Exception:
                pass
            raise
        if acquired:
            _pg_lock_conn = conn
            return True
        await conn.close()
        return False
    except Exception as exc:
        if raise_errors:
            raise
        logger.debug("leader: pg advisory lock check failed: %s", exc)
        return False


async def _release_pg_lock(lock_name: str) -> None:
    """Drop the advisory lock (and its pinned connection) if this replica holds it."""
    global _pg_lock_conn
    if _pg_lock_conn is None:
        return
    try:
        from sqlalchemy import text

        await _pg_lock_conn.execute(
            text("SELECT pg_advisory_unlock(hashtext(:name))"),
            {"name": lock_name},
        )
        await _pg_lock_conn.close()
    except Exception:
        pass
    _pg_lock_conn = None


async def _redis_leader_with_pg_guard(redis_says_leader: bool, lease_key: str) -> bool:
    """Combine the Redis lease with the PG lock (when Postgres is the database).

    * Redis says follower: give back any PG lock we hold, e.g. one taken while
      our Redis link was cut, so the lease holder can take it.
    * Redis says leader: also hold the PG lock. If another replica holds it
      (it fell back while its Redis was cut), stay follower until it gives it
      back; that replica is the leader meanwhile, so there is exactly one.
    * PG unreachable: trust Redis (a fallback replica needs PG too, so it
      cannot be leading either).
    """
    if not redis_says_leader:
        await _release_pg_lock(lease_key)
        return False
    try:
        pg_res = await _acquire_pg_advisory(lease_key, raise_errors=True)
    except Exception as exc:
        logger.debug("leader: PG guard unavailable (%s); trusting Redis lease", exc)
        return True
    if pg_res is False:
        logger.warning("leader: hold the Redis lease but another replica holds the PG lock; standing down")
        return False
    return True


async def try_acquire_leader(
    lease_key: str = DEFAULT_LEASE_KEY,
    ttl_s: int = DEFAULT_TTL_S,
    *,
    holder: Optional[str] = None,
    redis_client: Any = None,
) -> bool:
    """Acquire or renew the cluster observability leader lease."""
    global _last_leader
    if _is_leader_override is not None:
        _last_leader = bool(_is_leader_override)
        return _last_leader

    global _redis_fail_since
    owner = holder or instance_id()
    client = redis_client if redis_client is not None else await _get_redis()
    if client is None:
        # No Redis: the PG lock alone decides (single process on SQLite).
        pg_res = await _acquire_pg_advisory(lease_key)
        _last_leader = True if pg_res is None else pg_res
        return _last_leader

    try:
        redis_says_leader = await _acquire_redis(client, lease_key, owner, ttl_s)
    except Exception as exc:
        _last_leader = await _leader_without_redis(lease_key, ttl_s, exc)
        return _last_leader
    _redis_fail_since = None
    _last_leader = await _redis_leader_with_pg_guard(redis_says_leader, lease_key)
    return _last_leader


async def _leader_without_redis(lease_key: str, ttl_s: int, exc: Exception) -> bool:
    """Decide leadership while this replica cannot reach Redis.

    On Postgres the PG lock is safe to use at once: the Redis lease holder
    also holds it (see ``_redis_leader_with_pg_guard``), so a replica with
    only its own link cut finds it taken, and on a full outage the current
    leader keeps leading with no gap. Without Postgres there is no shared
    lock: stand down for 2x TTL (any lease elsewhere has expired by then),
    then assume a single process.
    """
    global _redis_fail_since
    now = time.monotonic()
    if _redis_fail_since is None:
        _redis_fail_since = now
        logger.warning("leader: Redis lease check failed (%s: %s); falling back to the PG lock",
                       type(exc).__name__, exc)
    pg_res = await _acquire_pg_advisory(lease_key)
    if pg_res is not None:
        if not pg_res:
            logger.warning("leader: Redis unreachable (%s); PG lock held elsewhere, follower", exc)
        return pg_res
    if now - _redis_fail_since < 2 * ttl_s:
        logger.warning("leader: Redis lease check failed (%s); standing down", exc)
        return False
    logger.warning("leader: Redis down for %.0fs (%s); no shared lock, assuming single process",
                   now - _redis_fail_since, exc)
    return True


async def release_leader(
    lease_key: str = DEFAULT_LEASE_KEY,
    *,
    holder: Optional[str] = None,
    redis_client: Any = None,
) -> None:
    """Release the leader lease if held by this replica."""
    global _last_leader
    owner = holder or instance_id()
    client = redis_client if redis_client is not None else await _get_redis()
    if client is not None:
        try:
            try:
                await asyncio.wait_for(client.eval(_RELEASE_LUA, 1, lease_key, owner), timeout=1.5)
            except (AttributeError, NotImplementedError):
                if await client.get(lease_key) == owner:
                    await client.delete(lease_key)
        except Exception as exc:
            logger.debug("leader: Redis release failed: %s", exc)

    await _release_pg_lock(lease_key)
    _last_leader = False
