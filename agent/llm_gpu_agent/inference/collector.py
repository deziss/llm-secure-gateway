"""Host-local, zero-dependency inference-engine & KV/prefix-cache collector.

Follows the same safety contract as ``llm_gpu_agent.engines``:
- Probes ``http://127.0.0.1:<port>`` for ports discovered on local engines, and the private
  Docker address of local inference containers that publish no port. Nothing else.
- Bounded timeout (``INFERENCE_PROBE_TIMEOUT_S``, default ``1.5`` s) and max ports.
- Pure stdlib (no Pydantic, FastAPI, or third-party dependencies).
- Honest provenance: direct Prometheus scrapes report ``confidence="direct"``;
  derived estimates (e.g. Ollama ``/api/ps``, llama.cpp ``/slots``) report
  ``confidence="inferred"``.
- Strictly separates prefix query ``hit_ratio`` (hits / queries) from
  ``token_reuse_ratio`` (cached_tokens / queried_tokens).
- Never reads or exports raw KV tensors.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .. import loopback

logger = logging.getLogger("llm_gpu_agent.inference")

PROBE_TIMEOUT_S = 1.5
MAX_PORTS_PER_REFRESH = 16
MAX_PORTS_PER_ENGINE = 4
MAX_CONTAINERS_PER_REFRESH = 32
MAX_BODY_BYTES = 8 * 1024 * 1024
CACHE_TTL_S = 5.0

_PROM_LINE_RE = re.compile(
    r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{((?:[^"}]|"(?:[^"\\]|\\.)*")*)\})?\s+([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|[+-]?Inf|NaN)'
)
_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def inference_metrics_enabled() -> bool:
    raw = os.getenv("GPU_AGENT_INFERENCE_METRICS", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def parse_prom_text(text: str) -> list[tuple[str, dict[str, str], float]]:
    """Minimal Prometheus text exposition parser (stdlib-only)."""
    samples: list[tuple[str, dict[str, str], float]] = []
    if not text:
        return samples
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE_RE.match(line)
        if not m:
            continue
        name, label_str, val_str = m.group(1), m.group(2) or "", m.group(3)
        try:
            value = float(val_str)
        except ValueError:
            continue
        if not math.isfinite(value):  # NaN and Inf carry no reading, and int(inf) raises
            continue
        labels = {lm.group(1): lm.group(2) for lm in _LABEL_RE.finditer(label_str)} if label_str else {}
        samples.append((name, labels, value))
    return samples


def _first_val(samples: list[tuple[str, dict[str, str], float]], names: tuple[str, ...]) -> Optional[float]:
    for target in names:
        for name, _labels, val in samples:
            if name == target:
                return val
    return None


def _sum_val(samples: list[tuple[str, dict[str, str], float]], names: tuple[str, ...]) -> Optional[float]:
    """Sum over the label sets of the first name present.

    ``names`` are spellings of one metric, so adding two of them would count it twice.
    """
    for target in names:
        values = [val for name, _labels, val in samples if name == target]
        if values:
            return sum(values)
    return None


def _mean_val(samples: list[tuple[str, dict[str, str], float]], names: tuple[str, ...]) -> Optional[float]:
    for target in names:
        values = [val for name, _labels, val in samples if name == target]
        if values:
            return sum(values) / len(values)
    return None


def _model_from_labels(samples: list[tuple[str, dict[str, str], float]], fallback: str) -> str:
    for _name, labels, _val in samples:
        for k in ("model_name", "model", "served_model_name"):
            v = labels.get(k)
            if v:
                return v
    return fallback


def _safe_ratio(num: Optional[float], den: Optional[float]) -> Optional[float]:
    if num is None or den is None or den <= 0:
        return None
    return round(max(0.0, min(1.0, num / den)), 6)


def _hist_mean_s(samples: list[tuple[str, dict[str, str], float]], base_names: tuple[str, ...]) -> Optional[float]:
    for base in base_names:
        s_val = _sum_val(samples, (f"{base}_sum",))
        c_val = _sum_val(samples, (f"{base}_count",))
        if s_val is not None and c_val is not None and c_val > 0:
            return round(s_val / c_val, 6)
    return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _base_snapshot(
    *,
    host_id: str,
    engine: str,
    model: str,
    runtime: str,
    container_id: Optional[str],
    method: str,
    confidence: str,
    level: str = "L1",
) -> dict[str, Any]:
    return {
        "host_id": host_id,
        "runtime": runtime,
        "container_id": container_id,
        "engine": engine,
        "model": model,
        "cache": {
            "tier": "gpu",
            "capacity_bytes": None,
            "used_bytes": None,
            "utilization": None,
            "free_blocks": None,
            "active_blocks": None,
            "evictable_blocks": None,
            "eviction_count": None,
            "reuse_rate": None,
            "residency_available": False,
            "fragmentation": None,
            "preemption_count": None,
            "allocation_failures": None,
            "transfer_bytes": None,
            "offload_bytes": None,
            "restore_bytes": None,
        },
        "prefix_cache": {
            "queries": None,
            "hits": None,
            "misses": None,
            "hit_ratio": None,
            "queried_tokens": None,
            "cached_tokens": None,
            "uncached_tokens": None,
            "token_reuse_ratio": None,
            "insertion_rate": None,
            "eviction_rate": None,
            "cache_source": "gpu",
        },
        "scheduler": {
            "prefill_latency_ms": None,
            "prefill_tok_s": None,
            "decode_latency_ms": None,
            "decode_tok_s": None,
            "ttft_ms": None,
            "itl_ms": None,
            "queue_latency_ms": None,
            "batch_size": None,
            "running_requests": None,
            "waiting_requests": None,
            "preemption_count": None,
            "spec_accept_rate": None,
            "cancellation_rate": None,
        },
        "collection": {
            "method": method,
            "confidence": confidence,
            "level": level,
            "timestamp": _now_iso(),
        },
        "raw_metrics_present": True,
    }


def _parse_vllm(samples: list[tuple[str, dict[str, str], float]], **meta: Any) -> dict[str, Any]:
    model = _model_from_labels(samples, meta.get("model") or "unknown")
    snap = _base_snapshot(
        host_id=meta["host_id"],
        engine="vllm",
        model=model,
        runtime=meta.get("runtime") or "native",
        container_id=meta.get("container_id"),
        method="prometheus_scrape",
        confidence="direct",
    )
    kv_util = _mean_val(samples, ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"))
    preemptions = _sum_val(samples, ("vllm:num_preemptions_total", "vllm:num_preemptions"))
    queries = _sum_val(samples, ("vllm:prefix_cache_queries_total", "vllm:prefix_cache_queries"))
    hits = _sum_val(samples, ("vllm:prefix_cache_hits_total", "vllm:prefix_cache_hits"))
    prompt_tokens = _sum_val(samples, ("vllm:prompt_tokens_total", "vllm:prompt_tokens"))
    cached_tokens = _sum_val(
        samples,
        ("vllm:prompt_tokens_cached_total", "vllm:prompt_tokens_cached",
         "vllm:prefix_cache_hit_tokens_total", "vllm:cached_prompt_tokens_total"),
    )
    running = _sum_val(samples, ("vllm:num_requests_running",))
    waiting = _sum_val(samples, ("vllm:num_requests_waiting",))
    residency_ok = any("kv_block_lifetime" in n or "kv_block_idle" in n or "kv_block_reuse" in n for n, _, _ in samples)

    c = snap["cache"]
    c["utilization"] = round(kv_util, 6) if kv_util is not None else None
    c["preemption_count"] = int(preemptions) if preemptions is not None else None
    c["residency_available"] = residency_ok

    pc = snap["prefix_cache"]
    pc["queries"] = int(queries) if queries is not None else None
    pc["hits"] = int(hits) if hits is not None else None
    if queries is not None and hits is not None:
        pc["misses"] = max(0, int(queries - hits))
    pc["hit_ratio"] = _safe_ratio(hits, queries)
    pc["queried_tokens"] = int(prompt_tokens) if prompt_tokens is not None else None
    pc["cached_tokens"] = int(cached_tokens) if cached_tokens is not None else None
    if prompt_tokens is not None and cached_tokens is not None:
        pc["uncached_tokens"] = max(0, int(prompt_tokens - cached_tokens))
    pc["token_reuse_ratio"] = _safe_ratio(cached_tokens, prompt_tokens)

    sc = snap["scheduler"]
    sc["running_requests"] = int(running) if running is not None else None
    sc["waiting_requests"] = int(waiting) if waiting is not None else None
    sc["preemption_count"] = int(preemptions) if preemptions is not None else None
    ttft_s = _hist_mean_s(samples, ("vllm:time_to_first_token_seconds",))
    itl_s = _hist_mean_s(samples, ("vllm:inter_token_latency_seconds", "vllm:time_per_output_token_seconds"))
    if ttft_s is not None:
        sc["ttft_ms"] = round(ttft_s * 1000.0, 3)
    if itl_s is not None:
        sc["itl_ms"] = round(itl_s * 1000.0, 3)
    return snap


def _parse_sglang(samples: list[tuple[str, dict[str, str], float]], **meta: Any) -> dict[str, Any]:
    model = _model_from_labels(samples, meta.get("model") or "unknown")
    snap = _base_snapshot(
        host_id=meta["host_id"],
        engine="sglang",
        model=model,
        runtime=meta.get("runtime") or "native",
        container_id=meta.get("container_id"),
        method="prometheus_scrape",
        confidence="direct",
    )
    tok_usage = _first_val(samples, ("sglang_token_usage", "sglang:token_usage"))
    cached_tok = _sum_val(samples, ("sglang_cached_tokens_total", "sglang:cached_tokens_total"))
    prompt_tok = _sum_val(samples, ("sglang_prompt_tokens_total", "sglang:prompt_tokens_total"))
    queries = _sum_val(samples, ("sglang_prefix_cache_queries_total", "sglang:prefix_cache_queries_total"))
    hits = _sum_val(samples, ("sglang_prefix_cache_hits_total", "sglang:prefix_cache_hits_total"))
    running = _first_val(samples, ("sglang_num_running_reqs", "sglang:num_running_reqs"))
    waiting = _first_val(samples, ("sglang_num_queue_reqs", "sglang:num_queue_reqs"))
    host_used = _first_val(samples, ("sglang_hicache_host_used_tokens", "sglang:hicache_host_used_tokens"))
    restore_bytes = _sum_val(samples, ("sglang_hicache_restore_bytes_total", "sglang:hicache_restore_bytes_total"))
    offload_bytes = _sum_val(samples, ("sglang_hicache_offload_bytes_total", "sglang:hicache_offload_bytes_total"))
    load_back_s = _hist_mean_s(samples, ("sglang_hicache_load_back_seconds", "sglang:hicache_load_back_seconds"))

    c = snap["cache"]
    c["utilization"] = round(tok_usage, 6) if tok_usage is not None else None
    c["offload_bytes"] = int(offload_bytes) if offload_bytes is not None else None
    c["restore_bytes"] = int(restore_bytes) if restore_bytes is not None else None
    c["residency_available"] = host_used is not None or load_back_s is not None
    if host_used is not None and host_used > 0:
        c["tier"] = "cpu"

    pc = snap["prefix_cache"]
    pc["queries"] = int(queries) if queries is not None else None
    pc["hits"] = int(hits) if hits is not None else None
    if queries is not None and hits is not None:
        pc["misses"] = max(0, int(queries - hits))
    pc["hit_ratio"] = _safe_ratio(hits, queries)
    pc["queried_tokens"] = int(prompt_tok) if prompt_tok is not None else None
    pc["cached_tokens"] = int(cached_tok) if cached_tok is not None else None
    if prompt_tok is not None and cached_tok is not None:
        pc["uncached_tokens"] = max(0, int(prompt_tok - cached_tok))
    pc["token_reuse_ratio"] = _safe_ratio(cached_tok, prompt_tok)
    if host_used is not None and host_used > 0:
        pc["cache_source"] = "cpu"

    sc = snap["scheduler"]
    sc["running_requests"] = int(running) if running is not None else None
    sc["waiting_requests"] = int(waiting) if waiting is not None else None
    if load_back_s is not None:
        sc["queue_latency_ms"] = round(load_back_s * 1000.0, 3)
    return snap


def _parse_ollama_ps(data: dict[str, Any], **meta: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in data.get("models") or []:
        if not isinstance(m, dict):
            continue
        name = str(m.get("name") or m.get("model") or meta.get("model") or "unknown")
        size = int(m.get("size") or 0)
        size_vram = int(m.get("size_vram") or 0)
        snap = _base_snapshot(
            host_id=meta["host_id"],
            engine="ollama",
            model=name,
            runtime=meta.get("runtime") or "native",
            container_id=meta.get("container_id"),
            method="inferred",
            confidence="inferred",
        )
        c = snap["cache"]
        c["capacity_bytes"] = size or None
        c["used_bytes"] = size_vram or None
        # `utilization` stays None: size_vram/size says how much of the model is on the GPU, not
        # how full its KV cache is. A fully offloaded, idle model would read as 100% pressure.
        if size > size_vram and size_vram >= 0:
            c["offload_bytes"] = size - size_vram
            c["tier"] = "cpu" if size_vram == 0 else "gpu"
        out.append(snap)
    return out


def _parse_generic_prom(engine: str, samples: list[tuple[str, dict[str, str], float]], **meta: Any) -> dict[str, Any]:
    model = _model_from_labels(samples, meta.get("model") or "unknown")
    snap = _base_snapshot(
        host_id=meta["host_id"],
        engine=engine,
        model=model,
        runtime=meta.get("runtime") or "native",
        container_id=meta.get("container_id"),
        method="prometheus_scrape",
        confidence="direct",
    )
    kv_util = _first_val(
        samples,
        (
            "tgi_kv_cache_usage",
            "llamacpp:kv_cache_usage_ratio",
        ),
    )
    waiting = _first_val(
        samples,
        ("tgi_queue_size", "llamacpp:requests_deferred", "nv_inference_pending_request_count"),
    )
    running = _first_val(
        samples,
        ("tgi_batch_current_size", "llamacpp:requests_processing"),
    )
    if kv_util is not None and 0.0 <= kv_util <= 1.0:
        snap["cache"]["utilization"] = round(kv_util, 6)
    if waiting is not None:
        snap["scheduler"]["waiting_requests"] = int(waiting)
    if running is not None:
        snap["scheduler"]["running_requests"] = int(running)
    return snap


def parse_engine_metrics(
    engine: str,
    payload: str | dict[str, Any],
    *,
    host_id: str,
    model: str = "unknown",
    runtime: str = "native",
    container_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Parse raw Prometheus text or engine JSON into normalized inference snapshots."""
    eng = (engine or "custom").strip().lower()
    meta = {
        "host_id": host_id,
        "model": model,
        "runtime": runtime,
        "container_id": container_id,
    }
    if eng == "ollama" and isinstance(payload, dict):
        return _parse_ollama_ps(payload, **meta)
    if isinstance(payload, str):
        samples = parse_prom_text(payload)
        if not samples:
            return []
        if eng == "vllm":
            return [_parse_vllm(samples, **meta)]
        if eng == "sglang":
            return [_parse_sglang(samples, **meta)]
        return [_parse_generic_prom(eng, samples, **meta)]
    return []


