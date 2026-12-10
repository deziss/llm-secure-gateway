"""Cross-replica invalidation for the in-process TTL caches.

Each gateway replica keeps local TTL caches (API key validation, system
settings, scope rules, policy profiles). A revoke, rotate or edit on replica A
only cleared A's cache, so B kept honouring the old state until the TTL ran
out. This module closes that gap when ``REDIS_URL`` is set:

* ``publish_invalidation(name, key)`` is called by the writer right after its
  local invalidate/clear. It publishes ``{"cache", "key", "origin"}`` on the
  ``gw:cache:invalidate`` pub/sub channel. ``key=None`` means "clear all".
* ``start_subscriber()`` runs one background task per replica. It applies every
  message from other origins to the locally registered cache, reconnects with
  backoff, and clears every local cache after a reconnect (messages published
  during the gap are lost, so nothing older than the reconnect survives).

Without ``REDIS_URL`` nothing is published and no subscriber runs, so behaviour
is unchanged. TTLs stay in place as a backstop in every case.

Failures never propagate: a publish error is logged, a malformed message is
dropped, and the subscriber loop survives anything except cancellation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from typing import Any, AsyncIterator, Dict, Optional, Protocol

logger = logging.getLogger(__name__)

CHANNEL = "gw:cache:invalidate"
_BACKOFF_MIN_S = 1.0
_BACKOFF_MAX_S = 30.0


class CacheTransport(Protocol):
    """Minimal pub/sub surface. ``messages`` yields ``None`` once per successful
    (re)subscription and the raw ``str`` payload for every message."""

    async def publish(self, channel: str, payload: str) -> None: ...

    def messages(self) -> AsyncIterator[Optional[str]]: ...


class RedisCacheTransport:
    """``redis.asyncio`` implementation of ``CacheTransport``."""

    def __init__(self, redis_url: str) -> None:
        from redis.asyncio import from_url  # type: ignore[import-untyped]

        self._client = from_url(redis_url, decode_responses=True, socket_timeout=5.0)

    async def publish(self, channel: str, payload: str) -> None:
        await self._client.publish(channel, payload)

    async def messages(self) -> AsyncIterator[Optional[str]]:
        pubsub = self._client.pubsub(ignore_subscribe_messages=True)
        try:
            await pubsub.subscribe(CHANNEL)
            yield None  # subscribed: lets the bus resync after a reconnect
            async for item in pubsub.listen():
                if item.get("type") == "message":
                    yield item.get("data")
        finally:
            try:
                await pubsub.aclose()
            except Exception:  # pragma: no cover - best effort
                pass


class CacheBus:
    def __init__(self, instance_id: Optional[str] = None) -> None:
        self.instance_id = instance_id or os.getenv("GATEWAY_INSTANCE_ID") or (
            f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        self.transport: Optional[CacheTransport] = None
        self._caches: Dict[str, Any] = {}
        self._pending: set[asyncio.Task] = set()

    # -- registration -------------------------------------------------------
    def register(self, name: str, cache: Any) -> None:
        """Map a bus name (e.g. ``auth.key``) to a local TTLCache instance."""
        self._caches[name] = cache

    # -- publishing ---------------------------------------------------------
    def publish(self, name: str, key: Optional[str] = None) -> None:
        """Fire-and-forget broadcast. No-op without a transport or running loop."""
        if self.transport is None:
            return
        payload = json.dumps({"cache": name, "key": key, "origin": self.instance_id})
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("cache bus: no running loop, skipping publish for %s", name)
            return
        task = loop.create_task(self._send(payload))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _send(self, payload: str) -> None:
        try:
            assert self.transport is not None
            await self.transport.publish(CHANNEL, payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("cache bus: publish failed (TTL backstop applies): %s", exc)

    # -- applying -----------------------------------------------------------
    def apply(self, raw: Any) -> bool:
        """Apply one message to the local caches. Returns True if it was applied."""
        try:
            msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
            if not isinstance(msg, dict):
                raise ValueError("message is not a JSON object")
            name = msg.get("cache")
            key = msg.get("key")
            origin = msg.get("origin")
            if not isinstance(name, str):
                raise ValueError("missing cache name")
            if key is not None and not isinstance(key, str):
                raise ValueError("key must be a string or null")
        except Exception as exc:
            logger.warning("cache bus: dropping malformed message: %s", exc)
            return False

        if origin == self.instance_id:
            return False
        cache = self._caches.get(name)
        if cache is None:
            return False
        if key is None:
            cache.clear()
        else:
            cache.invalidate(key)
        return True

    def clear_all(self) -> None:
        for cache in self._caches.values():
            cache.clear()

    async def run_subscriber(self, transport: CacheTransport) -> None:
        """Consume the channel forever. Only cancellation stops it."""
        backoff = _BACKOFF_MIN_S
        had_connection = False
        while True:
            try:
                async for item in transport.messages():
                    if item is None:
                        if had_connection:
                            # Messages published while disconnected are gone.
                            self.clear_all()
                            logger.info("cache bus: reconnected, local caches cleared")
                        had_connection = True
                        backoff = _BACKOFF_MIN_S
                        continue
                    backoff = _BACKOFF_MIN_S
                    try:
                        self.apply(item)
                    except Exception:
                        logger.exception("cache bus: failed to apply message")
                logger.warning("cache bus: subscription ended, reconnecting")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("cache bus: subscriber error (%s), retrying in %.0fs", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX_S)


bus = CacheBus()


def register(name: str, cache: Any) -> None:
    bus.register(name, cache)


def publish_invalidation(name: str, key: Optional[str] = None) -> None:
    bus.publish(name, key)


def start_subscriber() -> Optional[asyncio.Task]:
    """Start the subscriber task when ``REDIS_URL`` is set; otherwise return None."""
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        return None
    try:
        transport = RedisCacheTransport(redis_url)
    except Exception as exc:
        logger.warning("cache bus: Redis client init failed, caches are per replica: %s", exc)
        return None
    bus.transport = transport
    logger.info("cache bus: enabled on channel %s (instance %s)", CHANNEL, bus.instance_id)
    return asyncio.get_running_loop().create_task(bus.run_subscriber(transport))
