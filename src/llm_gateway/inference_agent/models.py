"""Normalized Pydantic schemas for Universal Inference Intelligence Agent telemetry.

All schemas represent metadata and numeric telemetry only — raw KV-cache tensor
contents are intentionally excluded and must never be stored or exposed.
"""
from __future__ import annotations

import time
from typing import Any, Literal

from pydantic import BaseModel, Field

CollectionMethod = Literal[
    "engine_native",
    "prometheus_scrape",
    "runtime_introspection",
    "inferred",
]
ConfidenceLevel = Literal["direct", "inferred"]
TelemetryLevel = Literal["L1", "L2", "L3"]
CacheTier = Literal["gpu", "cpu", "disk", "remote"]
EventType = Literal[
    "eviction",
    "preemption",
    "pressure",
    "allocation_failure",
    "offload",
    "restore",
]


class CollectionMeta(BaseModel):
    """Provenance metadata describing how a telemetry snapshot was obtained."""

    method: CollectionMethod = "inferred"
    confidence: ConfidenceLevel = "inferred"
    level: TelemetryLevel = "L1"
    timestamp: float = Field(default_factory=time.time)


class KvCacheMetrics(BaseModel):
    """Normalized KV-cache pool metrics for a single memory tier."""

    tier: CacheTier = "gpu"
    capacity_bytes: int | None = None
    used_bytes: int | None = None
    utilization: float | None = Field(default=None, ge=0.0, le=1.0)
    free_blocks: int | None = None
    active_blocks: int | None = None
    evictable_blocks: int | None = None
    eviction_count: int | None = None
    reuse_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    residency_available: bool = False
    fragmentation: float | None = Field(default=None, ge=0.0, le=1.0)
    preemption_count: int | None = None
    allocation_failures: int | None = None
    transfer_bytes: int | None = None
    offload_bytes: int | None = None
    restore_bytes: int | None = None


class PrefixCacheMetrics(BaseModel):
    """Normalized prefix-cache metrics.

    ``hit_ratio`` is strictly the query-level hit ratio (``hits / queries``).
    ``token_reuse_ratio`` is strictly the token-level reuse ratio
    (``cached_tokens / queried_tokens``). They are tracked independently and
    must never be substituted for one another.
    """

    queries: int | None = None
    hits: int | None = None
    misses: int | None = None
    hit_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    queried_tokens: int | None = None
    cached_tokens: int | None = None
    uncached_tokens: int | None = None
    token_reuse_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    insertion_rate: float | None = None
    eviction_rate: float | None = None
    cache_source: CacheTier = "gpu"


class SchedulerMetrics(BaseModel):
    """Normalized request scheduler and latency metrics."""

    prefill_latency_ms: float | None = None
    prefill_tok_s: float | None = None
    decode_latency_ms: float | None = None
    decode_tok_s: float | None = None
    ttft_ms: float | None = None
    itl_ms: float | None = None
    queue_latency_ms: float | None = None
    batch_size: int | None = None
    running_requests: int | None = None
    waiting_requests: int | None = None
    preemption_count: int | None = None
    spec_accept_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    cancellation_rate: float | None = Field(default=None, ge=0.0, le=1.0)


class InferenceTelemetrySnapshot(BaseModel):
    """Top-level normalized telemetry snapshot for one (host, engine, model)."""

    host_id: str = "local"
    runtime: str = "native"
    container_id: str | None = None
    engine: str
    model: str = "unknown"
    cache: list[KvCacheMetrics] = Field(default_factory=list)
    prefix_cache: PrefixCacheMetrics = Field(default_factory=PrefixCacheMetrics)
    scheduler: SchedulerMetrics = Field(default_factory=SchedulerMetrics)
    collection: CollectionMeta = Field(default_factory=CollectionMeta)
    raw_metrics_present: list[str] = Field(default_factory=list)


class ResidencySample(BaseModel):
    """Block/pool residency metadata sample (never raw KV tensors)."""

    host_id: str
    engine: str
    model: str
    tier: CacheTier = "gpu"
    residency_available: bool = False
    utilization: float | None = Field(default=None, ge=0.0, le=1.0)
    active_blocks: int | None = None
    free_blocks: int | None = None
    evictable_blocks: int | None = None
    histogram_buckets: dict[str, float] = Field(default_factory=dict)
    confidence: ConfidenceLevel = "direct"
    timestamp: float = Field(default_factory=time.time)


class KvCacheEvent(BaseModel):
    """Eviction, preemption, pressure, or transfer lifecycle event."""

    host_id: str
    engine: str
    model: str
    event_type: EventType
    tier: CacheTier = "gpu"
    count: int | None = None
    utilization: float | None = Field(default=None, ge=0.0, le=1.0)
    detail: str = ""
    confidence: ConfidenceLevel = "direct"
    timestamp: float = Field(default_factory=time.time)


class TierTransferStats(BaseModel):
    """Tier transfer counters and latency metadata (GPU <-> CPU <-> disk/remote)."""

    host_id: str
    engine: str
    model: str
    tier: CacheTier = "cpu"
    transfer_bytes: int | None = None
    offload_bytes: int | None = None
    restore_bytes: int | None = None
    load_back_seconds: float | None = None
    confidence: ConfidenceLevel = "direct"
    timestamp: float = Field(default_factory=time.time)


class ParseResult(BaseModel):
    """Internal helper carrying parsed snapshots plus optional sideband metadata."""

    snapshots: list[InferenceTelemetrySnapshot] = Field(default_factory=list)
    residency_samples: list[ResidencySample] = Field(default_factory=list)
    transfers: list[TierTransferStats] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)
