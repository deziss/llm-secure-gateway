"""Lifespan poller: scrapes model servers and GPU hosts into an in-memory snapshot.

Rules (see the module-level comments for why):
- DB is read in one short session, closed BEFORE any network I/O.
- One overall deadline per tick (0.8 x interval). Targets still running at the
  deadline are cancelled and recorded as "unreachable" (several real backends
  black-hole packets, so a single slow target must never stall the tick).
- Per-target connect 1.5 s / read 2 s, at most 8 targets in flight.
- Per-target exponential backoff after a failure (interval x 2^n, capped at 60 s).
- Targets whose URL has an open circuit in proxy_helpers are skipped.
- With REDIS_URL set, each tick also publishes this replica's LiveStats to
  obs:live:{instance} (TTL 10 s) so /admin/observability/live can merge replicas.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...models import GpuHost, ModelServer, ModelTelemetryRollup, NodeHost
from ...proxy_helpers import get_circuit_breaker
from . import gpu as gpu_mod
from . import hosts as hosts_mod
from .groups import group_key, load_overrides
from .servers import scrape_server

try:  # licensing is optional; without it the poller behaves as before
    from ...licensing.gate import capability as _capability
except ImportError:  # pragma: no cover - packaging without the licensing module
    def _capability(name: str) -> bool:
        return True

try:
    from ...licensing.entitlements import gpu_host_limit as _gpu_host_limit
except ImportError:  # pragma: no cover
    def _gpu_host_limit(state=None):
        return None

logger = logging.getLogger(__name__)


def _obs_mode() -> str:
    """``full`` | ``live`` | ``off``; mirrors ``licensing.gate.obs_mode`` through ``_capability``
    (the seam tests and the no-licensing fallback share).

    Only ``full`` persists anything. ``live`` keeps the in-memory boards fresh (servers and the
    first N GPU hosts; no nodes, traces, agent records, rollups or k8s) so routing still gets
    poller data on every tier; ``off`` does not poll.
    """
    if _capability("observability"):
        return "full"
    if _capability("observability_live"):
        return "live"
    return "off"


def allowed_gpu_hosts(rows: list[dict], limit: int | None) -> set[str]:
    """Names of the GPU hosts the plan covers: the ``limit`` oldest (name breaks ties).

    ``None`` means unlimited. Hosts outside this set are reported ``plan_limit`` and are neither
    polled nor accepted by push ingest, so the host that works never flips after a downgrade.
    """
    ordered = sorted(rows, key=lambda r: (str(r.get("created_at") or ""), str(r.get("name"))))
    names = [str(r["name"]) for r in ordered]
    return set(names if limit is None else names[: max(0, limit)])

MAX_CONCURRENCY = 8
MAX_BACKOFF_S = 30.0
CONNECT_TIMEOUT_S = 2.5
READ_TIMEOUT_S = 3.5
LIVE_KEY_PREFIX = "obs:live:"
# Per-second history shared between replicas, published only while someone watches
# a 1s view (the reader refreshes WANT_KEY on each request).
H1S_KEY_PREFIX = "obs:h1s:"
H1S_WANT_KEY = "obs:h1s:want"
H1S_TTL_S = 4
H1S_WANT_TTL_S = 10
LIVE_TTL_S = 10
TRACES_KEY_PREFIX = "obs:traces:"
TRACES_TTL_S = 120
TARGETS_KEY = "obs:cluster:targets"
# Pushed agent snapshots, written by whichever replica received the push
# (observability/ingest.py) and read by every replica for the live view.
PUSH_HOST_KEY_PREFIX = "obs:push_host:"
PUSH_NODE_KEY_PREFIX = "obs:push_node:"
PUSH_HOST_TTL_S = 60
ROLLUP_INTERVAL_S = 300.0

# Module-level state. Tests may monkeypatch _clock and the _read_config / _publish hooks.
_clock: Callable[[], float] = time.monotonic
_servers: dict[str, dict] = {}
_hosts: dict[str, dict] = {}
_nodes: dict[str, dict] = {}
_backoff: dict[str, dict] = {}          # job key -> {"failures", "next_at", "error"}
_targets: list[dict] = []               # last config read (models, gpu binding)
_overrides: dict[str, list[str]] | None = None   # None until the first config read
_redis: Any = None
_gpu_targets: list[dict] = []           # GPU host rows used by the fast GPU tick
_revision = 0                           # bumped whenever live data actually changed
_remote_sig: int | None = None          # fingerprint of shared Redis state last seen


def _interval() -> float:
    try:
        return max(1.0, float(os.getenv("OBS_POLL_INTERVAL", "5")))
    except ValueError:
        return 5.0


def _gpu_interval() -> float:
    """GPU hosts are read from the agent's cache (~5 ms round-trip, no extra
    NVML/rocm-smi work on the agent), so they are refreshed more often than
    model servers by default: 2 s unless OBS_GPU_POLL_INTERVAL says otherwise
    or the model-server interval is already shorter."""
    interval = _interval()
    try:
        raw = os.getenv("OBS_GPU_POLL_INTERVAL", "2")
    except Exception:
        raw = "2"
    try:
        return max(1.0, min(interval, float(raw)))
    except ValueError:
        return max(1.0, min(interval, 2.0))


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Public read API
# --------------------------------------------------------------------------- #
_shared: dict | None = None          # leader's snapshot as last read by this follower
_shared_at: float = 0.0


def _fetched(d: dict) -> str:
    return str(d.get("fetched_at") or "")


def _fresher(local: list[dict], shared: list[dict]) -> list[dict]:
    """Union by name; the entry with the newer fetched_at wins."""
    by_name = {d.get("name"): d for d in shared}
    for d in local:
        cur = by_name.get(d.get("name"))
        if cur is None or _fetched(d) >= _fetched(cur):
            by_name[d.get("name")] = d
    return list(by_name.values())


def _shared_fresh() -> dict | None:
    if _shared is None:
        return None
    from .. import leader

    if leader.is_leader() or _clock() - _shared_at > max(15.0, 3 * _interval()):
        return None
    return _shared


def get_snapshot() -> dict:
    """{servers, gpu_hosts, nodes} as of the last completed tick.

    On a follower this is the leader's scrape (shared through Redis), merged
    with anything fresher this replica holds (e.g. a push it received), so
    routing, history, gauges and the live pages agree on every replica.
    """
    servers = [dict(s) for s in _servers.values()]
    hosts = [dict(h) for h in _hosts.values()]
    nodes = [dict(n) for n in _nodes.values()]
    shared = _shared_fresh()
    if shared is not None:
        servers = [dict(s) for s in shared.get("servers") or []] or servers
        hosts = _fresher(hosts, [dict(h) for h in shared.get("gpu_hosts") or []])
        nodes = _fresher(nodes, [dict(n) for n in shared.get("nodes") or []])
    return {"servers": servers, "gpu_hosts": hosts, "nodes": nodes}


def get_overrides() -> dict[str, list[str]] | None:
    return None if _overrides is None else dict(_overrides)


def model_groups() -> list[tuple[str, str, str]]:
    """(server, model, group) for every configured model; used by llm_model_group_info."""
    ov = _overrides or {}
    return [(t["name"], m, group_key(m, ov)) for t in _targets for m in t.get("models") or []]


# --------------------------------------------------------------------------- #
# Config read (short DB session, closed before I/O)
# --------------------------------------------------------------------------- #
async def _read_config() -> tuple[list[dict], list[dict], dict[str, list[str]], list[dict]]:
    from ...database import get_session_context

    async with get_session_context() as session:
        servers = (await session.execute(select(ModelServer))).scalars().all()
        hosts = (await session.execute(select(GpuHost))).scalars().all()
        try:
            node_rows_db = (await session.execute(select(NodeHost))).scalars().all()
        except Exception:  # table missing until migration 013 is applied
            await session.rollback()
            node_rows_db = []
        overrides = await load_overrides(session)
        targets = [
            {
                "name": s.name,
                "server_type": getattr(s.backend_type, "value", s.backend_type),
                "base_url": s.base_url,
                "api_key": s.api_key,
                "models": list(s.models or []),
                "gpu_host": s.gpu_host,
                "gpu_indices": list(s.gpu_indices) if s.gpu_indices is not None else None,
                "metrics_url": getattr(s, "metrics_url", None),
                "dashboard_url": getattr(s, "dashboard_url", None),
            }
            for s in servers
        ]
        host_rows = [
            {"name": h.name, "url": h.url, "source": h.source, "enabled": bool(h.enabled),
             "mode": getattr(h, "mode", "pull") or "pull",
             "created_at": getattr(h, "created_at", None)}
            for h in hosts
        ]
        node_rows = [
            {"name": n.name, "url": n.url, "source": n.source, "enabled": bool(n.enabled),
             "mode": getattr(n, "mode", "pull") or "pull"}
            for n in node_rows_db
        ]
    return targets, host_rows, overrides, node_rows


# --------------------------------------------------------------------------- #
# GPU host fetch
# --------------------------------------------------------------------------- #
def _metrics_url(url: str) -> str:
    base = url.rstrip("/")
    return base if base.endswith("/metrics") else f"{base}/metrics"


def _agent_url(url: str) -> str:
    base = url.rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return f"{base}/v1/gpu"


async def _fetch_host(client: httpx.AsyncClient, host: dict, token: str | None) -> dict:
    """Returns the update for _hosts[name]: {status, error, gpus, engines, engines_error}."""
    src = host["source"]
    if src == "agent":
        if not token:
            return {"status": "unsupported", "error": "GPU_AGENT_TOKEN is not set on the gateway", "gpus": []}
        try:
            r = await client.get(_agent_url(host["url"]), headers={"Authorization": f"Bearer {token}"})
        except httpx.NetworkError:
            r = await client.get(_agent_url(host["url"]), headers={"Authorization": f"Bearer {token}"})
        if r.status_code in (401, 403):
            return {"status": "unreachable", "error": f"agent rejected token (HTTP {r.status_code})", "gpus": []}
        r.raise_for_status()
        payload = r.json() or {}
        gpus = gpu_mod.parse_agent(payload, host["name"])
        # `engines` names the inference engines the agent found (and the models each serves);
        # it is what turns an opaque VRAM-holding pid into a model's memory. Agents older than
        # 0.15 simply omit it.
        # `port_access` is the agent's socket-level record of who opened connections to the
        # ports the models are actually served on (direct, or through nginx / any other proxy).
        # Agents older than 1.0 omit it.
        return {"status": "ok", "error": None, "gpus": gpus,
                "engines": payload.get("engines") or [],
                "engines_error": payload.get("engines_error"),
                "port_access": payload.get("port_access"),
                # Docker-deployed inference containers (agent 1.2+, opt-in on the agent).
                "containers": payload.get("containers"),
                # KV-cache readings the agent took from its local engines (see apply_agent_kv).
                "inference": gpu_mod.parse_inference(payload)}
    if src in gpu_mod.PARSERS:
        try:
            r = await client.get(_metrics_url(host["url"]))
        except httpx.NetworkError:
            r = await client.get(_metrics_url(host["url"]))
        r.raise_for_status()
        gpus = gpu_mod.PARSERS[src](r.text, host["name"])
    else:
        return {"status": "unsupported", "error": f"unknown source {src!r}", "gpus": []}
    return {"status": "ok", "error": None, "gpus": gpus}


def _http_failure(e: BaseException) -> dict:
    if isinstance(e, httpx.TimeoutException):
        return {"status": "unreachable", "error": "timeout"}
    if isinstance(e, httpx.HTTPStatusError):
        return {"status": "unreachable", "error": f"HTTP {e.response.status_code}"}
    return {"status": "unreachable", "error": (str(e)[:200] or type(e).__name__)}


# --------------------------------------------------------------------------- #
# Node (Infrastructure Intelligence) fetch
# --------------------------------------------------------------------------- #
async def _fetch_node(client: httpx.AsyncClient, node: dict) -> dict:
    """Returns the update for _nodes[name]: {status, error, <parsed node fields>}."""
    src = node["source"]
    if src not in hosts_mod.PARSERS:
        return {"status": "unsupported", "error": f"unknown source {src!r}"}
    try:
        r = await client.get(_metrics_url(node["url"]))
    except httpx.NetworkError:
        r = await client.get(_metrics_url(node["url"]))
    r.raise_for_status()
    parsed = hosts_mod.PARSERS[src](r.text, node["name"])
    return {"status": "ok", "error": None, **parsed}


# --------------------------------------------------------------------------- #
# Job runner: backoff, circuit skip, deadline
# --------------------------------------------------------------------------- #
def _store_for(kind: str) -> dict:
    return _servers if kind == "server" else _nodes if kind == "node" else _hosts


def _carry(base: dict, prev: dict, status: str, error: str | None, kind: str) -> dict:
    """Skipped target: keep its last fetched_at (UI shows staleness). GPU hosts also keep
    their last GPU list and nodes their last metrics, since the hardware did not go away;
    server metrics are cleared."""
    out = {**base, "status": status, "error": error, "fetched_at": prev.get("fetched_at")}
    if kind == "gpu":
        out["gpus"] = prev.get("gpus") or []
        if prev.get("engines"):
            out["engines"] = prev["engines"]
            out["engines_error"] = prev.get("engines_error")
        if prev.get("port_access"):
            out["port_access"] = prev["port_access"]
        if prev.get("containers"):
            out["containers"] = prev["containers"]
    elif kind == "node":
        if prev:
            out = {**prev, **out}
    return out


async def _run_job(key: str, kind: str, name: str, url: str | None, base: dict,
                   sem: asyncio.Semaphore, fn: Callable[[], Awaitable[dict]]) -> None:
    store = _store_for(kind)
    now = _clock()
    bo = _backoff.get(key)
    prev = store.get(name, {})
    if bo and (now + 0.3) < bo["next_at"]:
        store[name] = _carry(base, prev, "backoff", bo["error"], kind)
        return
    if url and get_circuit_breaker().is_open(url):
        store[name] = _carry(base, prev, "circuit_open", "circuit breaker open", kind)
        return

    async def _finish(result: dict) -> None:
        result = {**base, **result, "fetched_at": _iso()}
        if result.get("status") == "unreachable":
            failures = (bo["failures"] if bo else 0) + 1
            delay = min(MAX_BACKOFF_S, _interval() * (2 ** min(failures - 1, 6)))
            _backoff[key] = {"failures": failures, "next_at": _clock() + delay, "error": result.get("error")}
            if kind == "gpu":
                if prev.get("gpus"):
                    result["gpus"] = prev["gpus"]
                if prev.get("engines"):
                    result["engines"] = prev["engines"]
                    result["engines_error"] = prev.get("engines_error")
                if prev.get("port_access"):
                    result["port_access"] = prev["port_access"]
                if prev.get("fetched_at"):
                    result["fetched_at"] = prev["fetched_at"]
            elif kind == "node" and prev:
                result = {**prev, **result}
        else:
            _backoff.pop(key, None)
        store[name] = result

    started = False
    try:
        async with sem:
            started = True
            result = await fn()
    except asyncio.CancelledError:
        if not started:
            # Cancelled while still queued on the semaphore: it was never probed, so it is not
            # unreachable and must not be backed off. Keep the previous data.
            store[name] = {**prev, "status": "skipped", "error": None} if prev else \
                _carry(base, prev, "skipped", None, kind)
            raise
        # Tick deadline reached while this target was in flight.
        await _finish({"status": "unreachable", "error": "poll deadline exceeded"})
        raise
    except httpx.HTTPError as e:
        result = _http_failure(e)
    except Exception as e:  # defensive: a parser bug must not kill the tick
        logger.warning("observability: %s %s failed: %s", kind, name, e)
        result = {"status": "unreachable", "error": f"{type(e).__name__}: {str(e)[:160]}"}
    await _finish(result)


async def poll_once(
    interval: float | None = None,
    client: httpx.AsyncClient | None = None,
    kinds: frozenset[str] | None = None,
    reuse_config: bool = False,
) -> None:
    """One tick. Safe to call directly from tests.

    ``kinds`` limits which job kinds run this tick (``"server"``, ``"gpu"``,
    ``"node"``); ``None`` runs all three. The fast GPU tick passes
    ``{"gpu"}`` so a cached-agent refresh never touches a model server, and
    ``reuse_config`` lets it skip the config query entirely and reuse the rows
    the last full tick read (host add/edit/disable still lands one full tick
    later, i.e. within ``OBS_POLL_INTERVAL``).
    """
    global _overrides, _targets, _gpu_targets
    from .. import leader

    global _shared, _shared_at, _revision
    is_ldr = await leader.try_acquire_leader()
    # A follower uses the leader's scrape, shared through Redis (TARGETS_KEY).
    # With no shared snapshot (no Redis, Redis down, or the leader has not
    # published yet) it scrapes locally so its pages and routing are not empty.
    # Only the leader records hardware samples, so GPU/node history has one writer.
    shared = None if is_ldr else await read_cluster_targets()
    if is_ldr:
        _shared = None

    interval = interval or _interval()
    deadline = max(3.5, 0.85 * interval) if interval >= 4.0 else 0.8 * interval
    want = kinds or frozenset({"server", "gpu", "node"})
    if reuse_config and want == frozenset({"gpu"}):
        targets, hosts, overrides = _targets, _gpu_targets, _overrides
        node_rows: list[dict] = []
    else:
        try:
            config = await _read_config()
            targets, hosts, overrides = config[0], config[1], config[2]
            node_rows = config[3] if len(config) > 3 else []
        except Exception:
            logger.exception("observability: config read failed; keeping last snapshot")
            return
    _targets = targets
    _gpu_targets = hosts
    _overrides = overrides

    mode = _obs_mode()
    if mode != "full":
        # Live-only plan: model servers and GPU hosts feed the in-memory boards and routing;
        # node hosts are a full-plan feature, so they are not polled and none is kept.
        want = want - {"node"}
        node_rows = []
    # GPU hosts beyond the plan's quota are not polled (reported "plan_limit" below).
    over_hosts: set[str] = set()
    host_limit = _gpu_host_limit()
    if host_limit is not None:
        over_hosts = {h["name"] for h in hosts} - allowed_gpu_hosts(hosts, host_limit)

    if isinstance(shared, dict):
        if shared != _shared:
            _revision += 1
        _shared, _shared_at = shared, _clock()
        return

    # Drop state for servers, hosts and nodes that were deleted.
    live_servers = {t["name"] for t in targets}
    live_hosts = {h["name"] for h in hosts}
    live_nodes = {n["name"] for n in node_rows}
    for n in list(_servers):
        if n not in live_servers:
            _servers.pop(n, None)
            _backoff.pop(f"server:{n}", None)
    for n in list(_hosts):
        if n not in live_hosts:
            _hosts.pop(n, None)
            _backoff.pop(f"gpu:{n}", None)
    for n in list(_nodes):
        if n not in live_nodes:
            _nodes.pop(n, None)
            _backoff.pop(f"node:{n}", None)

    own = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S))
    token = os.getenv("GPU_AGENT_TOKEN") or None
    sem = asyncio.Semaphore(MAX_CONCURRENCY)
    jobs: list[asyncio.Task] = []
    prev_fetch = {**{k: v.get("fetched_at") for k, v in _servers.items()},
                  **{k: v.get("fetched_at") for k, v in _hosts.items()},
                  **{k: v.get("fetched_at") for k, v in _nodes.items()}}
    try:
        if "server" in want:
            for t in targets:
                base = {
                    "name": t["name"], "server_type": t["server_type"], "url": t["base_url"],
                    "status": "unreachable", "error": None, "running": None, "waiting": None,
                    "kv_cache_pct": None, "gen_tok_s": None, "prompt_tok_s": None, "loaded_models": [],
                    "kind": t["server_type"], "models": list(t.get("models") or []), "engines": [], "model_stats": {},
                    "gpu_host": t["gpu_host"], "gpu_indices": t["gpu_indices"],
                }
                jobs.append(asyncio.ensure_future(_run_job(
                    f"server:{t['name']}", "server", t["name"], t["base_url"], base, sem,
                    lambda t=t: scrape_server(client, t, time.time()),
                )))
        if "gpu" in want:
            for h in hosts:
                if h["name"] in over_hosts:
                    _backoff.pop(f"gpu:{h['name']}", None)
                    state = {
                        "name": h["name"], "source": h["source"], "url": h["url"],
                        "enabled": h["enabled"], "mode": h.get("mode", "pull"),
                        "status": "plan_limit",
                        "error": "GPU host limit for this plan reached",
                        "gpus": [],
                    }
                    prev_state = _hosts.get(h["name"]) or {}
                    # Rewrite only on change, so an idle over-limit host does not bump the
                    # live revision (and push an SSE patch) on every tick.
                    if {k: v for k, v in prev_state.items() if k != "fetched_at"} != state:
                        _hosts[h["name"]] = {**state, "fetched_at": _iso()}
                    continue
                if h.get("mode", "pull") == "push":
                    continue
                base = {"name": h["name"], "source": h["source"], "url": h["url"], "enabled": h["enabled"],
                        "mode": h.get("mode", "pull"),
                        "status": "disabled" if not h["enabled"] else "unreachable", "error": None, "gpus": []}
                if not h["enabled"]:
                    _hosts[h["name"]] = {**base, "fetched_at": _iso()}
                    continue
                jobs.append(asyncio.ensure_future(_run_job(
                    f"gpu:{h['name']}", "gpu", h["name"], None, base, sem,
                    lambda h=h: _fetch_host(client, h, token),
                )))
        if "node" in want:
            for nd in node_rows:
                if nd.get("mode", "pull") == "push":
                    continue
                base = {"name": nd["name"], "source": nd["source"], "url": nd["url"], "enabled": nd["enabled"],
                        "mode": nd.get("mode", "pull"),
                        "status": "disabled" if not nd["enabled"] else "unreachable", "error": None}
                if not nd["enabled"]:
                    _nodes[nd["name"]] = {**base, "fetched_at": _iso()}
                    continue
                jobs.append(asyncio.ensure_future(_run_job(
                    f"node:{nd['name']}", "node", nd["name"], None, base, sem,
                    lambda nd=nd: _fetch_node(client, nd),
                )))
        if jobs:
            _done, pending = await asyncio.wait(jobs, timeout=deadline)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
    finally:
        if own:
            await client.aclose()

    for store in (_servers, _hosts, _nodes):
        for name, data in store.items():
            if data.get("fetched_at") and data["fetched_at"] != prev_fetch.get(name):
                _revision += 1
                break

    # Attribution is pure (no I/O). It mutates the process dicts shared with _hosts.
    gpu_mod.attribute_processes(targets, list(_hosts.values()))
    gpu_mod.publish_deploy_flags(targets, list(_servers.values()))
    gpu_mod.apply_agent_kv(list(_servers.values()), list(_hosts.values()))
    if "gpu" in want:
        try:
            from ...services import port_access_service

            port_access_service.record_background_snapshot(
                list(_hosts.values()),
                list(_servers.values()),
            )
        except Exception:
            logger.debug("port_access background trace recording skipped", exc_info=True)
    if "server" in want:
        record_poll_metrics()
    if is_ldr and mode == "full" and ("gpu" in want or "node" in want):
        from ..store import get_hardware_stats

        hw = get_hardware_stats()
        if "gpu" in want:
            for h in hosts:
                if h.get("mode", "pull") == "push":
                    continue
                hd = _hosts.get(h["name"])
                if hd and hd.get("status") == "ok" and hd.get("gpus"):
                    hw.record_gpu_sample(h["name"], hd["gpus"])
        if "node" in want:
            for nd in node_rows:
                if nd.get("mode", "pull") == "push":
                    continue
                nd_data = _nodes.get(nd["name"])
                if nd_data and nd_data.get("status") == "ok":
                    hw.record_node_sample(nd["name"], nd_data)


def revision() -> int:
    """Monotonic counter bumped whenever a tick refreshed a target's data.

    The SSE stream polls this to push a LivePayload the moment the scrape writes
    something new, instead of waiting for the next fixed 3 s slot."""
    return _revision


# --------------------------------------------------------------------------- #
# Telemetry Rollups Persistence & Pruning
# --------------------------------------------------------------------------- #
_last_rollup = 0.0
_last_rollup_flush_warn = 0.0


def record_poll_metrics() -> None:
    """Record concurrency samples and model server scrape metrics into in-memory LiveStats."""
    from ..store import get_live_stats

    store = get_live_stats()
    store.sample_concurrency()
    for t in _targets:
        srv_name = t.get("name")
        srv_type = t.get("server_type", "unknown")
        s_data = _servers.get(srv_name)
        if not s_data:
            continue
        model_stats = s_data.get("model_stats") or {}
        models = list(t.get("models") or [])
        if not models:
            models = [
                m for lm in (s_data.get("loaded_models") or [])
                for m in [lm.get("name") if isinstance(lm, dict) else lm]
                if isinstance(m, str) and m
            ]
        # Rollups keep the windowed efficiency ratio when the scraper could
        # compute one (since previous scrape), else fall back to the engine's
        # cumulative ratio; the historical average then tracks "recent effort".
        if model_stats:
            for m, mstat in model_stats.items():
                store.record_server_scrape(
                    server=srv_name,
                    server_type=srv_type,
                    model=m,
                    server_rps=mstat.get("rps"),
                    server_tok_s=mstat.get("out_tok_s"),
                    server_running=mstat.get("running"),
                    server_waiting=mstat.get("waiting"),
                    kv_cache_pct=mstat.get("kv_cache_pct"),
                    prefix_hit_pct=_first_num(mstat, "eff_prefix_hit_pct_win", "eff_prefix_hit_pct"),
                    spec_accept_pct=_first_num(mstat, "eff_spec_accept_pct_win", "eff_spec_accept_pct"),
                )
        elif models:
            for m in models:
                store.record_server_scrape(
                    server=srv_name,
                    server_type=srv_type,
                    model=m,
                    server_rps=None,
                    server_tok_s=s_data.get("gen_tok_s"),
                    server_running=s_data.get("running"),
                    server_waiting=s_data.get("waiting"),
                    kv_cache_pct=s_data.get("kv_cache_pct"),
                    prefix_hit_pct=_first_num(s_data, "eff_prefix_hit_pct_win", "eff_prefix_hit_pct"),
                    spec_accept_pct=_first_num(s_data, "eff_spec_accept_pct_win", "eff_spec_accept_pct"),
                )


def _first_num(d: dict, *keys: str):
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def _get_insert_stmt(session: AsyncSession, model_cls):
    dialect_name = ""
    try:
        bind = session.get_bind()
        if bind and hasattr(bind, "dialect"):
            dialect_name = getattr(bind.dialect, "name", "")
    except Exception:
        pass
    if "sqlite" in dialect_name:
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return sqlite_insert(model_cls)
    else:
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        return pg_insert(model_cls)


async def flush_telemetry_rollups(session: AsyncSession | None = None) -> int:
    """Flush pending minute rollups from LiveStats into model_telemetry_rollups.

    At-least-once: counters stay in memory until the commit is confirmed
    (LiveStats.take/confirm/release), so a failed write — aborted transaction,
    unmigrated schema, DB down, container killed — is retried by the next
    flush instead of silently destroying that minute's telemetry.

    Only the full observability plan persists. On a live-only plan the same
    take/confirm cycle runs without the write, so the open minute buckets are
    credited as stored and evicted once closed: memory stays bounded and
    nothing reaches the database.
    """
    from ..store import get_live_stats
    from ...services.telemetry_rollup import flush_1m_batch

    stats = get_live_stats()
    rollups = stats.take_minute_rollups()
    if not rollups:
        return 0

    if _obs_mode() != "full":
        stats.confirm_minute_rollups(rollups)
        return 0

    try:
        if session is not None:
            n = await flush_1m_batch(session, rollups)
        else:
            from ...database import get_session_context

            async with get_session_context() as sess:
                n = await flush_1m_batch(sess, rollups)
    except BaseException:
        # Includes CancelledError (e.g. app shutdown mid-flush): release the
        # take so the counters are retried, never silently stranded in-flight.
        stats.release_minute_rollups(rollups)
        raise
    stats.confirm_minute_rollups(rollups)
    return n


async def flush_hardware_rollups(session: AsyncSession | None = None) -> int:
    """Flush this replica's pending 1-minute GPU and node metric rollups."""
    from ..store import get_hardware_stats
    from ...services.telemetry_rollup import flush_gpu_1m_batch, flush_node_1m_batch

    hw = get_hardware_stats()
    gpu_rows, node_rows = hw.take_hw_rollups()
    if not gpu_rows and not node_rows:
        return 0

    if _obs_mode() != "full":  # live-only plan: take + confirm + discard, nothing is written
        hw.confirm_hw_rollups(gpu_rows, node_rows)
        return 0

    async def _do(sess: AsyncSession) -> int:
        n = 0
        if gpu_rows:
            n += await flush_gpu_1m_batch(sess, gpu_rows)
        if node_rows:
            n += await flush_node_1m_batch(sess, node_rows)
        return n

    try:
        if session is not None:
            total = await _do(session)
        else:
            from ...database import get_session_context

            async with get_session_context() as sess:
                total = await _do(sess)
    except BaseException:
        hw.release_hw_rollups(gpu_rows, node_rows)
        raise
    hw.confirm_hw_rollups(gpu_rows, node_rows)
    return total


