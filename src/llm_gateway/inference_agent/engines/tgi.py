"""Hugging Face Text Generation Inference (TGI) L1 Prometheus adapter."""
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
    clamp01,
    first_metric,
    hist_mean_ms,
    metric_names_present,
    now_or,
    parse_prom_text,
    safe_int,
)


class TgiAdapter(EngineAdapter):
    """Parse Prometheus text exposition from Hugging Face TGI servers."""

    engine_name = "tgi"
    default_metrics_path = "/metrics"
    supported_levels = ("L1",)

    def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
        if not isinstance(payload, str):
            return False
        return "tgi_" in payload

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

        batch_size = safe_int(first_metric(samples, ("tgi_batch_current_size",)))
        queue_size = safe_int(first_metric(samples, ("tgi_queue_size",)))
        kv_util = clamp01(first_metric(samples, ("tgi_kv_cache_usage", "tgi_cache_usage"), agg="mean"))
        prompt_tokens = safe_int(first_metric(samples, ("tgi_request_input_length_sum",)))

        itl_ms = hist_mean_ms(samples, ("tgi_request_mean_time_per_token_duration",))
        queue_ms = hist_mean_ms(samples, ("tgi_request_queue_duration",))
        decode_ms = hist_mean_ms(samples, ("tgi_request_inference_duration",))

        return [
            InferenceTelemetrySnapshot(
                host_id=host_id,
                runtime=runtime,
                container_id=container_id,
                engine=self.engine_name,
                model=model or "unknown",
                cache=[
                    KvCacheMetrics(
                        tier="gpu",
                        utilization=kv_util,
                        residency_available=False,
                    )
                ],
                prefix_cache=PrefixCacheMetrics(
                    queried_tokens=prompt_tokens,
                    cache_source="gpu",
                ),
                scheduler=SchedulerMetrics(
                    decode_latency_ms=decode_ms,
                    itl_ms=itl_ms,
                    queue_latency_ms=queue_ms,
                    batch_size=batch_size,
                    running_requests=batch_size,
                    waiting_requests=queue_size,
                ),
                collection=CollectionMeta(
                    method="prometheus_scrape",
                    confidence="direct",
                    level="L1",
                    timestamp=ts,
                ),
                raw_metrics_present=metric_names_present(samples),
            )
        ]
