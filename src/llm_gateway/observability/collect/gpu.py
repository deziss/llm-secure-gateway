"""GPU sources, parsed into one shape, plus GPU-to-server attribution.

Every source yields GPU dicts with the same keys (see `_gpu`). Exporters without a
per-process list (dcgm, nvidia_gpu_exporter, AMD) report `processes: None`, which the
UI shows as "n/a". Only the llm-gpu-agent gives per-process data.

Units: utilisation is percent (0..100) everywhere; memory is MiB; power is watts.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from . import promtext
from .groups import normalize

logger = logging.getLogger(__name__)

MIB = 1024 * 1024

# AMD device-metrics-exporter metric names. NOT yet verified against a live exporter:
# confirm these (and the gpu_id label) against the exporter docs before relying on them.
# VRAM values are assumed to be MB and are treated as MiB.
AMD_METRICS = {
    "util": "gpu_gfx_activity",
    "vram_used": "gpu_used_vram",
    "vram_total": "gpu_total_vram",
    "temp": "gpu_edge_temperature",
    "power": "gpu_average_socket_power",
}
AMD_ID_LABEL = "gpu_id"

DCGM_METRICS = {
    "util": "DCGM_FI_DEV_GPU_UTIL",
    "fb_used": "DCGM_FI_DEV_FB_USED",
    "fb_free": "DCGM_FI_DEV_FB_FREE",
    "temp": "DCGM_FI_DEV_GPU_TEMP",
    "power": "DCGM_FI_DEV_POWER_USAGE",
    # Extended telemetry (DCGM exporter field group "gpu_watch"/"custom"):
    "clock_sm": "DCGM_FI_DEV_SM_CLOCK",               # MHz
    "clock_mem": "DCGM_FI_DEV_MEM_CLOCK",             # MHz
    "ecc_dbe": "DCGM_FI_DEV_ECC_DBE_VOL_TOTAL_TOTAL",  # cumulative double-bit ECC errors
    "xid": "DCGM_FI_DEV_XID_ERRORS",                  # most recent XID code; non-zero = error
    "power_limit": "DCGM_FI_DEV_POWER_MGMT_LIMIT",    # watts, best-effort
}

NVIDIA_EXPORTER_METRICS = {
    "util": "nvidia_smi_utilization_gpu_ratio",   # 0..1 ratio
    "mem_used": "nvidia_smi_memory_used_bytes",
    "mem_total": "nvidia_smi_memory_total_bytes",
    "temp": "nvidia_smi_temperature_gpu",
    "power": "nvidia_smi_power_draw_watts",
    "power_limit": "nvidia_smi_power_limit_watts",
    # Plausible names from the nicolerenoux/nvidia-smi-exporter schema; absent ones are fine.
    "clock_sm": "nvidia_smi_clocks_current_sm_mhz",
    "clock_mem": "nvidia_smi_clocks_current_memory_mhz",
    "ecc_dbe": "nvidia_smi_ecc_errors_double_aggregate_total",
}

SOURCES = ("agent", "dcgm", "nvidia_smi_exporter", "amd_exporter")


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # NaN -> None


def _xid_error(xid_code: Any) -> int | None:
    """DCGM DCGM_FI_DEV_XID_ERRORS carries the most recent XID code: non-zero means an
    error occurred. Returns 1/0 when the metric was present, None when it was absent."""
    code = _num(xid_code)
    return None if code is None else (1 if code != 0 else 0)


def _gpu(host: str, index: Any, *, uuid: str | None = None, name: str | None = None, vendor: str,
         util_pct: Any = None, mem_used_mib: Any = None, mem_total_mib: Any = None,
         temp_c: Any = None, power_w: Any = None, power_limit_w: Any = None,
         clock_sm_mhz: Any = None, clock_mem_mhz: Any = None, ecc_dbe: Any = None,
         xid_error: Any = None, processes: list | None = None) -> dict:
    used = _num(mem_used_mib)
    total = _num(mem_total_mib)
    mem_pct = (used / total * 100.0) if (used is not None and total) else None
    try:
        idx = int(index)
    except (TypeError, ValueError):
        idx = index
    return {
        "host": host,
        "index": idx,
        "uuid": uuid or None,
        "name": name or None,
        "vendor": vendor,
        "util_pct": _num(util_pct),
        "mem_util_pct": mem_pct,
        "mem_used_mib": used,
        "mem_total_mib": total,
        "temp_c": _num(temp_c),
        "power_w": _num(power_w),
        "power_limit_w": _num(power_limit_w),
        "clock_sm_mhz": _num(clock_sm_mhz),
        "clock_mem_mhz": _num(clock_mem_mhz),
        "ecc_dbe": _num(ecc_dbe),
        "xid_error": xid_error,
        "processes": processes,
    }


def parse_agent(obj: dict, host: str) -> list[dict]:
    """llm-gpu-agent /v1/gpu JSON. Processes are nested under each GPU.

    The agent stamps each process with the engine it belongs to (name from the process table,
    e.g. "ollama" or "vllm") and the model names visible on its command line. Both are
    advisory until attribute_processes() confirms them against the host's `engines` block.
    """
    out = []
    for g in (obj or {}).get("gpus") or []:
        procs = []
        for p in g.get("processes") or []:
            procs.append({
                "pid": p.get("pid"),
                "name": p.get("name"),
                "used_mib": _num(p.get("used_mib")),
                "model_hint": p.get("model_hint") or None,
                "container_id": p.get("container_id") or None,
                "engine": p.get("engine") or None,
                "model_hints": [m for m in (p.get("model_hints") or []) if m][:16],
                "engine_models": None,
                "engine_url": None,
                "server": None,
            })
        out.append(_gpu(
            host, g.get("index"), uuid=g.get("uuid"), name=g.get("name"), vendor=g.get("vendor") or "nvidia",
            util_pct=g.get("util_pct"), mem_used_mib=g.get("mem_used_mib"), mem_total_mib=g.get("mem_total_mib"),
            temp_c=g.get("temp_c"), power_w=g.get("power_w"), power_limit_w=g.get("power_limit_w"),
            clock_sm_mhz=g.get("clock_sm_mhz"), clock_mem_mhz=g.get("clock_mem_mhz"),
            ecc_dbe=g.get("ecc_dbe"),
            xid_error=(None if g.get("xid_error") is None else (1 if g.get("xid_error") else 0)),
            processes=procs,
        ))
    return out


def parse_inference(obj: dict) -> list[dict]:
    """KV-cache readings from the agent's `inference` block, one row per engine.

    The agent scrapes each engine over loopback, so these exist even when the gateway cannot
    reach the engine's /metrics. Only direct measurements in 0..1 count; estimates are dropped.
    """
    out = []
    rows = (obj or {}).get("inference")
    for snap in rows if isinstance(rows, list) else []:
        if not isinstance(snap, dict):
            continue
        cache = snap.get("cache") if isinstance(snap.get("cache"), dict) else {}
        meta = snap.get("collection") if isinstance(snap.get("collection"), dict) else {}
        util = _num(cache.get("utilization"))
        if util is None or not 0.0 <= util <= 1.0 or meta.get("confidence") != "direct":
            continue
        port = snap.get("port")
        out.append({
            "engine": str(snap.get("engine") or "") or None,
            "model": str(snap.get("model") or "") or None,
            "port": port if isinstance(port, int) else None,
            "kv_cache_pct": round(util * 100.0, 1),
        })
    return out


def parse_dcgm(text: str, host: str) -> list[dict]:
    devs = promtext.by_device(promtext.parse(text), "gpu", DCGM_METRICS)
    out = []
    for dev, e in devs.items():
        lab = e["labels"]
        used, free = _num(e.get("fb_used")), _num(e.get("fb_free"))
        total = used + free if (used is not None and free is not None) else None
        out.append(_gpu(host, dev, uuid=lab.get("UUID"), name=lab.get("modelName"), vendor="nvidia",
                        util_pct=e.get("util"), mem_used_mib=used, mem_total_mib=total,
                        temp_c=e.get("temp"), power_w=e.get("power"), power_limit_w=e.get("power_limit"),
                        clock_sm_mhz=e.get("clock_sm"), clock_mem_mhz=e.get("clock_mem"),
                        ecc_dbe=e.get("ecc_dbe"), xid_error=_xid_error(e.get("xid"))))
    return out


def parse_nvidia_exporter(text: str, host: str) -> list[dict]:
    devs = promtext.by_device(promtext.parse(text), "index", NVIDIA_EXPORTER_METRICS)
    out = []
    for dev, e in devs.items():
        lab = e["labels"]
        util = _num(e.get("util"))
        used = _num(e.get("mem_used"))
        total = _num(e.get("mem_total"))
        out.append(_gpu(host, dev, uuid=lab.get("uuid"), name=lab.get("name"), vendor="nvidia",
                        util_pct=util * 100.0 if util is not None else None,
                        mem_used_mib=used / MIB if used is not None else None,
                        mem_total_mib=total / MIB if total is not None else None,
                        temp_c=e.get("temp"), power_w=e.get("power"), power_limit_w=e.get("power_limit"),
                        clock_sm_mhz=e.get("clock_sm"), clock_mem_mhz=e.get("clock_mem"),
                        ecc_dbe=e.get("ecc_dbe")))
    return out


def parse_amd(text: str, host: str) -> list[dict]:
    devs = promtext.by_device(promtext.parse(text), AMD_ID_LABEL, AMD_METRICS)
    out = []
    for dev, e in devs.items():
        lab = e["labels"]
        out.append(_gpu(host, dev, uuid=lab.get("gpu_uuid") or lab.get("uuid"), name=lab.get("card_model") or lab.get("model"),
                        vendor="amd", util_pct=e.get("util"), mem_used_mib=e.get("vram_used"),
                        mem_total_mib=e.get("vram_total"), temp_c=e.get("temp"), power_w=e.get("power")))
    return out


PARSERS = {
    "dcgm": parse_dcgm,
    "nvidia_smi_exporter": parse_nvidia_exporter,
    "amd_exporter": parse_amd,
}


def _same_model(a: str, b: str) -> bool:
    """Model names compared on letters and digits only ("Qwen3-30B-A3B" == "qwen-3-30b-a3b")."""
    ka, kb = re.sub(r"[^a-z0-9]", "", normalize(a)), re.sub(r"[^a-z0-9]", "", normalize(b))
    return bool(ka) and ka == kb


def _hostname(url: str | None) -> str | None:
    try:
        return (urlparse(url or "").hostname or "").lower() or None
    except ValueError:
        return None


def effective_host(server: dict, hosts: list[dict]) -> str | None:
    """The GPU host a server runs on: the explicit link, else the host that shares its IP/hostname.

    The automatic match means a second server on the same machine (another port) needs no manual
    link. An explicit link always wins, so a wrong link is the operator's to fix, not ours to guess.
    """
    if server.get("gpu_host"):
        return server["gpu_host"]
    mine = _hostname(server.get("url") or server.get("base_url"))
    if not mine:
        return None
    for h in hosts:
        if _hostname(h.get("url")) == mine:
            return h.get("name")
    return None


def _engines_by_pid(host: dict) -> dict[Any, dict]:
    """pid -> engine record, from the agent's `engines` block (empty for non-agent sources)."""
    idx: dict[Any, dict] = {}
    for engine in host.get("engines") or []:
        for pid in engine.get("pids") or []:
            idx.setdefault(pid, engine)
    return idx