async def prune_old_telemetry_rollups(session: AsyncSession | None = None, days: int = 30) -> int:
    """Prune rollup rows older than `days` days."""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    stmt = delete(ModelTelemetryRollup).where(ModelTelemetryRollup.bucket_time < cutoff)

    async def _do_prune(sess: AsyncSession) -> int:
        res = await sess.execute(stmt)
        await sess.commit()
        return res.rowcount or 0

    if session is not None:
        return await _do_prune(session)
    else:
        from ...database import get_session_context

        async with get_session_context() as sess:
            return await _do_prune(sess)


# --------------------------------------------------------------------------- #
# Multi-replica publish / read (optional REDIS_URL)
# --------------------------------------------------------------------------- #
def _instance() -> str:
    try:
        from .. import instance_id  # observability/__init__.py

        return instance_id()
    except Exception:
        return socket.gethostname()


async def _get_redis():
    global _redis
    url = os.getenv("REDIS_URL")
    if not url:
        return None
    if _redis is None:
        try:
            import redis.asyncio as aioredis  # type: ignore[import-untyped]
        except ImportError:
            logger.warning("REDIS_URL is set but the redis package is not installed")
            return None
        _redis = aioredis.from_url(url, decode_responses=True, socket_timeout=1.0, socket_connect_timeout=1.0)
    return _redis


