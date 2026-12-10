"""Scrapers for inference engines beyond vLLM, llama.cpp and Ollama.

Covers Ray Serve (incl. Ray Serve LLM), SGLang, LMDeploy, Hugging Face TGI, NVIDIA Triton /
TensorRT-LLM, and auto-detection for servers that wrap one of those (NVIDIA NIM, KServe,
Xinference, LocalAI, "custom" OpenAI-compatible servers).

Same contract as :mod:`servers`: each scraper returns a dict of ServerStat fields and raises
``ScrapeUnsupported`` / httpx errors, which ``scrape_server`` turns into a status. Only GET
requests are sent. Metric names drift between engine releases, so every lookup accepts several
spellings and the first one with samples wins.

Sources for the names (checked 2026-12):
  SGLang    docs.sglang.io/references/production_metrics.html
  LMDeploy  lmdeploy/metrics/loggers.py
  TGI       huggingface.co/docs/text-generation-inference/reference/metrics
  Triton    triton user_guide/metrics + tensorrtllm_backend README (nv_trt_llm_*)
  TRT-LLM   trtllm-serve /prometheus/metrics (trtllm_*)
  Ray Serve docs.ray.io/en/latest/serve/monitoring.html (+ dashboard /api/serve/applications/)
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import promtext
from .servers import (
    ScrapeUnsupported,
    _counter_delta,
    _efficiency,
    _get,
    _int,
    _rate,
    _series_rate,
    parse_vllm_samples,
    server_root,
)

logger = logging.getLogger(__name__)

# A Serve dashboard or a second metrics node must not stretch one scrape past the poller's
# per-target timeout; the shared httpx client already carries the connect/read limits.
MAX_METRICS_URLS = 8


# ------------------------------------------------------------------ helpers ----
def metrics_urls(target: dict, defaults: list[str]) -> list[str]:
    """Explicit ``metrics_url`` (comma/space separated, one per node) or the defaults."""
    raw = (target.get("metrics_url") or "").strip()
    if not raw:
        return defaults
    out = []
    for part in re.split(r"[\s,]+", raw):
        part = part.strip().rstrip("/")
        if not part:
            continue
        if not part.startswith(("http://", "https://")):
            part = f"http://{part}"
        if not urlsplit(part).path.rstrip("/"):
            part = f"{part}/metrics"
        out.append(part)
    return out[:MAX_METRICS_URLS] or defaults


async def fetch_samples(client: httpx.AsyncClient, target: dict, urls: list[str]) -> tuple[list, str]:
    """Samples from the first URL that answers; several explicit URLs (multi-node) are merged.

    Explicit metrics URLs are all read and concatenated (Ray exports per node). Default
    candidates are tried in order and the first success wins. Returns (samples, url used).
    """
    key = target.get("api_key")
    explicit = bool((target.get("metrics_url") or "").strip())
    if explicit and len(urls) > 1:
        merged: list = []
        errors: list[BaseException] = []
        for url in urls:
            try:
                merged.extend(promtext.parse((await _get(client, url, key)).text))
            except httpx.HTTPError as e:
                errors.append(e)
        if not merged and errors:
            raise errors[0]
        return merged, urls[0]
    last: BaseException | None = None
    for url in urls:
        try:
            return promtext.parse((await _get(client, url, key)).text), url
        except httpx.HTTPStatusError as e:
            last = e  # 404 on this path: try the next candidate
        except httpx.HTTPError as e:
            last = e
            if explicit:
                break
    if last is not None:
        raise last
    raise ScrapeUnsupported("no metrics URL")


def _first(samples: list, names: tuple[str, ...], agg: str = "sum", **match: str) -> float | None:
    """Value of the first metric name with samples: summed, or averaged for ratio gauges."""
    for name in names:
        vals = [s.value for s in promtext.select(samples, name, **match) if not math.isnan(s.value)]
        if vals:
            return sum(vals) / len(vals) if agg == "mean" else sum(vals)
    return None


def _group(samples: list, names: tuple[str, ...], label: str, agg: str = "sum",
           **match: str) -> dict[str, float]:
    """First metric name with labelled samples, aggregated per value of ``label``."""
    for name in names:
        buckets: dict[str, list[float]] = {}
        for s in promtext.select(samples, name, **match):
            if label in s.labels and not math.isnan(s.value):
                buckets.setdefault(s.labels[label], []).append(s.value)
        if buckets:
            return {k: (sum(v) / len(v) if agg == "mean" else sum(v)) for k, v in buckets.items()}
    return {}


def _pct(ratio: float | None) -> float | None:
    if ratio is None:
        return None
    return round(min(1.0, max(0.0, ratio)) * 100.0, 1)


def _hist_mean_win(state_key: str, sum_v: float | None, count_v: float | None,
                   scale: float = 1.0) -> float | None:
    """Mean of a histogram over the scrape window (delta sum / delta count), scaled."""
    d_sum = _counter_delta(state_key, "hs", sum_v)
    d_cnt = _counter_delta(state_key, "hc", count_v)
    if d_sum is None or not d_cnt:
        return None
    return round(d_sum / d_cnt * scale, 2)


def _keep_rank0(samples: list) -> list:
    """Drop tensor/pipeline-parallel replicas of a scheduler gauge (they repeat rank 0)."""
    return [s for s in samples
            if s.labels.get("tp_rank", "0") == "0" and s.labels.get("pp_rank", "0") == "0"]


# ----------------------------------------------------------- engine specs ----
@dataclass(frozen=True)
class EngineSpec:
    """Where one engine keeps the standard row fields. Tuples list alternative names."""
    kind: str
    running: tuple[str, ...] = ()
    waiting: tuple[str, ...] = ()
    kv_ratio: tuple[str, ...] = ()            # 0..1 gauge, averaged across ranks
    gen_counter: tuple[str, ...] = ()         # cumulative generated tokens
    prompt_counter: tuple[str, ...] = ()
    gen_gauge: tuple[str, ...] = ()           # tokens/s gauge when no counter exists
    success_counter: tuple[str, ...] = ()
    prefix_ratio: tuple[str, ...] = ()        # 0..1 gauge
    itl_hist: tuple[str, ...] = ()            # histogram base names, seconds
    spec_drafts: tuple[str, ...] = ()
    spec_draft_tokens: tuple[str, ...] = ()
    spec_accepted: tuple[str, ...] = ()
    model_label: str | None = "model_name"
    rank0_only: bool = False
    extra: dict = field(default_factory=dict)


SGLANG = EngineSpec(
    kind="sglang",
    running=("sglang:num_running_reqs",),
    waiting=("sglang:num_queue_reqs",),
    kv_ratio=("sglang:token_usage",),
    gen_counter=("sglang:generation_tokens_total",),
    prompt_counter=("sglang:prompt_tokens_total",),
    gen_gauge=("sglang:gen_throughput",),
    success_counter=("sglang:num_requests_total",),
    prefix_ratio=("sglang:cache_hit_rate",),
    itl_hist=("sglang:inter_token_latency_seconds", "sglang:request_time_per_output_token_seconds"),
    rank0_only=True,
)

LMDEPLOY = EngineSpec(
    kind="lmdeploy",
    running=("lmdeploy:num_requests_running",),
    waiting=("lmdeploy:num_requests_waiting",),
    kv_ratio=("lmdeploy:gpu_cache_usage_perc",),
    gen_counter=("lmdeploy:generation_tokens_total",),
    prompt_counter=("lmdeploy:prompt_tokens_total",),
    success_counter=("lmdeploy:request_success_total",),
    prefix_ratio=("lmdeploy:prefix_cache_hit_rate",),
    itl_hist=("lmdeploy:iter_token_latency", "lmdeploy:time_per_output_token_seconds"),
    spec_drafts=("lmdeploy:spec_decode_num_drafts_total",),
    spec_draft_tokens=("lmdeploy:spec_decode_num_draft_tokens_total",),
    spec_accepted=("lmdeploy:spec_decode_num_accepted_tokens_total",),
)

TGI = EngineSpec(
    kind="tgi",
    running=("tgi_batch_current_size",),
    waiting=("tgi_queue_size",),
    # Histogram sums are cumulative, so they work as token counters.
    gen_counter=("tgi_request_generated_tokens_sum",),
    prompt_counter=("tgi_request_input_length_sum",),
    success_counter=("tgi_request_success", "tgi_request_success_total"),
    itl_hist=("tgi_request_mean_time_per_token_duration",),
    model_label=None,
)

TRTLLM = EngineSpec(  # trtllm-serve /prometheus/metrics
    kind="trtllm",
    running=("trtllm_num_requests_running",),
    waiting=("trtllm_num_requests_waiting",),
    kv_ratio=("trtllm_kv_cache_utilization",),
    gen_counter=("trtllm_generation_tokens_total",),
    prompt_counter=("trtllm_prompt_tokens_total",),
    success_counter=("trtllm_request_success_total",),
    prefix_ratio=("trtllm_kv_cache_hit_rate",),
    model_label="model_name",
)

SPECS = {spec.kind: spec for spec in (SGLANG, LMDEPLOY, TGI, TRTLLM)}

# Metric family prefix -> engine. Order matters: Ray Serve before its embedded vLLM.
FAMILIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ray-serve", ("ray_serve_",)),
    ("ray-vllm", ("ray_vllm",)),
    ("vllm", ("vllm:",)),
    ("sglang", ("sglang:",)),
    ("lmdeploy", ("lmdeploy:",)),
    ("tgi", ("tgi_",)),
    ("triton", ("nv_inference_", "nv_trt_llm_")),
    ("trtllm", ("trtllm_",)),
    ("llamacpp", ("llamacpp:",)),
)


def detect_family(samples: list) -> str | None:
    names = {s.name for s in samples}
    for kind, prefixes in FAMILIES:
        if any(n.startswith(prefixes) for n in names):
            return kind
    return None


def parse_spec(spec: EngineSpec, target: dict, samples: list, now: float) -> dict[str, Any]:
    """Row fields + per-model stats for an engine described by an EngineSpec."""
    name = target["name"]
    gauges = _keep_rank0(samples) if spec.rank0_only else samples
    kv = _first(gauges, spec.kv_ratio, "mean")
    gen = _first(samples, spec.gen_counter)
    prompt = _first(samples, spec.prompt_counter)
    gen_s, prompt_s = _rate(name, now, gen, prompt)
    if gen_s is None and gen is None:
        gen_s = _first(gauges, spec.gen_gauge)
    itl = None
    for base in spec.itl_hist:
        hs, hc = _first(samples, (f"{base}_sum",)), _first(samples, (f"{base}_count",))
        if hs is not None:
            itl = _hist_mean_win(f"{name}:itl", hs, hc, 1000.0)
            break
    prefix = _first(gauges, spec.prefix_ratio, "mean")
    eff = _efficiency(f"{name}:total", None, None, prefix,
                      _first(samples, spec.spec_drafts), _first(samples, spec.spec_draft_tokens),
                      _first(samples, spec.spec_accepted))

    model_stats: dict[str, dict[str, Any]] = {}
    if spec.model_label:
        lbl = spec.model_label
        run_by = _group(gauges, spec.running, lbl)
        wait_by = _group(gauges, spec.waiting, lbl)
        gen_by = _group(samples, spec.gen_counter, lbl)
        ok_by = _group(samples, spec.success_counter, lbl)
        kv_by = _group(gauges, spec.kv_ratio, lbl, "mean")
        for m in sorted(set(run_by) | set(gen_by) | set(wait_by)):
            model_stats[m] = {
                "rps": _series_rate(name, "success", m, now, ok_by.get(m)),
                "running": _int(run_by.get(m)),
                "waiting": _int(wait_by.get(m)),
                "out_tok_s": _series_rate(name, "gen", m, now, gen_by.get(m)),
                "itl_ms": itl if len(set(run_by) | set(gen_by)) == 1 else None,
                "kv_cache_pct": _pct(kv_by.get(m)),
                "engines": 1,
            }
    return {
        "kind": spec.kind,
        "running": _int(_first(gauges, spec.running)),
        "waiting": _int(_first(gauges, spec.waiting)),
        "kv_cache_pct": _pct(kv),
        "gen_tok_s": gen_s,
        "prompt_tok_s": prompt_s,
        "itl_ms": itl,
        "loaded_models": [{"name": m} for m in sorted(model_stats)],
        "engines": [],
        "model_stats": model_stats,
        **eff,
    }


# ---------------------------------------------------------------- Triton ----
def parse_triton(target: dict, samples: list, now: float) -> dict[str, Any]:
    """Triton core metrics (per model) plus the TensorRT-LLM backend's nv_trt_llm_* gauges."""
    name = target["name"]
    active = _first(samples, ("nv_trt_llm_request_metrics",), request_type="active")
    waiting = _first(samples, ("nv_trt_llm_request_metrics",), request_type="waiting")
    if waiting is None:
        waiting = _first(samples, ("nv_inference_pending_request_count",))
    # Triton core has no in-flight gauge; only the TensorRT-LLM backend reports active requests.
    used = _first(samples, ("nv_trt_llm_kv_cache_block_metrics",), kv_cache_block_type="used")
    total = _first(samples, ("nv_trt_llm_kv_cache_block_metrics",), kv_cache_block_type="max")
    frac = _first(samples, ("nv_trt_llm_kv_cache_block_metrics",), "mean", kv_cache_block_type="fraction")
    kv = frac if frac is not None else (used / total if used is not None and total else None)

    ok_by = _group(samples, ("nv_inference_request_success",), "model")
    pend_by = _group(samples, ("nv_inference_pending_request_count",), "model")
    qd_by = _group(samples, ("nv_inference_queue_duration_us",), "model")
    cnt_by = _group(samples, ("nv_inference_request_success",), "model")
    model_stats: dict[str, dict[str, Any]] = {}
    for m in sorted(set(ok_by) | set(pend_by)):
        queue_ms = _hist_mean_win(f"{name}:q:{m}", qd_by.get(m), cnt_by.get(m), 0.001)
        model_stats[m] = {
            "rps": _series_rate(name, "success", m, now, ok_by.get(m)),
            "running": None,
            "waiting": _int(pend_by.get(m)),
            "out_tok_s": None,
            "itl_ms": None,
            "queue_ms": queue_ms,
            "kv_cache_pct": None,
            "engines": 1,
        }
    return {
        "kind": "triton",
        "running": _int(active),
        "waiting": _int(waiting),
        "kv_cache_pct": _pct(kv),
        "gen_tok_s": None,
        "prompt_tok_s": None,
        "loaded_models": [{"name": m} for m in sorted(model_stats)],
        "engines": [],
        "model_stats": model_stats,
        **_efficiency(f"{name}:total", None, None, None, None, None, None),
    }