def _default_fetch(url: str, timeout: float = PROBE_TIMEOUT_S) -> str:
    body = loopback.get(url, timeout, MAX_BODY_BYTES, {"Accept": "text/plain, application/json"})
    return body.decode("utf-8", errors="replace")


def _container_fetch(url: str, timeout: float = PROBE_TIMEOUT_S) -> str:
    body = loopback.get(url, timeout, MAX_BODY_BYTES, {"Accept": "text/plain, application/json"},
                        container=True)
    return body.decode("utf-8", errors="replace")


def _collect_engine(eng: dict[str, Any], endpoints: list[tuple[str, Optional[int]]], host: str,
                    fetch: Callable[[str, float], str], timeout: float) -> list[dict[str, Any]]:
    """Snapshots from the first of the engine's endpoints that serves metrics; [] when none does.

    An endpoint is (``ip:port`` to probe, the port it has on this host or None).

    An engine often listens on more than its API port (vLLM's distributed master and ZMQ
    sockets, Triton's separate metrics port), and the API port is not always the lowest.
    """
    kind = str(eng.get("kind") or "custom").lower()
    models = [str(m) for m in (eng.get("models") or []) if m]
    path = "/api/ps" if kind == "ollama" else "/metrics"
    for address, port in endpoints:
        url = f"http://{address}{path}"
        try:
            raw = fetch(url, timeout)
            found = parse_engine_metrics(kind, json.loads(raw) if kind == "ollama" else raw,
                                         host_id=host, model=models[0] if models else "unknown",
                                         container_id=eng.get("container_id"))
        except Exception as exc:
            logger.debug("inference probe skipped %s (%s): %s", url, kind, type(exc).__name__)
            continue
        if found:
            # Lets the gateway tell apart two engines serving the same model.
            return [{**snap, "port": port} for snap in found]
    return []