async def publish_replica() -> None:
    """Write this replica's LiveStats + process snapshot for the cluster view."""
    client = await _get_redis()
    if client is None:
        return
    from ..store import get_live_stats
    from .process import process_snapshot

    payload = {
        "instance": _instance(),
        "generated_at": _iso(),
        "models": get_live_stats().snapshot(),
        "process": process_snapshot(),
    }
    await asyncio.wait_for(
        client.set(f"{LIVE_KEY_PREFIX}{payload['instance']}", json.dumps(payload, default=str), ex=LIVE_TTL_S),
        timeout=2.0,
    )


async def publish_history_1s() -> None:
    """Write this replica's per-second window for the cluster's 1s view."""
    client = await _get_redis()
    if client is None:
        return
    from ..store import get_live_stats

    payload = {"instance": _instance(), "models": get_live_stats().get_1s_history()}
    await asyncio.wait_for(
        client.set(f"{H1S_KEY_PREFIX}{payload['instance']}", json.dumps(payload, default=str), ex=H1S_TTL_S),
        timeout=1.0,
    )


async def history_1s_publisher_loop() -> None:
    """Every second, publish the per-second window while a 1s view is open anywhere."""
    while True:
        await asyncio.sleep(1.0)
        try:
            client = await _get_redis()
            if client is None:
                await asyncio.sleep(30.0)
                continue
            if await asyncio.wait_for(client.get(H1S_WANT_KEY), timeout=0.5):
                await publish_history_1s()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - best effort, never stop the loop
            logger.debug("observability: 1s history publish skipped: %s", e)