def _proc_models(p: dict) -> list[str]:
    """Every model name this process may be serving: its command-line hints plus whatever the
    engine that owns the pid advertises. Ollama runners, Ray actors and containerised servers
    have opaque command lines, so only the engine's own model list can name them."""
    out: list[str] = []
    for candidate in [p.get("model_hint"), *(p.get("model_hints") or [])]:
        if candidate and candidate not in out:
            out.append(str(candidate))
    for m in p.get("engine_models") or []:
        if m and m not in out:
            out.append(str(m))
    return out


def _serves(p: dict, model: str) -> bool:
    return any(_same_model(candidate, model) for candidate in _proc_models(p))


def _deploy_of_engine(engine: dict) -> dict:
    """How this engine was launched, in the field names the gateway uses (empty when unstated)."""
    flags = engine.get("deploy_flags") or {}
    out: dict = {}
    if flags.get("enable_prefix_caching") is not None:
        out["deploy_prefix_caching"] = bool(flags["enable_prefix_caching"])
    if flags.get("speculative_decoding") is not None:
        out["deploy_spec_decode"] = bool(flags["speculative_decoding"])
    return out


def _deploy_for_target(target: dict, engines: list[dict]) -> dict:
    """Deploy flags of the engine record that serves this server's models.

    Two servers on one host are told apart by the models their engines advertise; when the
    server names no models, a lone engine is still unambiguous, and several ones are not.
    """
    models = list(target.get("models") or [])
    merged: dict = {}
    for engine in engines:
        if models:
            served = engine.get("models") or []
            if not any(_same_model(m, s) for m in models for s in served):
                continue
        elif len(engines) > 1:
            continue
        merged.update(_deploy_of_engine(engine))
    return merged


