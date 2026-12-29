"""Ollama L1 adapter normalizing ``/api/ps`` JSON responses.

Ollama does not expose direct KV-cache block/hit-rate counters on ``/api/ps``,
so derived memory/cache pressure metrics are honestly marked
``method="inferred", confidence="inferred"``.
"""
from __future__ import annotations

from typing import Any

from ..models import (
    CollectionMeta,
    InferenceTelemetrySnapshot,
    KvCacheMetrics,
    PrefixCacheMetrics,
    SchedulerMetrics,
)
from .base import EngineAdapter, now_or, parse_json_payload, safe_int, safe_ratio


class OllamaAdapter(EngineAdapter):
    """Normalize Ollama ``/api/ps`` JSON into inferred KV-cache telemetry."""

    engine_name = "ollama"
    default_metrics_path = "/api/ps"
    supported_levels = ("L1",)

    def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
        data = parse_json_payload(payload)
        if not isinstance(data, dict):
            return False
        models = data.get("models")
        if not isinstance(models, list):
            return False
        if not models:
            return False
        first = models[0]
        return isinstance(first, dict) and ("size_vram" in first or "context_length" in first)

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
        data = parse_json_payload(payload)
        if not isinstance(data, dict):
            return []
        rows = data.get("models")
        if not isinstance(rows, list):
            return []

        ts = now_or(timestamp)
        snapshots: list[InferenceTelemetrySnapshot] = []
        for entry in rows:
            if not isinstance(entry, dict):
                continue
            model_name = str(entry.get("name") or entry.get("model") or model or "unknown").strip()
            size_total = safe_int(entry.get("size"))
            size_vram = safe_int(entry.get("size_vram"))
            ctx_len = safe_int(entry.get("context_length"))

            raw_keys = sorted(
                k for k in ("size", "size_vram", "context_length", "expires_at", "digest")
                if k in entry
            )

            # Derived VRAM residency ratio — explicitly inferred, not direct KV usage.
            vram_ratio = safe_ratio(size_vram, size_total) if (size_total and size_vram is not None) else None

            pools: list[KvCacheMetrics] = [
                KvCacheMetrics(
                    tier="gpu",
                    capacity_bytes=size_total,
                    used_bytes=size_vram,
                    utilization=vram_ratio,
                    residency_available=False,
                )
            ]
            if size_total is not None and size_vram is not None and size_total > size_vram:
                pools.append(
                    KvCacheMetrics(
                        tier="cpu",
                        used_bytes=size_total - size_vram,
                        utilization=safe_ratio(size_total - size_vram, size_total),
                        residency_available=False,
                    )
                )

            snapshots.append(
                InferenceTelemetrySnapshot(
                    host_id=host_id,
                    runtime=runtime,
                    container_id=container_id,
                    engine=self.engine_name,
                    model=model_name or "unknown",
                    cache=pools,
                    prefix_cache=PrefixCacheMetrics(cache_source="gpu"),
                    scheduler=SchedulerMetrics(
                        running_requests=1 if ctx_len else None,
                    ),
                    collection=CollectionMeta(
                        method="inferred",
                        confidence="inferred",
                        level="L1",
                        timestamp=ts,
                    ),
                    raw_metrics_present=raw_keys,
                )
            )
        return snapshots