async def read_replica_history_1s() -> dict[str, list[dict]] | None:
    """{instance: models} from the other replicas' per-second windows; marks the view as watched.

    None when Redis is not configured or unreachable (single replica view).
    """
    client = await _get_redis()
    if client is None:
        return None
    try:
        async def _read() -> dict[str, list[dict]]:
            await client.set(H1S_WANT_KEY, "1", ex=H1S_WANT_TTL_S)
            out: dict[str, list[dict]] = {}
            keys = [k async for k in client.scan_iter(match=f"{H1S_KEY_PREFIX}*", count=100)]
            for key in keys:
                if key == H1S_WANT_KEY:
                    continue
                raw = await client.get(key)
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(data, dict) and isinstance(data.get("models"), list):
                    out[str(data.get("instance") or key)] = data["models"]
            return out

        return await asyncio.wait_for(_read(), timeout=1.0)
    except Exception as e:  # noqa: BLE001
        logger.debug("observability: 1s history read skipped: %s", e)
        return None


_traces_published_version = -1


async def publish_traces() -> None:
    """Share this replica's recent request traces so every replica's Traces page sees them."""
    global _traces_published_version
    client = await _get_redis()
    if client is None:
        return
    from ..traces import get_trace_buffer

    buf = get_trace_buffer()
    key = f"{TRACES_KEY_PREFIX}{_instance()}"
    if buf.version == _traces_published_version:
        # Unchanged: only keep the key alive.
        await asyncio.wait_for(client.expire(key, TRACES_TTL_S), timeout=2.0)
        return
    version = buf.version
    payload = [t.model_dump() for t in buf.get_all(limit=buf.capacity)]
    await asyncio.wait_for(
        client.set(key, json.dumps(payload, default=str), ex=TRACES_TTL_S),
        timeout=2.0,
    )
    _traces_published_version = version


