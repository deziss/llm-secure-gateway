"""Cluster leader lease for observability polling, rollups, and alerting.

Only one replica at a time holds the leader lease so N gateway replicas do not
scrape every model server/GPU host N times, fire duplicate alert notifications,
or race on 1h/1d rollup generation.

Resolution order:
1. Test hook ``_is_leader_override`` when not None.
2. Redis lease (``SET key instance_id EX ttl_s NX`` / Lua renew) when ``REDIS_URL``
   is configured and reachable (or when ``redis_client`` is injected).
3. PostgreSQL session advisory lock (``pg_try_advisory_lock(hashtext('obs_leader'))``)
   when running against Postgres without Redis.
4. Single-process ``True`` on SQLite without Redis.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_LEASE_KEY = "obs:leader"
DEFAULT_TTL_S = 15

_INSTANCE_TOKEN = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
_redis_client: Any = None
_pg_lock_conn: Any = None
_last_leader: bool = False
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


async def _acquire_pg_advisory(lock_name: str = "obs_leader") -> Optional[bool]:
    """Acquire a session-level PostgreSQL advisory lock on a pinned connection.

    Returns True/False on Postgres, or None when the active engine is not Postgres.
    """
    global _pg_lock_conn
    from sqlalchemy import text
    from ..database import engine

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
        res = await conn.execute(
            text("SELECT pg_try_advisory_lock(hashtext(:name))"),
            {"name": lock_name},
        )
        acquired = bool(res.scalar())
        if acquired:
            _pg_lock_conn = conn
            return True
        await conn.close()
        return False
    except Exception as exc:
        logger.debug("leader: pg advisory lock check failed: %s", exc)
        return False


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

    owner = holder or instance_id()
    client = redis_client if redis_client is not None else await _get_redis()
    if client is not None:
        try:
            _last_leader = await _acquire_redis(client, lease_key, owner, ttl_s)
            return _last_leader
        except Exception as exc:
            logger.warning("leader: Redis lease check failed (%s); falling back", exc)

    pg_res = await _acquire_pg_advisory(lease_key)
    if pg_res is not None:
        _last_leader = pg_res
        return _last_leader

    _last_leader = True
    return True


async def release_leader(
    lease_key: str = DEFAULT_LEASE_KEY,
    *,
    holder: Optional[str] = None,
    redis_client: Any = None,
) -> None:
    """Release the leader lease if held by this replica."""
    global _pg_lock_conn, _last_leader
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

    if _pg_lock_conn is not None:
        try:
            from sqlalchemy import text

            await _pg_lock_conn.execute(
                text("SELECT pg_advisory_unlock(hashtext(:name))"),
                {"name": lease_key},
            )
            await _pg_lock_conn.close()
        except Exception:
            pass
        _pg_lock_conn = None
    _last_leader = False