# ------------------------------------------------------------- Ray Serve ----
APP_STATUS = {0: "UNKNOWN", 1: "DEPLOY_FAILED", 2: "UNHEALTHY", 3: "NOT_STARTED", 4: "DELETING",
              5: "DEPLOYING", 6: "RUNNING"}
DEPLOYMENT_STATUS = {0: "UNKNOWN", 1: "DEPLOY_FAILED", 2: "UNHEALTHY", 3: "UPDATING", 4: "UPSCALING",
                     5: "DOWNSCALING", 6: "HEALTHY"}
UNHEALTHY_APP = frozenset({"DEPLOY_FAILED", "UNHEALTHY"})
UNHEALTHY_DEPLOYMENT = frozenset({"DEPLOY_FAILED", "UNHEALTHY"})


def ray_vllm_samples(samples: list) -> list:
    """Ray Serve LLM re-exports vLLM metrics with a ``ray_`` prefix and ``:`` turned into ``_``.

    Map them back to ``vllm:<name>`` so the vLLM parser reads them unchanged.
    """
    out = []
    for s in samples:
        n = s.name
        if n.startswith("ray_vllm:"):
            out.append(promtext.Sample("vllm:" + n[len("ray_vllm:"):], s.labels, s.value))
        elif n.startswith("ray_vllm_"):
            out.append(promtext.Sample("vllm:" + n[len("ray_vllm_"):], s.labels, s.value))
    return out