async def read_replica_traces() -> list[list[dict]] | None:
    """Trace lists published by the other replicas, or None without Redis."""
    client = await _get_redis()
    if client is None:
        return None
    me = f"{TRACES_KEY_PREFIX}{_instance()}"
    try:
        async def _read() -> list[list[dict]]:
            out: list[list[dict]] = []
            async for key in client.scan_iter(match=f"{TRACES_KEY_PREFIX}*", count=100):
                if key == me:
                    continue
                raw = await client.get(key)
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(data, list):
                    out.append(data)
            return out

        return await asyncio.wait_for(_read(), timeout=2.0)
    except Exception as e:
        logger.debug("observability: trace read from Redis failed: %s", e)
        return None


async def publish_targets() -> None:
    """Publish leader's scraped servers, gpu_hosts, and nodes snapshot to Redis."""
    client = await _get_redis()
    if client is None:
        return
    payload = {
        "instance": _instance(),
        "generated_at": _iso(),
        "servers": list(_servers.values()),
        "gpu_hosts": list(_hosts.values()),
        "nodes": list(_nodes.values()),
    }
    ttl = max(15, int(_interval() * 3))
    await asyncio.wait_for(
        client.set(TARGETS_KEY, json.dumps(payload, default=str), ex=ttl),
        timeout=2.0,
    )


