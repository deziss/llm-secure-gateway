"""Agent-to-agent data transfer & payload lineage tracker.

Tracks structured agent-to-agent message transfers in a thread-safe bounded
ring buffer with:

- Deterministic SHA-256 content hashing (``sha256:<hex>``) and integrity
  verification with structured ``payload_corruption`` alert emission.
- Strictly separated latency phases (never conflated into a single number):
  ``serialization_ms``, ``deserialization_ms``, ``transfer_latency_ms``,
  ``queue_wait_ms``, ``processing_ms``, and ``validation_ms``.
- Compression ratio computation and optional ``artifact_ref`` pointers for
  large offloaded payloads.
- Parent-linked chronological lineage reconstruction per ``trace_id``.
- Multi-tenant filtering via ``owner_id``.

This module uses only the Python standard library so it can be imported from
any gateway layer without introducing import cycles.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import logging
import math
import threading
from typing import Any, Callable, Optional
import uuid

logger = logging.getLogger("llm_gateway.observability.transfers")

DEFAULT_MAXLEN = 2000

LATENCY_FIELDS: tuple[str, ...] = (
    "serialization_ms",
    "deserialization_ms",
    "transfer_latency_ms",
    "queue_wait_ms",
    "processing_ms",
    "validation_ms",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_hash(value: str) -> str:
    cleaned = value.strip().lower()
    if cleaned.startswith("sha256:"):
        return cleaned
    if ":" not in cleaned:
        return f"sha256:{cleaned}"
    return cleaned


def _clean_latency(name: str, value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number or None, got bool")
    f = float(value)
    if not math.isfinite(f) or f < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return f


def _clean_non_negative_int(name: str, value: Optional[int]) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an int or None, got bool")
    i = int(value)
    if i < 0:
        raise ValueError(f"{name} must be non-negative, got {value!r}")
    return i


def _payload_to_bytes(payload: bytes | str) -> bytes:
    if isinstance(payload, str):
        return payload.encode("utf-8")
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return bytes(payload)
    raise TypeError(f"payload must be bytes or str, got {type(payload).__name__}")


def compute_content_hash(payload: bytes | str) -> str:
    """Compute a SHA-256 content hash formatted as ``sha256:<hex>``."""
    raw = _payload_to_bytes(payload)
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _build_corruption_alert(
    record: "AgentTransferRecord",
    *,
    expected_hash: Optional[str],
    actual_hash: Optional[str],
    error: str,
) -> dict[str, Any]:
    return {
        "event_type": "payload_corruption",
        "severity": "critical",
        "message_id": record.message_id,
        "trace_id": record.trace_id,
        "parent_message_id": record.parent_message_id,
        "source_agent": record.source_agent,
        "target_agent": record.target_agent,
        "owner_id": record.owner_id,
        "dataset_id": record.dataset_id,
        "context_epoch": record.context_epoch,
        "artifact_ref": record.artifact_ref,
        "expected_hash": expected_hash,
        "actual_hash": actual_hash,
        "error": error,
        "created_at": _utc_now_iso(),
    }


@dataclass
class AgentTransferRecord:
    """Immutable-friendly record of a single agent-to-agent data transfer."""

    message_id: str
    trace_id: str
    parent_message_id: Optional[str] = None
    source_agent: str = ""
    target_agent: str = ""
    owner_id: Optional[str] = None
    payload_type: str = "unknown"
    payload_size_bytes: int = 0
    compressed_size_bytes: Optional[int] = None
    compression_ratio: Optional[float] = None
    content_hash: Optional[str] = None
    dataset_id: Optional[str] = None
    context_epoch: Optional[int] = None
    artifact_ref: Optional[str] = None
    # Separated latencies (never conflated).
    serialization_ms: Optional[float] = None
    deserialization_ms: Optional[float] = None
    transfer_latency_ms: Optional[float] = None
    queue_wait_ms: Optional[float] = None
    processing_ms: Optional[float] = None
    validation_ms: Optional[float] = None
    retry_count: int = 0
    token_count: Optional[int] = None
    structured_data_bytes: Optional[int] = None
    integrity_ok: bool = True
    integrity_error: Optional[str] = None
    created_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TransferTracker:
    """Thread-safe bounded ring buffer tracking agent-to-agent transfers."""

    def __init__(
        self,
        maxlen: int = DEFAULT_MAXLEN,
        *,
        alert_maxlen: Optional[int] = None,
        on_alert: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        if maxlen < 1:
            raise ValueError(f"maxlen must be >= 1, got {maxlen}")
        resolved_alert_maxlen = maxlen if alert_maxlen is None else alert_maxlen
        if resolved_alert_maxlen < 1:
            raise ValueError(f"alert_maxlen must be >= 1, got {resolved_alert_maxlen}")

        self.maxlen = maxlen
        self._on_alert = on_alert
        self._lock = threading.Lock()
        # Entries stored as (seq, record) to break ties when created_at matches.
        self._records: deque[tuple[int, AgentTransferRecord]] = deque()
        self._by_message_id: dict[str, AgentTransferRecord] = {}
        self._alerts: deque[dict[str, Any]] = deque(maxlen=resolved_alert_maxlen)
        self._seq = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)

    def _emit_alert_unlocked(self, alert: dict[str, Any]) -> None:
        self._alerts.append(alert)

    def _notify_alert(self, alert: dict[str, Any]) -> None:
        logger.warning(
            "payload_corruption detected message_id=%s trace_id=%s source=%s target=%s error=%s",
            alert.get("message_id"),
            alert.get("trace_id"),
            alert.get("source_agent"),
            alert.get("target_agent"),
            alert.get("error"),
            extra={"transfer_alert": alert},
        )
        if self._on_alert is not None:
            try:
                self._on_alert(dict(alert))
            except Exception:
                logger.exception("TransferTracker on_alert callback failed")

    def record_transfer(
        self,
        *,
        source_agent: str,
        target_agent: str,
        trace_id: Optional[str] = None,
        message_id: Optional[str] = None,
        parent_message_id: Optional[str] = None,
        owner_id: Optional[str] = None,
        payload: Optional[bytes | str] = None,
        payload_type: str = "unknown",
        payload_size_bytes: Optional[int] = None,
        compressed_size_bytes: Optional[int] = None,
        compression_ratio: Optional[float] = None,
        content_hash: Optional[str] = None,
        expected_hash: Optional[str] = None,
        dataset_id: Optional[str] = None,
        context_epoch: Optional[int] = None,
        artifact_ref: Optional[str] = None,
        serialization_ms: Optional[float] = None,
        deserialization_ms: Optional[float] = None,
        transfer_latency_ms: Optional[float] = None,
        queue_wait_ms: Optional[float] = None,
        processing_ms: Optional[float] = None,
        validation_ms: Optional[float] = None,
        retry_count: int = 0,
        token_count: Optional[int] = None,
        structured_data_bytes: Optional[int] = None,
        created_at: Optional[str | datetime] = None,
    ) -> AgentTransferRecord:
        """Record a transfer, computing hash/ratio and verifying ``expected_hash``."""
        resolved_message_id = message_id or f"msg-{uuid.uuid4().hex[:16]}"
        resolved_trace_id = trace_id or f"trace-{uuid.uuid4().hex[:16]}"

        raw_bytes: Optional[bytes] = None
        if payload is not None:
            raw_bytes = _payload_to_bytes(payload)

        if content_hash is not None:
            resolved_hash: Optional[str] = _normalize_hash(content_hash)
        elif raw_bytes is not None:
            resolved_hash = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"
        else:
            resolved_hash = None

        if payload_size_bytes is None:
            resolved_size = len(raw_bytes) if raw_bytes is not None else 0
        else:
            resolved_size = _clean_non_negative_int("payload_size_bytes", payload_size_bytes) or 0

        resolved_compressed = _clean_non_negative_int("compressed_size_bytes", compressed_size_bytes)
        if resolved_compressed is not None and resolved_size > 0:
            resolved_ratio: Optional[float] = round(resolved_compressed / resolved_size, 4)
        elif resolved_compressed is not None:
            resolved_ratio = None
        else:
            resolved_ratio = compression_ratio

        if isinstance(created_at, datetime):
            if created_at.tzinfo is None:
                resolved_created_at = created_at.replace(tzinfo=timezone.utc).isoformat()
            else:
                resolved_created_at = created_at.isoformat()
        elif created_at is not None:
            resolved_created_at = created_at
        else:
            resolved_created_at = _utc_now_iso()

        resolved_retry_count = _clean_non_negative_int("retry_count", retry_count) or 0
        resolved_token_count = _clean_non_negative_int("token_count", token_count)
        resolved_structured_bytes = _clean_non_negative_int(
            "structured_data_bytes", structured_data_bytes
        )

        record = AgentTransferRecord(
            message_id=resolved_message_id,
            trace_id=resolved_trace_id,
            parent_message_id=parent_message_id,
            source_agent=source_agent,
            target_agent=target_agent,
            owner_id=owner_id,
            payload_type=payload_type,
            payload_size_bytes=resolved_size,
            compressed_size_bytes=resolved_compressed,
            compression_ratio=resolved_ratio,
            content_hash=resolved_hash,
            dataset_id=dataset_id,
            context_epoch=context_epoch,
            artifact_ref=artifact_ref,
            serialization_ms=_clean_latency("serialization_ms", serialization_ms),
            deserialization_ms=_clean_latency("deserialization_ms", deserialization_ms),
            transfer_latency_ms=_clean_latency("transfer_latency_ms", transfer_latency_ms),
            queue_wait_ms=_clean_latency("queue_wait_ms", queue_wait_ms),
            processing_ms=_clean_latency("processing_ms", processing_ms),
            validation_ms=_clean_latency("validation_ms", validation_ms),
            retry_count=resolved_retry_count,
            token_count=resolved_token_count,
            structured_data_bytes=resolved_structured_bytes,
            integrity_ok=True,
            integrity_error=None,
            created_at=resolved_created_at,
        )

        alert: Optional[dict[str, Any]] = None
        if expected_hash is not None:
            norm_expected = _normalize_hash(expected_hash)
            if resolved_hash is None:
                record.integrity_ok = False
                record.integrity_error = (
                    f"missing payload/content_hash to verify expected_hash={norm_expected}"
                )
                alert = _build_corruption_alert(
                    record,
                    expected_hash=norm_expected,
                    actual_hash=None,
                    error=record.integrity_error,
                )
            elif resolved_hash != norm_expected:
                record.integrity_ok = False
                record.integrity_error = (
                    f"content_hash mismatch: expected {norm_expected}, got {resolved_hash}"
                )
                alert = _build_corruption_alert(
                    record,
                    expected_hash=norm_expected,
                    actual_hash=resolved_hash,
                    error=record.integrity_error,
                )

        with self._lock:
            if len(self._records) >= self.maxlen:
                _, evicted = self._records.popleft()
                if self._by_message_id.get(evicted.message_id) is evicted:
                    del self._by_message_id[evicted.message_id]
            self._seq += 1
            self._records.append((self._seq, record))
            self._by_message_id[record.message_id] = record
            if alert is not None:
                self._emit_alert_unlocked(alert)

        if alert is not None:
            self._notify_alert(alert)

        return record

    def verify_payload_hash(self, message_id: str, payload: bytes | str) -> dict[str, Any]:
        """Verify ``payload`` SHA-256 against the recorded lineage hash for ``message_id``."""
        actual_hash = compute_content_hash(payload)
        alert: Optional[dict[str, Any]] = None

        with self._lock:
            record = self._by_message_id.get(message_id)
            if record is None:
                return {
                    "found": False,
                    "message_id": message_id,
                    "integrity_ok": False,
                    "expected_hash": None,
                    "actual_hash": actual_hash,
                    "error": f"transfer record not found for message_id={message_id}",
                    "alert": None,
                }
            expected_hash = record.content_hash
            if expected_hash is None:
                return {
                    "found": True,
                    "message_id": message_id,
                    "integrity_ok": False,
                    "expected_hash": None,
                    "actual_hash": actual_hash,
                    "error": f"no content_hash recorded for message_id={message_id}",
                    "alert": None,
                }
            if actual_hash != expected_hash:
                error = f"content_hash mismatch: expected {expected_hash}, got {actual_hash}"
                record.integrity_ok = False
                record.integrity_error = error
                alert = _build_corruption_alert(
                    record,
                    expected_hash=expected_hash,
                    actual_hash=actual_hash,
                    error=error,
                )
                self._emit_alert_unlocked(alert)
                result = {
                    "found": True,
                    "message_id": message_id,
                    "integrity_ok": False,
                    "expected_hash": expected_hash,
                    "actual_hash": actual_hash,
                    "error": error,
                    "alert": dict(alert),
                }
            else:
                result = {
                    "found": True,
                    "message_id": message_id,
                    "integrity_ok": True,
                    "expected_hash": expected_hash,
                    "actual_hash": actual_hash,
                    "error": None,
                    "alert": None,
                }

        if alert is not None:
            self._notify_alert(alert)

        return result

    def list_transfers(
        self,
        limit: int = 100,
        trace_id: Optional[str] = None,
        source_agent: Optional[str] = None,
        target_agent: Optional[str] = None,
        corrupted_only: bool = False,
        owner_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Return matching transfer records, newest first."""
        if limit <= 0:
            return []
        with self._lock:
            out: list[dict[str, Any]] = []
            for _, record in reversed(self._records):
                if trace_id is not None and record.trace_id != trace_id:
                    continue
                if source_agent is not None and record.source_agent != source_agent:
                    continue
                if target_agent is not None and record.target_agent != target_agent:
                    continue
                if corrupted_only and record.integrity_ok:
                    continue
                if owner_id is not None and record.owner_id != owner_id:
                    continue
                out.append(record.to_dict())
                if len(out) >= limit:
                    break
            return out

    def list_alerts(
        self,
        limit: int = 100,
        trace_id: Optional[str] = None,
        owner_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Return emitted payload corruption alerts, newest first."""
        if limit <= 0:
            return []
        with self._lock:
            out: list[dict[str, Any]] = []
            for alert in reversed(self._alerts):
                if trace_id is not None and alert.get("trace_id") != trace_id:
                    continue
                if owner_id is not None and alert.get("owner_id") != owner_id:
                    continue
                out.append(dict(alert))
                if len(out) >= limit:
                    break
            return out

    def get_transfer_summary(
        self,
        trace_id: Optional[str] = None,
        owner_id: Optional[str] = None,
        top_edges_limit: int = 20,
    ) -> dict[str, Any]:
        """Aggregate totals, separated avg/max latencies, and top agent edges."""
        with self._lock:
            records = [
                record
                for _, record in self._records
                if (trace_id is None or record.trace_id == trace_id)
                and (owner_id is None or record.owner_id == owner_id)
            ]

        total_count = len(records)
        total_bytes = sum(r.payload_size_bytes for r in records)
        total_compressed_bytes = sum(
            r.compressed_size_bytes for r in records if r.compressed_size_bytes is not None
        )
        total_structured_data_bytes = sum(
            r.structured_data_bytes for r in records if r.structured_data_bytes is not None
        )
        total_tokens = sum(r.token_count for r in records if r.token_count is not None)
        ratios = [r.compression_ratio for r in records if r.compression_ratio is not None]
        avg_compression_ratio = round(sum(ratios) / len(ratios), 4) if ratios else None
        retry_count = sum(r.retry_count for r in records)
        corrupted_count = sum(1 for r in records if not r.integrity_ok)

        latencies: dict[str, dict[str, Any]] = {}
        for field_name in LATENCY_FIELDS:
            vals = [getattr(r, field_name) for r in records if getattr(r, field_name) is not None]
            count = len(vals)
            latencies[field_name] = {
                "count": count,
                "avg_ms": round(sum(vals) / count, 3) if count else None,
                "max_ms": round(max(vals), 3) if count else None,
            }

        edge_stats: dict[tuple[str, str], dict[str, Any]] = {}
        for r in records:
            key = (r.source_agent, r.target_agent)
            entry = edge_stats.get(key)
            if entry is None:
                entry = {
                    "edge": f"{r.source_agent} -> {r.target_agent}",
                    "source_agent": r.source_agent,
                    "target_agent": r.target_agent,
                    "count": 0,
                    "total_bytes": 0,
                    "corrupted_count": 0,
                    "retry_count": 0,
                }
                edge_stats[key] = entry
            entry["count"] += 1
            entry["total_bytes"] += r.payload_size_bytes
            if not r.integrity_ok:
                entry["corrupted_count"] += 1
            entry["retry_count"] += r.retry_count

        top_edges = sorted(
            edge_stats.values(),
            key=lambda e: (-e["count"], e["source_agent"], e["target_agent"]),
        )[: max(0, top_edges_limit)]

        return {
            "total_count": total_count,
            "total_bytes": total_bytes,
            "total_compressed_bytes": total_compressed_bytes,
            "total_structured_data_bytes": total_structured_data_bytes,
            "total_tokens": total_tokens,
            "avg_compression_ratio": avg_compression_ratio,
            "retry_count": retry_count,
            "corrupted_count": corrupted_count,
            "latencies": latencies,
            "top_edges": top_edges,
        }

    def get_lineage_chain(
        self,
        trace_id: str,
        *,
        owner_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return the parent-linked message lineage graph ordered chronologically."""
        with self._lock:
            matched = [
                (seq, record)
                for seq, record in self._records
                if record.trace_id == trace_id
                and (owner_id is None or record.owner_id == owner_id)
            ]

        matched.sort(key=lambda item: (item[1].created_at, item[0]))
        ordered = [record for _, record in matched]
        by_id: dict[str, AgentTransferRecord] = {r.message_id: r for r in ordered}

        children_map: dict[str, list[str]] = {r.message_id: [] for r in ordered}
        edges: list[dict[str, Any]] = []
        roots: list[str] = []

        for r in ordered:
            parent_id = r.parent_message_id
            if parent_id is not None and parent_id in by_id and parent_id != r.message_id:
                children_map[parent_id].append(r.message_id)
                edges.append({
                    "from_message_id": parent_id,
                    "to_message_id": r.message_id,
                    "source_agent": r.source_agent,
                    "target_agent": r.target_agent,
                })
            else:
                roots.append(r.message_id)

        depth_map: dict[str, int] = {}

        def _compute_depth(mid: str, visiting: set[str]) -> int:
            if mid in depth_map:
                return depth_map[mid]
            rec = by_id[mid]
            parent_id = rec.parent_message_id
            if (
                parent_id is None
                or parent_id not in by_id
                or parent_id == mid
                or parent_id in visiting
            ):
                depth_map[mid] = 0
                return 0
            visiting.add(mid)
            d = _compute_depth(parent_id, visiting) + 1
            visiting.remove(mid)
            depth_map[mid] = d
            return d

        nodes: list[dict[str, Any]] = []
        for r in ordered:
            node = r.to_dict()
            node["depth"] = _compute_depth(r.message_id, set())
            node["children"] = list(children_map[r.message_id])
            nodes.append(node)

        return {
            "trace_id": trace_id,
            "total_messages": len(ordered),
            "roots": roots,
            "corrupted_count": sum(1 for r in ordered if not r.integrity_ok),
            "nodes": nodes,
            "edges": edges,
        }

    def clear(self) -> None:
        """Remove all recorded transfers and alerts."""
        with self._lock:
            self._records.clear()
            self._by_message_id.clear()
            self._alerts.clear()
            self._seq = 0


_global_transfer_tracker: Optional[TransferTracker] = None
_tracker_init_lock = threading.Lock()


def get_transfer_tracker() -> TransferTracker:
    """Return the process-wide singleton ``TransferTracker``."""
    global _global_transfer_tracker
    if _global_transfer_tracker is None:
        with _tracker_init_lock:
            if _global_transfer_tracker is None:
                _global_transfer_tracker = TransferTracker()
    return _global_transfer_tracker