def _status_name(value: float | None, table: dict[int, str]) -> str | None:
    if value is None:
        return None
    return table.get(int(value), "UNKNOWN")


def parse_ray_serve(target: dict, samples: list, now: float) -> dict[str, Any]:
    """Serve applications/deployments from Ray's Prometheus export (one or more nodes)."""
    name = target["name"]
    key = ("application", "deployment")

    def by_dep(metric: tuple[str, ...], agg: str = "sum") -> dict[tuple[str, str], float]:
        out: dict[tuple[str, str], list[float]] = {}
        for metric_name in metric:
            for s in promtext.select(samples, metric_name):
                if math.isnan(s.value):
                    continue
                k = (s.labels.get("application", ""), s.labels.get("deployment", ""))
                out.setdefault(k, []).append(s.value)
            if out:
                break
        return {k: (sum(v) / len(v) if agg == "mean" else sum(v)) for k, v in out.items()}

    ongoing = by_dep(("ray_serve_replica_processing_queries", "ray_serve_num_ongoing_requests_at_replicas"))
    queued = by_dep(("ray_serve_deployment_queued_queries",))
    reqs = by_dep(("ray_serve_deployment_request_counter_total", "ray_serve_deployment_request_counter"))
    errs = by_dep(("ray_serve_deployment_error_counter_total", "ray_serve_deployment_error_counter"))
    lat_sum = by_dep(("ray_serve_deployment_processing_latency_ms_sum",))
    lat_cnt = by_dep(("ray_serve_deployment_processing_latency_ms_count",))
    healthy = by_dep(("ray_serve_deployment_replica_healthy",))
    dep_status = by_dep(("ray_serve_deployment_status",), "mean")
    target_replicas = by_dep(("ray_serve_autoscaling_target_replicas",), "mean")
    app_status: dict[str, float] = {}
    for s in promtext.select(samples, "ray_serve_application_status"):
        app_status[s.labels.get("application", "")] = s.value

    apps: dict[str, dict[str, Any]] = {}
    deps = set(ongoing) | set(queued) | set(reqs) | set(healthy) | set(dep_status)
    for app_name, dep_name in sorted(deps):
        if not dep_name:
            continue
        app = apps.setdefault(app_name, {
            "name": app_name or "default",
            "status": _status_name(app_status.get(app_name), APP_STATUS),
            "deployments": [],
        })
        k = (app_name, dep_name)
        app["deployments"].append({
            "name": dep_name,
            "status": _status_name(dep_status.get(k), DEPLOYMENT_STATUS),
            "replicas_healthy": _int(healthy.get(k)),
            "replicas_target": _int(target_replicas.get(k)),
            "replica_states": {},
            "ongoing": _int(ongoing.get(k)),
            "queued": _int(queued.get(k)),
            "rps": _series_rate(name, "serve_req", f"{app_name}/{dep_name}", now, reqs.get(k)),
            "error_rps": _series_rate(name, "serve_err", f"{app_name}/{dep_name}", now, errs.get(k)),
            "latency_ms": _hist_mean_win(f"{name}:lat:{app_name}/{dep_name}", lat_sum.get(k), lat_cnt.get(k)),
        })
    for app_name, value in app_status.items():
        apps.setdefault(app_name, {"name": app_name or "default",
                                   "status": _status_name(value, APP_STATUS), "deployments": []})

    stat: dict[str, Any] = {
        "kind": "ray-serve",
        "running": _int(sum(ongoing.values())) if ongoing else None,
        "waiting": _int(sum(queued.values())) if queued else None,
        "kv_cache_pct": None,
        "gen_tok_s": None,
        "prompt_tok_s": None,
        "loaded_models": [],
        "engines": [],
        "model_stats": {},
        **_efficiency(f"{name}:total", None, None, None, None, None, None),
    }
    # Ray Serve LLM: the embedded vLLM engines are the source for KV cache, tokens and
    # per-model stats; Serve's own counters stay in ray_apps.
    inner = ray_vllm_samples(samples)
    if inner:
        vstat = parse_vllm_samples(target, inner, now)
        for fld in ("kv_cache_pct", "gen_tok_s", "prompt_tok_s", "loaded_models", "model_stats"):
            stat[fld] = vstat.get(fld)
        stat.update({k: v for k, v in vstat.items() if k.startswith("eff_")})
        if stat["running"] is None:
            stat["running"] = vstat.get("running")
        if stat["waiting"] is None:
            stat["waiting"] = vstat.get("waiting")
        stat["serve_llm"] = True
    stat["ray_apps"] = list(apps.values())
    _sync_ray_models(stat)
    return stat