async def read_cluster_targets() -> dict | None:
    """Read cluster target snapshots published by the leader, or None."""
    client = await _get_redis()
    if client is None:
        return None
    try:
        raw = await asyncio.wait_for(client.get(TARGETS_KEY), timeout=2.0)
        if not raw:
            return None
        return json.loads(raw)
    except Exception as e:
        logger.debug("observability: target read from Redis failed: %s", e)
        return None


async def read_replica_payloads() -> dict[str, dict] | None:
    """{instance: payload} for every live replica, or None when Redis is not configured/reachable."""
    client = await _get_redis()
    if client is None:
        return None
    try:
        async def _read() -> dict[str, dict]:
            out: dict[str, dict] = {}
            keys = [k async for k in client.scan_iter(match=f"{LIVE_KEY_PREFIX}*", count=100)]
            for key in keys:
                raw = await client.get(key)
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                out[str(data.get("instance") or key[len(LIVE_KEY_PREFIX):])] = data
            return out

        return await asyncio.wait_for(_read(), timeout=2.0)
    except Exception as e:
        logger.warning("observability: replica read from Redis failed: %s", e)
        return None


async def _read_push_raw(client: Any) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {"host": {}, "node": {}}
    for kind, prefix in (("host", PUSH_HOST_KEY_PREFIX), ("node", PUSH_NODE_KEY_PREFIX)):
        keys = [k async for k in client.scan_iter(match=f"{prefix}*", count=200)]
        if not keys:
            continue
        values = await client.mget(keys)
        for key, raw in zip(keys, values):
            if raw:
                out[kind][key[len(prefix):]] = raw
    return out


