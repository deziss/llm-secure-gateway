"""Per-request routing decision (contextvar) and affinity bookkeeping.

``get_target_backend`` records why it picked a backend here; the proxy routers
read it back to set the ``X-Gateway-Route-Reason`` response header and, for
``prefix_aware``, to learn which backend actually served the conversation.

Each request runs in its own task, but routers call :func:`begin` before
routing anyway so a decision never leaks from one request into the next.
"""
from __future__ import annotations

import logging
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Optional

logger = logging.getLogger(__name__)

ROUTE_REASON_HEADER = "X-Gateway-Route-Reason"


@dataclass
class RouteDecision:
    strategy: str
    reason: str
    backend: str = ""
    # prefix_aware only: affinity keys to learn once the response is known good.
    keys: list[str] = field(default_factory=list)
    ttl_s: int = 600


_current: ContextVar[Optional[RouteDecision]] = ContextVar("llm_gateway_route_decision", default=None)


def begin() -> None:
    """Forget any earlier decision in this context (call before routing)."""
    _current.set(None)


def record(decision: RouteDecision) -> None:
    _current.set(decision)


def current() -> Optional[RouteDecision]:
    return _current.get()


def header_value(*, admin_ui: bool) -> Optional[str]:
    """``X-Gateway-Route-Reason`` value, or None when none should be sent.

    Only admin UI callers get the header. For anyone else the reason is an
    oracle: ``prefix_aware:learned`` / ``session`` would tell an API-key caller
    that some earlier request (possibly another tenant's) carried the same
    prompt prefix or session id. The backend name is internal topology too.
    """
    if not admin_ui:
        return None
    d = _current.get()
    if d is None:
        return None
    value = f"{d.strategy}:{d.reason}" if d.reason else d.strategy
    if d.backend:
        value += f"; backend={d.backend}"
    return value


def learn(served_backend: str) -> bool:
    """Record the affinity keys of this request against the backend that served it.

    Called after a <400 response. ``served_backend`` is the backend that
    answered (a fallback-chain target when the primary failed), not
    necessarily the one routing picked. Returns True when keys were stored.
    """
    d = _current.get()
    if d is None or not d.keys or not served_backend:
        return False
    try:
        from .affinity_store import get_affinity_store

        get_affinity_store().record(d.keys, served_backend, ttl_s=d.ttl_s)
        return True
    except Exception as exc:  # learning is best effort, never fail the request
        logger.debug("Affinity learning skipped: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Affinity outcome counters: OTel ``gateway.routing.affinity{result}`` plus a
# short in-process window per server for the live servers snapshot.
# ---------------------------------------------------------------------------
AFFINITY_RESULTS = ("learned", "session", "hash", "spill", "fallback")
_WINDOW_S = 300.0
_events: deque = deque(maxlen=20000)   # (ts, server, result, spilled_from)
_events_lock = Lock()
_counter = None


def _otel_counter():
    global _counter
    if _counter is None:
        try:
            from opentelemetry import metrics

            _counter = metrics.get_meter("llm_gateway_metrics").create_counter(
                "gateway.routing.affinity",
                description="prefix_aware routing outcomes (learned/session/hash/spill/fallback)",
            )
        except Exception:  # pragma: no cover - otel missing
            _counter = False
    return _counter or None


def count_affinity(result: str, server: str, spilled_from: str = "") -> None:
    try:
        c = _otel_counter()
        if c is not None:
            c.add(1, {"result": result})
    except Exception:
        pass
    with _events_lock:
        _events.append((time.time(), server, result, spilled_from))


def reset_affinity_stats() -> None:
    with _events_lock:
        _events.clear()


def affinity_stats(now: Optional[float] = None) -> dict[str, dict]:
    """Per-server affinity figures over the last five minutes (this replica).

    ``affinity_hit_pct``: share of prefix_aware requests routed to the server
    that followed a learned or session key. ``affinity_spill_pct``: share of
    requests that preferred the server but were moved off by the load guard.
    """
    now = time.time() if now is None else now
    cutoff = now - _WINDOW_S
    with _events_lock:
        rows = [e for e in _events if e[0] >= cutoff]
    acc: dict[str, dict] = {}

    def slot(name: str) -> dict:
        return acc.setdefault(name, {"routed": 0, "hits": 0, "spilled_away": 0})

    for _ts, server, result, spilled_from in rows:
        s = slot(server)
        s["routed"] += 1
        if result in ("learned", "session"):
            s["hits"] += 1
        if spilled_from:
            slot(spilled_from)["spilled_away"] += 1
    out: dict[str, dict] = {}
    for name, s in acc.items():
        kept = s["routed"]
        preferred = kept + s["spilled_away"]
        out[name] = {
            "affinity_requests": kept,
            "affinity_hits": s["hits"],
            "affinity_spills": s["spilled_away"],
            "affinity_hit_pct": round(100.0 * s["hits"] / kept, 1) if kept else None,
            "affinity_spill_pct": round(100.0 * s["spilled_away"] / preferred, 1) if preferred else None,
        }
    return out


def affinity_fields(server: str, stats: Optional[dict] = None) -> dict:
    """Additive fields for one row of the live servers snapshot (None when idle)."""
    st = (affinity_stats() if stats is None else stats).get(server)
    if not st:
        return {"affinity_hit_pct": None, "affinity_spill_pct": None, "affinity_requests": 0}
    return {k: st[k] for k in ("affinity_hit_pct", "affinity_spill_pct", "affinity_requests")}
