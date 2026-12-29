"""NVIDIA Triton / TensorRT-LLM L1 Prometheus adapter."""
from __future__ import annotations

from typing import Any

from ..models import (
    CollectionMeta,
    InferenceTelemetrySnapshot,
    KvCacheMetrics,
    PrefixCacheMetrics,
    SchedulerMetrics,
)
from .base import (
    EngineAdapter,
    Sample,
    clamp01,
    filter_by_model,
    first_metric,
    metric_names_present,
    model_labels_in,
    now_or,
    parse_prom_text,
    safe_float,
    safe_int,
    safe_ratio,
)

_TRTLLM_KV_UTIL = ("trtllm_kv_cache_utilization", "nv_trt_llm_kv_cache_utilization")
_TRTLLM_HIT_RATE = ("trtllm_kv_cache_hit_rate", "nv_trt_llm_kv_cache_hit_rate")
_TRTLLM_EVICTIONS = ("nv_trt_llm_kv_cache_eviction_count", "trtllm_kv_cache_evictions_total")
_TRTLLM_RUNNING = ("trtllm_num_requests_running",)
_TRTLLM_WAITING = ("trtllm_num_requests_waiting",)
_TRTLLM_PROMPT_TOKENS = ("trtllm_prompt_tokens_total", "nv_trt_llm_prompt_tokens_total")
_TRTLLM_CACHED_TOKENS = ("trtllm_cached_tokens_total", "nv_trt_llm_kv_cache_reused_tokens_total")


class TritonAdapter(EngineAdapter):
    """Parse Prometheus text exposition from Triton + TensorRT-LLM backends."""

    engine_name = "triton"
    default_metrics_path = "/metrics"
    supported_levels = ("L1",)

    def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
        if not isinstance(payload, str):
            return False
        return (
            "nv_trt_llm_" in payload
            or "nv_inference_" in payload
            or "trtllm_" in payload
        )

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
        label_key = "model" if model_labels_in(samples, "model") else "model_name"
        models = model_labels_in(samples, label_key) or [model or "unknown"]
        return [
            self._build_snapshot(
                filter_by_model(samples, m, label_key),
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
        used_blocks = safe_int(
            first_metric(samples, ("nv_trt_llm_kv_cache_block_metrics",), kv_cache_block_type="used")
        )
        free_blocks = safe_int(
            first_metric(samples, ("nv_trt_llm_kv_cache_block_metrics",), kv_cache_block_type="free")
        )
        max_blocks = safe_int(
            first_metric(samples, ("nv_trt_llm_kv_cache_block_metrics",), kv_cache_block_type="max")
        )
        if free_blocks is None and max_blocks is not None and used_blocks is not None:
            free_blocks = max(0, max_blocks - used_blocks)

        util = clamp01(first_metric(samples, _TRTLLM_KV_UTIL, agg="mean"))
        if util is None and used_blocks is not None and max_blocks:
            util = safe_ratio(used_blocks, max_blocks)

        running = safe_int(
            first_metric(samples, ("nv_trt_llm_request_metrics",), request_type="active")
        )
        if running is None:
            running = safe_int(first_metric(samples, _TRTLLM_RUNNING))

        waiting = safe_int(
            first_metric(samples, ("nv_trt_llm_request_metrics",), request_type="waiting")
        )
        if waiting is None:
            waiting = safe_int(
                first_metric(samples, ("nv_inference_pending_request_count",) + _TRTLLM_WAITING)
            )

        queue_us = first_metric(samples, ("nv_inference_queue_duration_us",), agg="sum")
        infer_us = first_metric(samples, ("nv_inference_compute_infer_duration_us",), agg="sum")
        exec_cnt = first_metric(samples, ("nv_inference_exec_count",), agg="sum")
        queue_ms = round((queue_us / exec_cnt) / 1000.0, 3) if (queue_us is not None and exec_cnt) else None
        decode_ms = round((infer_us / exec_cnt) / 1000.0, 3) if (infer_us is not None and exec_cnt) else None

        evictions = safe_int(first_metric(samples, _TRTLLM_EVICTIONS))
        hit_ratio = clamp01(first_metric(samples, _TRTLLM_HIT_RATE, agg="mean"))

        queried_tok_raw = first_metric(samples, _TRTLLM_PROMPT_TOKENS)
        cached_tok_raw = first_metric(samples, _TRTLLM_CACHED_TOKENS)
        queried_tokens = safe_int(queried_tok_raw)
        cached_tokens = safe_int(cached_tok_raw)
        uncached_tokens = (
            max(0, queried_tokens - cached_tokens)
            if (queried_tokens is not None and cached_tokens is not None)
            else None
        )
        token_reuse_ratio = safe_ratio(cached_tok_raw, queried_tok_raw)

        return InferenceTelemetrySnapshot(
            host_id=host_id,
            runtime=runtime,
            container_id=container_id,
            engine=self.engine_name,
            model=model,
            cache=[
                KvCacheMetrics(
                    tier="gpu",
                    utilization=util,
                    free_blocks=free_blocks,
                    active_blocks=used_blocks,
                    eviction_count=evictions,
                    reuse_rate=token_reuse_ratio,
                    residency_available=False,
                )
            ],
            prefix_cache=PrefixCacheMetrics(
                hit_ratio=hit_ratio,
                queried_tokens=queried_tokens,
                cached_tokens=cached_tokens,
                uncached_tokens=uncached_tokens,
                token_reuse_ratio=token_reuse_ratio,
                cache_source="gpu",
            ),
            scheduler=SchedulerMetrics(
                decode_latency_ms=decode_ms,
                queue_latency_ms=queue_ms,
                running_requests=running,
                waiting_requests=waiting,
                batch_size=safe_int(safe_float(running)),
            ),
            collection=CollectionMeta(
                method="prometheus_scrape",
                confidence="direct",
                level="L1",
                timestamp=ts,
            ),
            raw_metrics_present=metric_names_present(samples),
        )
