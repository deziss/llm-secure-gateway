"""Base plugin interface and shared parsing helpers for inference engine adapters."""
from __future__ import annotations

import json
import math
import time
from abc import ABC, abstractmethod
from typing import Any

from ...observability.collect import promtext
from ..models import (
    InferenceTelemetrySnapshot,
    ResidencySample,
    TelemetryLevel,
    TierTransferStats,
)

Sample = promtext.Sample


def parse_prom_text(payload: str | dict[str, Any]) -> list[Sample]:
    """Parse Prometheus exposition text into ``Sample`` objects."""
    if not isinstance(payload, str):
        return []
    return promtext.parse(payload)


def parse_json_payload(payload: str | dict[str, Any] | list[Any]) -> dict[str, Any] | list[Any] | None:
    """Decode a JSON string or pass through a dict/list payload."""
    if isinstance(payload, (dict, list)):
        return payload
    if isinstance(payload, str):
        text = payload.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                return json.loads(text)
            except ValueError:
                return None
    return None


def clamp01(value: float | None) -> float | None:
    """Clamp a finite numeric ratio to ``[0.0, 1.0]``."""
    if value is None or math.isnan(value) or math.isinf(value):
        return None
    return round(min(1.0, max(0.0, float(value))), 6)


def safe_ratio(numerator: float | None, denominator: float | None) -> float | None:
    """Compute ``numerator / denominator`` clamped to ``[0.0, 1.0]`` when valid."""
    if numerator is None or denominator is None or denominator <= 0:
        return None
    if math.isnan(numerator) or math.isnan(denominator):
        return None
    return clamp01(numerator / denominator)


def safe_int(value: float | int | None) -> int | None:
    """Convert a finite numeric value to a non-negative int (or None)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    try:
        return max(0, int(round(float(value))))
    except (TypeError, ValueError):
        return None


def safe_float(value: float | int | None) -> float | None:
    """Convert a finite numeric value to float (or None)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def first_metric(
    samples: list[Sample],
    names: tuple[str, ...],
    *,
    agg: str = "sum",
    **match: str,
) -> float | None:
    """Return the aggregated value for the first matching metric name."""
    for name in names:
        hits = promtext.select(samples, name, **match)
        vals = [h.value for h in hits if not math.isnan(h.value) and not math.isinf(h.value)]
        if vals:
            return (sum(vals) / len(vals)) if agg == "mean" else sum(vals)
    return None


def hist_mean_ms(
    samples: list[Sample],
    base_names: tuple[str, ...],
    *,
    scale_to_ms: float = 1000.0,
    **match: str,
) -> float | None:
    """Return mean latency in milliseconds from cumulative histogram ``_sum``/``_count``."""
    for base in base_names:
        s_val = first_metric(samples, (f"{base}_sum",), **match)
        c_val = first_metric(samples, (f"{base}_count",), **match)
        if s_val is not None and c_val is not None and c_val > 0:
            return round((s_val / c_val) * scale_to_ms, 3)
    return None


def extract_hist_buckets(
    samples: list[Sample],
    metric_prefix: str,
) -> dict[str, float]:
    """Collect ``{le: count}`` buckets for matching histogram ``_bucket`` samples."""
    buckets: dict[str, float] = {}
    for s in samples:
        if s.name.startswith(metric_prefix) and s.name.endswith("_bucket"):
            le = s.labels.get("le")
            if le is not None and not math.isnan(s.value):
                buckets[le] = buckets.get(le, 0.0) + s.value
    return buckets


def metric_names_present(samples: list[Sample]) -> list[str]:
    """Sorted unique metric names observed in a Prometheus scrape."""
    return sorted({s.name for s in samples})


def model_labels_in(samples: list[Sample], label_key: str = "model_name") -> list[str]:
    """Return sorted distinct non-empty values for ``label_key`` across samples."""
    return sorted({str(s.labels[label_key]) for s in samples if s.labels.get(label_key)})


def filter_by_model(
    samples: list[Sample],
    model_name: str,
    label_key: str = "model_name",
) -> list[Sample]:
    """Return samples matching ``model_name`` plus unlabelled engine-wide samples."""
    return [
        s for s in samples
        if s.labels.get(label_key) == model_name or label_key not in s.labels
    ]


def now_or(timestamp: float | None) -> float:
    return float(timestamp) if timestamp is not None else time.time()


class EngineAdapter(ABC):
    """Plugin interface implemented by every inference engine telemetry adapter."""

    engine_name: str = ""
    default_metrics_path: str = "/metrics"
    supported_levels: tuple[TelemetryLevel, ...] = ("L1",)

    def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
        """Return True if this adapter recognizes ``payload`` for auto-detection."""
        return False

    @abstractmethod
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
        """Normalize an engine telemetry payload into snapshot models."""

    def extract_residency(
        self,
        payload: str | dict[str, Any] | list[Any],
        *,
        host_id: str = "local",
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[ResidencySample]:
        """Optional hook to extract residency histogram samples."""
        return []

    def extract_transfers(
        self,
        payload: str | dict[str, Any] | list[Any],
        *,
        host_id: str = "local",
        model: str | None = None,
        timestamp: float | None = None,
    ) -> list[TierTransferStats]:
        """Optional hook to extract tier transfer timing/byte stats."""
        return []
