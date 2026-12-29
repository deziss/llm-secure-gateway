"""vLLM L1 Prometheus adapter."""
from __future__ import annotations

from typing import Any

from ..models import (
    CollectionMeta,
    InferenceTelemetrySnapshot,
    KvCacheMetrics,
    PrefixCacheMetrics,
    ResidencySample,
    SchedulerMetrics,
)
from .base import (
    EngineAdapter,
    Sample,
    clamp01,
    extract_hist_buckets,
    filter_by_model,
    first_metric,
    hist_mean_ms,
    metric_names_present,
    model_labels_in,
    now_or,
    parse_prom_text,
    safe_float,
    safe_int,
    safe_ratio,
)

_GPU_KV_USAGE = ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc")
_CPU_KV_USAGE = ("vllm:cpu_cache_usage_perc",)
_GPU_BLOCKS_TOTAL = ("vllm:num_gpu_blocks", "vllm:cache_config_num_gpu_blocks")
_GPU_BLOCKS_FREE = ("vllm:kv_cache_num_free_blocks", "vllm:gpu_cache_num_free_blocks")
_GPU_BLOCKS_USED = ("vllm:kv_cache_num_used_blocks", "vllm:gpu_cache_num_used_blocks")
_GPU_BLOCKS_EVICTABLE = ("vllm:kv_cache_num_evictable_blocks",)
_GPU_EVICTIONS = ("vllm:kv_cache_evictions_total", "vllm:num_evictions_total")
_ALLOC_FAILURES = ("vllm:kv_cache_allocation_failures_total",)

_PREFIX_QUERIES = (
    "vllm:prefix_cache_queries",
    "vllm:prefix_cache_queries_total",
    "vllm:gpu_prefix_cache_queries",
    "vllm:gpu_prefix_cache_queries_total",
)
_PREFIX_HITS = (
    "vllm:prefix_cache_hits",
    "vllm:prefix_cache_hits_total",
    "vllm:gpu_prefix_cache_hits",
    "vllm:gpu_prefix_cache_hits_total",
)
_PREFIX_HIT_RATE_GAUGE = ("vllm:gpu_prefix_cache_hit_rate", "vllm:prefix_cache_hit_rate")
_PROMPT_TOKENS = ("vllm:prompt_tokens_total", "vllm:prompt_tokens")
_CACHED_TOKENS = (
    "vllm:prefix_cache_cached_tokens_total",
    "vllm:prompt_tokens_cached_total",
    "vllm:cached_prompt_tokens_total",
)
_EXTERNAL_OFFLOAD_BYTES = (
    "vllm:kv_cache_offload_bytes_total",
    "vllm:external_kv_offload_bytes_total",
)
_EXTERNAL_RESTORE_BYTES = (
    "vllm:kv_cache_restore_bytes_total",
    "vllm:external_kv_restore_bytes_total",
)

_PREEMPTIONS = ("vllm:num_preemptions", "vllm:num_preemptions_total")
_RUNNING = ("vllm:num_requests_running",)
_WAITING = ("vllm:num_requests_waiting",)
_TTFT = ("vllm:time_to_first_token_seconds",)
_ITL = ("vllm:inter_token_latency_seconds", "vllm:time_per_output_token_seconds")
_QUEUE_TIME = ("vllm:request_queue_time_seconds",)
_PREFILL_TIME = ("vllm:request_prefill_time_seconds",)
_DECODE_TIME = ("vllm:request_decode_time_seconds",)
_SPEC_DRAFT_TOKENS = (
    "vllm:spec_decode_num_draft_tokens",
    "vllm:spec_decode_num_draft_tokens_total",
)
_SPEC_ACCEPTED_TOKENS = (
    "vllm:spec_decode_num_accepted_tokens",
    "vllm:spec_decode_num_accepted_tokens_total",
)

_RESIDENCY_TOKENS = ("residency", "block_lifetime", "kv_block_age", "cache_lifetime")


