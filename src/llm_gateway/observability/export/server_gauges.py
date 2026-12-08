"""OTel observable gauges for model servers, GPUs and model groups.

Reads the poller snapshot at collection time, so the values are exactly what the
admin page shows. All instruments use unit "" so the Prometheus exporter does not
append a unit suffix; final names match the contract in the v0.14.0 plan.
"""
from __future__ import annotations

import logging

from ..collect import k8s as k8s_mod
from ..collect import poller
from ..collect.gpu import MIB

logger = logging.getLogger(__name__)


def _attrs(**kw) -> dict:
    return {k: ("" if v is None else str(v)) for k, v in kw.items()}


def _servers_rows() -> list[tuple[float, dict]]:
    rows: list[tuple[float, dict]] = []
    for s in poller.get_snapshot()["servers"]:
        name = s.get("name")
        if s.get("running") is not None:
            rows.append((float(s["running"]), _attrs(server=name, state="running")))
        if s.get("waiting") is not None:
            rows.append((float(s["waiting"]), _attrs(server=name, state="waiting")))
    return rows


def _kv_rows() -> list[tuple[float, dict]]:
    return [
        (s["kv_cache_pct"] / 100.0, _attrs(server=s.get("name")))
        for s in poller.get_snapshot()["servers"] if s.get("kv_cache_pct") is not None
    ]


def _gen_rows() -> list[tuple[float, dict]]:
    return [
        (float(s["gen_tok_s"]), _attrs(server=s.get("name")))
        for s in poller.get_snapshot()["servers"] if s.get("gen_tok_s") is not None
    ]


def _up_rows() -> list[tuple[float, dict]]:
    return [
        (1.0 if s.get("status") == "ok" else 0.0, _attrs(server=s.get("name")))
        for s in poller.get_snapshot()["servers"]
    ]


def _gpu_rows(field: str, scale: float = 1.0) -> list[tuple[float, dict]]:
    rows = []
    for h in poller.get_snapshot()["gpu_hosts"]:
        for g in h.get("gpus") or []:
            v = g.get(field)
            if v is None:
                continue
            rows.append((float(v) * scale, _attrs(host=g.get("host"), gpu=g.get("index"),
                                                  uuid=g.get("uuid"), name=g.get("name"),
                                                  vendor=g.get("vendor"))))
    return rows


def _gpu_mem_rows(field: str) -> list[tuple[float, dict]]:
    return _gpu_rows(field, MIB)


def _gpu_process_rows() -> list[tuple[float, dict]]:
    rows = []
    for h in poller.get_snapshot()["gpu_hosts"]:
        for g in h.get("gpus") or []:
            for p in g.get("processes") or []:
                if p.get("used_mib") is None:
                    continue
                rows.append((float(p["used_mib"]) * MIB, _attrs(
                    host=g.get("host"), gpu=g.get("index"), pid=p.get("pid"), process=p.get("name"),
                    model=p.get("model_hint"), server=p.get("server"))))
    return rows


def _engine_info_rows() -> list[tuple[float, dict]]:
    return [(1.0, _attrs(server=s.get("name"), server_type=s.get("server_type"), engine=s.get("kind")))
            for s in poller.get_snapshot()["servers"]]


_SERVE_OK = {"RUNNING", "HEALTHY"}


def _ray_serve_rows() -> list[tuple[float, dict]]:
    """1 per Ray Serve deployment that is healthy, 0 otherwise (server-scraped and k8s RayServices)."""
    rows = []
    for s in poller.get_snapshot()["servers"]:
        for app in s.get("ray_apps") or []:
            for d in app.get("deployments") or []:
                rows.append((1.0 if d.get("status") in _SERVE_OK else 0.0, _attrs(
                    server=s.get("name"), application=app.get("name"), deployment=d.get("name"),
                    status=d.get("status"))))
    for c in k8s_mod.get_snapshot():
        for w in c.get("workloads") or []:
            for app in w.get("ray_apps") or []:
                for d in app.get("deployments") or []:
                    rows.append((1.0 if d.get("status") in _SERVE_OK else 0.0, _attrs(
                        cluster=c.get("name"), namespace=w.get("namespace"), workload=w.get("name"),
                        application=app.get("name"), deployment=d.get("name"), status=d.get("status"))))
    return rows


def _k8s_attrs(c: dict, w: dict) -> dict:
    return _attrs(cluster=c.get("name"), namespace=w.get("namespace"), kind=w.get("kind"),
                  workload=w.get("name"), engine=w.get("engine"), model=w.get("model"))


def _k8s_replica_rows() -> list[tuple[float, dict]]:
    rows = []
    for c in k8s_mod.get_snapshot():
        for w in c.get("workloads") or []:
            base = _k8s_attrs(c, w)
            if w.get("replicas_desired") is not None:
                rows.append((float(w["replicas_desired"]), {**base, "state": "desired"}))
            rows.append((float(w.get("replicas_ready") or 0), {**base, "state": "ready"}))
    return rows


def _k8s_field_rows(field: str) -> list[tuple[float, dict]]:
    return [(float(w.get(field) or 0), _k8s_attrs(c, w))
            for c in k8s_mod.get_snapshot() for w in c.get("workloads") or []]


def _k8s_healthy_rows() -> list[tuple[float, dict]]:
    return [(1.0 if w.get("status") in ("healthy", "scaled-to-zero") else 0.0,
             {**_k8s_attrs(c, w), "status": w.get("status") or ""})
            for c in k8s_mod.get_snapshot() for w in c.get("workloads") or []]


