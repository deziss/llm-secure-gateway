"""Standalone zero-dependency inference-engine telemetry collector for llm-gpu-agent."""
from .collector import (
    collect_inference_snapshots,
    inference_metrics_enabled,
    parse_engine_metrics,
    parse_prom_text,
)

__all__ = [
    "collect_inference_snapshots",
    "inference_metrics_enabled",
    "parse_engine_metrics",
    "parse_prom_text",
]
