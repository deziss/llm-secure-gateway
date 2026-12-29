"""Generic custom OpenAI-compatible L1 Prometheus/JSON adapter."""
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


class CustomAdapter(EngineAdapter):
    """Fallback adapter for custom or OpenAI-compatible inference servers."""

    engine_name = "custom"
    default_metrics_path = "/metrics"
    supported_levels = ("L1",)

    def __init__(self, engine_name: str = "custom", default_metrics_path: str = "/metrics") -> None:
        self.engine_name = engine_name
        self.default_metrics_path = default_metrics_path

    def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
        data = parse_json_payload(payload)
        if isinstance(data, dict) and ("kv_cache_utilization" in data or "cache" in data):
            return True
        if isinstance(payload, str) and "kv_cache_utilization" in payload:
            return True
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
        if isinstance(data, dict):
            return [
                self._parse_json(
                    data,
                    host_id=host_id,
                    runtime=runtime,
                    container_id=container_id,
                    model=model,
                    ts=ts,
                )
            ]

        samples = parse_prom_text(payload)
        if not samples:
            return []

        util = clamp01(first_metric(samples, ("kv_cache_utilization", "kv_cache_usage_perc"), agg="mean"))
        queries_raw = first_metric(samples, ("prefix_cache_queries_total", "prefix_cache_queries"))
        hits_raw = first_metric(samples, ("prefix_cache_hits_total", "prefix_cache_hits"))
        queries = safe_int(queries_raw)
        hits = safe_int(hits_raw)
        misses = max(0, queries - hits) if (queries is not None and hits is not None) else None
        hit_ratio = safe_ratio(hits_raw, queries_raw)

        queried_tok_raw = first_metric(samples, ("prompt_tokens_total",))
        cached_tok_raw = first_metric(samples, ("cached_tokens_total",))
        queried_tokens = safe_int(queried_tok_raw)
        cached_tokens = safe_int(cached_tok_raw)
        uncached_tokens = (
            max(0, queried_tokens - cached_tokens)
            if (queried_tokens is not None and cached_tokens is not None)
            else None
        )
        token_reuse_ratio = safe_ratio(cached_tok_raw, queried_tok_raw)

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
                        utilization=util,
                        reuse_rate=token_reuse_ratio,
                        residency_available=False,
                    )
                ],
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
                scheduler=SchedulerMetrics(
                    running_requests=safe_int(first_metric(samples, ("requests_running",))),
                    waiting_requests=safe_int(first_metric(samples, ("requests_waiting",))),
                    decode_tok_s=safe_float(first_metric(samples, ("decode_tokens_per_second",), agg="mean")),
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

    def _parse_json(
        self,
        data: dict[str, Any],
        *,
        host_id: str,
        runtime: str,
        container_id: str | None,
        model: str | None,
        ts: float,
    ) -> InferenceTelemetrySnapshot:
        # If caller supplied a full/partial normalized snapshot dict, validate via Pydantic
        if "cache" in data and isinstance(data["cache"], list):
            merged = {
                "host_id": data.get("host_id", host_id),
                "runtime": data.get("runtime", runtime),
                "container_id": data.get("container_id", container_id),
                "engine": data.get("engine", self.engine_name),
                "model": data.get("model", model or "unknown"),
                "cache": data["cache"],
                "prefix_cache": data.get("prefix_cache") or {},
                "scheduler": data.get("scheduler") or {},
                "collection": data.get("collection")
                or {"method": "engine_native", "confidence": "direct", "level": "L1", "timestamp": ts},
                "raw_metrics_present": sorted(str(k) for k in data.keys()),
            }
            return InferenceTelemetrySnapshot.model_validate(merged)

        queries = safe_int(data.get("prefix_cache_queries"))
        hits = safe_int(data.get("prefix_cache_hits"))
        misses = max(0, queries - hits) if (queries is not None and hits is not None) else None
        hit_ratio = safe_ratio(hits, queries)
        queried_tokens = safe_int(data.get("prompt_tokens"))
        cached_tokens = safe_int(data.get("cached_tokens"))
        uncached_tokens = (
            max(0, queried_tokens - cached_tokens)
            if (queried_tokens is not None and cached_tokens is not None)
            else None
        )
        token_reuse_ratio = safe_ratio(cached_tokens, queried_tokens)

        return InferenceTelemetrySnapshot(
            host_id=str(data.get("host_id") or host_id),
            runtime=str(data.get("runtime") or runtime),
            container_id=data.get("container_id", container_id),
            engine=str(data.get("engine") or self.engine_name),
            model=str(data.get("model") or model or "unknown"),
            cache=[
                KvCacheMetrics(
                    tier="gpu",
                    utilization=clamp01(safe_float(data.get("kv_cache_utilization"))),
                    capacity_bytes=safe_int(data.get("capacity_bytes")),
                    used_bytes=safe_int(data.get("used_bytes")),
                    free_blocks=safe_int(data.get("free_blocks")),
                    active_blocks=safe_int(data.get("active_blocks")),
                    reuse_rate=token_reuse_ratio,
                )
            ],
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
            scheduler=SchedulerMetrics(
                running_requests=safe_int(data.get("running_requests")),
                waiting_requests=safe_int(data.get("waiting_requests")),
                ttft_ms=safe_float(data.get("ttft_ms")),
                itl_ms=safe_float(data.get("itl_ms")),
                decode_tok_s=safe_float(data.get("decode_tok_s")),
            ),
            collection=CollectionMeta(
                method="engine_native",
                confidence="direct",
                level="L1",
                timestamp=ts,
            ),
            raw_metrics_present=sorted(str(k) for k in data.keys()),
        )