async def read_push_states() -> tuple[dict[str, dict], dict[str, dict]] | None:
    """({gpu host: state}, {node: state}) pushed to any replica, or None without Redis."""
    client = await _get_redis()
    if client is None:
        return None
    try:
        raw = await asyncio.wait_for(_read_push_raw(client), timeout=2.0)
    except Exception as e:
        logger.debug("observability: push state read from Redis failed: %s", e)
        return None
    parsed: list[dict[str, dict]] = []
    for kind in ("host", "node"):
        states: dict[str, dict] = {}
        for name, value in raw[kind].items():
            try:
                data = json.loads(value)
            except ValueError:
                continue
            if isinstance(data, dict):
                states[name] = data
        parsed.append(states)
    return parsed[0], parsed[1]


async def forget_push_state(name: str, kind: str = "host") -> None:
    """Drop a deleted host's pushed snapshot so no replica re-adds it from Redis."""
    client = await _get_redis()
    if client is None:
        return
    prefix = PUSH_NODE_KEY_PREFIX if kind == "node" else PUSH_HOST_KEY_PREFIX
    try:
        await asyncio.wait_for(client.delete(f"{prefix}{name}"), timeout=2.0)
    except Exception as e:
        logger.debug("observability: could not drop pushed state for %s: %s", name, e)


async def sync_remote_revision() -> bool:
    """Bump ``_revision`` when shared Redis state changed (leader targets, pushes).

    The SSE stream only rebuilds when the revision moves. Without this, a
    replica's browsers would see the leader's scrapes and pushes received by
    other replicas only at the periodic full snapshot.
    """
    global _remote_sig, _revision
    client = await _get_redis()
    if client is None:
        return False
    try:
        async def _read() -> tuple[Any, dict[str, dict[str, str]]]:
            return await client.get(TARGETS_KEY), await _read_push_raw(client)

        targets_raw, push_raw = await asyncio.wait_for(_read(), timeout=2.0)
    except Exception as e:
        logger.debug("observability: remote revision sync skipped: %s", e)
        return False
    from .. import leader

    sig = hash((
        # The leader wrote TARGETS_KEY itself (and already bumped the revision
        # when it scraped); counting its own publish would rebuild every tick.
        None if leader.is_leader() else targets_raw,
        tuple(sorted(push_raw["host"].items())),
        tuple(sorted(push_raw["node"].items())),
    ))
    if sig == _remote_sig:
        return False
    _remote_sig = sig
    _revision += 1
    return True


