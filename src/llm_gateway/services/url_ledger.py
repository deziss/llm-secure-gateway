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

import ipaddress
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

# How many recent outbound requests one process remembers. Requests carry only
# a handful of scalars, so a few thousand entries is a few hundred KB.
MAX_ENTRIES = int(os.getenv("URL_LEDGER_MAX_ENTRIES", "4000"))

# Window used when deciding "was this port hit by the gateway recently?".
DEFAULT_WINDOW_SECONDS = 900.0


def _env_flag(name: str, default: str = "true") -> bool:
    return str(os.getenv(name, default)).strip().lower() in ("1", "true", "yes", "on")


class UrlLedger:
    """Bounded, thread-safe record of gateway-routed upstream requests."""

    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self._entries: deque[dict] = deque(maxlen=max(16, max_entries))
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
