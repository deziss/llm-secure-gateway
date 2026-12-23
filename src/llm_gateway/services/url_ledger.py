"""In-memory ledger of backend URLs the gateway itself routed traffic to.

Why this exists
---------------
`llm-gpu-agent` reports every new TCP connection it observes on the ports where
models are actually served (see `llm_gpu_agent.portwatch`). That count includes
traffic the gateway forwarded *and* traffic that skipped the gateway entirely -
someone curling vLLM directly, or hitting it through nginx / an ingress / any
other proxy. The security value of the feature is telling those apart, and the
gateway can only do that if it remembers which upstream URL it just used, and
for whom.

That is all this is: a bounded ring of recent outbound requests, keyed by
`host:port` so it can be joined against the agent's socket view. Like the rest
of the process-local observability state (`_backend_latency`, `tracking.py`) it
lives in memory, is per-process, and is intentionally empty on a fresh start -
it is a *correlation hint*, never the system of record. Nothing secret is kept:
API keys are stored only as their existing one-way hash, and never the
Authorization header itself.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# How many recent outbound requests one process remembers. Requests carry only
# a handful of scalars, so a few thousand entries is a few hundred KB.
MAX_ENTRIES = int(os.getenv("URL_LEDGER_MAX_ENTRIES", "4000"))

# Window used when deciding "was this port hit by the gateway recently?".
DEFAULT_WINDOW_SECONDS = 900.0

# Redis sorted set used to share recent ledger entries across replicas when REDIS_URL is set.
REDIS_KEY = "gw:url_ledger"

_async_redis: Any = None
_async_redis_url: Optional[str] = None
_pending_tasks: set[asyncio.Task[Any]] = set()


def _redis_url() -> str:
    return (os.getenv("REDIS_URL") or "").strip()


def _redis_key() -> str:
    return (os.getenv("URL_LEDGER_REDIS_KEY") or REDIS_KEY).strip() or REDIS_KEY


def redis_enabled() -> bool:
    """True when REDIS_URL is configured for cross-replica ledger sharing."""
    return bool(_redis_url())


def _get_async_redis() -> Any:
    """Lazily initialize async Redis client matching poller/cache_service conventions."""
    global _async_redis, _async_redis_url
    url = _redis_url()
    if not url:
        return None
    if _async_redis is None or _async_redis_url != url:
        try:
            import redis.asyncio as aioredis  # type: ignore[import-untyped]
        except ImportError:
            logger.debug("url_ledger: REDIS_URL set but redis package not installed")
            return None
        _async_redis = aioredis.from_url(
            url,
            decode_responses=True,
            socket_timeout=0.5,
            socket_connect_timeout=0.5,
        )
        _async_redis_url = url
    return _async_redis


def reset_redis_client() -> None:
    """Drop the cached async Redis client (used by tests)."""
    global _async_redis, _async_redis_url
    _async_redis = None
    _async_redis_url = None


async def _publish_entry_async(
    entry: dict[str, Any],
    *,
    max_entries: int = MAX_ENTRIES,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
) -> None:
    """Best-effort mirror of one ledger entry into Redis sorted set. Never raises."""
    client = _get_async_redis()
    if client is None:
        return
    try:
        key = _redis_key()
        now = float(entry.get("ts") or time.time())
        ttl = max(1.0, float(window_seconds))
        cutoff = now - ttl
        member = json.dumps(entry, separators=(",", ":"), sort_keys=True, default=str)
        pipe = client.pipeline(transaction=False)
        pipe.zadd(key, {member: now})
        pipe.zremrangebyscore(key, "-inf", cutoff)
        if max_entries > 0:
            pipe.zremrangebyrank(key, 0, -(int(max_entries) + 1))
        pipe.expire(key, max(60, int(ttl) + 60))
        await asyncio.wait_for(pipe.execute(), timeout=0.5)
    except Exception:  # pragma: no cover - observability must never break traffic
        logger.debug("url_ledger: redis publish failed", exc_info=True)


def _schedule_redis_publish(
    entry: dict[str, Any],
    *,
    max_entries: int = MAX_ENTRIES,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
) -> None:
    """Non-blocking publish when called inside an active event loop; fail-open otherwise."""
    if not _redis_url():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Outside an async event loop: do not block the caller or spawn unbounded threads.
        return
    try:
        task = loop.create_task(
            _publish_entry_async(
                entry,
                max_entries=max_entries,
                window_seconds=window_seconds,
            )
        )
        _pending_tasks.add(task)
        task.add_done_callback(_pending_tasks.discard)
    except Exception:  # pragma: no cover - observability must never break traffic
        logger.debug("url_ledger: failed to schedule redis publish", exc_info=True)


def _entry_dedupe_key(entry: dict[str, Any]) -> tuple:
    ts = entry.get("ts")
    ts_key = round(float(ts), 6) if isinstance(ts, (int, float)) else str(ts or "")
    return (
        ts_key,
        str(entry.get("host_port") or ""),
        str(entry.get("url") or ""),
        str(entry.get("api_key_hash") or ""),
        str(entry.get("owner_id") or ""),
        str(entry.get("model") or ""),
        str(entry.get("client_ip") or ""),
        str(entry.get("path") or ""),
        str(entry.get("method") or ""),
    )


def merge_entries(
    local_entries: Iterable[dict[str, Any]],
    remote_entries: Iterable[dict[str, Any]],
    *,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
    max_entries: int = MAX_ENTRIES,
) -> list[dict[str, Any]]:
    """Merge local and Redis ledger entries, deduplicated and sorted newest first."""
    cutoff = time.time() - max(1.0, float(window_seconds))
    seen: set[tuple] = set()
    merged: list[dict[str, Any]] = []
    for source in (local_entries, remote_entries):
        for row in source or ():
            if not isinstance(row, dict):
                continue
            ts = row.get("ts")
            if not isinstance(ts, (int, float)) or ts < cutoff:
                continue
            key = _entry_dedupe_key(row)
            if key in seen:
                continue
            seen.add(key)
            merged.append(dict(row))
    merged.sort(key=lambda r: float(r.get("ts") or 0.0), reverse=True)
    if max_entries > 0 and len(merged) > max_entries:
        merged = merged[:max_entries]
    return merged


async def fetch_redis_entries(
    *,
    window_seconds: float = DEFAULT_WINDOW_SECONDS,
    max_entries: int = MAX_ENTRIES,
) -> list[dict[str, Any]]:
    """Read recent ledger entries from Redis sorted set. Always fails open to []."""
    client = _get_async_redis()
    if client is None:
        return []
    cutoff = time.time() - max(1.0, float(window_seconds))
    try:
        raw_items = await asyncio.wait_for(
            client.zrevrangebyscore(
                _redis_key(),
                "+inf",
                cutoff,
                start=0,
                num=max(1, int(max_entries)),
            ),
            timeout=0.5,
        )
    except Exception:  # pragma: no cover - observability must never break traffic
        logger.debug("url_ledger: redis read failed", exc_info=True)
        return []
    out: list[dict[str, Any]] = []
    for raw in raw_items or []:
        try:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", "replace")
            item = json.loads(raw)
            if isinstance(item, dict):
                out.append(item)
        except (TypeError, ValueError):
            continue
    return out


def _env_flag(name: str, default: str = "true") -> bool:
    return str(os.getenv(name, default)).strip().lower() in ("1", "true", "yes", "on")


class UrlLedger:
    """Bounded, thread-safe record of gateway-routed upstream requests."""

    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self._max_entries = max(16, max_entries)
        self._entries: deque[dict] = deque(maxlen=self._max_entries)
        self._lock = threading.Lock()

    def record(
        self,
        url: Optional[str],
        *,
        identity: Optional[str] = None,
        api_key_hash: Optional[str] = None,
        owner_id: Optional[str] = None,
        model: Optional[str] = None,
        path: Optional[str] = None,
        method: Optional[str] = None,
        client_ip: Optional[str] = None,
    ) -> None:
        """Note that this process forwarded a request to `url`. Never raises."""
        if not url:
            return
        try:
            host_port = host_port_of(url)
            if not host_port:
                return
            entry = {
                "ts": time.time(),
                "iso": datetime.now(timezone.utc).isoformat(),
                "host_port": host_port,
                "url": url,
                "identity": identity,
                "api_key_hash": api_key_hash,
                "owner_id": owner_id,
                "model": model,
                "path": path,
                "method": method,
                "client_ip": normalize_ip(client_ip),
            }
            with self._lock:
                self._entries.append(entry)
            _schedule_redis_publish(
                entry,
                max_entries=self._max_entries,
                window_seconds=DEFAULT_WINDOW_SECONDS,
            )
        except Exception:  # pragma: no cover - observability must never break traffic
            pass

    def snapshot(self, *, window_seconds: float = DEFAULT_WINDOW_SECONDS,
                 host_port: Optional[str] = None) -> list[dict]:
        """Recent entries, newest first, optionally filtered to one host:port."""
        cutoff = time.time() - max(1.0, window_seconds)
        with self._lock:
            rows = list(self._entries)
        out = []
        for row in reversed(rows):
            if row["ts"] < cutoff:
                continue
            if host_port and row["host_port"] != host_port:
                continue
            out.append(dict(row))
        return out

    def by_host_port(self, *, window_seconds: float = DEFAULT_WINDOW_SECONDS) -> dict[str, list[dict]]:
        """Group recent entries by `host:port` (newest first within each group)."""
        grouped: dict[str, list[dict]] = {}
        for row in self.snapshot(window_seconds=window_seconds):
            grouped.setdefault(row["host_port"], []).append(row)
        return grouped

    async def merged_by_host_port(
        self, *, window_seconds: float = DEFAULT_WINDOW_SECONDS
    ) -> tuple[dict[str, list[dict]], str]:
        """Merge in-memory and Redis ledger entries, grouped by `host:port`.

        Returns ``(grouped, source)`` where ``source`` is ``"redis+memory"`` when
        Redis supplied entries and ``"memory"`` otherwise. Always fails open.
        """
        local = self.snapshot(window_seconds=window_seconds)
        remote = await fetch_redis_entries(
            window_seconds=window_seconds,
            max_entries=self._max_entries,
        )
        merged = merge_entries(
            local,
            remote,
            window_seconds=window_seconds,
            max_entries=self._max_entries,
        )
        grouped: dict[str, list[dict]] = {}
        for row in merged:
            hp = str(row.get("host_port") or "")
            if hp:
                grouped.setdefault(hp, []).append(row)
        return grouped, ("redis+memory" if remote else "memory")

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_ledger = UrlLedger()


def get_url_ledger() -> UrlLedger:
    return _ledger


def ledger_enabled() -> bool:
    return _env_flag("URL_LEDGER_ENABLED", "true")


def record_routed_url(
    url: Optional[str],
    *,
    request: Any = None,
    identity: Optional[str] = None,
    api_key_hash: Optional[str] = None,
    owner_id: Optional[str] = None,
    model: Optional[str] = None,
    client_ip: Optional[str] = None,
) -> None:
    """Record one gateway-routed upstream request, pulling identity from `request`.

    `request` is a FastAPI/Starlette request whose `state.user` may be an `APIKey`
    row (API-key traffic) or a workload dict (SPIFFE traffic). Missing identity is
    fine - it just means the join reports "unknown".
    """
    if not url or not ledger_enabled():
        return
    user = getattr(getattr(request, "state", None), "user", None)
    if api_key_hash is None:
        api_key_hash = getattr(user, "key_hash", None)
    if owner_id is None:
        owner_id = getattr(user, "owner_id", None)
    if identity is None:
        identity = identity_of(user)
    path = None
    method = None
    url_path = getattr(request, "url", None)
    if url_path is not None:
        path = getattr(url_path, "path", None)
    method = getattr(request, "method", None)
    if client_ip is None:
        client = getattr(request, "client", None)
        client_ip = getattr(client, "host", None)
    _ledger.record(url, identity=identity, api_key_hash=api_key_hash,
                   owner_id=owner_id, model=model, path=path, method=method,
                   client_ip=client_ip)


def identity_of(user: Any) -> Optional[str]:
    """Mirror `audit.py`'s identity strings so ledger rows join to the audit trail."""
    if user is None:
        return None
    if hasattr(user, "owner_id"):
        return f"apikey:{user.owner_id}"
    if isinstance(user, dict) and user.get("type") == "workload":
        return f"spiffe:{user.get('spiffe_id')}"
    return None