def _container_jobs(containers: list[dict[str, Any]], seen_ports: set[int]) -> list[tuple[dict, list]]:
    """Probe jobs for containers whose engine was not already found on a loopback port."""
    jobs = []
    for c in containers[:MAX_CONTAINERS_PER_REFRESH]:
        if seen_ports & {p for p in c["host_ports"].values() if p}:
            continue
        endpoints = [(f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}", c["host_ports"].get(port))
                     for port in c["ports"] for ip in c["ips"]]
        eng = {"kind": c["engine"], "models": [c["model"]] if c["model"] else [], "container_id": c["id"]}
        jobs.append((eng, endpoints[:MAX_PORTS_PER_ENGINE]))
    return jobs


def collect_inference_snapshots(
    engines: list[dict[str, Any]],
    host: str,
    containers: Optional[list[dict[str, Any]]] = None,
    *,
    fetcher: Optional[Callable[[str, float], str]] = None,
    timeout: float = PROBE_TIMEOUT_S,
) -> list[dict[str, Any]]:
    """Probe discovered local engines and return normalized snapshots.

    Engines are probed on ``http://127.0.0.1:<port>``; ``containers``
    (``DockerDiscovery.probe_targets()``) on their private Docker address. Never external URLs.
    Never raises — unreachable engines are skipped silently.
    """
    fetch = fetcher or _default_fetch
    jobs: list[tuple[dict[str, Any], list, Callable[[str, float], str]]] = []
    seen_ports: set[int] = set()
    left = MAX_PORTS_PER_REFRESH
    for eng in engines:
        if not isinstance(eng, dict) or left <= 0:
            continue
        ports = [int(p) for p in (eng.get("ports") or []) if isinstance(p, (int, str)) and str(p).isdigit()]
        ports = ports[:min(MAX_PORTS_PER_ENGINE, left)]
        if ports:
            jobs.append((eng, [(f"127.0.0.1:{p}", p) for p in ports], fetch))
            seen_ports.update(ports)
            left -= len(ports)
    jobs += [(eng, endpoints, fetcher or _container_fetch)
             for eng, endpoints in _container_jobs(containers or [], seen_ports)]
    if not jobs:
        return []
    # In parallel, so one hung engine does not hold up the readings of the others.
    with ThreadPoolExecutor(max_workers=min(8, len(jobs)), thread_name_prefix="inference") as pool:
        results = pool.map(lambda job: _collect_engine(job[0], job[1], host, job[2], timeout), jobs)
        return [snap for snaps in results for snap in snaps]


