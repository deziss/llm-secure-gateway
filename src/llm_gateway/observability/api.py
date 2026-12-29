"""/admin/observability/* — live model, group, server, GPU and gateway-process data.

Read endpoints need manager or admin (require_manager). Changes need admin (require_admin).
The browser never talks to model servers or GPU agents directly (CSP 'self' only); everything
is proxied through here and the poller snapshot.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import statistics
import time
from datetime import datetime, timezone, timedelta
from typing import List, Literal, Optional
from urllib.parse import urlparse

import httpx

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..database import get_session, get_read_session
from ..licensing.entitlements import check_gpu_host_quota, gpu_host_limit
from ..licensing.gate import capability, obs_mode, require_gate
from ..models import GpuHost, K8sCluster, ModelServer, ModelTelemetryRollup, NodeHost, SystemSetting, _utcnow
from ..routers.admin import require_admin, require_manager
from ..services.config_service import _backends_cache, _settings_cache
from .collect import gpu as gpu_mod
from .collect import k8s as k8s_mod
from .collect import poller
from .collect import servers as servers_mod
from .collect.groups import OVERRIDES_KEY, group_key, load_overrides, validate_overrides
from .store import calculate_percentile, gauge_average
from .traces import get_trace_buffer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/observability", tags=["observability"])

# main.py mounts this router behind require_any_gate("observability", "observability_live"), so
# Community reaches it in live-only mode. Every route NOT listed in the live set below carries
# this dependency and 403s unless the license has the full "observability" capability.
# Live set (no extra gate): /live, /stream, /history (1s window only, checked inline), /groups,
# /gpu-hosts*, /servers/{name}/gpu, /port-access*, and the integrations catalog (which degrades to
# the Prometheus card on its own). tests/test_obs_live_mode.py pins the classification.
_PRO_ONLY = [Depends(require_gate("observability"))]

GPU_SOURCES = Literal["agent", "dcgm", "nvidia_smi_exporter", "amd_exporter"]
NODE_SOURCES = Literal["node_exporter", "cadvisor", "linux_agent"]


# --------------------------------------------------------------------------- #
# Payload assembly
# --------------------------------------------------------------------------- #
def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _local_models() -> list[dict]:
    try:
        from .store import get_live_stats

        return list(get_live_stats().snapshot())
    except Exception:
        logger.debug("live stats unavailable", exc_info=True)
        return []


def _local_process() -> dict:
    try:
        from .collect.process import process_snapshot

        return process_snapshot()
    except Exception:
        logger.debug("process snapshot unavailable", exc_info=True)
        return {}


def _sinks() -> list[dict]:
    try:
        from .export.sinks import sinks_status

        return list(sinks_status())
    except Exception:
        logger.debug("sink status unavailable", exc_info=True)
        return []


def _instance() -> str:
    try:
        from . import instance_id

        return instance_id()
    except Exception:
        return socket.gethostname()


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _first_num(d: dict, *keys: str):
    """First non-None value among `keys` — windowed metric before cumulative."""
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def merge_models(replica_rows: list[list[dict]]) -> list[dict]:
    """Sum counts and rates per (server, model) across replicas."""
    acc: dict[tuple[str, str], dict] = {}
    decode: dict[tuple[str, str], list[float]] = {}
    ttft: dict[tuple[str, str], list[float]] = {}
    for rows in replica_rows:
        for r in rows:
            key = (r.get("server"), r.get("model"))
            m = acc.setdefault(key, {
                "server": r.get("server"), "server_type": r.get("server_type"), "model": r.get("model"),
                "rps_10s": 0.0, "rps_60s": 0.0, "requests_60s": 0, "errors_60s": 0,
                "waiting": 0, "generating": 0, "tok_s_throughput": 0.0, "tok_s_throughput_live": 0.0,
                "inflight_bytes": 0,
                "tokens_estimated": False, "tok_s_decode": None, "tok_s_decode_live": None, "ttft_p50_ms": None,
                "delta_s_avg": 0.0, "delta_s_live": 0.0, "total_deltas": 0,
            })
            for f in ("rps_10s", "rps_60s", "tok_s_throughput", "tok_s_throughput_live", "delta_s_avg", "delta_s_live"):
                m[f] += float(r.get(f) or 0.0)
            for f in ("requests_60s", "errors_60s", "waiting", "generating", "inflight_bytes", "total_deltas"):
                m[f] += int(r.get(f) or 0)
            # Sparklines: align by position (both are the last 60 seconds, oldest first).
            # All replicas of a key tick on the same wall-clock second, so per-point sums
            # stay honest; the longest list seen wins when one replica has just started.
            trend = r.get("rps_trend")
            if trend:
                cur = m.get("rps_trend") or [0] * len(trend)
                if len(cur) != len(trend):
                    cur = [0] * len(trend)
                m["rps_trend"] = [int(a) + int(b) for a, b in zip(cur, trend)]
            m["tokens_estimated"] = m["tokens_estimated"] or bool(r.get("tokens_estimated"))
            if r.get("tok_s_decode") is not None:
                decode.setdefault(key, []).append(float(r["tok_s_decode"]))
            if r.get("tok_s_decode_live") is not None:
                decode.setdefault(("live",) + key, []).append(float(r["tok_s_decode_live"]))
            if r.get("ttft_p50_ms") is not None:
                ttft.setdefault(key, []).append(float(r["ttft_p50_ms"]))
    for key, m in acc.items():
        m["tok_s_decode"] = _mean(decode.get(key, []))
        m["tok_s_decode_live"] = _mean(decode.get(("live",) + key, []))
        m["ttft_p50_ms"] = _mean(ttft.get(key, []))
    return list(acc.values())


def _notes_with_deploy(srv: dict) -> dict:
    """Stored notes, sharpened by what the agent read off the engine's command line.

    Notes are built at scrape time, when the agent's deployment flags may not be known yet, so
    they hedge about the engine version. Once the agent answers, the efficiency notes are
    recomputed with the real launch settings; every other note is left exactly as scraped.
    """
    notes = srv.get("metric_notes") or {}
    if srv.get("deploy_prefix_caching") is None and srv.get("deploy_spec_decode") is None:
        return notes
    recomputed = servers_mod.metric_notes(srv.get("server_type") or srv.get("kind"), srv, srv)
    out = dict(notes)
    for key in ("eff_prefix_hit_pct", "eff_spec_accept_pct"):
        if key in recomputed:
            out[key] = recomputed[key]
    return out


_GATEWAY_ZERO = {
    "rps_10s": 0.0, "rps_60s": 0.0, "requests_60s": 0, "errors_60s": 0, "waiting": 0, "generating": 0,
    "tok_s_throughput": 0.0, "tok_s_throughput_live": 0.0, "tok_s_decode": None, "tok_s_decode_live": None,
    "ttft_p50_ms": None, "inflight_bytes": 0,
    "tokens_estimated": False,
    "delta_s_avg": 0.0, "delta_s_live": 0.0, "total_deltas": 0,
    "rps_trend": None,
}


def with_server_rows(models: list[dict], servers: list[dict]) -> list[dict]:
    """Every configured (server, model) pair gets a row, not only those with gateway traffic.

    Clients often call model servers directly, so gateway counters stay at zero while the
    server is busy. Server-side figures come from the poller: per-model when the server
    reports them (vLLM model_name labels, router per-engine series), otherwise the server
    totals when it serves exactly one model.
    """
    by_key = {(m.get("server"), m.get("model")): {**m, "gateway_traffic": True} for m in models}
    for srv in servers:
        names = list(srv.get("models") or [])
        names += [m for m in (srv.get("model_stats") or {}) if m not in names]
        for lm in srv.get("loaded_models") or []:
            m = lm.get("name") if isinstance(lm, dict) else lm
            if isinstance(m, str) and m and m not in names:
                names.append(m)
        for model in names:
            by_key.setdefault((srv["name"], model), {
                "server": srv["name"], "server_type": srv.get("server_type"), "model": model,
                **_GATEWAY_ZERO, "gateway_traffic": False,
            })
    srv_by_name = {s["name"]: s for s in servers}
    from ..routing.decision import affinity_fields, affinity_stats  # prefix_aware routing
    _affinity = affinity_stats()
    out = []
    for (server, model), row in by_key.items():
        srv = srv_by_name.get(server) or {}
        stats = (srv.get("model_stats") or {}).get(model)
        if stats is not None:
            server_side = {
                "server_rps": stats.get("rps"), "server_running": stats.get("running"),
                "server_waiting": stats.get("waiting"), "server_tok_s": stats.get("out_tok_s"),
                "kv_cache_pct": stats.get("kv_cache_pct"),
                # Windowed ratio answers "is the optimization earning its keep
                # right now"; the cumulative one only backs it up when the
                # window has no traffic yet.
                "eff_prefix_hit_pct": _first_num(stats, "eff_prefix_hit_pct_win", "eff_prefix_hit_pct"),
                "eff_spec_accept_pct": _first_num(stats, "eff_spec_accept_pct_win", "eff_spec_accept_pct"),
                "eff_prefix_hit_pct_cum": stats.get("eff_prefix_hit_pct"),
                "eff_prefix_queries_win": stats.get("eff_prefix_queries_win"),
                "eff_spec_tokens_per_draft": stats.get("eff_spec_tokens_per_draft"),
                # The engine's own ITL wins; otherwise keep the gateway-measured one
                # the live snapshot already computed (routers report none).
                "itl_ms": stats.get("itl_ms") if stats.get("itl_ms") is not None else row.get("itl_ms"),
                "engines": stats.get("engines"),
            }
            server_side["server_scope"] = "model"
        elif srv:
            # No per-model figures: show the server's totals, shared by all of its models.
            server_side = {
                "server_rps": None, "server_running": srv.get("running"),
                "server_waiting": srv.get("waiting"), "server_tok_s": srv.get("gen_tok_s"),
                "kv_cache_pct": srv.get("kv_cache_pct"), "itl_ms": row.get("itl_ms"), "engines": None,
                "eff_prefix_hit_pct": _first_num(srv, "eff_prefix_hit_pct_win", "eff_prefix_hit_pct"),
                "eff_spec_accept_pct": _first_num(srv, "eff_spec_accept_pct_win", "eff_spec_accept_pct"),
                "eff_prefix_hit_pct_cum": srv.get("eff_prefix_hit_pct"),
                "eff_prefix_queries_win": srv.get("eff_prefix_queries_win"),
                "eff_spec_tokens_per_draft": srv.get("eff_spec_tokens_per_draft"),
                "server_scope": "server",
            }
        else:
            server_side = {"server_rps": None, "server_running": None, "server_waiting": None,
                           "server_tok_s": None, "kv_cache_pct": None, "itl_ms": None, "engines": None,
                           "eff_prefix_hit_pct": None, "eff_spec_accept_pct": None,
                           "eff_prefix_hit_pct_cum": None, "eff_prefix_queries_win": None,
                           "eff_spec_tokens_per_draft": None,
                           "server_scope": None}
        row.update(server_side)
        row["server_status"] = srv.get("status")
        row.update(affinity_fields(server, _affinity))
        # Blank cells are explained by the engine's own capabilities, not left to guesswork.
        row["metric_notes"] = _notes_with_deploy(srv) if srv else {}
        out.append(row)
    out.sort(key=lambda r: (str(r.get("server")), str(r.get("model"))))
    return out


def _totals(instances: list[dict]) -> dict:
    gpus: dict[tuple, dict] = {}
    for inst in instances:
        for g in inst["gpus"]:
            gpus[(g["host"], g["index"])] = g  # dedupe: two instances can share one GPU
    # VRAM used: a model's own process memory when known, else its GPUs' used memory (deduped).
    own = [i["model_vram_mib"] for i in instances if i.get("model_vram_mib") is not None]
    shared: dict[tuple, float] = {}
    for inst in instances:
        if inst.get("model_vram_mib") is None:
            for g in inst["gpus"]:
                if g["mem_used_mib"] is not None:
                    shared[(g["host"], g["index"])] = g["mem_used_mib"]
    used = own + list(shared.values())
    total = [g["mem_total_mib"] for g in gpus.values() if g["mem_total_mib"] is not None]
    util = [g["util_pct"] for g in gpus.values() if g["util_pct"] is not None]
    # Server-wide figures repeat on every model row of that server: count them once per server.
    seen_servers: set = set()
    srv_wait = []
    for i in instances:
        if i.get("server_scope") == "server":
            if i["server"] in seen_servers:
                continue
            seen_servers.add(i["server"])
        if i["server_waiting"] is not None:
            srv_wait.append(i["server_waiting"])
    vram_used = sum(used) if used else None
    vram_total = sum(total) if total else None
    def _best(inst: dict, server_field: str, gateway_field: str) -> float:
        # Per-model server figures cover direct clients too; server-wide ones can't be split
        # across models, so those rows use what the gateway saw. Fall back to the gateway
        # figure when the server reports None or 0.0 while gateway traffic is non-zero.
        v = inst.get(server_field) if inst.get("server_scope") == "model" else None
        gw = float(inst.get(gateway_field) or 0.0)
        if v is not None and (float(v) > 0.0 or gw <= 0.0):
            return float(v)
        return gw

    return {
        "rps_60s": round(sum(_best(i, "server_rps", "rps_60s") for i in instances), 3),
        "tok_s": round(sum(_best(i, "server_tok_s", "tok_s_throughput") for i in instances), 2),
        "waiting": sum(i["waiting"] or 0 for i in instances),
        "generating": sum(i["generating"] or 0 for i in instances),
        "server_waiting": sum(srv_wait) if srv_wait else None,
        "vram_used_mib": vram_used,
        "vram_total_mib": vram_total,
        "vram_pct": (vram_used / vram_total * 100.0) if (vram_used is not None and vram_total) else None,
        "gpu_util_avg_pct": _mean(util),
        "gpu_count": len(gpus),
        "instance_count": len(instances),
    }


def build_groups(models: list[dict], servers: list[dict], hosts: list[dict],
                 overrides: dict[str, list[str]]) -> tuple[list[dict], list[dict]]:
    """Attach `group` to each model row and build the collage (one entry per group)."""
    by_name = {s["name"]: s for s in servers}
    grouped: dict[str, list[dict]] = {}
    out_models = []
    # "Qwen3-30B-A3B" and "qwen-3-30b-a3b" are the same model: bucket on letters and digits
    # only, and label the bucket with the first spelling seen.
    label_for: dict[str, str] = {}
    for m in models:
        raw = group_key(m.get("model") or "", overrides)
        group = label_for.setdefault(re.sub(r"[^a-z0-9]", "", raw.lower()) or raw, raw)
        out_models.append({**m, "group": group})
        srv = by_name.get(m.get("server"), {})
        gpus, attribution = gpu_mod.model_gpus(srv, m.get("model") or "", hosts) if srv else ([], "none")
        own_vram = gpu_mod.model_vram_mib(srv, m.get("model") or "", hosts) if srv else None
        grouped.setdefault(group, []).append({
            "server": m.get("server"),
            "model": m.get("model"),
            "server_type": m.get("server_type"),
            "rps_60s": m.get("rps_60s", 0.0),
            "tok_s_throughput": m.get("tok_s_throughput"),
            "tok_s_decode": m.get("tok_s_decode"),
            "waiting": m.get("waiting"),
            "generating": m.get("generating"),
            "server_rps": m.get("server_rps"),
            "server_tok_s": m.get("server_tok_s"),
            "itl_ms": m.get("itl_ms"),
            "server_running": m.get("server_running"),
            "server_waiting": m.get("server_waiting"),
            "kv_cache_pct": m.get("kv_cache_pct"),
            "eff_prefix_hit_pct": m.get("eff_prefix_hit_pct"),
            "eff_spec_accept_pct": m.get("eff_spec_accept_pct"),
            "eff_spec_tokens_per_draft": m.get("eff_spec_tokens_per_draft"),
            "server_scope": m.get("server_scope"),
            "gpus": gpu_mod.summarize(gpus, attribution),
            "gpu_attribution": attribution,
            "model_vram_mib": own_vram,
            "gpu_note": gpu_mod.gpu_note(srv, m.get("model") or "", hosts, attribution) if srv else "Unknown server",
            "has_traffic": bool(m.get("gateway_traffic")) or bool(m.get("server_running") or m.get("server_waiting")),
        })
    groups = [
        {"group": g, "instances": insts, "totals": _totals(insts)}
        for g, insts in sorted(grouped.items())
    ]
    return out_models, groups


async def _cluster_view(local_models: list[dict], instance: str) -> tuple[str, list[str], list[dict]]:
    replicas = await poller.read_replica_payloads()
    if replicas is None:
        return "replica", [instance], local_models
    payloads = {k: v for k, v in replicas.items() if k != instance}
    rows = [local_models] + [p.get("models") or [] for p in payloads.values()]
    return "cluster", sorted({instance, *payloads}), merge_models(rows)


def _fetched_at(state: dict) -> datetime:
    raw = str(state.get("fetched_at") or "")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _merge_fresher(current: list[dict], pushed: dict[str, dict]) -> list[dict]:
    """Overlay pushed snapshots (from any replica) where they are newer.

    A pushed agent reaches only the replica its request landed on; Redis
    carries the snapshot to the others. Pull hosts and anything this replica
    saw more recently keep the local copy.
    """
    if not pushed:
        return current
    by_name = {h.get("name"): h for h in current}
    for name, state in pushed.items():
        mine = by_name.get(name)
        if mine is None or _fetched_at(state) > _fetched_at(mine):
            by_name[name] = state
    return list(by_name.values())


async def build_payload(overrides: dict[str, list[str]]) -> dict:
    from . import leader

    snap = poller.get_snapshot()
    servers, hosts, nodes = snap["servers"], snap["gpu_hosts"], snap.get("nodes", [])
    if not leader.is_leader():
        cluster_targets = await poller.read_cluster_targets()
        if isinstance(cluster_targets, dict):
            servers = cluster_targets.get("servers") or servers
            if cluster_targets.get("gpu_hosts"):
                by_name = {h.get("name"): h for h in cluster_targets["gpu_hosts"]}
                for h in hosts:
                    by_name[h.get("name")] = h
                hosts = list(by_name.values())
            if cluster_targets.get("nodes"):
                by_node = {n.get("name"): n for n in cluster_targets["nodes"]}
                for n in nodes:
                    by_node[n.get("name")] = n
                nodes = list(by_node.values())
    pushed = await poller.read_push_states()
    if pushed is not None:
        hosts = _merge_fresher(hosts, pushed[0])
        nodes = _merge_fresher(nodes, pushed[1])
    instance = _instance()
    local_models = _local_models()
    process = _local_process()
    scope, replicas, models = await _cluster_view(local_models, instance)
    models = with_server_rows(models, servers)
    out_models, groups = build_groups(models, servers, hosts, overrides)
    return {
        "instance": instance,
        "replicas": replicas,
        "scope": scope,
        "generated_at": _iso_now(),
        "process": process,
        "models": out_models,
        "groups": groups,
        "servers": servers,
        "gpus": hosts,
        "nodes": nodes,
        "sinks": _sinks(),
        "deployments": build_deployments(servers, hosts, k8s_mod.get_snapshot()),
    }


def _public_cluster(c: dict) -> dict:
    """Cluster refresh result without anything credential-shaped."""
    return {k: v for k, v in c.items() if k not in ("token", "ca_cert")}


def _ray_proc_tags(proc_name: str) -> tuple[str, ...] | None:
    low = (proc_name or "").strip().lower()
    if not low.startswith("ray::servereplica:"):
        return None
    parts = [p.strip() for p in proc_name.strip()[len("ray::servereplica:"):].split(":") if p.strip()]
    return tuple(parts) if parts else None


def _enrich_ray_apps(ray_apps: list[dict] | None, hosts: list[dict], gpu_host: str | None) -> list[dict] | None:
    if not ray_apps:
        return ray_apps
    scoped_hosts = [h for h in hosts if not gpu_host or h.get("name") == gpu_host]
    multi_host = len(scoped_hosts) > 1
    procs: list[tuple[str, int, dict]] = []
    for h in scoped_hosts:
        hname = str(h.get("name") or "")
        for g in h.get("gpus") or []:
            gidx = g.get("index")
            if gidx is None:
                continue
            for p in g.get("processes") or []:
                procs.append((hname, int(gidx), p))
    out_apps: list[dict] = []
    for app in ray_apps:
        app_name = str(app.get("name") or "")
        new_deps: list[dict] = []
        for dep in app.get("deployments") or []:
            dep_name = str(dep.get("name") or "")
            model_name = str(dep.get("model_name") or "")
            candidates = [c for c in (model_name, dep_name, app_name) if c and c.lower() != "default"]
            matched: list[tuple[str, int, dict]] = []
            for hname, gidx, p in procs:
                pname = str(p.get("name") or "")
                tags = _ray_proc_tags(pname)
                if tags is not None:
                    tag_app = tags[0].lower() if len(tags) >= 1 else ""
                    tag_dep = tags[1].lower() if len(tags) >= 2 else ""
                    if (app_name and tag_app == app_name.lower() and (not tag_dep or tag_dep == dep_name.lower())) or (
                        not app_name and tag_dep == dep_name.lower()
                    ):
                        matched.append((hname, gidx, p))
                    # A tagged replica belongs to exactly the app/deployment in
                    # its tag; the engine-wide model list must not re-attach it
                    # to sibling deployments.
                    continue
                if p.get("engine") == "ray" or pname.lower().startswith("ray::"):
                    p_models = gpu_mod._proc_models(p)
                    if any(gpu_mod._same_model(pm, cand) for pm in p_models for cand in candidates):
                        matched.append((hname, gidx, p))
            pids = {p.get("pid") for _, _, p in matched if p.get("pid") is not None}
            gpu_replicas = len(pids) if pids else len(matched)
            vrams = [float(p["used_memory_mib"]) for _, _, p in matched if p.get("used_memory_mib") is not None]
            gpus = sorted({f"{hname}:GPU{gidx}" if multi_host else f"GPU{gidx}" for hname, gidx, _ in matched})
            new_deps.append({
                **dep,
                "gpu_replicas": gpu_replicas,
                "vram_used_mib": round(sum(vrams), 1) if vrams else None,
                "gpus": gpus,
            })
        out_apps.append({**app, "deployments": new_deps})
    return out_apps


def _build_host_models(hosts: list[dict]) -> list[dict]:
    """Per-host breakdown of deployed models & Ray Serve replicas from GPU processes."""
    buckets: dict[tuple[str, str, str, str], dict] = {}
    for h in hosts:
        hname = str(h.get("name") or "")
        gpu_totals: dict[int, float] = {}
        for g in h.get("gpus") or []:
            gidx = g.get("index")
            if gidx is None:
                continue
            if g.get("mem_total_mib") is not None:
                gpu_totals[int(gidx)] = float(g["mem_total_mib"])
            for p in g.get("processes") or []:
                pname = str(p.get("name") or "")
                tags = _ray_proc_tags(pname)
                if tags is not None:
                    label = ":".join(tags[1:]) if tags[0].lower() == "default" and len(tags) > 1 else ":".join(tags)
                    engine = str(p.get("engine") or "ray")
                else:
                    p_models = gpu_mod._proc_models(p)
                    if not p_models:
                        continue
                    label = p_models[0]
                    engine = str(p.get("engine") or ("ray" if pname.lower().startswith("ray::") else "unknown"))
                server = str(p.get("server") or "")
                key = (hname, label, engine, server)
                b = buckets.setdefault(key, {
                    "host": hname,
                    "model": label,
                    "engine": engine,
                    "server": server or None,
                    "pids": set(),
                    "proc_count": 0,
                    "vram_used_mib": 0.0,
                    "has_vram": False,
                    "gpu_indices": set(),
                })
                if p.get("pid") is not None:
                    b["pids"].add(p["pid"])
                b["proc_count"] += 1
                if p.get("used_memory_mib") is not None:
                    b["vram_used_mib"] += float(p["used_memory_mib"])
                    b["has_vram"] = True
                b["gpu_indices"].add(int(gidx))
        for b in buckets.values():
            if b["host"] == hname and "gpu_total_mib" not in b:
                totals = [gpu_totals[idx] for idx in b["gpu_indices"] if idx in gpu_totals]
                b["gpu_total_mib"] = round(sum(totals), 1) if totals else None
    rows: list[dict] = []
    for b in buckets.values():
        replicas = len(b["pids"]) if b["pids"] else b["proc_count"]
        rows.append({
            "host": b["host"],
            "model": b["model"],
            "engine": b["engine"],
            "server": b["server"],
            "replicas": replicas,
            "vram_used_mib": round(b["vram_used_mib"], 1) if b["has_vram"] else None,
            "gpu_total_mib": b.get("gpu_total_mib"),
            "gpus": [f"GPU{idx}" for idx in sorted(b["gpu_indices"])],
        })
    rows.sort(key=lambda r: (r["host"], -(r["vram_used_mib"] or 0.0), r["model"]))
    return rows


def build_deployments(servers: list[dict], hosts: list[dict], clusters: list[dict]) -> dict:
    """Where models are deployed and whether those deployments are healthy.

    Three sources: model servers scraped directly (engine kind, Ray Serve apps), inference
    containers the GPU agents found in Docker, and workloads on registered Kubernetes clusters.
    """
    links = k8s_mod.link_servers(servers, clusters)
    engines = []
    for s in servers:
        engines.append({
            "server": s.get("name"),
            "server_type": s.get("server_type"),
            "kind": s.get("kind"),
            "status": s.get("status"),
            "error": s.get("error"),
            "running": s.get("running"),
            "waiting": s.get("waiting"),
            "kv_cache_pct": s.get("kv_cache_pct"),
            "gen_tok_s": s.get("gen_tok_s"),
            "ray_apps": _enrich_ray_apps(s.get("ray_apps"), hosts, s.get("gpu_host")),
            "loaded_models": s.get("loaded_models") or [],
            "models": s.get("models") or [],
            "ray_dashboard_error": s.get("ray_dashboard_error"),
            "ray_metrics_error": s.get("ray_metrics_error"),
            "k8s": links.get(s.get("name") or ""),
            "fetched_at": s.get("fetched_at"),
        })
    containers = []
    for h in hosts:
        block = h.get("containers") or {}
        for c in (block.get("items") or []) if isinstance(block, dict) else []:
            containers.append({**c, "host": h.get("name")})
    docker_errors = [{"host": h.get("name"), "error": (h.get("containers") or {}).get("error")}
                     for h in hosts if isinstance(h.get("containers"), dict) and (h.get("containers") or {}).get("error")]
    return {
        "engines": engines,
        "containers": containers,
        "docker_errors": docker_errors,
        "clusters": [_public_cluster(c) for c in clusters],
        "host_models": _build_host_models(hosts),
    }


def _downsample_rollups(
    rows: list[ModelTelemetryRollup],
    start_time: datetime,
    end_time: datetime,
    bucket_interval_s: int,
    total_seconds: float,
) -> tuple[dict, list[dict]]:
    if end_time <= start_time:
        end_time = start_time + timedelta(seconds=bucket_interval_s)

    binned: dict[int, list[ModelTelemetryRollup]] = {}
    for r in rows:
        idx = int((r.bucket_time - start_time).total_seconds() // bucket_interval_s)
        binned.setdefault(idx, []).append(r)

    num_buckets = max(1, int((end_time - start_time).total_seconds() // bucket_interval_s))
    points = []

    for i in range(num_buckets):
        b_start = start_time + timedelta(seconds=i * bucket_interval_s)
        b_rows = binned.get(i, [])

        reqs = sum(r.requests for r in b_rows)
        errs = sum(r.errors for r in b_rows)
        prom_tok = sum(r.prompt_tokens for r in b_rows)
        comp_tok = sum(r.completion_tokens for r in b_rows)
        tot_tok = sum(r.total_tokens for r in b_rows)

        rps = round(reqs / bucket_interval_s, 3)
        tok_s = round(comp_tok / bucket_interval_s, 2)

        ttft_weights = sum(r.ttft_count for r in b_rows if r.ttft_p50_ms is not None and r.ttft_count > 0)
        p50 = round(sum(r.ttft_p50_ms * r.ttft_count for r in b_rows if r.ttft_p50_ms is not None and r.ttft_count > 0) / ttft_weights, 1) if ttft_weights > 0 else (
            round(statistics.mean([r.ttft_p50_ms for r in b_rows if r.ttft_p50_ms is not None]), 1) if any(r.ttft_p50_ms is not None for r in b_rows) else None
        )
        p90 = round(sum(r.ttft_p90_ms * r.ttft_count for r in b_rows if r.ttft_p90_ms is not None and r.ttft_count > 0) / ttft_weights, 1) if ttft_weights > 0 else (
            round(statistics.mean([r.ttft_p90_ms for r in b_rows if r.ttft_p90_ms is not None]), 1) if any(r.ttft_p90_ms is not None for r in b_rows) else None
        )

        itl_cnt = sum(r.itl_count for r in b_rows)
        itl = round(sum(r.itl_sum_ms for r in b_rows) / itl_cnt, 1) if itl_cnt > 0 else None

        s_run = gauge_average(b_rows, "server_running_sum", "server_running_count")
        s_wait = gauge_average(b_rows, "server_waiting_sum", "server_waiting_count")
        kv = gauge_average(b_rows, "kv_cache_pct_sum", "kv_cache_count")
        pfx_c = sum(r.prefix_hit_count for r in b_rows)
        pfx = round(sum(r.prefix_hit_pct_sum for r in b_rows) / pfx_c, 2) if pfx_c > 0 else None
        spec_c = sum(r.spec_accept_count for r in b_rows)
        spec = round(sum(r.spec_accept_pct_sum for r in b_rows) / spec_c, 2) if spec_c > 0 else None

        samp = sum(r.samples_count for r in b_rows)
        wait_avg = round(sum(r.waiting_sum for r in b_rows) / samp, 2) if samp > 0 else 0
        gen_avg = round(sum(r.generating_sum for r in b_rows) / samp, 2) if samp > 0 else 0

        points.append({
            "timestamp": b_start.isoformat() + "Z",
            "requests": reqs,
            "errors": errs,
            "prompt_tokens": prom_tok,
            "completion_tokens": comp_tok,
            "tokens": tot_tok,
            "rps": rps,
            "tok_s": tok_s,
            "ttft_p50_ms": p50,
            "ttft_p90_ms": p90,
            "itl_ms": itl,
            "server_running": s_run,
            "server_waiting": s_wait,
            "kv_cache_pct": kv,
            "eff_prefix_hit_pct": pfx,
            "eff_spec_accept_pct": spec,
            "waiting": wait_avg,
            "generating": gen_avg,
        })

    tot_reqs = sum(r.requests for r in rows)
    tot_errs = sum(r.errors for r in rows)
    err_rate = round((tot_errs / tot_reqs) * 100, 2) if tot_reqs > 0 else 0.0
    tot_tokens = sum(r.total_tokens for r in rows)
    tot_comp_tokens = sum(r.completion_tokens for r in rows)

    avg_rps = round(tot_reqs / total_seconds, 3) if total_seconds > 0 else 0.0
    peak_rps = round(max((p["rps"] for p in points), default=0.0), 3)

    tot_dec_sum = sum(r.decode_tps_sum for r in rows)
    tot_dec_n = sum(r.decode_n for r in rows)
    tok_s_decode = round(tot_dec_sum / tot_dec_n, 2) if tot_dec_n > 0 else None
    tok_s_throughput = round(tot_comp_tokens / total_seconds, 2) if total_seconds > 0 else 0.0

    all_ttft_weights = sum(r.ttft_count for r in rows if r.ttft_p50_ms is not None and r.ttft_count > 0)
    ttft_p50_ms = round(sum(r.ttft_p50_ms * r.ttft_count for r in rows if r.ttft_p50_ms is not None and r.ttft_count > 0) / all_ttft_weights, 1) if all_ttft_weights > 0 else (
        round(statistics.mean([r.ttft_p50_ms for r in rows if r.ttft_p50_ms is not None]), 1) if any(r.ttft_p50_ms is not None for r in rows) else None
    )
    ttft_p90_ms = round(sum(r.ttft_p90_ms * r.ttft_count for r in rows if r.ttft_p90_ms is not None and r.ttft_count > 0) / all_ttft_weights, 1) if all_ttft_weights > 0 else (
        round(statistics.mean([r.ttft_p90_ms for r in rows if r.ttft_p90_ms is not None]), 1) if any(r.ttft_p90_ms is not None for r in rows) else None
    )

    all_itl_cnt = sum(r.itl_count for r in rows)
    itl_ms = round(sum(r.itl_sum_ms for r in rows) / all_itl_cnt, 1) if all_itl_cnt > 0 else None

    all_sc = sum(r.server_scrape_count for r in rows)
    server_rps = round(sum(r.server_rps_sum for r in rows) / all_sc, 2) if all_sc > 0 else None
    server_tok_s = round(sum(r.server_tok_s_sum for r in rows) / all_sc, 2) if all_sc > 0 else None
    server_running_avg = gauge_average(rows, "server_running_sum", "server_running_count")
    server_waiting_avg = gauge_average(rows, "server_waiting_sum", "server_waiting_count")
    kv_cache_pct_avg = gauge_average(rows, "kv_cache_pct_sum", "kv_cache_count")
    pfx_avg_c = sum(r.prefix_hit_count for r in rows)
    prefix_hit_avg = round(sum(r.prefix_hit_pct_sum for r in rows) / pfx_avg_c, 2) if pfx_avg_c > 0 else None
    spec_avg_c = sum(r.spec_accept_count for r in rows)
    spec_accept_avg = round(sum(r.spec_accept_pct_sum for r in rows) / spec_avg_c, 2) if spec_avg_c > 0 else None

    summary = {
        "avg_rps": avg_rps,
        "peak_rps": peak_rps,
        "total_requests": tot_reqs,
        "errors": tot_errs,
        "error_rate_pct": err_rate,
        "tok_s_decode": tok_s_decode,
        "tok_s_throughput": tok_s_throughput,
        "total_tokens": tot_tokens,
        "ttft_p50_ms": ttft_p50_ms,
        "ttft_p90_ms": ttft_p90_ms,
        "itl_ms": itl_ms,
        "server_rps": server_rps,
        "server_tok_s": server_tok_s,
        "server_running_avg": server_running_avg,
        "server_waiting_avg": server_waiting_avg,
        "kv_cache_pct_avg": kv_cache_pct_avg,
        "eff_prefix_hit_pct_avg": prefix_hit_avg,
        "eff_spec_accept_pct_avg": spec_accept_avg,
    }
    return summary, points


# --------------------------------------------------------------------------- #
# Live + stream + history
# --------------------------------------------------------------------------- #
@router.get("/history")
async def history(
    timeframe: Literal["1s", "1m", "1h", "6h", "12h", "24h", "7d", "30d"] = "1s",
    server: Optional[str] = None,
    model: Optional[str] = None,
    session: AsyncSession = Depends(get_read_session),
    user=Depends(require_manager),
) -> dict:
    from .store import get_live_stats
    from ..services.telemetry_rollup import query_model_history

    if timeframe != "1s" and obs_mode() != "full":
        # Live-only plans serve the in-memory 1 s window; longer history is stored data.
        raise HTTPException(
            status_code=403,
            detail=(
                "History beyond the live 1s window requires a Licencia license upgrade on "
                "this gateway. Activate a key or upgrade from Settings > License & Subscription."
            ),
        )

    now_utc = datetime.now(timezone.utc)
    now_naive = now_utc.replace(tzinfo=None)

    if timeframe == "1s":
        models = get_live_stats().get_1s_history(server=server, model=model)
        # Several replicas each hold only the requests they served: merge their windows
        # (published through Redis while a 1s view is open) so every replica answers alike.
        remote = await poller.read_replica_history_1s()
        if remote:
            me = _instance()
            others = [
                [m for m in rows if (server is None or m.get("server") == server)
                 and (model is None or m.get("model") == model)]
                for inst, rows in remote.items() if inst != me
            ]
            if others:
                from .store import merge_1s_history
                models = merge_1s_history(models, others)
        snapshot = poller.get_snapshot()
        servers_snap = {s["name"]: s for s in snapshot.get("servers", [])}
        existing_keys = {(m["server"], m["model"]) for m in models}

        configured_pairs: set[tuple[str, str, str]] = set()
        for srv in snapshot.get("servers", []):
            s_name = srv.get("name")
            s_type = srv.get("server_type") or srv.get("kind", "unknown")
            srv_models = list(srv.get("models") or [])
            srv_models += [m for m in (srv.get("model_stats") or {}) if m not in srv_models]
            for lm in srv.get("loaded_models") or []:
                m = lm.get("name") if isinstance(lm, dict) else lm
                if isinstance(m, str) and m and m not in srv_models:
                    srv_models.append(m)
            for mdl in srv_models:
                if (server is None or server == s_name) and (model is None or model == mdl):
                    configured_pairs.add((s_name, s_type, mdl))

        for s_name, s_type, mdl in sorted(configured_pairs):
            if (s_name, mdl) not in existing_keys:
                dummy_summary = {
                    "avg_rps": 0.0,
                    "peak_rps": 0.0,
                    "total_requests": 0,
                    "errors": 0,
                    "error_rate_pct": 0.0,
                    "tok_s_decode": None,
                    "tok_s_throughput": 0.0,
                    "tok_s_throughput_live": 0.0,
                    "tok_s_decode_live": None,
                    "total_tokens": 0,
                    "ttft_p50_ms": None,
                    "ttft_p90_ms": None,
                    "itl_ms": None,
                    "server_rps": None,
                    "server_tok_s": None,
                    "server_running_avg": None,
                    "server_waiting_avg": None,
                    "kv_cache_pct_avg": None,
                    "eff_prefix_hit_pct_avg": None,
                    "eff_spec_accept_pct_avg": None,
                }
                dummy_series = [
                    {
                        "sec_offset": -i,
                        "timestamp": (now_naive - timedelta(seconds=i)).isoformat(),
                        "requests": 0,
                        "errors": 0,
                        "tokens": 0,
                        "rps": 0.0,
                        "tok_s": 0.0,
                        "ttft_p50_ms": None,
                        "ttft_p90_ms": None,
                    }
                    for i in range(59, -1, -1)
                ]
                models.append({
                    "server": s_name,
                    "server_type": s_type,
                    "model": mdl,
                    "summary": dummy_summary,
                    "series": dummy_series,
                    **dummy_summary,
                })

        for m in models:
            s_name = m.get("server")
            m_name = m.get("model")
            srv = servers_snap.get(s_name, {})
            mstat = (srv.get("model_stats") or {}).get(m_name)
            if mstat:
                m["server_rps"] = mstat.get("rps")
                m["server_tok_s"] = mstat.get("out_tok_s")
                m["server_running_avg"] = mstat.get("running")
                m["server_waiting_avg"] = mstat.get("waiting")
                m["kv_cache_pct_avg"] = mstat.get("kv_cache_pct")
                m["eff_prefix_hit_pct_avg"] = _first_num(mstat, "eff_prefix_hit_pct_win", "eff_prefix_hit_pct")
                m["eff_spec_accept_pct_avg"] = _first_num(mstat, "eff_spec_accept_pct_win", "eff_spec_accept_pct")
            elif srv:
                m["server_rps"] = None
                m["server_tok_s"] = srv.get("gen_tok_s")
                m["server_running_avg"] = srv.get("running")
                m["server_waiting_avg"] = srv.get("waiting")
                m["kv_cache_pct_avg"] = srv.get("kv_cache_pct")
                m["eff_prefix_hit_pct_avg"] = _first_num(srv, "eff_prefix_hit_pct_win", "eff_prefix_hit_pct")
                m["eff_spec_accept_pct_avg"] = _first_num(srv, "eff_spec_accept_pct_win", "eff_spec_accept_pct")
            # Explain dashes the engine cannot produce (router queue depth, KV cache...).
            m["metric_notes"] = _notes_with_deploy(srv)
            if "summary" in m:
                m["summary"]["server_rps"] = m.get("server_rps")
                m["summary"]["server_tok_s"] = m.get("server_tok_s")
                m["summary"]["server_running_avg"] = m.get("server_running_avg")
                m["summary"]["server_waiting_avg"] = m.get("server_waiting_avg")
                m["summary"]["kv_cache_pct_avg"] = m.get("kv_cache_pct_avg")
                m["summary"]["eff_prefix_hit_pct_avg"] = m.get("eff_prefix_hit_pct_avg")
                m["summary"]["eff_spec_accept_pct_avg"] = m.get("eff_spec_accept_pct_avg")

        return {
            "timeframe": "1s",
            "start_time": (now_utc - timedelta(seconds=60)).isoformat(),
            "end_time": now_utc.isoformat(),
            "bucket_interval_s": 1,
            "models": models,
        }

    snapshot = poller.get_snapshot()
    server_notes = {
        srv.get("name"): _notes_with_deploy(srv)
        for srv in snapshot.get("servers", [])
        if srv.get("name")
    }
    return await query_model_history(
        session,
        timeframe=timeframe,
        server=server,
        model=model,
        now=now_naive,
        configured_servers=snapshot.get("servers", []),
        server_notes=server_notes,
    )


@router.get("/gpu-history", dependencies=_PRO_ONLY)
async def gpu_history(
    timeframe: Literal["1m", "1h", "6h", "12h", "24h", "7d", "30d"] = "1h",
    host: Optional[str] = None,
    gpu_index: Optional[int] = None,
    session: AsyncSession = Depends(get_read_session),
    user=Depends(require_manager),
) -> dict:
    from ..services.telemetry_rollup import query_gpu_history

    return await query_gpu_history(
        session,
        timeframe=timeframe,
        host=host,
        gpu_index=gpu_index,
    )


@router.get("/live")
async def live(
    topics: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict:
    from .live_hub import get_live_hub, parse_topics

    try:
        active = parse_topics(topics)
    except ValueError as exc:
        await session.close()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    overrides = await load_overrides(session)
    await session.close()  # no DB connection held during the Redis read
    return await get_live_hub().get_payload(poller.revision(), overrides, topics=active)


@router.get("/fleet-control")
async def fleet_control(
    session: AsyncSession = Depends(get_read_session),
    user=Depends(require_manager),
) -> dict:
    """Unified AI Infrastructure Control Center snapshot (Community live-mode enabled)."""
    from ..proxy_helpers import get_active_quarantines, get_circuit_breaker
    from ..services.config_service import get_config_service
    from .fleet_control import build_fleet_control_snapshot
    from .store import get_live_stats

    try:
        backends = await get_config_service().list_backends(session)
    except Exception:
        logger.debug("fleet-control: failed to list backends", exc_info=True)
        backends = []

    try:
        k8s_workloads = k8s_mod.get_snapshot()
    except Exception:
        logger.debug("fleet-control: k8s snapshot unavailable", exc_info=True)
        k8s_workloads = []

    snapshot = poller.get_snapshot()
    live_stats = list(get_live_stats().snapshot())
    active_quarantines = get_active_quarantines()
    breaker_states = get_circuit_breaker().get_status()

    return build_fleet_control_snapshot(
        session,
        snapshot,
        live_stats=live_stats,
        backends=backends,
        k8s_workloads=k8s_workloads,
        active_quarantines=active_quarantines,
        breaker_states=breaker_states,
    )


@router.get("/stream")
async def stream(
    request: Request,
    topics: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> StreamingResponse:
    """SSE LivePayload stream via shared LiveHub with topic filtering & delta patches."""
    from .live_hub import get_live_hub, parse_topics

    try:
        active = parse_topics(topics)
    except ValueError as exc:
        await session.close()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    overrides = await load_overrides(session)
    await session.close()

    hub = get_live_hub()
    return StreamingResponse(
        hub.stream_events(request, overrides, topics=active),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/traces", dependencies=_PRO_ONLY)
async def list_recent_traces(limit: int = 100, user=Depends(require_manager)):
    """Recent request traces for the live waterfall explorer.

    Each replica keeps its own ring buffer; with Redis the other replicas'
    buffers are merged in, so the page shows the whole cluster.
    """
    limit = max(1, min(int(limit), 500))
    local = [t.model_dump() for t in get_trace_buffer().get_all(limit=limit)]
    others = await poller.read_replica_traces()
    if not others:
        return local
    from .traces import merge_traces

    return merge_traces([local, *others], limit)


class TracemallocIn(BaseModel):
    enable: bool


@router.post("/tracemalloc", dependencies=_PRO_ONLY)
async def tracemalloc_toggle(body: TracemallocIn, user=Depends(require_admin)) -> dict:
    try:
        from .collect.process import set_tracemalloc
    except ImportError as e:
        raise HTTPException(status_code=503, detail="process collector not available") from e
    set_tracemalloc(body.enable)
    return {"enabled": body.enable}


# --------------------------------------------------------------------------- #
# Model groups (OBS_MODEL_GROUPS)
# --------------------------------------------------------------------------- #
class GroupsIn(BaseModel):
    overrides: dict[str, List[str]] = Field(default_factory=dict)


async def _save_setting(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(SystemSetting, key)
    if row is None:
        session.add(SystemSetting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = _utcnow()
        session.add(row)
    await session.commit()
    _settings_cache.invalidate(key)
    from .. import cache_bus

    cache_bus.publish_invalidation("config.settings", key)
    if key == "SCOPE_RULES":
        from ..policy import _rules_cache

        _rules_cache.clear()
        cache_bus.publish_invalidation("policy.rules", None)


@router.get("/groups")
async def get_groups(session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> dict:
    return {"overrides": await load_overrides(session)}


@router.put("/groups")
async def put_groups(body: GroupsIn, session: AsyncSession = Depends(get_session),
                     user=Depends(require_admin)) -> dict:
    try:
        clean = validate_overrides(body.overrides)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    await _save_setting(session, OVERRIDES_KEY, json.dumps(clean, sort_keys=True))
    return {"overrides": clean}


# --------------------------------------------------------------------------- #
# GPU hosts
# --------------------------------------------------------------------------- #
_NAME_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"


def _check_url(v: str) -> str:
    v = (v or "").strip()
    parsed = urlparse(v)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("url must be an http(s) URL")
    return v


HOST_MODES = Literal["pull", "push"]


def _check_host_url(v: str, mode: str) -> str:
    v = (v or "").strip()
    if mode == "push":
        if not v or v.startswith("push://"):
            return v
    return _check_url(v)


class GpuHostIn(BaseModel):
    name: str = Field(pattern=_NAME_PATTERN)
    url: str = ""
    source: GPU_SOURCES
    enabled: bool = True
    mode: HOST_MODES = "pull"

    @model_validator(mode="after")
    def _validate_url_for_mode(self):
        self.url = _check_host_url(self.url, self.mode)
        return self


class GpuHostUpdate(BaseModel):
    url: Optional[str] = None
    source: Optional[GPU_SOURCES] = None
    enabled: Optional[bool] = None
    mode: Optional[HOST_MODES] = None

    @field_validator("url")
    @classmethod
    def _url(cls, v):
        if v is None:
            return None
        v_clean = v.strip()
        if v_clean == "" or v_clean.startswith("push://"):
            return v_clean
        return _check_url(v_clean)


def _host_out(h: GpuHost) -> dict:
    return {
        "name": h.name,
        "url": h.url,
        "source": h.source,
        "enabled": bool(h.enabled),
        "mode": getattr(h, "mode", "pull") or "pull",
        "has_token": bool(getattr(h, "token_hash", None)),
        "created_at": (h.created_at.isoformat() + "Z") if h.created_at else None,
    }


@router.get("/gpu-hosts")
async def list_gpu_hosts(session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> list:
    from sqlmodel import select

    rows = (await session.execute(select(GpuHost).order_by(GpuHost.name))).scalars().all()
    return [_host_out(h) for h in rows]


@router.post("/gpu-hosts", status_code=201)
async def create_gpu_host(body: GpuHostIn, session: AsyncSession = Depends(get_session),
                          user=Depends(require_admin)) -> dict:
    if await session.get(GpuHost, body.name):
        raise HTTPException(status_code=409, detail="a GPU host with this name already exists")
    if gpu_host_limit() is not None:  # skip the count on unlimited plans
        existing = (await session.execute(select(func.count()).select_from(GpuHost))).scalar()
        check_gpu_host_quota(int(existing or 0))
    row = GpuHost(name=body.name, url=body.url, source=body.source, enabled=body.enabled, mode=body.mode)
    session.add(row)
    await session.commit()
    poller._backoff.pop(f"gpu:{body.name}", None)
    return _host_out(row)


@router.put("/gpu-hosts/{name}")
async def update_gpu_host(name: str, body: GpuHostUpdate, session: AsyncSession = Depends(get_session),
                          user=Depends(require_admin)) -> dict:
    row = await session.get(GpuHost, name)
    if row is None:
        raise HTTPException(status_code=404, detail="GPU host not found")
    target_mode = body.mode or getattr(row, "mode", "pull") or "pull"
    if body.url is not None:
        try:
            _check_host_url(body.url, target_mode)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    for field in ("url", "source", "enabled", "mode"):
        value = getattr(body, field)
        if value is not None:
            setattr(row, field, value)
    session.add(row)
    await session.commit()
    poller._backoff.pop(f"gpu:{name}", None)
    return _host_out(row)


@router.post("/gpu-hosts/{name}/token")
async def rotate_gpu_host_token(name: str, session: AsyncSession = Depends(get_session),
                                user=Depends(require_admin)) -> dict:
    row = await session.get(GpuHost, name)
    if row is None:
        raise HTTPException(status_code=404, detail="GPU host not found")
    raw_token = secrets.token_urlsafe(32)
    row.token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    session.add(row)
    await session.commit()
    return {"name": row.name, "token": raw_token, "mode": getattr(row, "mode", "pull") or "pull"}


@router.post("/gpu-hosts/{name}/test")
async def test_gpu_host(name: str, session: AsyncSession = Depends(get_session),
                        user=Depends(require_admin)) -> dict:
    row = await session.get(GpuHost, name)
    if row is None:
        raise HTTPException(status_code=404, detail="GPU host not found")
    host_dict = {"name": row.name, "url": row.url, "source": row.source, "enabled": row.enabled}
    token = os.getenv("GPU_AGENT_TOKEN") or None
    t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
        try:
            result = await poller._fetch_host(client, host_dict, token)
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
    if result.get("status") == "ok":
        poller._backoff.pop(f"gpu:{name}", None)
        poller._hosts[name] = {**host_dict, **result, "fetched_at": poller._iso()}
        return {
            "ok": True,
            "status": "ok",
            "gpus_count": len(result.get("gpus", [])),
            "latency_ms": elapsed_ms,
            "message": f"Connected to {name}: {len(result.get('gpus', []))} GPUs detected ({elapsed_ms}ms)",
        }
    return {
        "ok": False,
        "status": result.get("status"),
        "error": result.get("error") or "Host probe failed",
        "latency_ms": elapsed_ms,
    }


@router.delete("/gpu-hosts/{name}")
async def delete_gpu_host(name: str, session: AsyncSession = Depends(get_session),
                          user=Depends(require_admin)) -> dict:
    row = await session.get(GpuHost, name)
    if row is None:
        raise HTTPException(status_code=404, detail="GPU host not found")
    await session.execute(
        update(ModelServer).where(ModelServer.gpu_host == name).values(gpu_host=None, gpu_indices=None)
    )
    await session.delete(row)
    await session.commit()
    _backends_cache.clear()
    poller._hosts.pop(name, None)
    await poller.forget_push_state(name, "host")
    return {"deleted": name}


class ServerGpuIn(BaseModel):
    gpu_host: Optional[str] = Field(default=None, pattern=_NAME_PATTERN)
    gpu_indices: Optional[List[int]] = None

    @field_validator("gpu_indices")
    @classmethod
    def _indices(cls, v):
        if v is None:
            return None
        if any(i < 0 for i in v) or len(set(v)) != len(v):
            raise ValueError("gpu_indices must be unique non-negative integers")
        return v


@router.put("/servers/{name}/gpu")
async def set_server_gpu(name: str, body: ServerGpuIn, session: AsyncSession = Depends(get_session),
                         user=Depends(require_admin)) -> dict:
    server = await session.get(ModelServer, name)
    if server is None:
        raise HTTPException(status_code=404, detail="model server not found")
    if body.gpu_host is not None and await session.get(GpuHost, body.gpu_host) is None:
        raise HTTPException(status_code=422, detail="gpu_host does not exist")
    server.gpu_host = body.gpu_host
    server.gpu_indices = body.gpu_indices if body.gpu_host else None
    session.add(server)
    await session.commit()
    _backends_cache.clear()
    return {"name": name, "gpu_host": server.gpu_host, "gpu_indices": server.gpu_indices}


# --------------------------------------------------------------------------- #
# Node hosts (Infrastructure Intelligence: CPU / RAM / disk / containers)
# --------------------------------------------------------------------------- #
class NodeHostIn(BaseModel):
    name: str = Field(pattern=_NAME_PATTERN)
    url: str = ""
    source: NODE_SOURCES
    enabled: bool = True
    mode: HOST_MODES = "pull"

    @model_validator(mode="after")
    def _validate_url_for_mode(self):
        self.url = _check_host_url(self.url, self.mode)
        return self


class NodeHostUpdate(BaseModel):
    url: Optional[str] = None
    source: Optional[NODE_SOURCES] = None
    enabled: Optional[bool] = None
    mode: Optional[HOST_MODES] = None

    @field_validator("url")
    @classmethod
    def _url(cls, v):
        if v is None:
            return None
        v_clean = v.strip()
        if v_clean == "" or v_clean.startswith("push://"):
            return v_clean
        return _check_url(v_clean)


def _node_out(h: NodeHost) -> dict:
    return {
        "name": h.name,
        "url": h.url,
        "source": h.source,
        "enabled": bool(h.enabled),
        "mode": getattr(h, "mode", "pull") or "pull",
        "has_token": bool(getattr(h, "token_hash", None)),
        "created_at": (h.created_at.isoformat() + "Z") if h.created_at else None,
        "updated_at": (h.updated_at.isoformat() + "Z") if h.updated_at else None,
    }


@router.get("/node-hosts", dependencies=_PRO_ONLY)
async def list_node_hosts(session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> list:
    from sqlmodel import select

    rows = (await session.execute(select(NodeHost).order_by(NodeHost.name))).scalars().all()
    return [_node_out(h) for h in rows]


@router.post("/node-hosts", status_code=201, dependencies=_PRO_ONLY)
async def create_node_host(body: NodeHostIn, session: AsyncSession = Depends(get_session),
                           user=Depends(require_admin)) -> dict:
    if await session.get(NodeHost, body.name):
        raise HTTPException(status_code=409, detail="a node with this name already exists")
    now = _utcnow()
    row = NodeHost(name=body.name, url=body.url, source=body.source, enabled=body.enabled,
                   mode=body.mode, created_at=now, updated_at=now)
    session.add(row)
    await session.commit()
    poller._backoff.pop(f"node:{body.name}", None)
    return _node_out(row)


@router.put("/node-hosts/{name}", dependencies=_PRO_ONLY)
async def update_node_host(name: str, body: NodeHostUpdate, session: AsyncSession = Depends(get_session),
                           user=Depends(require_admin)) -> dict:
    row = await session.get(NodeHost, name)
    if row is None:
        raise HTTPException(status_code=404, detail="node not found")
    target_mode = body.mode or getattr(row, "mode", "pull") or "pull"
    if body.url is not None:
        try:
            _check_host_url(body.url, target_mode)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    for field in ("url", "source", "enabled", "mode"):
        value = getattr(body, field)
        if value is not None:
            setattr(row, field, value)
    row.updated_at = _utcnow()
    session.add(row)
    await session.commit()
    poller._backoff.pop(f"node:{name}", None)
    return _node_out(row)


@router.post("/node-hosts/{name}/token", dependencies=_PRO_ONLY)
async def rotate_node_host_token(name: str, session: AsyncSession = Depends(get_session),
                                 user=Depends(require_admin)) -> dict:
    row = await session.get(NodeHost, name)
    if row is None:
        raise HTTPException(status_code=404, detail="node not found")
    raw_token = secrets.token_urlsafe(32)
    row.token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    row.updated_at = _utcnow()
    session.add(row)
    await session.commit()
    return {"name": row.name, "token": raw_token, "mode": getattr(row, "mode", "pull") or "pull"}


@router.post("/node-hosts/{name}/test", dependencies=_PRO_ONLY)
async def test_node_host(name: str, session: AsyncSession = Depends(get_session),
                         user=Depends(require_admin)) -> dict:
    row = await session.get(NodeHost, name)
    if row is None:
        raise HTTPException(status_code=404, detail="node not found")
    node_dict = {"name": row.name, "url": row.url, "source": row.source, "enabled": row.enabled}
    t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=3.0)) as client:
        try:
            result = await poller._fetch_node(client, node_dict)
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
    if result.get("status") == "ok":
        poller._backoff.pop(f"node:{name}", None)
        poller._nodes[name] = {**node_dict, **result, "fetched_at": poller._iso()}
        extra = (f"{len(result.get('containers') or [])} containers"
                 if result.get("source") == "cadvisor"
                 else f"mem {result.get('mem_used_pct')}% used")
        return {"ok": True, "status": "ok", "latency_ms": elapsed_ms,
                "message": f"Connected to {name}: {extra} ({elapsed_ms}ms)"}
    return {"ok": False, "status": result.get("status"),
            "error": result.get("error") or "Node probe failed", "latency_ms": elapsed_ms}


@router.delete("/node-hosts/{name}", dependencies=_PRO_ONLY)
async def delete_node_host(name: str, session: AsyncSession = Depends(get_session),
                           user=Depends(require_admin)) -> dict:
    row = await session.get(NodeHost, name)
    if row is None:
        raise HTTPException(status_code=404, detail="node not found")
    await session.delete(row)
    await session.commit()
    poller._nodes.pop(name, None)
    poller._backoff.pop(f"node:{name}", None)
    await poller.forget_push_state(name, "node")
    return {"deleted": name}


# --------------------------------------------------------------------------- #
# Kubernetes clusters (read-only tracking of models deployed there)
# --------------------------------------------------------------------------- #
def _check_api_url(v: str) -> str:
    v = (v or "").strip().rstrip("/")
    if v == k8s_mod.IN_CLUSTER:
        return v
    return _check_url(v)


class K8sClusterIn(BaseModel):
    name: str = Field(pattern=_NAME_PATTERN)
    api_url: str
    token: Optional[str] = None
    ca_cert: Optional[str] = None
    verify_tls: bool = True
    namespaces: List[str] = Field(default_factory=list, max_length=k8s_mod.MAX_NAMESPACES)
    scrape_metrics: bool = True
    enabled: bool = True

    @field_validator("api_url")
    @classmethod
    def _url(cls, v):
        return _check_api_url(v)

    @field_validator("namespaces")
    @classmethod
    def _ns(cls, v):
        out = [n.strip() for n in v or [] if n and n.strip()]
        for n in out:
            if not re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", n):
                raise ValueError(f"invalid namespace name: {n!r}")
        return out


class K8sClusterUpdate(BaseModel):
    api_url: Optional[str] = None
    token: Optional[str] = None          # empty string clears; masked value / omitted keeps
    ca_cert: Optional[str] = None
    verify_tls: Optional[bool] = None
    namespaces: Optional[List[str]] = None
    scrape_metrics: Optional[bool] = None
    enabled: Optional[bool] = None

    @field_validator("api_url")
    @classmethod
    def _url(cls, v):
        return None if v is None else _check_api_url(v)

    @field_validator("namespaces")
    @classmethod
    def _ns(cls, v):
        return None if v is None else K8sClusterIn._ns(v)


def _cluster_out(row: K8sCluster) -> dict:
    from ..services.secret_crypto import mask_secret

    return {
        "name": row.name,
        "api_url": row.api_url,
        "token": mask_secret(row.token) if row.token else None,
        "has_ca_cert": bool(row.ca_cert),
        "verify_tls": bool(row.verify_tls),
        "namespaces": list(row.namespaces or []),
        "scrape_metrics": bool(row.scrape_metrics),
        "enabled": bool(row.enabled),
        "created_at": (row.created_at.isoformat() + "Z") if row.created_at else None,
        "updated_at": (row.updated_at.isoformat() + "Z") if row.updated_at else None,
    }


@router.get("/k8s-clusters", dependencies=_PRO_ONLY)
async def list_k8s_clusters(session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> list:
    rows = (await session.execute(select(K8sCluster).order_by(K8sCluster.name))).scalars().all()
    return [_cluster_out(r) for r in rows]


@router.post("/k8s-clusters", status_code=201, dependencies=_PRO_ONLY)
async def create_k8s_cluster(body: K8sClusterIn, session: AsyncSession = Depends(get_session),
                             user=Depends(require_admin)) -> dict:
    if await session.get(K8sCluster, body.name):
        raise HTTPException(status_code=409, detail="a cluster with this name already exists")
    now = _utcnow()
    row = K8sCluster(name=body.name, api_url=body.api_url, token=(body.token or "").strip() or None,
                     ca_cert=(body.ca_cert or "").strip() or None, verify_tls=body.verify_tls,
                     namespaces=body.namespaces, scrape_metrics=body.scrape_metrics,
                     enabled=body.enabled, created_at=now, updated_at=now)
    session.add(row)
    await session.commit()
    return _cluster_out(row)


@router.put("/k8s-clusters/{name}", dependencies=_PRO_ONLY)
async def update_k8s_cluster(name: str, body: K8sClusterUpdate, session: AsyncSession = Depends(get_session),
                             user=Depends(require_admin)) -> dict:
    from ..services.secret_crypto import is_masked

    row = await session.get(K8sCluster, name)
    if row is None:
        raise HTTPException(status_code=404, detail="cluster not found")
    updates = body.model_dump(exclude_unset=True)
    if "token" in updates:
        tok = (updates.pop("token") or "").strip()
        if not is_masked(tok):
            row.token = tok or None
    if "ca_cert" in updates:
        row.ca_cert = (updates.pop("ca_cert") or "").strip() or None
    for field, value in updates.items():
        if value is not None:
            setattr(row, field, value)
    row.updated_at = _utcnow()
    session.add(row)
    await session.commit()
    return _cluster_out(row)


@router.post("/k8s-clusters/{name}/test", dependencies=_PRO_ONLY)
async def test_k8s_cluster(name: str, session: AsyncSession = Depends(get_session),
                           user=Depends(require_admin)) -> dict:
    row = await session.get(K8sCluster, name)
    if row is None:
        raise HTTPException(status_code=404, detail="cluster not found")
    cluster = k8s_mod.cluster_dict(row)
    await session.close()  # no pooled connection held across cluster I/O
    t0 = time.monotonic()
    result = await k8s_mod.fetch_cluster({**cluster, "enabled": True}, deadline_s=20.0)
    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
    if result.get("status") == "ok":
        if cluster["enabled"]:
            k8s_mod._clusters[name] = result
        wl = result.get("workloads") or []
        return {"ok": True, "status": "ok", "latency_ms": elapsed_ms, "warnings": result.get("warnings"),
                "message": f"Connected to {name}: {len(wl)} inference workloads"
                           f"{' · CRDs: ' + ', '.join(result['crds']) if result.get('crds') else ''} ({elapsed_ms}ms)"}
    return {"ok": False, "status": result.get("status"), "error": result.get("error") or "cluster probe failed",
            "warnings": result.get("warnings"), "latency_ms": elapsed_ms}


@router.delete("/k8s-clusters/{name}", dependencies=_PRO_ONLY)
async def delete_k8s_cluster(name: str, session: AsyncSession = Depends(get_session),
                             user=Depends(require_admin)) -> dict:
    row = await session.get(K8sCluster, name)
    if row is None:
        raise HTTPException(status_code=404, detail="cluster not found")
    await session.delete(row)
    await session.commit()
    k8s_mod.forget(name)
    return {"deleted": name}


# --------------------------------------------------------------------------- #
# Integrations (export to Langfuse, SigNoz, OpenObserve, Grafana, Phoenix, ...)
# --------------------------------------------------------------------------- #
class IntegrationIn(BaseModel):
    enabled: bool = True
    config: dict[str, str] = Field(default_factory=dict)
    secrets: dict[str, str] = Field(default_factory=dict)   # non-empty value = set/replace
    clear_secrets: List[str] = Field(default_factory=list)  # explicit removal; omission keeps the stored value


def _prom_card() -> dict:
    import os
    from .export.prometheus import prometheus_enabled, prometheus_status

    token_set = bool(os.getenv("OBS_METRICS_TOKEN", "").strip())
    scrape = (
        "scrape_configs:\n"
        "  - job_name: llm-gateway\n"
        "    metrics_path: /metrics\n"
        + ("    authorization:\n      type: Bearer\n      credentials: <OBS_METRICS_TOKEN>\n" if token_set else "")
        + "    static_configs:\n      - targets: ['<gateway-host>:6130']\n"
    )
    return {
        "name": "prometheus", "builtin": True, "title": "Prometheus (pull)",
        "description": "Scrape GET /metrics with Prometheus, Grafana Agent/Alloy or VictoriaMetrics. Always on unless OBS_PROMETHEUS=false.",
        "docs": "https://prometheus.io/docs/prometheus/latest/configuration/configuration/#scrape_config",
        "signals": ["metrics"], "enabled": prometheus_enabled(), "source": "env",
        "token_set": token_set, "scrape_config": scrape,
        "howto": [
            "Add the scrape job below to prometheus.yml (replace the host).",
            "Grafana: add that Prometheus as a data source, then import grafana/llm-gateway-dashboard.json from the repo.",
            "Control: OBS_PROMETHEUS, OBS_METRICS_TOKEN and OBS_METRICS_ALLOW_ANONYMOUS are environment settings.",
        ],
        "status": prometheus_status(),
    }


async def _load_rows(session) -> dict:
    from sqlmodel import select
    from ..models import ObsIntegration

    rows = (await session.execute(select(ObsIntegration))).scalars().all()
    return {r.name: r for r in rows}


def _catalog(rows: dict) -> list[dict]:
    from .export import manager
    from .export.presets import META
    from .export.sinks import configured_names, sinks_status

    runtime = manager.runtime_status()
    traces_only = {"phoenix", "langfuse", "langsmith"}
    env_names = {s["name"] for s in sinks_status() if s.get("source") == "env" and s["name"] != "prometheus"}
    out = []
    for name in sorted(META):
        meta = META[name]
        row = rows.get(name)
        env = manager.row_env(row) if row else {}
        fields = []
        for f in meta["fields"]:
            item = dict(f)
            if f["secret"]:
                item["set"] = bool(env.get(f["key"]))
            else:
                item["value"] = env.get(f["key"], "")
            fields.append(item)
        rt = runtime.get(name) or {}
        out.append({
            "name": name, "builtin": False, "title": meta["title"], "description": meta["description"],
            "docs": meta["docs"], "howto": meta["howto"], "fields": fields,
            "signals": ["traces"] if name in traces_only else ["traces", "metrics"],
            "configured": row is not None, "enabled": bool(row.enabled) if row else False,
            "active": bool(rt.get("active")), "mode": rt.get("mode"),
            "status": rt.get("status"), "error": rt.get("error"),
            "env_configured": name in env_names or name in configured_names(),
            "updated_at": (row.updated_at.isoformat() + "Z") if row and row.updated_at else None,
        })
    return out


@router.get("/integrations")
async def list_integrations(session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> dict:
    # Without the "integrations" license only the Prometheus card stays visible: it documents the
    # env-configured pull scraping (/metrics is never gated), so community users can still set it up.
    if not capability("integrations"):
        await session.close()
        return {"integrations": [_prom_card()], "gated": True}

    rows = await _load_rows(session)
    await session.close()
    return {"integrations": [_prom_card()] + _catalog(rows)}


def _validate_input(name: str, body: IntegrationIn) -> None:
    from .export import manager

    allowed = manager.allowed_keys(name)
    if not allowed:
        raise HTTPException(status_code=404, detail=f"unknown integration '{name}'")
    for key, value in list(body.config.items()) + list(body.secrets.items()):
        if key not in allowed:
            raise HTTPException(status_code=422, detail=f"unknown field {key!r} for {name}")
        if len(value) > 2048:
            raise HTTPException(status_code=422, detail=f"{key} is too long")
    for key in body.secrets:
        if not allowed[key]["secret"]:
            raise HTTPException(status_code=422, detail=f"{key} is not a secret field; send it under config")
    for key in body.config:
        if allowed[key]["secret"]:
            raise HTTPException(status_code=422, detail=f"{key} is a secret field; send it under secrets")
    for key in body.clear_secrets:
        if key not in allowed or not allowed[key]["secret"]:
            raise HTTPException(status_code=422, detail=f"cannot clear {key!r}")
    for key, value in body.config.items():
        v = value.strip()
        if v and ("ENDPOINT" in key or key.endswith("_URL") or key.endswith("_HOST")):
            try:
                _check_url(v)
            except ValueError:
                raise HTTPException(status_code=422, detail=f"{allowed[key]['label']} must be an http(s) URL") from None


def _merged_env(name: str, row, body: IntegrationIn) -> dict:
    """Stored values with the request applied on top (blank secrets keep the stored value)."""
    from .export import manager

    env = manager.row_env(row) if row else {}
    for key, value in body.config.items():
        if value.strip():
            env[key] = value.strip()
        else:
            env.pop(key, None)
    for key, value in body.secrets.items():
        if value.strip():
            env[key] = value.strip()
    for key in body.clear_secrets:
        env.pop(key, None)
    return env


@router.put("/integrations/{name}", dependencies=[Depends(require_gate("integrations")), *_PRO_ONLY])
async def save_integration(name: str, body: IntegrationIn, session: AsyncSession = Depends(get_session),
                           user=Depends(require_admin)) -> dict:
    from .export import manager
    from .export.presets import PresetError, resolve
    from ..models import ObsIntegration

    _validate_input(name, body)
    allowed = manager.allowed_keys(name)
    row = await session.get(ObsIntegration, name)
    env = _merged_env(name, row, body)
    try:
        resolve(name, env)  # reject incomplete config before storing it
    except PresetError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    plain = {k: v for k, v in env.items() if not allowed.get(k, {}).get("secret")}
    secret = {k: v for k, v in env.items() if allowed.get(k, {}).get("secret")}
    if row is None:
        row = ObsIntegration(name=name)
    row.enabled = body.enabled
    row.config = plain
    row.secrets_enc = manager._encrypt_secrets(secret)
    row.updated_at = _utcnow()
    row.updated_by = getattr(user, "email", None)
    session.add(row)
    await session.commit()
    await session.close()
    await manager.load_and_apply()
    return {"saved": name, "enabled": body.enabled}


class IntegrationToggle(BaseModel):
    enabled: bool


@router.post("/integrations/{name}/enabled", dependencies=[Depends(require_gate("integrations")), *_PRO_ONLY])
async def toggle_integration(name: str, body: IntegrationToggle, session: AsyncSession = Depends(get_session),
                             user=Depends(require_admin)) -> dict:
    from .export import manager
    from ..models import ObsIntegration

    row = await session.get(ObsIntegration, name)
    if row is None:
        raise HTTPException(status_code=404, detail="integration is not configured yet")
    row.enabled = body.enabled
    row.updated_at = _utcnow()
    session.add(row)
    await session.commit()
    await session.close()
    await manager.load_and_apply()
    return {"name": name, "enabled": body.enabled}


@router.delete("/integrations/{name}", dependencies=[Depends(require_gate("integrations")), *_PRO_ONLY])
async def delete_integration(name: str, session: AsyncSession = Depends(get_session),
                             user=Depends(require_admin)) -> dict:
    from .export import manager
    from ..models import ObsIntegration

    row = await session.get(ObsIntegration, name)
    if row is None:
        raise HTTPException(status_code=404, detail="integration is not configured")
    await session.delete(row)
    await session.commit()
    await session.close()
    await manager.load_and_apply()
    return {"deleted": name}


def _test_span_bytes() -> bytes:
    """One OTLP-encoded span. Built directly (not through a TracerProvider) so it works even when
    OTEL_SDK_DISABLED is set in the process, which would turn real spans into no-ops."""
    import os
    import time as _time
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.sdk.util.instrumentation import InstrumentationScope
    from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

    now = _time.time_ns()
    ctx = SpanContext(trace_id=int.from_bytes(os.urandom(16), "big") or 1, span_id=int.from_bytes(os.urandom(8), "big") or 1,
                      is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED))
    span = ReadableSpan(
        name="llm-gateway integration test", context=ctx, parent=None,
        resource=Resource.create({"service.name": "llm-gateway"}),
        attributes={"openinference.span.kind": "LLM", "llm.model_name": "integration-test",
                    "gen_ai.system": "llm-gateway",
                    "input.value": "Integration test from the LLM Gateway admin page."},
        kind=SpanKind.INTERNAL, status=Status(StatusCode.OK), start_time=now - 1_000_000, end_time=now,
        instrumentation_scope=InstrumentationScope("llm_gateway.integration_test"),
    )
    return encode_spans([span]).SerializePartialToString()


@router.post("/integrations/{name}/test", dependencies=[Depends(require_gate("integrations")), *_PRO_ONLY])
async def test_integration(name: str, body: IntegrationIn | None = None, session: AsyncSession = Depends(get_session),
                           user=Depends(require_admin)) -> dict:
    """Send one real span to the integration's traces endpoint and report what the backend said.
    Uses the submitted (unsaved) values on top of the stored ones, so a form can be tried first."""
    import time as _time

    import httpx
    from ..models import ObsIntegration
    from .export.presets import PresetError, resolve
    from .export.sinks import redact_url

    body = body or IntegrationIn()
    _validate_input(name, body)
    row = await session.get(ObsIntegration, name)
    await session.close()
    try:
        preset = resolve(name, _merged_env(name, row, body))
    except PresetError as exc:
        return {"ok": False, "stage": "config", "message": str(exc)}
    if preset.traces is None:
        return {"ok": False, "stage": "config", "message": "this integration has no traces endpoint to test"}
    headers = {**preset.traces.headers, "Content-Type": "application/x-protobuf"}
    t0 = _time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0), follow_redirects=False) as client:
            r = await client.post(preset.traces.endpoint, content=_test_span_bytes(), headers=headers)
    except httpx.TimeoutException:
        return {"ok": False, "stage": "network", "message": "timed out connecting to the endpoint",
                "endpoint": redact_url(preset.traces.endpoint)}
    except httpx.HTTPError as exc:
        return {"ok": False, "stage": "network", "message": redact_url(f"{type(exc).__name__}: {exc}")[:300],
                "endpoint": redact_url(preset.traces.endpoint)}
    ms = round((_time.monotonic() - t0) * 1000)
    hint = {401: "credentials rejected", 403: "credentials rejected or not allowed",
            404: "endpoint path not found (check the URL / region)", 415: "backend refused protobuf OTLP"}.get(r.status_code)
    return {"ok": 200 <= r.status_code < 300, "stage": "http", "status_code": r.status_code, "latency_ms": ms,
            "endpoint": redact_url(preset.traces.endpoint),
            "message": "span accepted" if r.is_success else (hint or r.text[:200] or f"HTTP {r.status_code}")}


# --------------------------------------------------------------------------- #
# Agent intelligence: runs, steps (waterfall), per-agent summary
# --------------------------------------------------------------------------- #
@router.get("/agent-runs", dependencies=_PRO_ONLY)
async def agent_runs(limit: int = 50, agent: Optional[str] = None,
                     status: Optional[str] = None,
                     user=Depends(require_manager)) -> dict:
    from .agents import agent_run_queries

    limit = max(1, min(limit, 200))
    if status not in ("active", "completed", "failed"):
        status = None
    return {"runs": await agent_run_queries(limit=limit, agent=agent, status=status)}


@router.get("/agent-runs/{run_id}", dependencies=_PRO_ONLY)
async def agent_run_detail(run_id: str, user=Depends(require_manager)) -> dict:
    from .agents import agent_run_detail as _detail

    data = await _detail(run_id[:64])
    if data is None:
        raise HTTPException(status_code=404, detail="Unknown run")
    return data


@router.get("/agent-runs/{run_id}/timeline", dependencies=_PRO_ONLY)
async def agent_run_timeline(run_id: str, user=Depends(require_manager)) -> dict:
    from .agents import agent_run_timeline as _timeline

    data = await _timeline(run_id[:64])
    if data is None:
        raise HTTPException(status_code=404, detail="Unknown run")
    return data


@router.get("/agents/summary", dependencies=_PRO_ONLY)
async def agents_summary(hours: int = 1, user=Depends(require_manager)) -> dict:
    from .agents import agents_summary as _summary

    return await _summary(hours=max(1, min(hours, 168)))


@router.get("/agent-insights", dependencies=_PRO_ONLY)
async def agent_insights(hours: int = 24, user=Depends(require_manager)) -> dict:
    """Leaderboards + run anomalies for the Agent Intelligence tab."""
    from .insights import detect_recent_anomalies, leaderboards

    lb = await leaderboards(hours=hours)
    anomalies = await detect_recent_anomalies(hours=min(max(hours, 1), 24))
    return {"leaderboards": lb, "anomalies": anomalies}


@router.get("/agent-runs/{run_id}/compare", dependencies=_PRO_ONLY)
async def agent_run_compare(run_id: str, user=Depends(require_manager)) -> dict:
    """This run vs the agent's trailing baselines (robust p50, log-space)."""
    from .insights import compare_run

    data = await compare_run(run_id[:64])
    if data is None:
        raise HTTPException(status_code=404, detail="Unknown run")
    return data


