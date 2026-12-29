"""llama.cpp (``llama-server``) L1 Prometheus & ``/slots`` JSON adapter."""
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
    metric_names_present,
    now_or,
    parse_json_payload,
    parse_prom_text,
    safe_float,
    safe_int,
    safe_ratio,
)


class LlamaCppAdapter(EngineAdapter):
    """Parse llama.cpp Prometheus exposition or ``/slots`` JSON output."""

    engine_name = "llamacpp"
    default_metrics_path = "/metrics"
    supported_levels = ("L1",)

    def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
        if isinstance(payload, str) and "llamacpp:" in payload:
            return True
        data = parse_json_payload(payload)
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return "n_ctx" in data[0] and "is_processing" in data[0]
        return False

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
        ts = now_or(timestamp)
        data = parse_json_payload(payload)
        if isinstance(data, list):
            return self._parse_slots(
                data,
                host_id=host_id,
                runtime=runtime,
                container_id=container_id,
                model=model or "unknown",
                ts=ts,
            )

        samples = parse_prom_text(payload)
        if not samples:
            return []

        kv_util = clamp01(first_metric(samples, ("llamacpp:kv_cache_usage_ratio",), agg="mean"))
        kv_tokens = safe_int(first_metric(samples, ("llamacpp:kv_cache_tokens",)))
        running = safe_int(first_metric(samples, ("llamacpp:requests_processing",)))
        waiting = safe_int(first_metric(samples, ("llamacpp:requests_deferred",)))
        prompt_tokens = safe_int(first_metric(samples, ("llamacpp:prompt_tokens_total",)))
        prompt_tps = safe_float(first_metric(samples, ("llamacpp:prompt_tokens_seconds",), agg="mean"))
        decode_tps = safe_float(first_metric(samples, ("llamacpp:predicted_tokens_seconds",), agg="mean"))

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
                        active_blocks=kv_tokens,
                        residency_available=False,
                    )
                ],
                prefix_cache=PrefixCacheMetrics(
                    queried_tokens=prompt_tokens,
                    cache_source="gpu",
                ),
                scheduler=SchedulerMetrics(
                    prefill_tok_s=prompt_tps,
                    decode_tok_s=decode_tps,
                    running_requests=running,
                    waiting_requests=waiting,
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

    def _parse_slots(
        self,
        slots: list[Any],
        *,
        host_id: str,
        runtime: str,
        container_id: str | None,
        model: str,
        ts: float,
    ) -> list[InferenceTelemetrySnapshot]:
        rows = [s for s in slots if isinstance(s, dict)]
        if not rows:
            return []
        active = sum(1 for s in rows if s.get("is_processing"))
        total_ctx = sum(safe_int(s.get("n_ctx")) or 0 for s in rows)
        used_ctx = sum(safe_int(s.get("n_past")) or 0 for s in rows)
        return [
            InferenceTelemetrySnapshot(
                host_id=host_id,
                runtime=runtime,
                container_id=container_id,
                engine=self.engine_name,
                model=model,
                cache=[
                    KvCacheMetrics(
                        tier="gpu",
                        utilization=safe_ratio(used_ctx, total_ctx) if total_ctx > 0 else None,
                        active_blocks=used_ctx if used_ctx > 0 else None,
                        free_blocks=max(0, total_ctx - used_ctx) if total_ctx > 0 else None,
                        residency_available=False,
                    )
                ],
                prefix_cache=PrefixCacheMetrics(cache_source="gpu"),
                scheduler=SchedulerMetrics(
                    running_requests=active,
                    batch_size=len(rows),
                ),
                collection=CollectionMeta(
                    method="runtime_introspection",
                    confidence="inferred",
                    level="L1",
                    timestamp=ts,
                ),
                raw_metrics_present=["is_processing", "n_ctx", "n_past"],
            )
        ]