def _k8s_metric_rows(field: str, scale: float = 1.0) -> list[tuple[float, dict]]:
    rows = []
    for c in k8s_mod.get_snapshot():
        for w in c.get("workloads") or []:
            v = (w.get("metrics") or {}).get(field)
            if v is not None:
                rows.append((float(v) * scale, _k8s_attrs(c, w)))
    return rows


def _k8s_up_rows() -> list[tuple[float, dict]]:
    return [(1.0 if c.get("status") == "ok" else 0.0, _attrs(cluster=c.get("name")))
            for c in k8s_mod.get_snapshot()]


def _container_rows() -> list[tuple[float, dict]]:
    rows = []
    for h in poller.get_snapshot()["gpu_hosts"]:
        block = h.get("containers") or {}
        for c in (block.get("items") or []) if isinstance(block, dict) else []:
            ok = c.get("state") == "running" and c.get("health") in (None, "healthy")
            rows.append((1.0 if ok else 0.0, _attrs(
                host=h.get("name"), container=c.get("name"), engine=c.get("engine"), model=c.get("model"),
                state=c.get("state"), health=c.get("health"))))
    return rows


def _container_restart_rows() -> list[tuple[float, dict]]:
    rows = []
    for h in poller.get_snapshot()["gpu_hosts"]:
        block = h.get("containers") or {}
        for c in (block.get("items") or []) if isinstance(block, dict) else []:
            rows.append((float(c.get("restart_count") or 0), _attrs(
                host=h.get("name"), container=c.get("name"), engine=c.get("engine"), model=c.get("model"))))
    return rows


def _group_rows() -> list[tuple[float, dict]]:
    return [(1.0, _attrs(server=srv, model=model, group=group)) for srv, model, group in poller.model_groups()]


def register_server_gauges(meter) -> None:
    """Register the server, GPU and group gauges on an OTel meter."""
    from opentelemetry.metrics import Observation

    def _cb(fn):
        def callback(options):
            try:
                return [Observation(v, attrs) for v, attrs in fn()]
            except Exception:
                logger.debug("server gauge callback failed", exc_info=True)
                return []
        return callback

    specs = [
        ("llm_server_requests", "Requests running or waiting on a model server", _servers_rows),
        ("llm_server_kv_cache_usage_ratio", "KV cache usage of a model server (0..1)", _kv_rows),
        ("llm_server_generation_tokens_per_second", "Server-reported generation tokens per second", _gen_rows),
        ("llm_server_up", "1 when the last scrape of the model server succeeded", _up_rows),
        ("llm_gpu_utilization_ratio", "GPU utilisation (0..1)", lambda: _gpu_rows("util_pct", 0.01)),
        ("llm_gpu_memory_used_bytes", "GPU memory in use", lambda: _gpu_mem_rows("mem_used_mib")),
        ("llm_gpu_memory_total_bytes", "GPU memory capacity", lambda: _gpu_mem_rows("mem_total_mib")),
        ("llm_gpu_temperature_celsius", "GPU temperature", lambda: _gpu_rows("temp_c")),
        ("llm_gpu_power_watts", "GPU power draw", lambda: _gpu_rows("power_w")),
        ("llm_gpu_process_memory_bytes", "GPU memory used by one process (agent sources only)", _gpu_process_rows),
        ("llm_model_group_info", "Maps server+model to its model group (join helper)", _group_rows),
        ("llm_server_engine_info", "Detected inference engine of a model server (join helper)", _engine_info_rows),
        ("llm_ray_serve_deployment_healthy", "1 when a Ray Serve deployment is HEALTHY/RUNNING", _ray_serve_rows),
        ("llm_k8s_cluster_up", "1 when the last read of a Kubernetes cluster succeeded", _k8s_up_rows),
        ("llm_k8s_workload_replicas", "Desired and ready replicas of an inference workload on Kubernetes", _k8s_replica_rows),
        ("llm_k8s_workload_healthy", "1 when a Kubernetes inference workload is healthy", _k8s_healthy_rows),
        ("llm_k8s_workload_restarts", "Container restarts across a workload's pods", lambda: _k8s_field_rows("restarts")),
        ("llm_k8s_workload_gpus_requested", "GPUs requested by a workload's pods", lambda: _k8s_field_rows("gpus_requested")),
        ("llm_k8s_workload_requests_running", "Requests running on a workload (engine metrics via pod proxy)", lambda: _k8s_metric_rows("running")),
        ("llm_k8s_workload_requests_waiting", "Requests queued on a workload (engine metrics via pod proxy)", lambda: _k8s_metric_rows("waiting")),
        ("llm_k8s_workload_generation_tokens_per_second", "Generation tokens/s of a workload", lambda: _k8s_metric_rows("gen_tok_s")),
        ("llm_k8s_workload_kv_cache_usage_ratio", "Mean KV cache usage of a workload (0..1)", lambda: _k8s_metric_rows("kv_cache_pct", 0.01)),
        ("llm_docker_container_up", "1 when a Docker inference container is running and not unhealthy", _container_rows),
        ("llm_docker_container_restarts", "Restart count of a Docker inference container", _container_restart_rows),
    ]
    for name, desc, fn in specs:
        meter.create_observable_gauge(name, callbacks=[_cb(fn)], description=desc, unit="")