def host_port_of(url: Optional[str]) -> Optional[str]:
    """`http://10.0.0.5:8000/v1` -> `10.0.0.5:8000`; scheme defaults supply the port."""
    if not url:
        return None
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return None
    host = parts.hostname
    if not host:
        return None
    port = parts.port
    if port is None:
        port = 443 if parts.scheme.lower() == "https" else 80
    return f"{normalize_ip(host)}:{port}"


def normalize_ip(value: Optional[str]) -> Optional[str]:
    """Canonical IPv6 so `::ffff:127.0.0.1` and `127.0.0.1` compare equal.

    Mirrors `llm_gpu_agent.portwatch.normalize_ip` - the two must agree or the
    gateway-routed / direct-hit comparison silently misses every IPv6 peer.
    """
    if not value:
        return None
    text = str(value).strip().strip("[]")
    if not text:
        return None
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return text.lower() if ":" in text or "." in text else text
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


def normalize_ip_list(values: Iterable[Any]) -> set[str]:
    out = set()
    for value in values:
        normed = normalize_ip(value)
        if normed:
            out.add(normed)
    return out


def key_prefix(api_key_hash: Optional[str]) -> Optional[str]:
    """Short, non-secret label for an API key hash, for display only."""
    if not api_key_hash:
        return None
    return str(api_key_hash)[:12]