def publish_deploy_flags(targets: list[dict], servers: list[dict]) -> None:
    """Copy what the agent read off the engine's command line onto the live server dicts.

    The API reads the servers store, not the config targets, so the deployment flags have to be
    handed over. The fields are always written: a dashboard must be able to tell "the agent told
    us nothing" (None) from "the agent never answered" (field absent on an unreachable server).
    """
    by_name = {t.get("name"): t for t in targets}
    for srv in servers:
        t = by_name.get(srv.get("name")) or {}
        srv["deploy_prefix_caching"] = t.get("deploy_prefix_caching")
        srv["deploy_spec_decode"] = t.get("deploy_spec_decode")


def attribute_processes(targets: list[dict], hosts: list[dict]) -> None:
    """Set process["server"] (and the engine facts behind it) in place.

    A process belongs to a server when a model it serves normalises to one of that server's
    models and the server is bound to the same host. Models come from the command line, or
    from the engine that owns the pid when the command line does not name the model.

    Each server target also picks up how its engine was launched (deploy_prefix_caching,
    deploy_spec_decode) from the same agent record, so a missing efficiency counter can be
    explained by the command line instead of guessed at.
    """
    by_host: dict[str, list[dict]] = {}
    for t in targets:
        t.setdefault("deploy_prefix_caching", None)
        t.setdefault("deploy_spec_decode", None)
        name = effective_host(t, hosts)
        if name:
            by_host.setdefault(name, []).append(t)
    for host in hosts:
        servers_on_host = by_host.get(host.get("name"), [])
        by_pid = _engines_by_pid(host)
        for t in servers_on_host:
            t.update(_deploy_for_target(t, list(host.get("engines") or [])))
        for gpu_row in host.get("gpus") or []:
            for p in gpu_row.get("processes") or []:
                p["server"] = None
                p["engine_models"] = None
                engine = by_pid.get(p.get("pid"))
                if engine is not None:
                    p["engine"] = engine.get("kind") or p.get("engine")
                    p["engine_models"] = list(engine.get("models") or [])
                    p["engine_url"] = (engine.get("urls") or [None])[0]
                for name in _proc_models(p):
                    match = next(
                        (t["name"] for t in servers_on_host
                         if any(_same_model(name, m) for m in t.get("models") or [])), None)
                    if match:
                        p["server"] = match
                        break


