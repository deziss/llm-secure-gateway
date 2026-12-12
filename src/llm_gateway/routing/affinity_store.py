"""Where prefix_aware routing remembers which backend holds a conversation's KV blocks.

* In-process LRU (50k entries) with a per-entry TTL (``PREFIX_AFFINITY_TTL_S``,
  default 600 s, about how long vLLM keeps an idle prefix cached under load).
* Optional Redis (``REDIS_URL``) so replicas share what they learned: writes are
  fire-and-forget ``SET EX``, reads are one ``MGET`` bounded by a 25 ms timeout.
  Any Redis error or timeout degrades to the local answer; routing never waits
  longer than that and never fails because of Redis.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import OrderedDict
from typing import Any, Optional

logger = logging.getLogger(__name__)

MAX_ENTRIES = 50_000
DEFAULT_TTL_S = 600
REDIS_TIMEOUT_S = 0.025
REDIS_PREFIX = "llmgw:aff:"


class AffinityStore:
    def __init__(self, max_entries: int = MAX_ENTRIES, redis: Any = None,
                 redis_timeout_s: float = REDIS_TIMEOUT_S) -> None:
        self.max_entries = max_entries
        self._local: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
        self._redis = redis
        self.redis_timeout_s = redis_timeout_s
        self._tasks: set = set()

    # -- local LRU -----------------------------------------------------------
    def _get_local(self, key: str, now: float) -> Optional[str]:
        hit = self._local.get(key)
        if hit is None:
            return None
        backend, expires = hit
        if expires <= now:
            self._local.pop(key, None)
            return None
        self._local.move_to_end(key)
        return backend

    def _set_local(self, key: str, backend: str, expires: float) -> None:
        self._local[key] = (backend, expires)
        self._local.move_to_end(key)
        while len(self._local) > self.max_entries:
            self._local.popitem(last=False)

    def clear(self) -> None:
        self._local.clear()

    def __len__(self) -> int:
        return len(self._local)

    # -- API -----------------------------------------------------------------
    async def lookup(self, keys: list[str]) -> Optional[tuple[str, str]]:
        """Deepest known key -> (key, backend). ``keys`` are ordered most specific first."""
        if not keys:
            return None
        now = time.time()
        local_idx = None
        local_hit = None
        for i, k in enumerate(keys):
            b = self._get_local(k, now)
            if b:
                local_idx, local_hit = i, (k, b)
                break
        if local_idx == 0 or self._redis is None:
            return local_hit
        deeper = keys if local_idx is None else keys[:local_idx]
        try:
            values = await asyncio.wait_for(
                self._redis.mget([REDIS_PREFIX + k for k in deeper]), timeout=self.redis_timeout_s)
        except asyncio.TimeoutError:
            logger.debug("Affinity Redis lookup timed out; using local entries")
            return local_hit
        except Exception as exc:
            logger.debug("Affinity Redis lookup failed (%s); using local entries", exc)
            return local_hit
        for k, v in zip(deeper, values or []):
            if v:
                v = v.decode() if isinstance(v, (bytes, bytearray)) else str(v)
                return k, v
        return local_hit

    def record(self, keys: list[str], backend: str, ttl_s: int = DEFAULT_TTL_S) -> None:
        if not keys or not backend:
            return
        ttl_s = max(1, int(ttl_s or DEFAULT_TTL_S))
        expires = time.time() + ttl_s
        for k in keys:
            self._set_local(k, backend, expires)
        if self._redis is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._redis_write(list(keys), backend, ttl_s))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _redis_write(self, keys: list[str], backend: str, ttl_s: int) -> None:
        try:
            pipe = self._redis.pipeline()
            for k in keys:
                pipe.set(REDIS_PREFIX + k, backend, ex=ttl_s)
            await pipe.execute()
        except Exception as exc:
            logger.debug("Affinity Redis write failed: %s", exc)


_store: Optional[AffinityStore] = None


def _make_redis():
    url = os.getenv("REDIS_URL")
    if not url:
        return None
    try:
        from redis.asyncio import from_url  # type: ignore[import-untyped]

        return from_url(url, decode_responses=True, socket_timeout=1.0, socket_connect_timeout=1.0)
    except Exception as exc:
        logger.warning("Prefix affinity store: Redis unavailable (%s), local only", exc)
        return None


def get_affinity_store() -> AffinityStore:
    global _store
    if _store is None:
        _store = AffinityStore(redis=_make_redis())
    return _store


def set_affinity_store(store: Optional[AffinityStore]) -> None:
    """Swap the process store (tests)."""
    global _store
    _store = store