# --------------------------------------------------------------------------- #
# Port access: who hit the model-serving ports directly (bypass detection)
# --------------------------------------------------------------------------- #
@router.get("/port-access")
async def port_access(refresh: bool = False, user=Depends(require_manager)) -> dict:
    """Direct/proxy hits on model-serving ports, joined with gateway routing.

    The GPU agent reports every connection it saw on the ports its models
    actually serve (``llm-gw-agent --watch-ports``); the gateway's URL ledger
    remembers which of those host:ports it routed to itself. A peer the gateway
    cannot account for is reported as ``unexplained`` — that is a request that
    reached the model without going through the gateway's auth, rate limits
    or logging, whether it came straight to the port or via nginx.
    """
    from ..services import port_access_service

    return await port_access_service.get_report(use_cache=not refresh)


@router.get("/agents/health")
async def agent_trace_health(user=Depends(require_manager)) -> dict:
    """Runtime diagnostics for AgentRecorder queue, flushes, drops, and entitlement mode."""
    from .agents import get_agent_trace_health

    return get_agent_trace_health()


@router.get("/port-access/traces")
async def port_access_traces(
    limit: int = Query(100, ge=1, le=500),
    host: Optional[str] = None,
    unexplained_only: bool = False,
    user=Depends(require_manager),
) -> dict:
    """Recent recorded direct port access & unattributed GPU load traces."""
    from ..services import port_access_service

    traces = await port_access_service.aget_direct_traces(
        limit=limit,
        host=host,
        unexplained_only=unexplained_only,
    )
    return {"traces": traces, "total": len(traces)}


class _ExplainKeyRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)


@router.get("/port-access/diagnostics")
async def port_access_diagnostics(user=Depends(require_manager)) -> dict:
    """Pipeline diagnostics explaining why port-access events were recorded or excluded."""
    from ..services import port_access_service

    return port_access_service.get_direct_trace_diagnostics()


@router.post("/port-access/explain")
async def port_access_explain_post(
    body: _ExplainKeyRequest, user=Depends(require_manager)
) -> dict:
    """Map a raw API key to its token hash. POST keeps the key out of URLs and access logs."""
    from ..services import port_access_service

    return {"key_hash": port_access_service.explain_key_hash(body.key)}


@router.get("/port-access/explain", deprecated=True)
async def port_access_explain(key: str, user=Depends(require_manager)) -> dict:
    """Deprecated: the key lands in access logs. Use POST with ``{"key": ...}``."""
    from ..services import port_access_service

    return {"key_hash": port_access_service.explain_key_hash(key)}