# A push host keeps its last state when it goes silent; older KV readings are not shown as live.
INFERENCE_MAX_AGE_S = 120.0


def _inference_rows(host: dict) -> list[dict]:
    """The host's KV readings, or [] when the host is down or its state is stale."""
    if host.get("status") != "ok" or not host.get("inference"):
        return []
    try:
        fetched = datetime.fromisoformat(str(host.get("fetched_at")))
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
    except ValueError:
        return []
    if (datetime.now(timezone.utc) - fetched).total_seconds() > INFERENCE_MAX_AGE_S:
        return []
    return host["inference"]


def _url_port(url: str | None) -> int | None:
    try:
        return urlparse(url or "").port
    except ValueError:
        return None


def _server_models(server: dict) -> list[str]:
    names = [*(server.get("models") or []), *(server.get("model_stats") or {})]
    for lm in server.get("loaded_models") or []:
        names.append(lm.get("name") if isinstance(lm, dict) else lm)
    return [n for n in names if isinstance(n, str) and n]


def _kv_rows_for(server: dict, host: dict, neighbours: list[dict]) -> list[dict]:
    """The readings that belong to one server: by port, else by model, else the only pair."""
    rows = _inference_rows(host)
    url = server.get("url") or server.get("base_url")
    # Compare ports only when the server is addressed on this host, not through a proxy.
    if _hostname(url) and _hostname(url) == _hostname(host.get("url")):
        by_port = [r for r in rows if r.get("port") and r["port"] == _url_port(url)]
        if by_port:
            return by_port

    def claims(srv: dict, row: dict) -> bool:
        return any(_same_model(row.get("model") or "", m) for m in _server_models(srv))

    mine = [r for r in rows if claims(server, r)]
    if mine:
        # Two servers with the same model: without a port match, whose reading is it?
        shared = any(claims(other, r) for other in neighbours for r in mine)
        return [] if shared else mine
    return rows if len(rows) == 1 and not neighbours else []