class CachedInferenceCollector:
    """Serves the last result at once and refreshes it in the background.

    The caller is the GPU poll loop. Probing there would let a hung engine delay every GPU
    sample, and /readyz would report the host as down.
    """

    def __init__(self, ttl: float = CACHE_TTL_S,
                 collect: Callable[..., list[dict[str, Any]]] = collect_inference_snapshots) -> None:
        self.ttl = max(1.0, float(ttl))
        self._collect = collect
        self._lock = threading.Lock()
        self._refreshing = False
        self._last_ts = float("-inf")
        self._last: list[dict[str, Any]] = []

    def collect(self, engines: list[dict[str, Any]], host: str,
                containers: Optional[list[dict[str, Any]]] = None) -> list[dict[str, Any]]:
        with self._lock:
            if not self._refreshing and time.monotonic() - self._last_ts >= self.ttl:
                self._refreshing = True
                threading.Thread(target=self._refresh, args=(list(engines), host, list(containers or [])),
                                 name="inference-refresh", daemon=True).start()
            return self._last

    def _refresh(self, engines: list[dict[str, Any]], host: str,
                 containers: list[dict[str, Any]]) -> None:
        result: list[dict[str, Any]] = []
        try:
            result = self._collect(engines, host, containers) if containers else self._collect(engines, host)
        except Exception:
            logger.debug("inference refresh failed", exc_info=True)
        finally:
            with self._lock:
                self._last, self._last_ts, self._refreshing = result, time.monotonic(), False