_RAY_PROXY_DEPLOYMENTS = frozenset({
    "Router", "ProxyActor", "HTTPProxyActor", "OpenAIProxy", "OpenAIProxyActor",
})
_RAY_GENERIC_DEPLOYMENTS = frozenset({
    "VLLMDeployment", "LLMDeployment", "Deployment", "ModelDeployment",
})


def _ray_user_config_model(dbody: dict[str, Any]) -> str | None:
    cfg = (dbody.get("deployment_config") or {}).get("user_config")
    if not isinstance(cfg, dict):
        return None
    for key in ("model_id", "model_name", "model"):
        val = cfg.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    llm_cfg = cfg.get("llm_config")
    if isinstance(llm_cfg, dict):
        for nested_key in ("model_id", "model_name", "model"):
            val = llm_cfg.get(nested_key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        loading = llm_cfg.get("model_loading_config")
        if isinstance(loading, dict):
            val = loading.get("model_id") or loading.get("model_source")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _sync_ray_models(stat: dict[str, Any]) -> None:
    """Populate loaded_models (and model_stats if empty) from Ray Serve apps/deployments."""
    model_stats = stat.setdefault("model_stats", {})
    if model_stats:
        if not stat.get("loaded_models"):
            stat["loaded_models"] = [{"name": m} for m in sorted(model_stats)]
        return
    loaded: list[dict[str, str]] = []
    seen: set[str] = set()
    for app in stat.get("ray_apps") or []:
        app_name = app.get("name") or "default"
        deps = [d for d in (app.get("deployments") or []) if d.get("name") not in _RAY_PROXY_DEPLOYMENTS]
        for dep in deps:
            dep_name = dep.get("name")
            if not dep_name:
                continue
            model_name = dep.get("model_name")
            if not model_name:
                if len(deps) == 1 and app_name != "default" and dep_name in _RAY_GENERIC_DEPLOYMENTS:
                    model_name = app_name
                else:
                    model_name = dep_name
            if model_name not in seen:
                seen.add(model_name)
                loaded.append({"name": model_name})
            if model_name not in model_stats:
                model_stats[model_name] = {
                    "rps": dep.get("rps"),
                    "running": dep.get("ongoing"),
                    "waiting": dep.get("queued"),
                    "out_tok_s": None,
                    "itl_ms": dep.get("latency_ms"),
                    "kv_cache_pct": None,
                    "engines": dep.get("replicas_healthy") or 1,
                }
    if loaded:
        stat["loaded_models"] = loaded


MAX_RAY_REPLICAS = 32
RAY_DASHBOARD_PORT = 8265


def merge_ray_dashboard(stat: dict[str, Any], payload: Any) -> None:
    """Overlay authoritative status from ``GET /api/serve/applications/`` onto ray_apps."""
    if not isinstance(payload, dict):
        return
    apps_payload = payload.get("applications")
    if not isinstance(apps_payload, dict):
        return
    apps = {a["name"]: a for a in stat.get("ray_apps") or []}
    for app_name, body in apps_payload.items():
        if not isinstance(body, dict):
            continue
        app = apps.setdefault(app_name or "default", {"name": app_name or "default",
                                                      "status": None, "deployments": []})
        app["status"] = body.get("status") or app.get("status")
        if body.get("message"):
            app["message"] = str(body["message"])[:300]
        if body.get("route_prefix"):
            app["route_prefix"] = body["route_prefix"]
        deps = {d["name"]: d for d in app["deployments"]}
        for dep_name, dbody in (body.get("deployments") or {}).items():
            if not isinstance(dbody, dict):
                continue
            dep = deps.get(dep_name)
            if dep is None:
                dep = {"name": dep_name, "status": None, "replicas_healthy": None,
                       "replicas_target": None, "replica_states": {}, "ongoing": None,
                       "queued": None, "rps": None, "error_rps": None, "latency_ms": None}
                app["deployments"].append(dep)
            dep["status"] = dbody.get("status") or dep.get("status")
            states = dbody.get("replica_states")
            if isinstance(states, dict):
                dep["replica_states"] = {str(k): _int(v) for k, v in states.items()
                                         if isinstance(v, (int, float))}
                if dep.get("replicas_healthy") is None:
                    dep["replicas_healthy"] = dep["replica_states"].get("RUNNING")
            target_n = dbody.get("target_num_replicas")
            if not isinstance(target_n, int):
                cfg = dbody.get("deployment_config") if isinstance(dbody.get("deployment_config"), dict) else {}
                target_n = cfg.get("num_replicas") if isinstance(cfg.get("num_replicas"), int) else None
            if target_n is not None and dep.get("replicas_target") is None:
                dep["replicas_target"] = target_n
            reps = dbody.get("replicas")
            if isinstance(reps, list):
                dep["replicas"] = [
                    {"id": str(rp.get("replica_id") or rp.get("actor_id") or "")[:64],
                     "state": rp.get("state"), "node_ip": rp.get("node_ip"), "pid": _int(rp.get("pid")),
                     "started_at": rp.get("start_time_s")}
                    for rp in reps[:MAX_RAY_REPLICAS] if isinstance(rp, dict)
                ]
                if not dep.get("replica_states"):
                    counts: dict[str, int] = {}
                    for rp in dep["replicas"]:
                        st = str(rp.get("state") or "UNKNOWN")
                        counts[st] = counts.get(st, 0) + 1
                    dep["replica_states"] = counts
                if dep.get("replicas_healthy") is None:
                    dep["replicas_healthy"] = sum(1 for rp in dep["replicas"] if rp.get("state") == "RUNNING")
            if dbody.get("message"):
                dep["message"] = str(dbody["message"])[:300]
            cfg_model = _ray_user_config_model(dbody)
            if cfg_model:
                dep["model_name"] = cfg_model
    stat["ray_apps"] = list(apps.values())
    _sync_ray_models(stat)


def ray_health(stat: dict[str, Any]) -> dict[str, int]:
    """Counts of unhealthy apps/deployments, for alerts and the row badge."""
    bad_apps = sum(1 for a in stat.get("ray_apps") or [] if a.get("status") in UNHEALTHY_APP)
    bad_deps = sum(1 for a in stat.get("ray_apps") or [] for d in a.get("deployments") or []
                   if d.get("status") in UNHEALTHY_DEPLOYMENT)
    return {"ray_unhealthy_apps": bad_apps, "ray_unhealthy_deployments": bad_deps}


def _dashboard_url(target: dict) -> str | None:
    raw = (target.get("dashboard_url") or "").strip().rstrip("/")
    if not raw:
        return None
    if not raw.startswith(("http://", "https://")):
        raw = f"http://{raw}"
    return raw


async def scrape_ray_serve(client: httpx.AsyncClient, target: dict, now: float) -> dict[str, Any]:
    dash = _dashboard_url(target)
    if dash is None and not (target.get("metrics_url") or "").strip() and target.get("base_url"):
        # Nothing configured: the Ray dashboard usually sits on the same host at :8265.
        guess = _with_port(target["base_url"], RAY_DASHBOARD_PORT, "").rstrip("/")
        try:
            r = await _get(client, f"{guess}/api/serve/applications/", None)
            payload = r.json()
        except (httpx.HTTPError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("applications"), dict):
            stat = parse_ray_serve(target, [], now)
            merge_ray_dashboard(stat, payload)
            stat["ray_dashboard_error"] = None
            stat["ray_dashboard_url"] = guess
            stat.update(ray_health(stat))
            return stat
    stat: dict[str, Any] | None = None
    metrics_error: str | None = None
    if (target.get("metrics_url") or "").strip():
        try:
            samples, _ = await fetch_samples(client, target, metrics_urls(target, []))
            if not any(s.name.startswith(("ray_serve_", "ray_vllm")) for s in samples):
                raise ScrapeUnsupported("no ray_serve_* metrics at the metrics URL")
            stat = parse_ray_serve(target, samples, now)
        except (httpx.HTTPError, ScrapeUnsupported) as e:
            if dash is None:
                raise
            metrics_error = str(e)[:200] or type(e).__name__
    elif dash is None:
        raise ScrapeUnsupported(
            "Ray Serve metrics live on Ray's metrics export port, not the Serve proxy: set the "
            "server's metrics URL (e.g. http://<head>:8080) and/or dashboard URL (:8265); "
            "the dashboard was not found on this host at :8265")
    if stat is None:
        stat = parse_ray_serve(target, [], now)
    if dash is not None:
        try:
            r = await _get(client, f"{dash}/api/serve/applications/", None)
            merge_ray_dashboard(stat, r.json())
            stat["ray_dashboard_error"] = None
        except (httpx.HTTPError, ValueError) as e:
            stat["ray_dashboard_error"] = str(e)[:200] or type(e).__name__
    if metrics_error:
        stat["ray_metrics_error"] = metrics_error
    stat.update(ray_health(stat))
    return stat


# -------------------------------------------------------------- dispatch ----
def _with_port(url: str, port: int, path: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return urlunsplit((parts.scheme or "http", f"{host}:{port}", path, "", ""))


def parse_detected(target: dict, samples: list, now: float) -> dict[str, Any]:
    family = detect_family(samples)
    if family == "ray-serve":
        return parse_ray_serve(target, samples, now)
    if family == "ray-vllm":
        return parse_vllm_samples(target, ray_vllm_samples(samples), now)
    if family == "vllm":
        return parse_vllm_samples(target, samples, now)
    if family == "triton":
        return parse_triton(target, samples, now)
    if family == "llamacpp":
        return {
            "kind": "llamacpp",
            "running": _int(promtext.total(samples, "llamacpp:requests_processing")),
            "waiting": _int(promtext.total(samples, "llamacpp:requests_deferred")),
            "kv_cache_pct": None,
            "gen_tok_s": promtext.total(samples, "llamacpp:predicted_tokens_seconds"),
            "prompt_tok_s": None,
            "loaded_models": [],
        }
    if family in SPECS:
        return parse_spec(SPECS[family], target, samples, now)
    raise ScrapeUnsupported("no recognised inference-engine metrics (vllm, sglang, lmdeploy, tgi, "
                            "triton, trtllm, ray_serve) at the metrics endpoint")


def _defaults_for(server_type: str, target: dict) -> list[str]:
    root = server_root(target["base_url"])
    if server_type == "triton":
        # Triton serves metrics on its own port; trtllm-serve under /prometheus/metrics.
        return [_with_port(root, 8002, "/metrics"), f"{root}/prometheus/metrics", f"{root}/metrics"]
    return [f"{root}/metrics", f"{root}/prometheus/metrics"]


def _typed(server_type: str):
    async def scrape(client: httpx.AsyncClient, target: dict, now: float) -> dict[str, Any]:
        urls = metrics_urls(target, _defaults_for(server_type, target))
        try:
            samples, _ = await fetch_samples(client, target, urls)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                raise ScrapeUnsupported(HINTS.get(server_type, "metrics endpoint not exposed")) from e
            raise
        return parse_detected(target, samples, now)
    scrape.__name__ = f"scrape_{server_type.replace('-', '_')}"
    return scrape


# What to switch on when /metrics is missing.
HINTS = {
    "sglang": "start SGLang with --enable-metrics",
    "lmdeploy": "start `lmdeploy serve api_server` with --enable-metrics",
    "tgi": "TGI serves /metrics on its router port; check the URL",
    "triton": "Triton metrics are on :8002/metrics (set the metrics URL if remapped); "
              "trtllm-serve uses /prometheus/metrics",
    "nim": "this NIM exposes no Prometheus metrics at /metrics or /v1/metrics",
    "kserve": "the predictor's metrics port is not reachable through this URL; set the metrics URL",
    "xinference": "Xinference exposes no engine metrics at /metrics on this URL",
    "localai": "LocalAI exposes no engine metrics at /metrics on this URL",
    "custom": "no Prometheus /metrics on this server",
    "openai-compatible": "no Prometheus /metrics on this server",
}

SCRAPERS = {
    "ray-serve": scrape_ray_serve,
    **{t: _typed(t) for t in ("sglang", "lmdeploy", "tgi", "triton", "nim", "kserve",
                              "xinference", "localai", "custom")},
}

NOTES = {
    "sglang": {
        "itl_ms": "Needs sglang:inter_token_latency_seconds (recent SGLang) and traffic in the window",
        "eff_spec_accept_pct": "SGLang publishes speculative-decoding step gauges, not acceptance counters",
    },
    "lmdeploy": {
        "itl_ms": "Needs lmdeploy:iter_token_latency samples in the scrape window",
    },
    "tgi": {
        "kv_cache_pct": "TGI exposes no KV-cache utilisation metric",
        "eff_prefix_hit_pct": "TGI publishes no prefix-cache counters",
        "eff_spec_accept_pct": "TGI publishes no speculative-decoding counters",
        "server_tok_s": "Token rate comes from tgi_request_generated_tokens_sum; it updates as requests finish",
    },
    "triton": {
        "server_tok_s": "Triton core metrics count requests, not tokens",
        "kv_cache_pct": "KV-cache usage needs the TensorRT-LLM backend (nv_trt_llm_kv_cache_block_metrics)",
        "itl_ms": "Triton exposes no inter-token latency",
        "eff_prefix_hit_pct": "Triton publishes no prefix-cache ratio",
        "eff_spec_accept_pct": "Triton publishes no speculative-decoding counters",
    },
    "trtllm": {
        "itl_ms": "trtllm-serve exposes no inter-token latency series",
        "eff_spec_accept_pct": "trtllm-serve publishes no speculative-decoding counters",
    },
    "ray-serve": {
        "kv_cache_pct": "Plain Ray Serve apps have no KV cache; Ray Serve LLM fills this from vLLM engine metrics",
        "server_tok_s": "Token rates need Ray Serve LLM engine metrics (log_engine_metrics, on by default in Ray 2.51+)",
        "itl_ms": "Ray Serve exposes per-deployment latency, not inter-token latency",
        "eff_prefix_hit_pct": "Needs Ray Serve LLM engine metrics",
        "eff_spec_accept_pct": "Needs Ray Serve LLM engine metrics with speculative decoding on",
    },
}