def apply_agent_kv(servers: list[dict], hosts: list[dict]) -> None:
    """Fill kv_cache_pct from the GPU agent where the gateway's own scrape has none.

    The gateway's scrape always wins. A value filled here is marked kv_cache_source="agent"
    and is recomputed on every call, so it disappears when the agent stops reporting it.
    """
    by_name = {h.get("name"): h for h in hosts}
    placed = [(s, effective_host(s, hosts)) for s in servers]
    for srv, host_name in placed:
        stats = srv.get("model_stats") or {}
        if srv.get("kv_cache_source") == "agent":
            srv["kv_cache_pct"] = None
            srv["kv_cache_source"] = None
            stats = {m: {**st, "kv_cache_pct": None, "kv_cache_source": None}
                     if st.get("kv_cache_source") == "agent" else st for m, st in stats.items()}
            srv["model_stats"] = stats
        host = by_name.get(host_name) if host_name else None
        if host is None or srv.get("kv_cache_pct") is not None:
            continue
        neighbours = [s for s, name in placed if name == host_name and s is not srv]
        rows = _kv_rows_for(srv, host, neighbours)
        if not rows:
            continue

        def mean(found: list[dict]) -> float | None:
            return round(sum(r["kv_cache_pct"] for r in found) / len(found), 1) if found else None

        srv["kv_cache_pct"] = mean(rows)
        srv["kv_cache_source"] = "agent"
        filled = {}
        for m, st in stats.items():
            own = [r for r in rows if _same_model(r.get("model") or "", m)]
            value = mean(own or (rows if len(stats) == 1 else []))
            filled[m] = st if st.get("kv_cache_pct") is not None or value is None else \
                {**st, "kv_cache_pct": value, "kv_cache_source": "agent"}
        srv["model_stats"] = filled


