"""Prometheus + in-memory metrics for the Redis Context Manager."""
from __future__ import annotations

import threading
from typing import Any

try:
    from prometheus_client import Counter, Histogram

    _TOKENS = Histogram(
        "gateway_context_tokens",
        "Estimated/measured prompt tokens entering the context manager",
        buckets=(1024, 4096, 16384, 32768, 65536, 131072, 180000, 262144),
    )
    _UTIL = Histogram(
        "gateway_context_utilization_ratio",
        "Context window utilization ratio before dispatch (0..1+)",
        buckets=(0.1, 0.25, 0.5, 0.65, 0.75, 0.85, 0.95, 1.0, 1.25),
    )
    _COMPACTIONS = Counter(
        "gateway_context_compactions_total",
        "Context management actions by strategy and outcome",
        ["strategy", "outcome"],
    )
    _TOKENS_SAVED = Counter(
        "gateway_context_tokens_saved_total",
        "Total prompt tokens saved by context management",
        ["strategy"],
    )
    _CACHE_HIT_RATIO = Histogram(
        "gateway_context_prefix_cache_hit_ratio",
        "Upstream cached_tokens / prompt_tokens ratio after context management",
        buckets=(0.0, 0.1, 0.25, 0.5, 0.7, 0.85, 0.95, 1.0),
    )
    _HAS_PROM = True
except Exception:  # pragma: no cover
    _HAS_PROM = False

_lock = threading.Lock()
_stats: dict[str, Any] = {
    "requests_observed": 0,
    "compactions_total": 0,
    "tool_clears_total": 0,
    "forks_total": 0,
    "tokens_saved_total": 0,
    "by_strategy": {},
    "cache_hit_samples": 0,
    "cache_hit_sum": 0.0,
}


def record_observation(
    *,
    tokens_before: int,
    tokens_after: int,
    max_context: int | None,
    strategy: str,
    outcome: str = "ok",
    is_fork: bool = False,
) -> None:
    saved = max(0, int(tokens_before) - int(tokens_after))
    if _HAS_PROM:
        _TOKENS.observe(max(0, tokens_before))
        if max_context and max_context > 0:
            _UTIL.observe(tokens_before / max_context)
        if strategy != "observe" or outcome != "noop":
            _COMPACTIONS.labels(strategy=strategy, outcome=outcome).inc()
        if saved > 0:
            _TOKENS_SAVED.labels(strategy=strategy).inc(saved)

    with _lock:
        _stats["requests_observed"] += 1
        if is_fork:
            _stats["forks_total"] += 1
        if strategy == "clear_tools" and outcome == "applied":
            _stats["tool_clears_total"] += 1
        if strategy in ("compact", "manual_compact", "hybrid") and outcome == "applied":
            _stats["compactions_total"] += 1
        _stats["tokens_saved_total"] += saved
        bucket = _stats["by_strategy"].setdefault(strategy, {"count": 0, "tokens_saved": 0})
        bucket["count"] += 1
        bucket["tokens_saved"] += saved


def record_cache_hit(cached_tokens: int, prompt_tokens: int) -> None:
    if prompt_tokens <= 0 or cached_tokens < 0:
        return
    ratio = min(1.0, cached_tokens / prompt_tokens)
    if _HAS_PROM:
        _CACHE_HIT_RATIO.observe(ratio)
    with _lock:
        _stats["cache_hit_samples"] += 1
        _stats["cache_hit_sum"] += ratio


def snapshot() -> dict[str, Any]:
    with _lock:
        samples = _stats["cache_hit_samples"]
        return {
            "requests_observed": _stats["requests_observed"],
            "compactions_total": _stats["compactions_total"],
            "tool_clears_total": _stats["tool_clears_total"],
            "forks_total": _stats["forks_total"],
            "tokens_saved_total": _stats["tokens_saved_total"],
            "by_strategy": {k: dict(v) for k, v in _stats["by_strategy"].items()},
            "avg_prefix_cache_hit_ratio": round(_stats["cache_hit_sum"] / samples, 4) if samples else None,
        }


def reset_for_tests() -> None:
    with _lock:
        _stats["requests_observed"] = 0
        _stats["compactions_total"] = 0
        _stats["tool_clears_total"] = 0
        _stats["forks_total"] = 0
        _stats["tokens_saved_total"] = 0
        _stats["by_strategy"] = {}
        _stats["cache_hit_samples"] = 0
        _stats["cache_hit_sum"] = 0.0