def _find_residency_prefixes(samples: list[Sample]) -> list[str]:
    prefixes: set[str] = set()
    for s in samples:
        low = s.name.lower()
        if any(tok in low for tok in _RESIDENCY_TOKENS) and low.endswith("_bucket"):
            prefixes.add(s.name[: -len("_bucket")])
    return sorted(prefixes)


def _has_residency(samples: list[Sample]) -> bool:
    return any(
        any(tok in s.name.lower() for tok in _RESIDENCY_TOKENS)
        for s in samples
    )


class VllmAdapter(EngineAdapter):
    """Parse Prometheus text exposition from vLLM servers."""

    engine_name = "vllm"
    default_metrics_path = "/metrics"
    supported_levels = ("L1",)

    def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
        if not isinstance(payload, str):
            return False
        return "vllm:" in payload

    def parse(
        self,
        payload: str | dict[str, Any] | list[Any],
        *,
        host_id: str = "local",
        runtime: str = "native",
        container_id: str | None = None,
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[InferenceTelemetrySnapshot]:
        samples = parse_prom_text(payload)
        if not samples:
            return []
        ts = now_or(timestamp)
        models = model_labels_in(samples, "model_name")
        if not models:
            models = [model or "unknown"]

        snapshots: list[InferenceTelemetrySnapshot] = []
        for m in models:
            scoped = filter_by_model(samples, m, "model_name")
            snapshots.append(
                self._build_snapshot(
                    scoped,
                    host_id=host_id,
                    runtime=runtime,
                    container_id=container_id,
                    model=m,
                    ts=ts,
                )
            )
        return snapshots

    def _build_snapshot(
        self,
        samples: list[Sample],
        *,
        host_id: str,
        runtime: str,
        container_id: str | None,
        model: str,
        ts: float,
    ) -> InferenceTelemetrySnapshot:
        gpu_util = clamp01(first_metric(samples, _GPU_KV_USAGE, agg="mean"))
        cpu_util = clamp01(first_metric(samples, _CPU_KV_USAGE, agg="mean"))
        total_blocks = safe_int(first_metric(samples, _GPU_BLOCKS_TOTAL))
        free_blocks = safe_int(first_metric(samples, _GPU_BLOCKS_FREE))
        active_blocks = safe_int(first_metric(samples, _GPU_BLOCKS_USED))
        if active_blocks is None and total_blocks is not None and free_blocks is not None:
            active_blocks = max(0, total_blocks - free_blocks)
        elif free_blocks is None and total_blocks is not None and active_blocks is not None:
            free_blocks = max(0, total_blocks - active_blocks)

        evictable = safe_int(first_metric(samples, _GPU_BLOCKS_EVICTABLE))
        evictions = safe_int(first_metric(samples, _GPU_EVICTIONS))
        preemptions = safe_int(first_metric(samples, _PREEMPTIONS))
        alloc_fail = safe_int(first_metric(samples, _ALLOC_FAILURES))
        offload_b = safe_int(first_metric(samples, _EXTERNAL_OFFLOAD_BYTES))
        restore_b = safe_int(first_metric(samples, _EXTERNAL_RESTORE_BYTES))
        transfer_b = (
            (offload_b or 0) + (restore_b or 0)
            if (offload_b is not None or restore_b is not None)
            else None
        )
        residency_ok = _has_residency(samples)

        queries_raw = first_metric(samples, _PREFIX_QUERIES)
        hits_raw = first_metric(samples, _PREFIX_HITS)
        queries = safe_int(queries_raw)
        hits = safe_int(hits_raw)
        misses = max(0, queries - hits) if (queries is not None and hits is not None) else None

        # Strictly query-level hit ratio (hits / queries).
        hit_ratio = safe_ratio(hits_raw, queries_raw)
        if hit_ratio is None:
            hit_ratio = clamp01(first_metric(samples, _PREFIX_HIT_RATE_GAUGE, agg="mean"))

        # Strictly token-level reuse ratio (cached_tokens / queried_tokens).
        queried_tok_raw = first_metric(samples, _PROMPT_TOKENS)
        cached_tok_raw = first_metric(samples, _CACHED_TOKENS)
        queried_tokens = safe_int(queried_tok_raw)
        cached_tokens = safe_int(cached_tok_raw)
        uncached_tokens = (
            max(0, queried_tokens - cached_tokens)
            if (queried_tokens is not None and cached_tokens is not None)
            else None
        )
        token_reuse_ratio = safe_ratio(cached_tok_raw, queried_tok_raw)

        cache_pools = [
            KvCacheMetrics(
                tier="gpu",
                utilization=gpu_util,
                free_blocks=free_blocks,
                active_blocks=active_blocks,
                evictable_blocks=evictable,
                eviction_count=evictions,
                reuse_rate=token_reuse_ratio,
                residency_available=residency_ok,
                preemption_count=preemptions,
                allocation_failures=alloc_fail,
                transfer_bytes=transfer_b,
                offload_bytes=offload_b,
                restore_bytes=restore_b,
            )
        ]
        if cpu_util is not None:
            cache_pools.append(
                KvCacheMetrics(
                    tier="cpu",
                    utilization=cpu_util,
                    residency_available=residency_ok,
                )
            )

        spec_draft = first_metric(samples, _SPEC_DRAFT_TOKENS)
        spec_accept = first_metric(samples, _SPEC_ACCEPTED_TOKENS)

        scheduler = SchedulerMetrics(
            prefill_latency_ms=hist_mean_ms(samples, _PREFILL_TIME),
            decode_latency_ms=hist_mean_ms(samples, _DECODE_TIME),
            ttft_ms=hist_mean_ms(samples, _TTFT),
            itl_ms=hist_mean_ms(samples, _ITL),
            queue_latency_ms=hist_mean_ms(samples, _QUEUE_TIME),
            running_requests=safe_int(first_metric(samples, _RUNNING)),
            waiting_requests=safe_int(first_metric(samples, _WAITING)),
            preemption_count=preemptions,
            spec_accept_rate=safe_ratio(spec_accept, spec_draft),
        )

        return InferenceTelemetrySnapshot(
            host_id=host_id,
            runtime=runtime,
            container_id=container_id,
            engine=self.engine_name,
            model=model,
            cache=cache_pools,
            prefix_cache=PrefixCacheMetrics(
                queries=queries,
                hits=hits,
                misses=misses,
                hit_ratio=hit_ratio,
                queried_tokens=queried_tokens,
                cached_tokens=cached_tokens,
                uncached_tokens=uncached_tokens,
                token_reuse_ratio=token_reuse_ratio,
                cache_source="gpu",
            ),
            scheduler=scheduler,
            collection=CollectionMeta(
                method="prometheus_scrape",
                confidence="direct",
                level="L1",
                timestamp=ts,
            ),
            raw_metrics_present=metric_names_present(samples),
        )

    def extract_residency(
        self,
        payload: str | dict[str, Any] | list[Any],
        *,
        host_id: str = "local",
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[ResidencySample]:
        samples = parse_prom_text(payload)
        if not samples:
            return []
        prefixes = _find_residency_prefixes(samples)
        if not prefixes:
            return []
        ts = now_or(timestamp)
        models = model_labels_in(samples, "model_name") or [model or "unknown"]
        out: list[ResidencySample] = []
        for m in models:
            scoped = filter_by_model(samples, m, "model_name")
            merged: dict[str, float] = {}
            for prefix in prefixes:
                for le, val in extract_hist_buckets(scoped, prefix).items():
                    merged[le] = safe_float(val) or 0.0
            out.append(
                ResidencySample(
                    host_id=host_id,
                    engine=self.engine_name,
                    model=m,
                    tier="gpu",
                    residency_available=True,
                    utilization=clamp01(first_metric(scoped, _GPU_KV_USAGE, agg="mean")),
                    active_blocks=safe_int(first_metric(scoped, _GPU_BLOCKS_USED)),
                    free_blocks=safe_int(first_metric(scoped, _GPU_BLOCKS_FREE)),
                    evictable_blocks=safe_int(first_metric(scoped, _GPU_BLOCKS_EVICTABLE)),
                    histogram_buckets=merged,
                    confidence="direct",
                    timestamp=ts,
                )
            )
        return out