def server_gpus(server: dict, hosts: list[dict]) -> tuple[list[dict], str]:
    """GPUs backing one model server, and how they were chosen.

    Returns (gpus, attribution) with attribution one of:
      "none"    no gpu_host, or the host is unknown
      "pinned"  gpu_indices set on the server
      "process" GPUs where this server's agent processes run
      "host"    every GPU on the host (cannot tell which one the server uses)
    """
    host_name = effective_host(server, hosts)
    if not host_name:
        return [], "none"
    host = next((h for h in hosts if h.get("name") == host_name), None)
    if host is None:
        return [], "none"
    gpus = host.get("gpus") or []
    indices = server.get("gpu_indices")
    if indices is not None:
        wanted = {int(i) for i in indices}
        return [g for g in gpus if g.get("index") in wanted], "pinned"
    picked = [
        g for g in gpus
        if any(p.get("server") == server.get("name") for p in (g.get("processes") or []))
    ]
    if picked:
        return picked, "process"
    return gpus, "host"


def model_gpus(server: dict, model: str, hosts: list[dict]) -> tuple[list[dict], str]:
    """GPUs running one model of a server: GPUs with a process whose model hint matches the
    model and that belongs to this server. Falls back to server_gpus() when no process matches
    (pinned indices, other processes of the server, or the whole host)."""
    host_name = effective_host(server, hosts)
    host = next((h for h in hosts if h.get("name") == host_name), None) if host_name else None
    if host is not None and server.get("gpu_indices") is None:
        picked = [
            g for g in host.get("gpus") or []
            if any(p.get("server") == server.get("name") and _serves(p, model)
                   for p in (g.get("processes") or []))
        ]
        if picked:
            return picked, "process"
        if any(p.get("server") == server.get("name")
               for g in host.get("gpus") or [] for p in (g.get("processes") or [])):
            # The server's other models are visible on this host but this one is not, so it
            # runs somewhere the agent cannot see. Showing the whole host would be wrong.
            return [], "none"
    return server_gpus(server, hosts)


def model_vram_mib(server: dict, model: str, hosts: list[dict]) -> float | None:
    """VRAM this model's own processes hold (MiB), or None when no process is attributed to it.
    A GPU is usually shared by several models, so the GPU's used memory is not the model's."""
    host_name = effective_host(server, hosts)
    host = next((h for h in hosts if h.get("name") == host_name), None) if host_name else None
    if host is None:
        return None
    used, seen = 0.0, False
    for g in host.get("gpus") or []:
        for p in g.get("processes") or []:
            if p.get("server") == server.get("name") and _serves(p, model):
                seen = True
                used += float(p.get("used_mib") or 0.0)
    return used if seen else None


def gpu_note(server: dict, model: str, hosts: list[dict], attribution: str) -> str | None:
    """Why a model has no GPU figures, in words an operator can act on."""
    if attribution != "none":
        return None
    name = effective_host(server, hosts)
    if not name:
        return "No GPU host linked to this server"
    host = next((h for h in hosts if h.get("name") == name), None)
    if host is None:
        return f"GPU host {name!r} not found"
    if host.get("status") not in (None, "ok") and not host.get("gpus"):
        return f"GPU host {name} is {host.get('status')}"
    if host.get("gpus") and all(g.get("processes") is None for g in host["gpus"]):
        return f"{name} exports no per-process data; link GPU indices to attribute"
    return f"No process for this model found on {name} (engine not running there?)"


def summarize(gpus: list[dict], attribution: str) -> list[dict]:
    """Compact per-GPU view used by the live payload's instance rows."""
    return [
        {
            "host": g.get("host"),
            "index": g.get("index"),
            "name": g.get("name"),
            "util_pct": g.get("util_pct"),
            "mem_used_mib": g.get("mem_used_mib"),
            "mem_total_mib": g.get("mem_total_mib"),
        }
        for g in gpus
    ]