# --------------------------------------------------------------------------- #
# Loop
# --------------------------------------------------------------------------- #
def _advance(prev_due: float, step: float, now: float) -> float:
    """Next tick on a fixed grid; snap to now+step if a slow tick fell behind, so
    schedule drift never accumulates and we never busy-loop to catch up."""
    nxt = prev_due + step
    return nxt if nxt > now else now + step


async def _full_tail(client: httpx.AsyncClient, gpu_fast: bool) -> None:
    """Heavy bookkeeping that only needs to run once per model-server tick.

    All replicas publish their local LiveStats, flush 1m request counters,
    agent records and hardware rollups (pushes land on any replica; the 1m
    GPU/node upserts merge weighted averages, so concurrent writers are safe),
    and watch shared Redis state for changes. Only the cluster leader
    publishes scraped target snapshots, evaluates alerts, and runs 1h/1d rollups.

    On a live-only plan the flush_* calls below discard instead of writing (see their
    docstrings), traces are not shared and the 1h/1d rollups do not run.
    """
    global _last_rollup, _last_rollup_flush_warn
    from .. import leader

    persist = _obs_mode() == "full"
    try:
        await publish_replica()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("observability: replica publish skipped: %s", e)
    try:
        if persist:  # traces are a full-plan page; the ring buffer itself is bounded
            await publish_traces()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("observability: trace publish skipped: %s", e)
    try:
        await flush_telemetry_rollups()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        # Rollups are retried by the next flush (at-least-once), but persistent
        # failures mean the dashboard's telemetry cards stay empty — surface it
        # instead of hiding it at debug like the old data-destroying pipeline did.
        if _clock() - _last_rollup_flush_warn > 300:
            _last_rollup_flush_warn = _clock()
            logger.warning(
                "observability: rollup flush failed (telemetry cards may be empty; "
                "data is retried until it lands): %s", e,
            )
    try:
        from ..agents import flush_agent_records

        await flush_agent_records()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("observability: agent flush skipped: %s", e)

    try:
        await flush_hardware_rollups()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        # Retried next tick (at-least-once), but a persistent failure leaves
        # GPU/node history empty: surface it like the telemetry flush does.
        logger.warning("observability: hardware rollup flush failed (retried next tick): %s", e)
    try:
        await sync_remote_revision()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("observability: remote revision sync failed: %s", e)

    is_ldr = await leader.try_acquire_leader()
    if not is_ldr:
        return

    try:
        await publish_targets()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("observability: targets publish skipped: %s", e)

    try:
        # License-gated separately from collection: alert_center alone can be off.
        if _capability("alert_center"):
            from ...alerts.incidents import alert_tick

            await alert_tick()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("observability: alert tick skipped: %s", e)

    if persist and _clock() - _last_rollup >= ROLLUP_INTERVAL_S:
        _last_rollup = _clock()
        try:
            from ...services.telemetry_rollup import run_rollup_once

            await run_rollup_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("observability: tiered rollup skipped: %s", e)


async def _drain_idle_buffers() -> None:
    """Observability off: nothing is polled or stored, but request counters still pile up in
    memory. The flush_* calls discard (rather than write) when the mode is not ``full``, so
    running them here keeps those buffers bounded."""
    from ..agents import flush_agent_records

    for flush in (flush_telemetry_rollups, flush_hardware_rollups, flush_agent_records):
        try:
            await flush()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("observability: idle buffer drain skipped: %s", e)


async def poller_loop() -> None:
    """Forever. Started from the app lifespan; cancel on shutdown.

    Runs on an absolute-time grid (no drift) and, when OBS_GPU_POLL_INTERVAL is
    set below OBS_POLL_INTERVAL, refreshes GPU hosts on the shorter cadence in
    between model-server ticks. The agent answers /v1/gpu from its cache in a
    few milliseconds, so the extra requests cost almost nothing (no extra
    NVML/rocm-smi or /proc work) while GPU numbers on the dashboard look and
    stay live. Model servers keep their own, heavier cadence."""
    interval = _interval()
    gpu_iv = _gpu_interval()
    client = httpx.AsyncClient(timeout=httpx.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S))
    fast_gpu = gpu_iv < interval - 0.001
    try:
        while True:
            # License gate, re-checked every tick so a key upgrade activates collection
            # (and a downgrade stops it) without a restart. The task itself keeps running.
            # "full" persists history; "live" (Community) polls the same targets for the
            # in-memory boards and routing but writes nothing; "off" does not poll.
            if _obs_mode() == "off":
                await _drain_idle_buffers()
                await asyncio.sleep(interval)
                continue
            started = _clock()
            server_due = started          # first tick runs immediately
            gpu_due = started
            while True:
                step = min(server_due, gpu_due) - _clock()
                if step > 0:
                    await asyncio.sleep(step)
                if _obs_mode() == "off":  # switched off mid-run: idle in the outer loop
                    break
                now = _clock()
                do_server = now >= server_due - 0.01
                do_gpu = fast_gpu and now >= gpu_due - 0.01 and (not do_server)
                if do_server:
                    try:
                        await poll_once(interval, client=client)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("observability: poll tick failed")
                    server_due = _advance(server_due, interval, _clock())
                    # The full tick just refreshed the GPUs, so restart that grid
                    # from now: the agent cache then never gets older than gpu_iv.
                    gpu_due = _clock() + gpu_iv
                    await _full_tail(client, fast_gpu)
                elif do_gpu:
                    try:
                        await poll_once(gpu_iv, client=client, kinds=frozenset({"gpu"}), reuse_config=True)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("observability: gpu fast tick failed")
                    gpu_due = _advance(gpu_due, gpu_iv, _clock())
                else:  # clock jumped (sleep returned late); snap both grids
                    server_due = _clock() + interval
                    gpu_due = server_due if not fast_gpu else _clock() + gpu_iv
    finally:
        await client.aclose()
