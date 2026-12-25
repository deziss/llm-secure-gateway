"""AI Infrastructure Control Center (Fleet Control) snapshot builder.

Merges live GPU host telemetry, process-to-model VRAM allocations, model-server
health/capacity metrics, Kubernetes inference workloads, active model
quarantines, and per-backend circuit-breaker states into a unified operational
view with capacity heuristics and deterministic recommendations.

Capacity heuristic (``estimated_max_concurrent_agents``):
    When any telemetry exists for a model (observed ``tok_s``, ``tps``,
    ``kv_cache_pct``, active/queued requests, or a healthy ``ok`` server),
    the estimator computes concurrent interactive agent capacity from two bounds:

    1. **Throughput bound**: uses observed per-stream decode speed ``tps``
       (defaulting to ``DEFAULT_SINGLE_STREAM_TPS = 35.0`` tok/s when not yet
       measured). Each concurrent agent stream is budgeted
       ``MIN_AGENT_TPS_RATIO * single_stream_tps`` (0.5x baseline, floored at
       ``MIN_AGENT_TPS = 10.0`` tok/s) to keep multi-step tool loops responsive.
       When the server is idle or handling a single stream, continuous-batching
       headroom is projected as ``single_stream_tps * BATCH_SCALE_FACTOR *
       max(1, healthy_replicas)`` (``BATCH_SCALE_FACTOR = 4.0``), floored by
       observed ``tok_s``.
    2. **KV-cache headroom**: scales remaining throughput capacity by
       ``max(0.0, 100.0 - kv_cache_pct) / 100.0`` and adds currently
       ``running`` requests. When ``healthy_replicas == 0``, capacity is ``0``.

    Returns ``None`` only when zero telemetry and zero healthy servers exist.
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Iterable, Optional

from .collect import gpu as gpu_mod
from .store import percentile_from_hist

DEFAULT_SINGLE_STREAM_TPS = 35.0
MIN_AGENT_TPS_RATIO = 0.5
MIN_AGENT_TPS = 10.0
BATCH_SCALE_FACTOR = 4.0

KV_SATURATED_PCT = 88.0
KV_CRITICAL_PCT = 95.0
KV_CONSTRAINED_PCT = 70.0
HIGH_QUEUE_WAITING = 4
CRITICAL_QUEUE_WAITING = 12
HIGH_TEMP_C = 83.0
CRITICAL_TEMP_C = 90.0
UNATTRIBUTED_UTIL_PCT = 70.0
UNATTRIBUTED_VRAM_PCT = 25.0
UNATTRIBUTED_VRAM_MB = 2048.0
IDLE_LARGE_VRAM_MB = 4096.0

_SEVERITY_ORDER = {"critical": 0, "warn": 1, "info": 2}
_DEGRADED_SERVER_STATUSES = frozenset({
    "unreachable", "backoff", "circuit_open", "error", "down", "degraded", "disabled",
})


def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _int_val(value: Any) -> Optional[int]:
    f = _num(value)
    return int(f) if f is not None else None


def _opt_round(value: Optional[float], ndigits: int = 1) -> Optional[float]:
    return round(value, ndigits) if value is not None else None


def _first_num(d: dict, *keys: str) -> Optional[float]:
    for key in keys:
        v = _num(d.get(key))
        if v is not None:
            return v
    return None


def _first_int(d: dict, *keys: str) -> Optional[int]:
    for key in keys:
        v = _int_val(d.get(key))
        if v is not None:
            return v
    return None


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _resolve_model_name(raw_name: str, canonical_by_norm: dict[str, str]) -> str:
    if not raw_name:
        return raw_name
    norm = _norm_key(raw_name)
    return canonical_by_norm.get(norm, raw_name)


def _attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _normalize_breaker_states(breaker_states: dict | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(breaker_states, dict):
        return out
    for k, v in breaker_states.items():
        if not k:
            continue
        state = str(v.get("state") if isinstance(v, dict) else v).strip().lower()
        out[str(k)] = state
        out[str(k).rstrip("/")] = state
    return out


def _server_circuit_state(
    srv_name: str,
    base_url: str,
    fallback_urls: list[str],
    breakers: dict[str, str],
) -> str:
    candidates = [srv_name]
    if base_url:
        candidates.extend([base_url, base_url.rstrip("/")])
    for fu in fallback_urls:
        if fu:
            candidates.extend([fu, fu.rstrip("/")])
    states = [breakers[c] for c in candidates if c in breakers]
    if "open" in states:
        return "open"
    if "half_open" in states:
        return "half_open"
    return states[0] if states else "closed"


def _normalize_live_rows(
    snapshot: dict,
    live_stats: dict | list | None,
) -> list[dict]:
    rows: list[dict] = []

    def _ingest(item: Any, fallback_key: Any = None) -> None:
        if not isinstance(item, dict):
            return
        row = dict(item)
        if not row.get("model") and fallback_key is not None:
            if isinstance(fallback_key, tuple) and len(fallback_key) >= 2:
                row.setdefault("server", fallback_key[0])
                row["model"] = fallback_key[-1]
            elif isinstance(fallback_key, str):
                if "|" in fallback_key:
                    srv, mdl = fallback_key.split("|", 1)
                    row.setdefault("server", srv)
                    row["model"] = mdl
                else:
                    row["model"] = fallback_key
        if row.get("model"):
            rows.append(row)

    for item in snapshot.get("models") or []:
        _ingest(item)

    if isinstance(live_stats, list):
        for item in live_stats:
            _ingest(item)
    elif isinstance(live_stats, dict):
        if isinstance(live_stats.get("models"), list):
            for item in live_stats["models"]:
                _ingest(item)
        else:
            for key, item in live_stats.items():
                _ingest(item, fallback_key=key)

    # Deduplicate by (server, model), letting later/richer entries overlay earlier ones.
    merged: dict[tuple[Optional[str], str], dict] = {}
    for row in rows:
        key = (row.get("server"), str(row["model"]))
        if key not in merged:
            merged[key] = row
        else:
            cur = dict(merged[key])
            for k, v in row.items():
                if v is not None or k not in cur:
                    cur[k] = v
            merged[key] = cur
    return list(merged.values())


def _normalize_k8s_workloads(k8s_workloads: list | None) -> list[dict]:
    out: list[dict] = []
    for item in k8s_workloads or []:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("workloads"), list):
            cluster_name = item.get("name")
            for w in item["workloads"]:
                if isinstance(w, dict):
                    row = dict(w)
                    if cluster_name and not row.get("cluster"):
                        row["cluster"] = cluster_name
                    out.append(row)
        else:
            out.append(dict(item))
    return out


def _build_gpu_inventory(gpu_hosts: list[dict]) -> tuple[list[dict], dict[str, Any]]:
    inventory: list[dict] = []
    total_gpus = 0
    total_used_mb = 0.0
    total_cap_mb = 0.0

    for host in gpu_hosts:
        if not isinstance(host, dict):
            continue
        host_name = str(host.get("name") or "unknown")
        gpus_out: list[dict] = []
        host_used_mb = 0.0
        host_cap_mb = 0.0
        has_used = False
        has_cap = False
        utils: list[float] = []

        for g in host.get("gpus") or []:
            if not isinstance(g, dict):
                continue
            util = _num(g.get("util_pct"))
            used_mb = _first_num(g, "mem_used_mib", "memory_used_mb", "mem_used_mb")
            cap_mb = _first_num(g, "mem_total_mib", "memory_total_mb", "mem_total_mb")
            temp_c = _num(g.get("temp_c"))
            power_w = _num(g.get("power_w"))
            xid = _first_int(g, "xid_errors", "xid_error")

            if util is not None:
                utils.append(util)
            if used_mb is not None:
                host_used_mb += used_mb
                total_used_mb += used_mb
                has_used = True
            if cap_mb is not None:
                host_cap_mb += cap_mb
                total_cap_mb += cap_mb
                has_cap = True

            gpus_out.append({
                "index": g.get("index"),
                "name": g.get("name"),
                "vendor": g.get("vendor"),
                "uuid": g.get("uuid"),
                "util_pct": _opt_round(util, 1),
                "memory_used_mb": _opt_round(used_mb, 1),
                "memory_total_mb": _opt_round(cap_mb, 1),
                "temp_c": _opt_round(temp_c, 1),
                "power_w": _opt_round(power_w, 1),
                "xid_errors": xid,
                "ecc_dbe": _int_val(g.get("ecc_dbe")),
            })

        total_gpus += len(gpus_out)
        vram_used_gib = round(host_used_mb / 1024.0, 2) if has_used else 0.0
        vram_total_gib = round(host_cap_mb / 1024.0, 2) if has_cap else 0.0
        vram_headroom_pct = (
            round(max(0.0, (host_cap_mb - host_used_mb) / host_cap_mb * 100.0), 1)
            if has_cap and host_cap_mb > 0
            else None
        )
        inventory.append({
            "name": host_name,
            "status": host.get("status") or "ok",
            "source": host.get("source"),
            "error": host.get("error"),
            "gpu_count": len(gpus_out),
            "vram_used_gib": vram_used_gib,
            "vram_total_gib": vram_total_gib,
            "vram_headroom_pct": vram_headroom_pct,
            "avg_util_pct": round(sum(utils) / len(utils), 1) if utils else None,
            "gpus": gpus_out,
        })

    totals = {
        "hosts": len(inventory),
        "gpus_total": total_gpus,
        "vram_total_gib": round(total_cap_mb / 1024.0, 2),
        "vram_used_gib": round(total_used_mb / 1024.0, 2),
        "vram_free_gib": round(max(0.0, total_cap_mb - total_used_mb) / 1024.0, 2),
    }
    return inventory, totals


def _infer_process_model(
    proc: dict,
    servers_by_name: dict[str, dict],
    canonical_by_norm: dict[str, str],
) -> Optional[str]:
    explicit = proc.get("model")
    if isinstance(explicit, str) and explicit.strip():
        return _resolve_model_name(explicit.strip(), canonical_by_norm)

    candidates = gpu_mod._proc_models(proc)
    if candidates:
        return _resolve_model_name(candidates[0], canonical_by_norm)

    proc_name = str(proc.get("name") or proc.get("process_name") or "")
    low = proc_name.strip().lower()
    if low.startswith("ray::servereplica:"):
        parts = [p.strip() for p in proc_name.strip()[len("ray::servereplica:"):].split(":") if p.strip()]
        if parts:
            label = ":".join(parts[1:]) if parts[0].lower() == "default" and len(parts) > 1 else ":".join(parts)
            return _resolve_model_name(label, canonical_by_norm)

    srv_name = proc.get("server")
    if srv_name and srv_name in servers_by_name:
        srv_models = servers_by_name[srv_name].get("models") or []
        if len(srv_models) == 1:
            return _resolve_model_name(srv_models[0], canonical_by_norm)
    return None


def _build_process_allocations(
    gpu_hosts: list[dict],
    servers_by_name: dict[str, dict],
    canonical_by_norm: dict[str, str],
) -> tuple[list[dict], dict[str, dict], dict[tuple[str, Any], dict]]:
    by_model: dict[str, dict] = {}
    gpu_attr_stats: dict[tuple[str, Any], dict] = {}

    for host in gpu_hosts:
        if not isinstance(host, dict):
            continue
        host_name = str(host.get("name") or "unknown")
        for g in host.get("gpus") or []:
            if not isinstance(g, dict):
                continue
            g_idx = g.get("index")
            procs = g.get("processes")
            stat = gpu_attr_stats.setdefault((host_name, g_idx), {
                "has_process_list": isinstance(procs, list),
                "attributed_count": 0,
                "unattributed_count": 0,
                "attributed_vram_mb": 0.0,
                "unattributed_vram_mb": 0.0,
            })
            if not isinstance(procs, list):
                continue

            for p in procs:
                if not isinstance(p, dict):
                    continue
                pid = p.get("pid")
                proc_name = p.get("name") or p.get("process_name") or "unknown"
                engine = p.get("engine")
                srv_name = p.get("server")
                mem_mb = _first_num(p, "used_mib", "memory_mb", "used_mb", "used_memory_mib")
                model = _infer_process_model(p, servers_by_name, canonical_by_norm)

                proc_entry = {
                    "pid": pid,
                    "name": proc_name,
                    "process_name": proc_name,
                    "engine": engine,
                    "model": model,
                    "server": srv_name,
                    "host": host_name,
                    "gpu_index": g_idx,
                    "memory_mb": _opt_round(mem_mb, 1),
                }

                if model:
                    stat["attributed_count"] += 1
                    if mem_mb is not None:
                        stat["attributed_vram_mb"] += mem_mb
                    bucket = by_model.setdefault(model, {
                        "model": model,
                        "vram_mb": 0.0,
                        "worker_pids": set(),
                        "gpu_indices": set(),
                        "hosts": set(),
                        "servers": set(),
                        "engines": set(),
                        "processes": [],
                    })
                    if mem_mb is not None:
                        bucket["vram_mb"] += mem_mb
                    if pid is not None:
                        bucket["worker_pids"].add(pid)
                    if g_idx is not None:
                        bucket["gpu_indices"].add(g_idx)
                    bucket["hosts"].add(host_name)
                    if srv_name:
                        bucket["servers"].add(srv_name)
                    if engine:
                        bucket["engines"].add(engine)
                    bucket["processes"].append(proc_entry)
                else:
                    stat["unattributed_count"] += 1
                    if mem_mb is not None:
                        stat["unattributed_vram_mb"] += mem_mb

    allocations: list[dict] = []
    alloc_by_model: dict[str, dict] = {}
    for model, b in sorted(by_model.items(), key=lambda kv: (-kv[1]["vram_mb"], kv[0])):
        row = {
            "model": model,
            "vram_mb": round(b["vram_mb"], 1),
            "worker_pids": sorted(b["worker_pids"], key=lambda x: str(x)),
            "gpu_indices": sorted(b["gpu_indices"], key=lambda x: (isinstance(x, str), str(x))),
            "hosts": sorted(b["hosts"]),
            "servers": sorted(b["servers"]),
            "engines": sorted(b["engines"]),
            "process_count": len(b["processes"]),
            "processes": b["processes"],
        }
        allocations.append(row)
        alloc_by_model[model] = row

    return allocations, alloc_by_model, gpu_attr_stats


def _build_servers_map(
    snapshot_servers: list[dict],
    backends: list | None,
    breakers: dict[str, str],
) -> dict[str, dict]:
    servers: dict[str, dict] = {}

    for b in backends or []:
        name = _attr(b, "name")
        if not name:
            continue
        bt = _attr(b, "backend_type") or _attr(b, "server_type")
        server_type = getattr(bt, "value", bt) if bt is not None else "unknown"
        base_url = str(_attr(b, "base_url") or _attr(b, "url") or "")
        fallback_urls = list(_attr(b, "fallback_urls") or [])
        models = [str(m) for m in (_attr(b, "models") or []) if m]
        servers[name] = {
            "name": name,
            "server_type": str(server_type),
            "base_url": base_url,
            "fallback_urls": fallback_urls,
            "models": models,
            "gpu_host": _attr(b, "gpu_host"),
            "gpu_indices": _attr(b, "gpu_indices"),
            "status": "ok",
            "running": None,
            "waiting": None,
            "kv_cache_pct": None,
            "gen_tok_s": None,
            "prompt_tok_s": None,
            "model_stats": {},
            "loaded_models": [],
            "error": None,
        }

    for s in snapshot_servers:
        if not isinstance(s, dict):
            continue
        name = s.get("name")
        if not name:
            continue
        cur = servers.get(name, {
            "name": name,
            "server_type": s.get("server_type") or s.get("kind") or "unknown",
            "base_url": s.get("url") or s.get("base_url") or "",
            "fallback_urls": list(s.get("fallback_urls") or []),
            "models": [],
            "gpu_host": s.get("gpu_host"),
            "gpu_indices": s.get("gpu_indices"),
        })
        models = list(cur.get("models") or [])
        for m in s.get("models") or []:
            if m and m not in models:
                models.append(m)
        for m in (s.get("model_stats") or {}):
            if m and m not in models:
                models.append(m)
        for lm in s.get("loaded_models") or []:
            m = lm.get("name") if isinstance(lm, dict) else lm
            if isinstance(m, str) and m and m not in models:
                models.append(m)

        cur.update({
            "server_type": s.get("server_type") or s.get("kind") or cur.get("server_type") or "unknown",
            "base_url": s.get("url") or s.get("base_url") or cur.get("base_url") or "",
            "models": models,
            "gpu_host": s.get("gpu_host") if s.get("gpu_host") is not None else cur.get("gpu_host"),
            "gpu_indices": s.get("gpu_indices") if s.get("gpu_indices") is not None else cur.get("gpu_indices"),
            "status": s.get("status") or cur.get("status") or "ok",
            "running": _int_val(s.get("running")),
            "waiting": _int_val(s.get("waiting")),
            "kv_cache_pct": _num(s.get("kv_cache_pct")),
            "gen_tok_s": _num(s.get("gen_tok_s")),
            "prompt_tok_s": _num(s.get("prompt_tok_s")),
            "model_stats": dict(s.get("model_stats") or {}),
            "loaded_models": list(s.get("loaded_models") or []),
            "error": s.get("error"),
        })
        servers[name] = cur

    for name, srv in servers.items():
        c_state = _server_circuit_state(
            name,
            srv.get("base_url") or "",
            srv.get("fallback_urls") or [],
            breakers,
        )
        srv["circuit_state"] = c_state
        raw_status = str(srv.get("status") or "ok").lower()
        effective_status = "circuit_open" if c_state == "open" else raw_status
        srv["effective_status"] = effective_status
        srv["is_healthy"] = effective_status not in _DEGRADED_SERVER_STATUSES

    return servers


def _estimate_max_concurrent_agents(
    *,
    has_telemetry: bool,
    healthy_replicas: int,
    tok_s: Optional[float],
    tps: Optional[float],
    kv_cache_pct: Optional[float],
    running: int,
) -> Optional[int]:
    if not has_telemetry:
        return None
    if healthy_replicas <= 0:
        return 0

    single_stream = tps if (tps is not None and tps > 0) else DEFAULT_SINGLE_STREAM_TPS
    per_agent_tps = max(MIN_AGENT_TPS, single_stream * MIN_AGENT_TPS_RATIO)

    if tok_s is not None and tok_s > 0:
        if running <= 1 and tok_s <= single_stream * 1.25:
            effective_tok_s = max(tok_s, single_stream * BATCH_SCALE_FACTOR * healthy_replicas)
        else:
            effective_tok_s = max(tok_s, single_stream * healthy_replicas)
    else:
        effective_tok_s = single_stream * BATCH_SCALE_FACTOR * healthy_replicas

    compute_cap = max(1, int(round(effective_tok_s / per_agent_tps)))

    if kv_cache_pct is not None:
        kv_headroom = max(0.0, 100.0 - kv_cache_pct) / 100.0
        if kv_cache_pct >= KV_CRITICAL_PCT:
            return max(1, running)
        additional = int(round(compute_cap * kv_headroom))
        return max(running, running + additional)

    return max(running, compute_cap)


def _compute_headroom_pct(
    *,
    replicas: int,
    healthy_replicas: int,
    kv_cache_pct: Optional[float],
    waiting: int,
) -> Optional[float]:
    if replicas <= 0:
        return None
    if healthy_replicas <= 0:
        return 0.0
    health_ratio = healthy_replicas / replicas
    if kv_cache_pct is not None:
        base = max(0.0, 100.0 - kv_cache_pct)
        queue_penalty = min(30.0, waiting * 5.0) if waiting > 0 else 0.0
        return round(max(0.0, (base - queue_penalty) * health_ratio), 1)
    queue_penalty = min(50.0, waiting * 10.0) if waiting > 0 else 0.0
    return round(max(0.0, 100.0 * health_ratio - queue_penalty), 1)


def _compute_capacity_status(
    *,
    quarantined: bool,
    replicas: int,
    healthy_replicas: int,
    degraded_replicas: int,
    kv_cache_pct: Optional[float],
    max_kv_cache_pct: Optional[float],
    waiting: int,
    k8s_ready_replicas: Optional[int],
    k8s_desired_replicas: Optional[int],
    headroom_pct: Optional[float],
) -> str:
    if quarantined:
        return "degraded"
    if replicas > 0 and healthy_replicas == 0:
        return "degraded"
    if k8s_desired_replicas and k8s_desired_replicas > 0 and k8s_ready_replicas == 0:
        return "degraded"
    if degraded_replicas > healthy_replicas:
        return "degraded"

    effective_kv = max_kv_cache_pct if max_kv_cache_pct is not None else kv_cache_pct
    if effective_kv is not None and effective_kv >= KV_SATURATED_PCT:
        return "saturated"
    if waiting >= CRITICAL_QUEUE_WAITING or (headroom_pct is not None and headroom_pct <= 12.0):
        return "saturated"

    if effective_kv is not None and effective_kv >= KV_CONSTRAINED_PCT:
        return "constrained"
    if waiting >= 2 or degraded_replicas > 0:
        return "constrained"
    if k8s_desired_replicas and k8s_ready_replicas is not None and k8s_ready_replicas < k8s_desired_replicas:
        return "constrained"
    if headroom_pct is not None and headroom_pct < 35.0:
        return "constrained"

    return "optimal"


def _extract_ttft_p95(row: dict) -> Optional[float]:
    p95 = _num(row.get("ttft_p95_ms"))
    if p95 is not None:
        return p95
    hist = row.get("ttft_hist")
    if isinstance(hist, list):
        return percentile_from_hist(hist, 0.95)
    return None


def _pinned_vram_fallback(
    srv: dict,
    gpu_hosts: list[dict],
) -> float:
    host_name = gpu_mod.effective_host(srv, gpu_hosts)
    if not host_name:
        return 0.0
    host = next((h for h in gpu_hosts if h.get("name") == host_name), None)
    if not host:
        return 0.0
    indices = srv.get("gpu_indices")
    gpus = host.get("gpus") or []
    if indices is not None:
        wanted = {int(i) for i in indices}
        selected = [g for g in gpus if g.get("index") in wanted]
    else:
        return 0.0
    # Only fall back when the host exports no per-process table (e.g. DCGM).
    if any(isinstance(g.get("processes"), list) for g in selected):
        return 0.0
    used = sum(_first_num(g, "mem_used_mib", "memory_used_mb", "mem_used_mb") or 0.0 for g in selected)
    n_models = max(1, len(srv.get("models") or []))
    return used / n_models


def build_fleet_control_snapshot(
    session: Any,
    snapshot: dict,
    *,
    live_stats: dict | list | None = None,
    backends: list | None = None,
    k8s_workloads: list | None = None,
    active_quarantines: list | None = None,
    breaker_states: dict | None = None,
) -> dict:
    """Assemble the AI Infrastructure Control Center snapshot.

    ``session`` is accepted for service/caller symmetry; all DB data should be
    pre-fetched (e.g., ``backends`` via ``config_service.list_backends(session)``)
    so this builder stays pure, deterministic, and non-blocking.
    """
    _ = session  # reserved / caller symmetry; computation is pure in-memory
    snap = snapshot if isinstance(snapshot, dict) else {}
    raw_hosts = [h for h in (snap.get("gpu_hosts") or snap.get("gpus") or []) if isinstance(h, dict)]
    raw_servers = [s for s in (snap.get("servers") or []) if isinstance(s, dict)]
    breakers = _normalize_breaker_states(breaker_states)
    servers_by_name = _build_servers_map(raw_servers, backends, breakers)

    # Canonical model names come first from configured backends/servers so case/punctuation
    # variations in GPU process hints merge cleanly onto the served model name.
    canonical_by_norm: dict[str, str] = {}

    def _register_canonical(name: Optional[str]) -> Optional[str]:
        if not name or not isinstance(name, str):
            return None
        clean = name.strip()
        if not clean:
            return None
        nk = _norm_key(clean)
        if nk:
            return canonical_by_norm.setdefault(nk, clean)
        return clean

    for srv in servers_by_name.values():
        for m in srv.get("models") or []:
            _register_canonical(m)

    live_rows = _normalize_live_rows(snap, live_stats)
    for row in live_rows:
        _register_canonical(str(row.get("model") or ""))

    workloads = _normalize_k8s_workloads(k8s_workloads)
    for w in workloads:
        _register_canonical(w.get("model"))

    quarantine_list = [q for q in (active_quarantines or []) if isinstance(q, dict)]
    for q in quarantine_list:
        _register_canonical(q.get("model_name") or q.get("model"))

    gpu_inventory, gpu_totals = _build_gpu_inventory(raw_hosts)
    allocations, alloc_by_model, gpu_attr_stats = _build_process_allocations(
        raw_hosts, servers_by_name, canonical_by_norm
    )

    # Index live rows by (server, canonical_model) and by canonical_model.
    live_by_srv_model: dict[tuple[Optional[str], str], dict] = {}
    live_by_model: dict[str, list[dict]] = {}
    for row in live_rows:
        c_model = _resolve_model_name(str(row["model"]), canonical_by_norm)
        srv_name = row.get("server")
        live_by_srv_model[(srv_name, c_model)] = row
        live_by_model.setdefault(c_model, []).append(row)

    # Index quarantines by (backend_name, canonical_model) and by canonical_model.
    quarantines_by_pair: dict[tuple[str, str], dict] = {}
    quarantines_by_model: dict[str, list[dict]] = {}
    for q in quarantine_list:
        b_name = str(q.get("backend_name") or q.get("server") or q.get("backend") or "")
        m_name = _resolve_model_name(str(q.get("model_name") or q.get("model") or ""), canonical_by_norm)
        if not m_name:
            continue
        if b_name:
            quarantines_by_pair[(b_name, m_name)] = q
        quarantines_by_model.setdefault(m_name, []).append(q)

    # Index k8s workloads by canonical_model.
    k8s_by_model: dict[str, list[dict]] = {}
    for w in workloads:
        m_name = _resolve_model_name(str(w.get("model") or ""), canonical_by_norm)
        if m_name:
            k8s_by_model.setdefault(m_name, []).append(w)

    # Discover all models across every source.
    all_models: set[str] = set(canonical_by_norm.values()) | set(alloc_by_model.keys())
    server_models_resolved: dict[str, list[str]] = {}
    for srv_name, srv in servers_by_name.items():
        resolved = []
        for m in srv.get("models") or []:
            cm = _resolve_model_name(m, canonical_by_norm)
            if cm and cm not in resolved:
                resolved.append(cm)
        server_models_resolved[srv_name] = resolved
        all_models.update(resolved)

    model_rows: list[dict] = []
    # Track server-scoped running/waiting once per server for accurate fleet totals.
    server_level_counted: set[str] = set()
    fleet_waiting = 0
    fleet_running = 0
    model_diagnostics: dict[str, dict] = {}

    for model in sorted(all_models):
        serving_names: list[str] = []
        for srv_name, srv_models in server_models_resolved.items():
            if model in srv_models and srv_name not in serving_names:
                serving_names.append(srv_name)
        for row in live_by_model.get(model, []):
            sn = row.get("server")
            if sn and sn not in serving_names:
                serving_names.append(sn)
        for sn in (alloc_by_model.get(model) or {}).get("servers") or []:
            if sn and sn not in serving_names:
                serving_names.append(sn)

        srv_entries: list[dict] = []
        replicas = 0
        healthy_replicas = 0
        kv_vals: list[float] = []
        waiting_vals: list[int] = []
        srv_waiting_total = 0
        srv_running_total = 0
        tok_s_total = 0.0
        has_tok_s = False
        tps_vals: list[float] = []
        rps_total = 0.0
        has_rps = False
        ttft_p50_vals: list[float] = []
        ttft_p95_vals: list[float] = []
        requests_60s_total = 0
        any_srv_ok = False
        pinned_vram = 0.0

        for srv_name in serving_names:
            srv = servers_by_name.get(srv_name)
            live = live_by_srv_model.get((srv_name, model)) or {}
            mstats = (srv.get("model_stats") or {}) if srv else {}
            mstat = mstats.get(model)
            if mstat is None and mstats:
                # Case/punctuation fallback inside model_stats.
                m_norm = _norm_key(model)
                mstat = next((v for k, v in mstats.items() if _norm_key(k) == m_norm), None)

            srv_models_count = len(server_models_resolved.get(srv_name, [])) or 1
            is_model_scoped = mstat is not None

            if srv and srv.get("effective_status") == "ok":
                any_srv_ok = True

            if mstat is not None:
                s_run = _int_val(mstat.get("running"))
                s_wait = _int_val(mstat.get("waiting"))
                s_kv = _num(mstat.get("kv_cache_pct"))
                s_tok = _num(mstat.get("out_tok_s"))
                s_rps = _num(mstat.get("rps"))
                s_rep = max(1, _int_val(mstat.get("engines")) or 1)
            elif srv is not None:
                s_run = _int_val(srv.get("running")) if srv_models_count <= 1 else None
                s_wait = _int_val(srv.get("waiting")) if srv_models_count <= 1 else None
                s_kv = _num(srv.get("kv_cache_pct"))
                s_tok = _num(srv.get("gen_tok_s")) if srv_models_count <= 1 else None
                s_rps = None
                s_rep = 1
            else:
                s_run = s_wait = s_kv = s_tok = s_rps = None
                s_rep = 1

            gw_run = _int_val(live.get("generating"))
            gw_wait = _int_val(live.get("waiting"))
            gw_tok = _first_num(live, "tok_s_throughput_live", "tok_s_throughput", "server_tok_s")
            gw_tps = _first_num(live, "tok_s_decode_live", "tok_s_decode", "tps")
            gw_rps = _first_num(live, "server_rps", "rps_10s", "rps_60s")
            gw_kv = _num(live.get("kv_cache_pct"))

            eff_run = s_run if s_run is not None else (gw_run if gw_run is not None else (
                _int_val(srv.get("running")) if srv is not None else None
            ))
            eff_wait = s_wait if s_wait is not None else (gw_wait if gw_wait is not None else (
                _int_val(srv.get("waiting")) if srv is not None else None
            ))
            eff_kv = s_kv if s_kv is not None else gw_kv

            # Prefer per-model server throughput when >0 or gateway is 0; else gateway live throughput.
            if s_tok is not None and (s_tok > 0.0 or (gw_tok or 0.0) <= 0.0):
                eff_tok: Optional[float] = s_tok
            else:
                eff_tok = gw_tok

            if s_rps is not None and (s_rps > 0.0 or (gw_rps or 0.0) <= 0.0):
                eff_rps: Optional[float] = s_rps
            else:
                eff_rps = gw_rps

            # Fleet-level waiting/running avoiding server-level double counting across models.
            if is_model_scoped or s_run is not None or gw_run is not None or gw_wait is not None:
                fleet_waiting += (s_wait if s_wait is not None else (gw_wait or 0))
                fleet_running += (s_run if s_run is not None else (gw_run or 0))
            elif srv is not None and srv_name not in server_level_counted:
                server_level_counted.add(srv_name)
                fleet_waiting += _int_val(srv.get("waiting")) or 0
                fleet_running += _int_val(srv.get("running")) or 0

            if eff_kv is not None:
                kv_vals.append(eff_kv)
            if eff_wait is not None:
                waiting_vals.append(eff_wait)
                srv_waiting_total += eff_wait
            if eff_run is not None:
                srv_running_total += eff_run
            if eff_tok is not None:
                tok_s_total += eff_tok
                has_tok_s = True
            if gw_tps is not None:
                tps_vals.append(gw_tps)
            if eff_rps is not None:
                rps_total += eff_rps
                has_rps = True

            p50 = _num(live.get("ttft_p50_ms"))
            p95 = _extract_ttft_p95(live)
            if p50 is not None:
                ttft_p50_vals.append(p50)
            if p95 is not None:
                ttft_p95_vals.append(p95)
            requests_60s_total += _int_val(live.get("requests_60s")) or 0

            q_pair = quarantines_by_pair.get((srv_name, model))
            srv_healthy = bool(srv.get("is_healthy", True)) if srv else True
            if q_pair is not None:
                srv_healthy = False

            replicas += s_rep
            if srv_healthy:
                healthy_replicas += s_rep

            if srv is not None:
                pinned_vram += _pinned_vram_fallback(srv, raw_hosts)

            srv_entries.append({
                "name": srv_name,
                "server_type": (srv.get("server_type") if srv else live.get("server_type")) or "unknown",
                "status": srv.get("effective_status") if srv else "ok",
                "circuit_state": srv.get("circuit_state") if srv else "closed",
                "quarantined": q_pair is not None,
                "kv_cache_pct": _opt_round(eff_kv, 1),
                "running": eff_run,
                "waiting": eff_wait,
                "tok_s": _opt_round(eff_tok, 2),
                "rps": _opt_round(eff_rps, 3),
            })

        # Unbound live entries (no server name) if any.
        if (None, model) in live_by_srv_model:
            live = live_by_srv_model[(None, model)]
            if _num(live.get("ttft_p50_ms")) is not None:
                ttft_p50_vals.append(float(live["ttft_p50_ms"]))
            p95 = _extract_ttft_p95(live)
            if p95 is not None:
                ttft_p95_vals.append(p95)
            gw_tok = _first_num(live, "tok_s_throughput_live", "tok_s_throughput")
            if gw_tok is not None:
                tok_s_total += gw_tok
                has_tok_s = True
            gw_tps = _first_num(live, "tok_s_decode_live", "tok_s_decode", "tps")
            if gw_tps is not None:
                tps_vals.append(gw_tps)
            gw_rps = _first_num(live, "rps_10s", "rps_60s")
            if gw_rps is not None:
                rps_total += gw_rps
                has_rps = True
            gw_wait = _int_val(live.get("waiting")) or 0
            gw_run = _int_val(live.get("generating")) or 0
            srv_waiting_total += gw_wait
            srv_running_total += gw_run
            fleet_waiting += gw_wait
            fleet_running += gw_run
            requests_60s_total += _int_val(live.get("requests_60s")) or 0

        # Kubernetes workloads for this model.
        m_workloads = k8s_by_model.get(model, [])
        k8s_ready: Optional[int] = None
        k8s_desired: Optional[int] = None
        if m_workloads:
            k8s_ready = sum(_int_val(w.get("replicas_ready")) or 0 for w in m_workloads)
            desired_vals = [_int_val(w.get("replicas_desired")) for w in m_workloads if _int_val(w.get("replicas_desired")) is not None]
            k8s_desired = sum(desired_vals) if desired_vals else k8s_ready
            # Incorporate k8s-only metrics if no direct server reported them.
            if not serving_names:
                replicas = k8s_desired if k8s_desired is not None else k8s_ready
                healthy_replicas = min(replicas, k8s_ready)
                for w in m_workloads:
                    wm = w.get("metrics") or {}
                    if isinstance(wm, dict):
                        if _num(wm.get("kv_cache_pct")) is not None:
                            kv_vals.append(float(wm["kv_cache_pct"]))
                        if _num(wm.get("gen_tok_s")) is not None:
                            tok_s_total += float(wm["gen_tok_s"])
                            has_tok_s = True
                        w_wait = _int_val(wm.get("waiting"))
                        w_run = _int_val(wm.get("running"))
                        if w_wait is not None:
                            srv_waiting_total += w_wait
                            waiting_vals.append(w_wait)
                            fleet_waiting += w_wait
                        if w_run is not None:
                            srv_running_total += w_run
                            fleet_running += w_run

        degraded_replicas = max(0, replicas - healthy_replicas)

        # Quarantine state for this model.
        m_quars = quarantines_by_model.get(model, [])
        quarantined = bool(m_quars)
        quarantine_reason: Optional[str] = None
        quarantine_remaining_s: Optional[int] = None
        if m_quars:
            q0 = max(m_quars, key=lambda x: _int_val(x.get("remaining_seconds")) or 0)
            rem = _int_val(q0.get("remaining_seconds"))
            quarantine_remaining_s = rem
            reason_txt = q0.get("reason")
            b_name = q0.get("backend_name") or q0.get("server") or q0.get("backend") or "backend"
            if reason_txt:
                quarantine_reason = f"{reason_txt} on {b_name}" + (f" ({rem}s remaining)" if rem is not None else "")
            else:
                quarantine_reason = f"Quarantined on {b_name}" + (f" ({rem}s remaining)" if rem is not None else "")

        kv_avg = round(sum(kv_vals) / len(kv_vals), 1) if kv_vals else None
        kv_max = max(kv_vals) if kv_vals else None
        tok_s = round(tok_s_total, 2) if has_tok_s else None
        tps = round(sum(tps_vals) / len(tps_vals), 2) if tps_vals else (tok_s if tok_s and srv_running_total <= 1 else None)
        rps = round(rps_total, 3) if has_rps else 0.0
        ttft_p50 = round(sum(ttft_p50_vals) / len(ttft_p50_vals), 1) if ttft_p50_vals else None
        ttft_p95 = round(max(ttft_p95_vals), 1) if ttft_p95_vals else None

        alloc = alloc_by_model.get(model)
        vram_allocated_mb = round(alloc["vram_mb"], 1) if alloc else round(pinned_vram, 1)

        has_telemetry = (
            tok_s is not None
            or tps is not None
            or kv_avg is not None
            or srv_waiting_total > 0
            or srv_running_total > 0
            or any_srv_ok
            or (k8s_ready is not None and k8s_ready > 0)
        )
        est_agents = _estimate_max_concurrent_agents(
            has_telemetry=has_telemetry,
            healthy_replicas=healthy_replicas,
            tok_s=tok_s,
            tps=tps,
            kv_cache_pct=kv_avg,
            running=srv_running_total,
        )
        headroom_pct = _compute_headroom_pct(
            replicas=replicas,
            healthy_replicas=healthy_replicas,
            kv_cache_pct=kv_avg,
            waiting=srv_waiting_total,
        )
        capacity_status = _compute_capacity_status(
            quarantined=quarantined,
            replicas=replicas,
            healthy_replicas=healthy_replicas,
            degraded_replicas=degraded_replicas,
            kv_cache_pct=kv_avg,
            max_kv_cache_pct=kv_max,
            waiting=srv_waiting_total,
            k8s_ready_replicas=k8s_ready,
            k8s_desired_replicas=k8s_desired,
            headroom_pct=headroom_pct,
        )

        queue_depth = srv_waiting_total + srv_running_total
        model_rows.append({
            "model": model,
            "servers": srv_entries,
            "replicas": replicas,
            "healthy_replicas": healthy_replicas,
            "degraded_replicas": degraded_replicas,
            "kv_cache_pct": kv_avg,
            "waiting": srv_waiting_total,
            "running": srv_running_total,
            "queue_depth": queue_depth,
            "ttft_p50_ms": ttft_p50,
            "ttft_p95_ms": ttft_p95,
            "tok_s": tok_s,
            "tps": tps,
            "rps": rps,
            "vram_allocated_mb": vram_allocated_mb,
            "quarantined": quarantined,
            "quarantine_reason": quarantine_reason,
            "quarantine_remaining_s": quarantine_remaining_s,
            "k8s_ready_replicas": k8s_ready,
            "k8s_desired_replicas": k8s_desired,
            "estimated_max_concurrent_agents": est_agents,
            "headroom_pct": headroom_pct,
            "capacity_status": capacity_status,
        })
        model_diagnostics[model] = {
            "max_kv": kv_max,
            "waiting_vals": waiting_vals,
            "requests_60s": requests_60s_total,
            "gpu_count": len((alloc or {}).get("gpu_indices") or []),
        }

    recommendations = _build_recommendations(
        model_rows=model_rows,
        model_diagnostics=model_diagnostics,
        gpu_inventory=gpu_inventory,
        gpu_attr_stats=gpu_attr_stats,
        servers_by_name=servers_by_name,
        breakers=breakers,
        quarantines=quarantine_list,
    )

    servers_total = len(servers_by_name)
    servers_healthy = sum(1 for s in servers_by_name.values() if s.get("is_healthy"))
    open_circuits = sum(1 for state in breakers.values() if state == "open")
    # Deduplicate trailing-slash aliases in open_circuits count if raw breaker_states had both.
    raw_open_keys = {
        str(k).rstrip("/")
        for k, v in (breaker_states or {}).items()
        if str(v.get("state") if isinstance(v, dict) else v).strip().lower() == "open"
    }
    open_circuits = len(raw_open_keys) if breaker_states else open_circuits

    summary = {
        **gpu_totals,
        "servers_total": servers_total,
        "servers_healthy": servers_healthy,
        "models_total": len(model_rows),
        "models_saturated": sum(1 for m in model_rows if m["capacity_status"] == "saturated"),
        "active_quarantines": len(quarantine_list),
        "open_circuits": open_circuits,
        "total_tok_s": round(sum(m["tok_s"] or 0.0 for m in model_rows), 2),
        "total_waiting": fleet_waiting,
        "total_running": fleet_running,
    }

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "gpu_hosts": gpu_inventory,
        "process_allocations": allocations,
        "models": model_rows,
        "servers": [
            {
                "name": s["name"],
                "server_type": s["server_type"],
                "status": s["effective_status"],
                "circuit_state": s["circuit_state"],
                "is_healthy": s["is_healthy"],
                "gpu_host": s.get("gpu_host"),
                "models": server_models_resolved.get(s["name"], s.get("models") or []),
                "running": s.get("running"),
                "waiting": s.get("waiting"),
                "kv_cache_pct": _opt_round(_num(s.get("kv_cache_pct")), 1),
                "tok_s": _opt_round(_num(s.get("gen_tok_s")), 2),
                "error": s.get("error"),
            }
            for s in sorted(servers_by_name.values(), key=lambda x: x["name"])
        ],
        "recommendations": recommendations,
    }


def _host_has_linked_server(host_name: str, gpu_index: Any, servers_by_name: dict[str, dict]) -> bool:
    for srv in servers_by_name.values():
        if srv.get("gpu_host") != host_name:
            continue
        indices = srv.get("gpu_indices")
        if indices is None or gpu_index in indices:
            return True
    return False


def _build_recommendations(
    *,
    model_rows: list[dict],
    model_diagnostics: dict[str, dict],
    gpu_inventory: list[dict],
    gpu_attr_stats: dict[tuple[str, Any], dict],
    servers_by_name: dict[str, dict],
    breakers: dict[str, str],
    quarantines: list[dict],
) -> list[dict]:
    recs: list[dict] = []

    for row in model_rows:
        model = row["model"]
        diag = model_diagnostics.get(model, {})
        kv_eff = diag.get("max_kv") if diag.get("max_kv") is not None else row.get("kv_cache_pct")
        if kv_eff is not None and kv_eff >= KV_SATURATED_PCT:
            recs.append({
                "severity": "critical" if kv_eff >= KV_CRITICAL_PCT else "warn",
                "code": "kv_cache_saturated",
                "target": model,
                "message": f"KV cache usage is {kv_eff:.1f}% on {model} (threshold {KV_SATURATED_PCT:.0f}%).",
                "action": "Enable prefix_aware spill routing or reduce max_concurrency cap to avoid KV eviction.",
            })

        waiting = int(row.get("waiting") or 0)
        waiting_vals: list[int] = diag.get("waiting_vals") or []
        unbalanced = len(waiting_vals) > 1 and max(waiting_vals) >= HIGH_QUEUE_WAITING and min(waiting_vals) == 0
        if waiting >= HIGH_QUEUE_WAITING or unbalanced:
            recs.append({
                "severity": "critical" if waiting >= CRITICAL_QUEUE_WAITING else "warn",
                "code": "high_queue_depth",
                "target": model,
                "message": (
                    f"Unbalanced queue on {model}: max replica waiting={max(waiting_vals)}, total waiting={waiting}."
                    if unbalanced
                    else f"High queue depth on {model}: {waiting} request(s) waiting across {row['replicas']} replica(s)."
                ),
                "action": "Scale replicas horizontally or apply adaptive throttling / queue-aware routing.",
            })

        vram_mb = float(row.get("vram_allocated_mb") or 0.0)
        rps = float(row.get("rps") or 0.0)
        if (
            vram_mb >= IDLE_LARGE_VRAM_MB
            and rps == 0.0
            and int(diag.get("requests_60s") or 0) == 0
            and int(row.get("running") or 0) == 0
            and waiting == 0
        ):
            recs.append({
                "severity": "info",
                "code": "consolidation_candidate",
                "target": model,
                "message": (
                    f"Idle large VRAM model {model} holds {vram_mb / 1024.0:.1f} GiB VRAM "
                    f"with 0 recent RPS."
                ),
                "action": "Consolidate onto shared GPUs, unload idle weights, or scale replicas to zero.",
            })

    # Open circuit breakers (dedupe by normalized URL).
    seen_circuits: set[str] = set()
    url_to_srv: dict[str, str] = {}
    for srv_name, srv in servers_by_name.items():
        if srv.get("base_url"):
            url_to_srv[srv["base_url"].rstrip("/")] = srv_name
        for fu in srv.get("fallback_urls") or []:
            if fu:
                url_to_srv[fu.rstrip("/")] = srv_name

    for target_key, state in breakers.items():
        norm_key = target_key.rstrip("/")
        if state != "open" or norm_key in seen_circuits:
            continue
        seen_circuits.add(norm_key)
        srv_label = url_to_srv.get(norm_key, target_key)
        recs.append({
            "severity": "critical",
            "code": "circuit_breaker_open",
            "target": srv_label,
            "message": f"Circuit breaker is OPEN for {srv_label} ({target_key}).",
            "action": "Inspect backend health/connectivity and confirm fallback targets are healthy.",
        })

    # Active model quarantines.
    for q in quarantines:
        b_name = str(q.get("backend_name") or q.get("server") or q.get("backend") or "unknown")
        m_name = str(q.get("model_name") or q.get("model") or "unknown")
        rem = _int_val(q.get("remaining_seconds"))
        rem_txt = f" ({rem}s remaining)" if rem is not None else ""
        recs.append({
            "severity": "warn",
            "code": "model_quarantined",
            "target": f"{b_name}/{m_name}",
            "message": f"Model {m_name} on backend {b_name} is quarantined{rem_txt}.",
            "action": "Inspect upstream 429/5xx errors and ensure fallback chain capacity.",
        })

    # GPU hardware errors, thermal alerts, and unattributed GPU load.
    for host in gpu_inventory:
        host_name = host["name"]
        for g in host.get("gpus") or []:
            idx = g.get("index")
            target = f"{host_name}:gpu{idx}"
            xid = g.get("xid_errors")
            if xid is not None and xid > 0:
                recs.append({
                    "severity": "critical",
                    "code": "gpu_xid_error",
                    "target": target,
                    "message": f"GPU {idx} on {host_name} reported XID hardware error(s) ({xid}).",
                    "action": "Drain workloads from this GPU/host and run hardware diagnostics.",
                })

            temp_c = g.get("temp_c")
            if temp_c is not None and temp_c >= HIGH_TEMP_C:
                recs.append({
                    "severity": "critical" if temp_c >= CRITICAL_TEMP_C else "warn",
                    "code": "gpu_high_temperature",
                    "target": target,
                    "message": f"GPU {idx} on {host_name} temperature is {temp_c:.1f}C (>= {HIGH_TEMP_C:.0f}C).",
                    "action": "Check host cooling/airflow, cap GPU power limit, or shift traffic away.",
                })

            stat = gpu_attr_stats.get((host_name, idx), {})
            util = g.get("util_pct")
            mem_total = g.get("memory_total_mb")
            mem_used = g.get("memory_used_mb")
            unattr_mb = float(stat.get("unattributed_vram_mb") or 0.0)
            attr_cnt = int(stat.get("attributed_count") or 0)
            has_proc_list = bool(stat.get("has_process_list"))
            unattr_vram_pct = (unattr_mb / mem_total * 100.0) if (mem_total and mem_total > 0) else 0.0
            gpu_vram_pct = (mem_used / mem_total * 100.0) if (mem_used is not None and mem_total and mem_total > 0) else 0.0

            high_unattr_procs = (
                has_proc_list
                and (unattr_vram_pct >= UNATTRIBUTED_VRAM_PCT or unattr_mb >= UNATTRIBUTED_VRAM_MB)
                and ((util is not None and util >= UNATTRIBUTED_UTIL_PCT) or gpu_vram_pct >= 50.0)
            )
            high_unlinked_gpu = (
                attr_cnt == 0
                and not _host_has_linked_server(host_name, idx, servers_by_name)
                and (
                    (util is not None and util >= UNATTRIBUTED_UTIL_PCT)
                    or gpu_vram_pct >= 60.0
                )
            )
            if high_unattr_procs or high_unlinked_gpu:
                recs.append({
                    "severity": "warn",
                    "code": "high_unattributed_gpu_load",
                    "target": target,
                    "message": (
                        f"GPU {idx} on {host_name} shows high unattributed load "
                        f"(util={util if util is not None else 'n/a'}%, unattributed_vram={unattr_mb:.0f} MB)."
                    ),
                    "action": "Identify non-gateway GPU processes or link the serving backend to this GPU host.",
                })

    recs.sort(key=lambda r: (_SEVERITY_ORDER.get(r["severity"], 99), r["code"], r["target"]))
    return recs
