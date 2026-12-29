"""Thread-safe ring-buffer store for normalized inference & KV-cache telemetry.

Never stores raw KV tensor contents — only normalized numeric/metadata telemetry,
residency histogram summaries, lifecycle events, and tier transfer counters.
"""
from __future__ import annotations

import threading
import time
from collections import Counter, deque
from typing import Any, Iterable

from .engines.registry import EngineAdapterRegistry, get_default_registry
from .models import (
    InferenceTelemetrySnapshot,
    KvCacheEvent,
    ResidencySample,
    TierTransferStats,
)

PRESSURE_UTILIZATION_THRESHOLD = 0.85

SnapshotKey = tuple[str, str, str]


def _prom_escape(value: str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def _prom_labels(labels: dict[str, str]) -> str:
    parts = [f'{k}="{_prom_escape(v)}"' for k, v in labels.items()]
    return "{" + ",".join(parts) + "}"


def _matches(
    item_host: str,
    item_engine: str,
    item_model: str,
    *,
    host_id: str | None = None,
    engine: str | None = None,
    model: str | None = None,
) -> bool:
    if host_id and item_host != host_id:
        return False
    if engine and item_engine.lower() != engine.lower():
        return False
    if model and item_model != model:
        return False
    return True


class InferenceTelemetryStore:
    """Thread-safe bounded store for inference telemetry snapshots and sidebands."""

    def __init__(
        self,
        *,
        max_history: int = 500,
        max_events: int = 500,
        max_residency: int = 500,
        max_transfers: int = 500,
        pressure_threshold: float = PRESSURE_UTILIZATION_THRESHOLD,
    ) -> None:
        self._lock = threading.RLock()
        self._pressure_threshold = pressure_threshold
        self._latest: dict[SnapshotKey, InferenceTelemetrySnapshot] = {}
        self._history: deque[InferenceTelemetrySnapshot] = deque(maxlen=max(1, max_history))
        self._residency: deque[ResidencySample] = deque(maxlen=max(1, max_residency))
        self._events: deque[KvCacheEvent] = deque(maxlen=max(1, max_events))
        self._transfers: deque[TierTransferStats] = deque(maxlen=max(1, max_transfers))

    def clear(self) -> None:
        with self._lock:
            self._latest.clear()
            self._history.clear()
            self._residency.clear()
            self._events.clear()
            self._transfers.clear()

    def ingest(
        self,
        snapshot: InferenceTelemetrySnapshot,
        *,
        record_derived_residency: bool = True,
        record_derived_transfers: bool = True,
    ) -> None:
        """Store a normalized snapshot and derive metadata events/samples."""
        key: SnapshotKey = (snapshot.host_id, snapshot.engine.lower(), snapshot.model)
        ts = snapshot.collection.timestamp or time.time()
        confidence = snapshot.collection.confidence

        with self._lock:
            prev = self._latest.get(key)
            self._latest[key] = snapshot
            self._history.append(snapshot)

            prev_pools = {p.tier: p for p in prev.cache} if prev else {}
            for pool in snapshot.cache:
                prev_pool = prev_pools.get(pool.tier)

                if record_derived_residency and (
                    pool.residency_available
                    or pool.active_blocks is not None
                    or pool.free_blocks is not None
                ):
                    self._residency.append(
                        ResidencySample(
                            host_id=snapshot.host_id,
                            engine=snapshot.engine,
                            model=snapshot.model,
                            tier=pool.tier,
                            residency_available=pool.residency_available,
                            utilization=pool.utilization,
                            active_blocks=pool.active_blocks,
                            free_blocks=pool.free_blocks,
                            evictable_blocks=pool.evictable_blocks,
                            confidence=confidence,
                            timestamp=ts,
                        )
                    )

                # Eviction events
                if pool.eviction_count is not None and pool.eviction_count > 0:
                    delta = (
                        pool.eviction_count - prev_pool.eviction_count
                        if (prev_pool and prev_pool.eviction_count is not None)
                        else pool.eviction_count
                    )
                    if delta > 0:
                        self._events.append(
                            KvCacheEvent(
                                host_id=snapshot.host_id,
                                engine=snapshot.engine,
                                model=snapshot.model,
                                event_type="eviction",
                                tier=pool.tier,
                                count=delta,
                                utilization=pool.utilization,
                                detail=f"{delta} KV cache eviction(s) observed on {pool.tier} tier",
                                confidence=confidence,
                                timestamp=ts,
                            )
                        )

                # Preemption events
                if pool.preemption_count is not None and pool.preemption_count > 0:
                    delta = (
                        pool.preemption_count - prev_pool.preemption_count
                        if (prev_pool and prev_pool.preemption_count is not None)
                        else pool.preemption_count
                    )
                    if delta > 0:
                        self._events.append(
                            KvCacheEvent(
                                host_id=snapshot.host_id,
                                engine=snapshot.engine,
                                model=snapshot.model,
                                event_type="preemption",
                                tier=pool.tier,
                                count=delta,
                                utilization=pool.utilization,
                                detail=f"{delta} request preemption(s) observed on {pool.tier} tier",
                                confidence=confidence,
                                timestamp=ts,
                            )
                        )

                # Allocation failure events
                if pool.allocation_failures is not None and pool.allocation_failures > 0:
                    delta = (
                        pool.allocation_failures - prev_pool.allocation_failures
                        if (prev_pool and prev_pool.allocation_failures is not None)
                        else pool.allocation_failures
                    )
                    if delta > 0:
                        self._events.append(
                            KvCacheEvent(
                                host_id=snapshot.host_id,
                                engine=snapshot.engine,
                                model=snapshot.model,
                                event_type="allocation_failure",
                                tier=pool.tier,
                                count=delta,
                                utilization=pool.utilization,
                                detail=f"{delta} KV allocation failure(s) on {pool.tier} tier",
                                confidence=confidence,
                                timestamp=ts,
                            )
                        )

                # High-utilization pressure event
                if (
                    pool.utilization is not None
                    and pool.utilization >= self._pressure_threshold
                ):
                    self._events.append(
                        KvCacheEvent(
                            host_id=snapshot.host_id,
                            engine=snapshot.engine,
                            model=snapshot.model,
                            event_type="pressure",
                            tier=pool.tier,
                            utilization=pool.utilization,
                            detail=(
                                f"KV cache utilization {pool.utilization:.1%} exceeds "
                                f"pressure threshold {self._pressure_threshold:.0%}"
                            ),
                            confidence=confidence,
                            timestamp=ts,
                        )
                    )

                # Transfer stats derived from pool counters
                if record_derived_transfers and any(
                    v is not None and v > 0
                    for v in (pool.transfer_bytes, pool.offload_bytes, pool.restore_bytes)
                ):
                    self._transfers.append(
                        TierTransferStats(
                            host_id=snapshot.host_id,
                            engine=snapshot.engine,
                            model=snapshot.model,
                            tier=pool.tier,
                            transfer_bytes=pool.transfer_bytes,
                            offload_bytes=pool.offload_bytes,
                            restore_bytes=pool.restore_bytes,
                            confidence=confidence,
                            timestamp=ts,
                        )
                    )

    def ingest_batch(self, snapshots: Iterable[InferenceTelemetrySnapshot]) -> int:
        count = 0
        for snap in snapshots:
            self.ingest(snap)
            count += 1
        return count

    def record_residency(self, sample: ResidencySample) -> None:
        with self._lock:
            self._residency.append(sample)

    def record_transfer(self, stat: TierTransferStats) -> None:
        with self._lock:
            self._transfers.append(stat)

    def record_event(self, event: KvCacheEvent) -> None:
        with self._lock:
            self._events.append(event)

    def ingest_payload(
        self,
        engine_name: str | None,
        payload: str | dict[str, Any] | list[Any],
        *,
        registry: EngineAdapterRegistry | None = None,
        host_id: str = "local",
        runtime: str = "native",
        container_id: str | None = None,
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[InferenceTelemetrySnapshot]:
        """Parse an engine payload via ``registry`` and ingest all outputs."""
        reg = registry or get_default_registry()
        extra_residency = reg.extract_residency(
            engine_name, payload, host_id=host_id, model=model, timestamp=timestamp
        )
        extra_transfers = reg.extract_transfers(
            engine_name, payload, host_id=host_id, model=model, timestamp=timestamp
        )
        snapshots = reg.parse(
            engine_name,
            payload,
            host_id=host_id,
            runtime=runtime,
            container_id=container_id,
            model=model,
            timestamp=timestamp,
        )
        for snap in snapshots:
            self.ingest(
                snap,
                record_derived_residency=not bool(extra_residency),
                record_derived_transfers=not bool(extra_transfers),
            )
        for sample in extra_residency:
            self.record_residency(sample)
        for transfer in extra_transfers:
            self.record_transfer(transfer)
        return snapshots

    def list_snapshots(
        self,
        *,
        host_id: str | None = None,
        engine: str | None = None,
        model: str | None = None,
    ) -> list[InferenceTelemetrySnapshot]:
        with self._lock:
            return [
                snap
                for snap in self._latest.values()
                if _matches(
                    snap.host_id,
                    snap.engine,
                    snap.model,
                    host_id=host_id,
                    engine=engine,
                    model=model,
                )
            ]

    def get_pools(
        self,
        *,
        host_id: str | None = None,
        engine: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        pools: list[dict[str, Any]] = []
        for snap in self.list_snapshots(host_id=host_id, engine=engine, model=model):
            for pool in snap.cache:
                pools.append(
                    {
                        "host_id": snap.host_id,
                        "runtime": snap.runtime,
                        "engine": snap.engine,
                        "model": snap.model,
                        "tier": pool.tier,
                        "capacity_bytes": pool.capacity_bytes,
                        "used_bytes": pool.used_bytes,
                        "utilization": pool.utilization,
                        "reuse_rate": pool.reuse_rate,
                        "fragmentation": pool.fragmentation,
                        "residency_available": pool.residency_available,
                        "confidence": snap.collection.confidence,
                        "method": snap.collection.method,
                        "level": snap.collection.level,
                        "timestamp": snap.collection.timestamp,
                    }
                )
        return pools

    def get_blocks(
        self,
        *,
        host_id: str | None = None,
        engine: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return block metadata/counts only — never raw KV tensor contents."""
        rows: list[dict[str, Any]] = []
        for snap in self.list_snapshots(host_id=host_id, engine=engine, model=model):
            for pool in snap.cache:
                rows.append(
                    {
                        "host_id": snap.host_id,
                        "engine": snap.engine,
                        "model": snap.model,
                        "tier": pool.tier,
                        "free_blocks": pool.free_blocks,
                        "active_blocks": pool.active_blocks,
                        "evictable_blocks": pool.evictable_blocks,
                        "eviction_count": pool.eviction_count,
                        "allocation_failures": pool.allocation_failures,
                        "confidence": snap.collection.confidence,
                        "timestamp": snap.collection.timestamp,
                    }
                )
        return rows

    def get_residency(
        self,
        *,
        host_id: str | None = None,
        engine: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            samples = [
                r.model_dump()
                for r in self._residency
                if _matches(
                    r.host_id,
                    r.engine,
                    r.model,
                    host_id=host_id,
                    engine=engine,
                    model=model,
                )
            ]
        snaps = self.list_snapshots(host_id=host_id, engine=engine, model=model)
        available = any(
            pool.residency_available for snap in snaps for pool in snap.cache
        ) or any(s.get("residency_available") for s in samples)
        return {
            "residency_available": available,
            "count": len(samples),
            "samples": samples,
        }

    def get_events(
        self,
        *,
        host_id: str | None = None,
        engine: str | None = None,
        model: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        cap = max(1, min(int(limit), 1000))
        with self._lock:
            matched = [
                e.model_dump()
                for e in reversed(self._events)
                if _matches(
                    e.host_id,
                    e.engine,
                    e.model,
                    host_id=host_id,
                    engine=engine,
                    model=model,
                )
            ]
        return matched[:cap]

    def get_transfers(
        self,
        *,
        host_id: str | None = None,
        engine: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            return [
                t.model_dump()
                for t in self._transfers
                if _matches(
                    t.host_id,
                    t.engine,
                    t.model,
                    host_id=host_id,
                    engine=engine,
                    model=model,
                )
            ]

    def get_diagnostics(self) -> dict[str, Any]:
        snaps = self.list_snapshots()
        engines = Counter(s.engine for s in snaps)
        confidence = Counter(s.collection.confidence for s in snaps)
        methods = Counter(s.collection.method for s in snaps)
        levels = Counter(s.collection.level for s in snaps)
        with self._lock:
            history_len = len(self._history)
            events_len = len(self._events)
            residency_len = len(self._residency)
            transfers_len = len(self._transfers)

        residency_engines = sorted(
            {
                s.engine
                for s in snaps
                if any(p.residency_available for p in s.cache)
            }
        )
        return {
            "total_snapshots": len(snaps),
            "history_size": history_len,
            "events_count": events_len,
            "residency_samples_count": residency_len,
            "transfers_count": transfers_len,
            "engines_covered": sorted(engines.keys()),
            "registered_engines": get_default_registry().list_engines(),
            "per_engine_counts": dict(sorted(engines.items())),
            "confidence_breakdown": {
                "direct": confidence.get("direct", 0),
                "inferred": confidence.get("inferred", 0),
            },
            "method_breakdown": dict(sorted(methods.items())),
            "level_breakdown": dict(sorted(levels.items())),
            "residency_engines": residency_engines,
        }

    def export_json(self) -> dict[str, Any]:
        """Export full normalized telemetry state as JSON-safe dict (no raw tensors)."""
        return {
            "snapshots": [s.model_dump() for s in self.list_snapshots()],
            "pools": self.get_pools(),
            "blocks": self.get_blocks(),
            "residency": self.get_residency(),
            "events": self.get_events(),
            "transfers": self.get_transfers(),
            "diagnostics": self.get_diagnostics(),
        }

    def export_prometheus(self) -> str:
        """Export normalized metrics in Prometheus text exposition format 0.0.4."""
        snaps = self.list_snapshots()
        lines: list[str] = [
            "# HELP inference_kv_cache_utilization Normalized KV cache utilization ratio (0..1).",
            "# TYPE inference_kv_cache_utilization gauge",
            "# HELP inference_kv_cache_blocks Normalized KV cache block count by state.",
            "# TYPE inference_kv_cache_blocks gauge",
            "# HELP inference_prefix_cache_hit_ratio Query-level prefix cache hit ratio (hits/queries).",
            "# TYPE inference_prefix_cache_hit_ratio gauge",
            "# HELP inference_prefix_cache_token_reuse_ratio Token-level prefix cache reuse ratio (cached_tokens/queried_tokens).",
            "# TYPE inference_prefix_cache_token_reuse_ratio gauge",
            "# HELP inference_scheduler_requests Scheduler request counts by state.",
            "# TYPE inference_scheduler_requests gauge",
            "# HELP inference_scheduler_preemptions_total Preemption count reported by the engine.",
            "# TYPE inference_scheduler_preemptions_total counter",
            "# HELP inference_kv_cache_transfer_bytes_total Tier transfer bytes by direction.",
            "# TYPE inference_kv_cache_transfer_bytes_total counter",
        ]

        for snap in snaps:
            base = {
                "host_id": snap.host_id,
                "engine": snap.engine,
                "model": snap.model,
                "confidence": snap.collection.confidence,
                "level": snap.collection.level,
            }
            for pool in snap.cache:
                tier_lbl = {**base, "tier": pool.tier}
                if pool.utilization is not None:
                    lines.append(f"inference_kv_cache_utilization{_prom_labels(tier_lbl)} {pool.utilization}")
                if pool.active_blocks is not None:
                    lines.append(f"inference_kv_cache_blocks{_prom_labels({**tier_lbl, 'state': 'active'})} {pool.active_blocks}")
                if pool.free_blocks is not None:
                    lines.append(f"inference_kv_cache_blocks{_prom_labels({**tier_lbl, 'state': 'free'})} {pool.free_blocks}")
                if pool.evictable_blocks is not None:
                    lines.append(f"inference_kv_cache_blocks{_prom_labels({**tier_lbl, 'state': 'evictable'})} {pool.evictable_blocks}")
                if pool.offload_bytes is not None:
                    lines.append(f"inference_kv_cache_transfer_bytes_total{_prom_labels({**tier_lbl, 'direction': 'offload'})} {pool.offload_bytes}")
                if pool.restore_bytes is not None:
                    lines.append(f"inference_kv_cache_transfer_bytes_total{_prom_labels({**tier_lbl, 'direction': 'restore'})} {pool.restore_bytes}")
                if pool.transfer_bytes is not None:
                    lines.append(f"inference_kv_cache_transfer_bytes_total{_prom_labels({**tier_lbl, 'direction': 'total'})} {pool.transfer_bytes}")

            pc = snap.prefix_cache
            if pc.hit_ratio is not None:
                lines.append(
                    f"inference_prefix_cache_hit_ratio{_prom_labels({**base, 'cache_source': pc.cache_source})} {pc.hit_ratio}"
                )
            if pc.token_reuse_ratio is not None:
                lines.append(
                    f"inference_prefix_cache_token_reuse_ratio{_prom_labels({**base, 'cache_source': pc.cache_source})} {pc.token_reuse_ratio}"
                )

            sched = snap.scheduler
            if sched.running_requests is not None:
                lines.append(f"inference_scheduler_requests{_prom_labels({**base, 'state': 'running'})} {sched.running_requests}")
            if sched.waiting_requests is not None:
                lines.append(f"inference_scheduler_requests{_prom_labels({**base, 'state': 'waiting'})} {sched.waiting_requests}")
            if sched.preemption_count is not None:
                lines.append(f"inference_scheduler_preemptions_total{_prom_labels(base)} {sched.preemption_count}")

        return "\n".join(lines) + "\n"


_default_store = InferenceTelemetryStore()


def get_inference_store() -> InferenceTelemetryStore:
    """Return the process-wide default ``InferenceTelemetryStore``."""
    return _default_store


def set_inference_store(store: InferenceTelemetryStore) -> None:
    """Replace the default store (primarily for tests)."""
    global _default_store
    _default_store = store
