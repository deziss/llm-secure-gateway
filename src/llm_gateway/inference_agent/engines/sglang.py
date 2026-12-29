"""SGLang & HiCache L1 Prometheus adapter."""
from __future__ import annotations

from typing import Any

from ..models import (
    CollectionMeta,
    InferenceTelemetrySnapshot,
    KvCacheMetrics,
    PrefixCacheMetrics,
    SchedulerMetrics,
    TierTransferStats,
)
from .base import (
    EngineAdapter,
    Sample,
    clamp01,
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

# SGLang metrics appear with both ":" and "_" separators across versions/exporters.
_TOKEN_USAGE = ("sglang:token_usage", "sglang_token_usage")
_CACHED_TOKENS = ("sglang:cached_tokens_total", "sglang_cached_tokens_total")
_PROMPT_TOKENS = ("sglang:prompt_tokens_total", "sglang_prompt_tokens_total")
_PREFIX_QUERIES = (
    "sglang:prefix_cache_queries_total",
    "sglang_prefix_cache_queries_total",
    "sglang:cache_queries_total",
    "sglang_cache_queries_total",
)
_PREFIX_HITS = (
    "sglang:prefix_cache_hits_total",
    "sglang_prefix_cache_hits_total",
    "sglang:cache_hits_total",
    "sglang_cache_hits_total",
)
_CACHE_HIT_RATE = ("sglang:cache_hit_rate", "sglang_cache_hit_rate")

_RUNNING = ("sglang:num_running_reqs", "sglang_num_running_reqs")
_WAITING = ("sglang:num_queue_reqs", "sglang_num_queue_reqs")
_GEN_THROUGHPUT = ("sglang:gen_throughput", "sglang_gen_throughput")
_TTFT = ("sglang:time_to_first_token_seconds", "sglang_time_to_first_token_seconds")
_ITL = (
    "sglang:inter_token_latency_seconds",
    "sglang_inter_token_latency_seconds",
    "sglang:request_time_per_output_token_seconds",
    "sglang_request_time_per_output_token_seconds",
)
_PREEMPTIONS = ("sglang:num_preemptions_total", "sglang_num_preemptions_total")

# HiCache (L2 host CPU / L3 storage) metrics
_HICACHE_HOST_USED_TOKENS = (
    "sglang:hicache_host_used_tokens",
    "sglang_hicache_host_used_tokens",
)
_HICACHE_HOST_CAPACITY_TOKENS = (
    "sglang:hicache_host_capacity_tokens",
    "sglang_hicache_host_capacity_tokens",
)
_HICACHE_HOST_USED_BYTES = (
    "sglang:hicache_host_used_bytes",
    "sglang_hicache_host_used_bytes",
)
_HICACHE_HOST_CAPACITY_BYTES = (
    "sglang:hicache_host_capacity_bytes",
    "sglang_hicache_host_capacity_bytes",
)
_HICACHE_LOAD_BACK_SECONDS = (
    "sglang:hicache_load_back_seconds",
    "sglang_hicache_load_back_seconds",
)
_HICACHE_OFFLOAD_BYTES = (
    "sglang:hicache_write_through_bytes_total",
    "sglang_hicache_write_through_bytes_total",
    "sglang:hicache_offload_bytes_total",
    "sglang_hicache_offload_bytes_total",
)
_HICACHE_RESTORE_BYTES = (
    "sglang:hicache_load_back_bytes_total",
    "sglang_hicache_load_back_bytes_total",
    "sglang:hicache_restore_bytes_total",
    "sglang_hicache_restore_bytes_total",
)
_HICACHE_EVICTIONS = (
    "sglang:hicache_evictions_total",
    "sglang_hicache_evictions_total",
)


def _extract_load_back_seconds(samples: list[Sample]) -> float | None:
    """Return direct gauge or histogram mean for ``hicache_load_back_seconds``."""
    direct = first_metric(samples, _HICACHE_LOAD_BACK_SECONDS, agg="mean")
    if direct is not None:
        return round(direct, 6)
    ms = hist_mean_ms(samples, _HICACHE_LOAD_BACK_SECONDS, scale_to_ms=1000.0)
    if ms is not None:
        return round(ms / 1000.0, 6)
    return None


class SglangAdapter(EngineAdapter):
    """Parse Prometheus text exposition from SGLang and HiCache."""

    engine_name = "sglang"
    default_metrics_path = "/metrics"
    supported_levels = ("L1",)

    def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
        if not isinstance(payload, str):
            return False
        return "sglang:" in payload or "sglang_" in payload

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

        return [
            self._build_snapshot(
                filter_by_model(samples, m, "model_name"),
                host_id=host_id,
                runtime=runtime,
                container_id=container_id,
                model=m,
                ts=ts,
            )
            for m in models
        ]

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
        gpu_util = clamp01(first_metric(samples, _TOKEN_USAGE, agg="mean"))
        preemptions = safe_int(first_metric(samples, _PREEMPTIONS))

        # Strictly query-level hit ratio (hits / queries or explicit hit-rate gauge).
        queries_raw = first_metric(samples, _PREFIX_QUERIES)
        hits_raw = first_metric(samples, _PREFIX_HITS)
        queries = safe_int(queries_raw)
        hits = safe_int(hits_raw)
        misses = max(0, queries - hits) if (queries is not None and hits is not None) else None
        hit_ratio = safe_ratio(hits_raw, queries_raw)
        if hit_ratio is None:
            hit_ratio = clamp01(first_metric(samples, _CACHE_HIT_RATE, agg="mean"))

        # Strictly token-level reuse ratio (cached_tokens / prompt_tokens).
        prompt_tok_raw = first_metric(samples, _PROMPT_TOKENS)
        cached_tok_raw = first_metric(samples, _CACHED_TOKENS)
        queried_tokens = safe_int(prompt_tok_raw)
        cached_tokens = safe_int(cached_tok_raw)
        uncached_tokens = (
            max(0, queried_tokens - cached_tokens)
            if (queried_tokens is not None and cached_tokens is not None)
            else None
        )
        token_reuse_ratio = safe_ratio(cached_tok_raw, prompt_tok_raw)

        # HiCache host (CPU) tier
        host_used_tokens = first_metric(samples, _HICACHE_HOST_USED_TOKENS)
        host_cap_tokens = first_metric(samples, _HICACHE_HOST_CAPACITY_TOKENS)
        host_used_bytes = safe_int(first_metric(samples, _HICACHE_HOST_USED_BYTES))
        host_cap_bytes = safe_int(first_metric(samples, _HICACHE_HOST_CAPACITY_BYTES))
        offload_b = safe_int(first_metric(samples, _HICACHE_OFFLOAD_BYTES))
        restore_b = safe_int(first_metric(samples, _HICACHE_RESTORE_BYTES))
        transfer_b = (
            (offload_b or 0) + (restore_b or 0)
            if (offload_b is not None or restore_b is not None)
            else None
        )
        hicache_evictions = safe_int(first_metric(samples, _HICACHE_EVICTIONS))
        load_back_s = _extract_load_back_seconds(samples)

        has_hicache = any(
            v is not None
            for v in (
                host_used_tokens,
                host_cap_tokens,
                host_used_bytes,
                host_cap_bytes,
                offload_b,
                restore_b,
                load_back_s,
            )
        )

        cache_pools = [
            KvCacheMetrics(
                tier="gpu",
                utilization=gpu_util,
                reuse_rate=token_reuse_ratio,
                residency_available=False,
                preemption_count=preemptions,
            )
        ]

        if has_hicache:
            cpu_util = safe_ratio(host_used_tokens, host_cap_tokens)
            if cpu_util is None and host_used_bytes is not None and host_cap_bytes:
                cpu_util = safe_ratio(host_used_bytes, host_cap_bytes)
            cache_pools.append(
                KvCacheMetrics(
                    tier="cpu",
                    capacity_bytes=host_cap_bytes,
                    used_bytes=host_used_bytes,
                    utilization=cpu_util,
                    active_blocks=safe_int(host_used_tokens),
                    free_blocks=(
                        max(0, safe_int(host_cap_tokens) - safe_int(host_used_tokens))
                        if (host_cap_tokens is not None and host_used_tokens is not None)
                        else None
                    ),
                    eviction_count=hicache_evictions,
                    residency_available=False,
                    transfer_bytes=transfer_b,
                    offload_bytes=offload_b,
                    restore_bytes=restore_b,
                )
            )

        scheduler = SchedulerMetrics(
            decode_tok_s=safe_float(first_metric(samples, _GEN_THROUGHPUT, agg="mean")),
            ttft_ms=hist_mean_ms(samples, _TTFT),
            itl_ms=hist_mean_ms(samples, _ITL),
            running_requests=safe_int(first_metric(samples, _RUNNING)),
            waiting_requests=safe_int(first_metric(samples, _WAITING)),
            preemption_count=preemptions,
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
                cache_source="cpu" if has_hicache else "gpu",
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

    def extract_transfers(
        self,
        payload: str | dict[str, Any] | list[Any],
        *,
        host_id: str = "local",
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[TierTransferStats]:
        samples = parse_prom_text(payload)
        if not samples:
            return []
        ts = now_or(timestamp)
        models = model_labels_in(samples, "model_name") or [model or "unknown"]
        out: list[TierTransferStats] = []
        for m in models:
            scoped = filter_by_model(samples, m, "model_name")
            offload_b = safe_int(first_metric(scoped, _HICACHE_OFFLOAD_BYTES))
            restore_b = safe_int(first_metric(scoped, _HICACHE_RESTORE_BYTES))
            load_back_s = _extract_load_back_seconds(scoped)
            if offload_b is None and restore_b is None and load_back_s is None:
                continue
            transfer_b = (
                (offload_b or 0) + (restore_b or 0)
                if (offload_b is not None or restore_b is not None)
                else None
            )
            out.append(
                TierTransferStats(
                    host_id=host_id,
                    engine=self.engine_name,
                    model=m,
                    tier="cpu",
                    transfer_bytes=transfer_b,
                    offload_bytes=offload_b,
                    restore_bytes=restore_b,
                    load_back_seconds=load_back_s,
                    confidence="direct",
                    timestamp=ts,
                )
            )
        return out
