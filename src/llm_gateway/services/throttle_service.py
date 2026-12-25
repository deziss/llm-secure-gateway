"""Adaptive throttling, concurrency control, and fair admission queuing.

Protects downstream LLM inference backends from KV-cache exhaustion, VRAM
pressure, thermal throttling, and queue blow-ups using:

* 3-tier config resolution: ``env`` -> ``SystemSetting`` -> ``Owner.throttle_config``
* ``_HoltForecaster``: lightweight Holt double-exponential smoothing with an
  optional seasonal blend to anticipate short-horizon pressure spikes
* ``Gradient2Limiter``: per-``(backend_name, model)`` adaptive concurrency
  limiter inspired by Netflix Gradient2 + Little's Law over TTFT / ITL
* ``FairAdmissionQueue``: bounded async priority queue with aging and clean
  disconnect cancellation
* ``ThrottleController``: admission coordinator with ``off``, ``observe``,
  ``queue``, and ``throttle_and_fallback`` modes
"""
from __future__ import annotations

import asyncio
import heapq
import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .. import cache_bus, config
from ..cache import TTLCache

logger = logging.getLogger(__name__)

_project_override_cache = TTLCache(ttl_seconds=30.0, max_size=1024)
cache_bus.register("throttle.project_override", _project_override_cache)


def invalidate_project_override(owner_id: Optional[str] = None) -> None:
    if owner_id is None:
        _project_override_cache.clear()
    else:
        _project_override_cache.invalidate(owner_id)
    cache_bus.publish_invalidation("throttle.project_override", owner_id)

# Optional Prometheus metrics (fail-open when prometheus_client is absent or
# duplicate collectors are registered during hot reload / test collection).
try:
    from prometheus_client import Counter, Gauge

    _PROM_PRESSURE = Gauge(
        "gateway_throttle_pressure",
        "Normalized backend pressure score (0..1)",
        ["backend", "model"],
    )
    _PROM_LIMIT = Gauge(
        "gateway_throttle_limit",
        "Current adaptive concurrency limit per backend/model",
        ["backend", "model"],
    )
    _PROM_EVENTS = Counter(
        "gateway_throttle_events_total",
        "Adaptive throttle admission decisions by backend, model, and action",
        ["backend", "model", "action"],
    )
    _HAS_PROM = True
except Exception:  # pragma: no cover
    _PROM_PRESSURE = None
    _PROM_LIMIT = None
    _PROM_EVENTS = None
    _HAS_PROM = False

VALID_THROTTLE_MODES = ("off", "observe", "queue", "throttle_and_fallback")

OVERRIDE_KEYS = (
    "mode",
    "soft_kv_pct",
    "hard_kv_pct",
    "soft_vram_pct",
    "hard_vram_pct",
    "soft_util_pct",
    "hard_util_pct",
    "soft_temp_c",
    "hard_temp_c",
    "soft_queue_depth",
    "hard_queue_depth",
    "min_concurrency",
    "max_concurrency",
    "gradient_shrink",
    "queue_max_depth",
    "queue_timeout_s",
    "queue_aging_s",
    "forecast_enabled",
    "forecast_horizon_s",
    "seasonal_weight",
    "allow_model_fallback",
    "fallback_chain_id",
    "fallback_targets",
    "priority",
    "max_simultaneous",
    "max_queued",
)

THROTTLE_SETTING_KEYS: dict[str, str] = {
    "mode": "THROTTLE_MODE",
    "soft_kv_pct": "THROTTLE_SOFT_KV_PCT",
    "hard_kv_pct": "THROTTLE_HARD_KV_PCT",
    "soft_vram_pct": "THROTTLE_SOFT_VRAM_PCT",
    "hard_vram_pct": "THROTTLE_HARD_VRAM_PCT",
    "soft_util_pct": "THROTTLE_SOFT_UTIL_PCT",
    "hard_util_pct": "THROTTLE_HARD_UTIL_PCT",
    "soft_temp_c": "THROTTLE_SOFT_TEMP_C",
    "hard_temp_c": "THROTTLE_HARD_TEMP_C",
    "soft_queue_depth": "THROTTLE_SOFT_QUEUE_DEPTH",
    "hard_queue_depth": "THROTTLE_HARD_QUEUE_DEPTH",
    "min_concurrency": "THROTTLE_MIN_CONCURRENCY",
    "max_concurrency": "THROTTLE_MAX_CONCURRENCY",
    "gradient_shrink": "THROTTLE_GRADIENT_SHRINK",
    "queue_max_depth": "THROTTLE_QUEUE_MAX_DEPTH",
    "queue_timeout_s": "THROTTLE_QUEUE_TIMEOUT_S",
    "queue_aging_s": "THROTTLE_QUEUE_AGING_S",
    "forecast_enabled": "THROTTLE_FORECAST_ENABLED",
    "forecast_horizon_s": "THROTTLE_FORECAST_HORIZON_S",
    "seasonal_weight": "THROTTLE_SEASONAL_WEIGHT",
    "allow_model_fallback": "THROTTLE_ALLOW_MODEL_FALLBACK",
    "fallback_chain_id": "THROTTLE_FALLBACK_CHAIN_ID",
    "fallback_targets": "THROTTLE_FALLBACK_TARGETS",
    "priority": "THROTTLE_PRIORITY",
    "max_simultaneous": "THROTTLE_MAX_SIMULTANEOUS",
    "max_queued": "THROTTLE_MAX_QUEUED",
}

_BOOL_KEYS = frozenset({"forecast_enabled", "allow_model_fallback"})

_INT_BOUNDS: dict[str, tuple[int, int]] = {
    "soft_queue_depth": (0, 10_000),
    "hard_queue_depth": (1, 10_000),
    "min_concurrency": (1, 10_000),
    "max_concurrency": (1, 10_000),
    "queue_max_depth": (0, 10_000),
    "fallback_chain_id": (1, 2_147_483_647),
    "priority": (1, 10),
    "max_simultaneous": (1, 10_000),
    "max_queued": (0, 10_000),
}

_FLOAT_BOUNDS: dict[str, tuple[float, float]] = {
    "soft_kv_pct": (0.0, 100.0),
    "hard_kv_pct": (0.0, 100.0),
    "soft_vram_pct": (0.0, 100.0),
    "hard_vram_pct": (0.0, 100.0),
    "soft_util_pct": (0.0, 100.0),
    "hard_util_pct": (0.0, 100.0),
    "soft_temp_c": (0.0, 150.0),
    "hard_temp_c": (0.0, 150.0),
    "gradient_shrink": (0.1, 0.999),
    "queue_timeout_s": (0.0, 600.0),
    "queue_aging_s": (0.1, 3600.0),
    "forecast_horizon_s": (1.0, 600.0),
    "seasonal_weight": (0.0, 1.0),
}

_ORDERED_PAIRS: tuple[tuple[str, str], ...] = (
    ("soft_kv_pct", "hard_kv_pct"),
    ("soft_vram_pct", "hard_vram_pct"),
    ("soft_util_pct", "hard_util_pct"),
    ("soft_temp_c", "hard_temp_c"),
    ("soft_queue_depth", "hard_queue_depth"),
    ("min_concurrency", "max_concurrency"),
)

_MAX_FALLBACK_TARGETS = 32


def _parse_bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    text = str(val).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return max(lo, min(hi, f))


def _parse_fallback_targets_strict(val: Any) -> list[dict[str, Any]]:
    if not isinstance(val, list):
        raise ValueError("fallback_targets must be a list of objects")
    if len(val) > _MAX_FALLBACK_TARGETS:
        raise ValueError(f"fallback_targets may contain at most {_MAX_FALLBACK_TARGETS} entries")
    cleaned: list[dict[str, Any]] = []
    for idx, item in enumerate(val):
        if not isinstance(item, dict):
            raise ValueError(f"fallback_targets[{idx}] must be an object")
        backend_name = item.get("backend_name")
        model = item.get("model")
        if not isinstance(backend_name, str) or not backend_name.strip():
            raise ValueError(f"fallback_targets[{idx}].backend_name must be a non-empty string")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"fallback_targets[{idx}].model must be a non-empty string")
        entry = dict(item)
        entry["backend_name"] = backend_name.strip()
        entry["model"] = model.strip()
        cleaned.append(entry)
    return cleaned


def _parse_fallback_targets_lenient(val: Any) -> Optional[list[dict[str, Any]]]:
    if val is None:
        return None
    if isinstance(val, str):
        raw = val.strip()
        if not raw:
            return None
        try:
            val = json.loads(raw)
        except Exception:
            return None
    try:
        return _parse_fallback_targets_strict(val)
    except ValueError:
        return None


@dataclass
class ThrottleConfig:
    """Effective adaptive throttling configuration for a single request."""

    mode: str = "off"
    soft_kv_pct: float = 80.0
    hard_kv_pct: float = 95.0
    soft_vram_pct: float = 96.0
    hard_vram_pct: float = 99.5
    soft_util_pct: float = 90.0
    hard_util_pct: float = 99.0
    soft_temp_c: float = 80.0
    hard_temp_c: float = 88.0
    soft_queue_depth: int = 8
    hard_queue_depth: int = 32
    min_concurrency: int = 1
    max_concurrency: int = 64
    gradient_shrink: float = 0.85
    queue_max_depth: int = 64
    queue_timeout_s: float = 15.0
    queue_aging_s: float = 10.0
    forecast_enabled: bool = True
    forecast_horizon_s: float = 30.0
    seasonal_weight: float = 0.15
    allow_model_fallback: bool = False
    fallback_chain_id: Optional[int] = None
    fallback_targets: list[dict[str, Any]] = field(default_factory=list)
    # Project-level knobs
    priority: int = 5
    max_simultaneous: Optional[int] = None
    max_queued: int = 16

    @property
    def enabled(self) -> bool:
        return self.mode != "off"


def throttle_config_to_dict(cfg: ThrottleConfig) -> dict[str, Any]:
    """Serialize ThrottleConfig fields to a plain JSON-safe dict."""
    out: dict[str, Any] = {}
    for key in OVERRIDE_KEYS:
        val = getattr(cfg, key)
        if key == "fallback_targets":
            out[key] = [dict(t) for t in (val or [])]
        else:
            out[key] = val
    return out


def _clone_config(cfg: ThrottleConfig) -> ThrottleConfig:
    data = throttle_config_to_dict(cfg)
    return ThrottleConfig(**data)


def _order_thresholds(cfg: ThrottleConfig) -> None:
    """Keep paired soft/hard and min/max thresholds ordered safely."""
    for lo_key, hi_key in _ORDERED_PAIRS:
        lo_val = getattr(cfg, lo_key)
        hi_val = getattr(cfg, hi_key)
        if lo_val > hi_val:
            setattr(cfg, lo_key, hi_val)


def validate_throttle_config(payload: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Validate and normalize a global or per-project throttle config override.

    Drops ``None`` and blank-string entries so callers can clear fields back to
    inherit. Raises ``ValueError`` for unknown keys, invalid types, out-of-range
    numbers, inverted threshold pairs, or malformed ``fallback_targets`` entries.
    """
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise ValueError("throttle_config must be a JSON object")

    unknown = sorted(set(payload.keys()) - set(OVERRIDE_KEYS))
    if unknown:
        raise ValueError(f"Unknown throttle_config keys: {', '.join(unknown)}")

    cleaned: dict[str, Any] = {}
    for key, val in payload.items():
        if val is None or (isinstance(val, str) and val.strip() == ""):
            continue
        if key == "mode":
            if not isinstance(val, str):
                raise ValueError("mode must be a string")
            m = val.strip().lower()
            if m not in VALID_THROTTLE_MODES:
                raise ValueError(f"Invalid mode {val!r}; expected one of {VALID_THROTTLE_MODES}")
            cleaned[key] = m
        elif key in _BOOL_KEYS:
            if not isinstance(val, bool):
                raise ValueError(f"{key} must be a boolean")
            cleaned[key] = val
        elif key in _INT_BOUNDS:
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{key} must be an integer")
            lo, hi = _INT_BOUNDS[key]
            if val < lo or val > hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            cleaned[key] = val
        elif key in _FLOAT_BOUNDS:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"{key} must be a number")
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"{key} must be a finite number")
            lo, hi = _FLOAT_BOUNDS[key]
            if fval < lo or fval > hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            cleaned[key] = fval
        elif key == "fallback_targets":
            cleaned[key] = _parse_fallback_targets_strict(val)

    for lo_key, hi_key in _ORDERED_PAIRS:
        if lo_key in cleaned and hi_key in cleaned and cleaned[lo_key] > cleaned[hi_key]:
            raise ValueError(f"{lo_key} ({cleaned[lo_key]}) must be <= {hi_key} ({cleaned[hi_key]})")

    return cleaned or None


def _apply_override_lenient(cfg: ThrottleConfig, data: Optional[dict[str, Any]]) -> list[str]:
    """Apply override fields from persisted settings/JSON, failing open on bad values."""
    if not isinstance(data, dict) or not data:
        return []
    applied: list[str] = []
    for key in OVERRIDE_KEYS:
        if key not in data:
            continue
        val = data[key]
        if val is None or (isinstance(val, str) and val.strip() == ""):
            continue
        if key == "mode":
            if isinstance(val, str) and val.strip().lower() in VALID_THROTTLE_MODES:
                cfg.mode = val.strip().lower()
                applied.append(key)
        elif key in _BOOL_KEYS:
            if isinstance(val, bool):
                setattr(cfg, key, val)
                applied.append(key)
            elif isinstance(val, str) and val.strip().lower() in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                setattr(cfg, key, _parse_bool(val, getattr(cfg, key)))
                applied.append(key)
        elif key in _INT_BOUNDS:
            if isinstance(val, bool):
                continue
            lo, hi = _INT_BOUNDS[key]
            try:
                n = int(val)
            except (TypeError, ValueError):
                continue
            setattr(cfg, key, max(lo, min(hi, n)))
            applied.append(key)
        elif key in _FLOAT_BOUNDS:
            if isinstance(val, bool):
                continue
            lo, hi = _FLOAT_BOUNDS[key]
            try:
                f = float(val)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(f):
                continue
            setattr(cfg, key, max(lo, min(hi, f)))
            applied.append(key)
        elif key == "fallback_targets":
            parsed = _parse_fallback_targets_lenient(val)
            if parsed is not None:
                cfg.fallback_targets = parsed
                applied.append(key)
    return applied


def _clean_stored_override(raw: Any) -> dict[str, Any]:
    """Extract a sanitized override dict from stored JSON, failing open on errors."""
    if not isinstance(raw, dict):
        return {}
    tmp = default_throttle_config()
    applied = _apply_override_lenient(tmp, raw)
    out: dict[str, Any] = {}
    for key in applied:
        val = getattr(tmp, key)
        out[key] = [dict(t) for t in val] if key == "fallback_targets" else val
    return out


def default_throttle_config() -> ThrottleConfig:
    """Build base ThrottleConfig from environment / ``config`` module defaults."""
    env_data: dict[str, Any] = {}
    for field_name, setting_key in THROTTLE_SETTING_KEYS.items():
        raw = os.getenv(setting_key)
        if raw is None or raw == "":
            raw = getattr(config, setting_key, None)
        if raw is not None and raw != "":
            env_data[field_name] = raw

    cfg = ThrottleConfig()
    _apply_override_lenient(cfg, env_data)
    _order_thresholds(cfg)
    return cfg


async def _load_global_settings(
    config_service: Any = None,
    session: Any = None,
) -> tuple[ThrottleConfig, list[str]]:
    """Overlay ``SystemSetting`` rows onto env defaults (fail-open)."""
    cfg = default_throttle_config()
    applied: list[str] = []
    if config_service is not None and session is not None:
        try:
            get = config_service.get_setting
            overrides: dict[str, Any] = {}
            for field_name, setting_key in THROTTLE_SETTING_KEYS.items():
                raw = await get(session, setting_key, None)
                if raw is not None and (not isinstance(raw, str) or raw.strip() != ""):
                    overrides[field_name] = raw
            applied = _apply_override_lenient(cfg, overrides)
        except Exception as exc:
            logger.debug("throttle settings read skipped: %s", exc)
    _order_thresholds(cfg)
    return cfg, applied


async def _fetch_project_override(session: Any, owner_id: Optional[str]) -> dict[str, Any]:
    """Read ``Owner.throttle_config`` if present; fail open on missing column/DB."""
    if not owner_id or owner_id == "anonymous" or session is None:
        return {}
    hit, cached = _project_override_cache.get(owner_id)
    if hit:
        return cached
    try:
        from ..models import Owner

        owner = await session.get(Owner, owner_id)
        if owner is None:
            _project_override_cache.set(owner_id, {})
            return {}
        override = _clean_stored_override(getattr(owner, "throttle_config", None))
        _project_override_cache.set(owner_id, override)
        return override
    except Exception as exc:
        logger.debug("throttle owner override skipped: %s", exc)
        return {}


async def _resolve_layers(
    config_service: Any = None,
    session: Any = None,
    *,
    owner_id: Optional[str] = None,
) -> tuple[ThrottleConfig, dict[str, Any], dict[str, Any], dict[str, str]]:
    global_cfg, global_applied = await _load_global_settings(config_service, session)
    global_dict = throttle_config_to_dict(global_cfg)

    sources: dict[str, str] = {key: "env" for key in OVERRIDE_KEYS}
    for key in global_applied:
        sources[key] = "global"

    cfg = _clone_config(global_cfg)
    project_override = await _fetch_project_override(session, owner_id)
    for key in _apply_override_lenient(cfg, project_override):
        sources[key] = "project"

    _order_thresholds(cfg)
    return cfg, global_dict, project_override, sources


async def resolve_throttle_config(
    config_service: Any = None,
    session: Any = None,
    *,
    owner_id: Optional[str] = None,
) -> dict[str, Any]:
    """Resolve ``env`` -> ``SystemSetting`` -> ``Owner.throttle_config`` layers."""
    cfg, global_dict, project_override, sources = await _resolve_layers(
        config_service,
        session,
        owner_id=owner_id,
    )
    return {
        "global": global_dict,
        "project": project_override,
        "effective": throttle_config_to_dict(cfg),
        "sources": sources,
    }


async def load_throttle_config(
    config_service: Any = None,
    session: Any = None,
    *,
    owner_id: Optional[str] = None,
) -> ThrottleConfig:
    """Load effective ``ThrottleConfig`` for a request."""
    cfg, _, _, _ = await _resolve_layers(
        config_service,
        session,
        owner_id=owner_id,
    )
    return cfg


class _HoltForecaster:
    """Lightweight Holt double-exponential smoothing pressure forecaster.

    Blends a trend-projected pressure score over ``horizon_s`` with a small
    seasonal adjustment derived from the smoothed residual baseline so sudden
    ramps trigger queueing slightly before hitting hard saturation.
    """

    def __init__(self, alpha: float = 0.35, beta: float = 0.15) -> None:
        self._alpha = max(0.05, min(0.95, alpha))
        self._beta = max(0.01, min(0.9, beta))
        self._level: Optional[float] = None
        self._trend: float = 0.0
        self._seasonal_ewma: float = 0.0
        self._last_ts: Optional[float] = None
        self._samples: int = 0

    def observe(self, value: float, *, now: Optional[float] = None) -> float:
        ts = time.monotonic() if now is None else now
        v = max(0.0, min(1.0, float(value)))
        if self._level is None or self._last_ts is None:
            self._level = v
            self._trend = 0.0
            self._seasonal_ewma = 0.0
            self._last_ts = ts
            self._samples = 1
            return v

        dt = max(0.1, min(60.0, ts - self._last_ts))
        prev_level = self._level
        prev_trend = self._trend
        expected = prev_level + prev_trend * dt
        residual = v - expected

        new_level = self._alpha * v + (1.0 - self._alpha) * expected
        inst_trend = (new_level - prev_level) / dt
        new_trend = self._beta * inst_trend + (1.0 - self._beta) * prev_trend

        self._level = max(0.0, min(1.0, new_level))
        self._trend = max(-0.5, min(0.5, new_trend))
        self._seasonal_ewma = 0.1 * residual + 0.9 * self._seasonal_ewma
        self._last_ts = ts
        self._samples += 1
        return self._level

    def forecast(self, horizon_s: float = 30.0, seasonal_weight: float = 0.15) -> float:
        if self._level is None:
            return 0.0
        h = max(0.0, min(600.0, float(horizon_s)))
        sw = max(0.0, min(1.0, float(seasonal_weight)))
        # Damp the linear trend so noisy spikes don't extrapolate wildly.
        damped_h = h * (1.0 / (1.0 + 0.05 * h))
        raw = self._level + self._trend * damped_h + sw * self._seasonal_ewma
        return max(0.0, min(1.0, raw))

    def snapshot(self) -> dict[str, Any]:
        return {
            "level": round(self._level, 4) if self._level is not None else None,
            "trend_per_s": round(self._trend, 5),
            "seasonal": round(self._seasonal_ewma, 4),
            "samples": self._samples,
        }


class Gradient2Limiter:
    """Adaptive concurrency limiter using Gradient2 + Little's Law over TTFT/ITL.

    Each instance tracks a single ``(backend_name, model)`` key. When short-term
    latency climbs above the slow baseline or hardware pressure rises, the
    concurrency ceiling shrinks multiplicatively (down to ``min_c``). When
    latency and pressure are healthy, it recovers additively up to ``max_c``.
    """

    def __init__(
        self,
        min_c: int = 1,
        max_c: int = 64,
        gradient_shrink: float = 0.85,
        *,
        short_alpha: float = 0.25,
        long_alpha: float = 0.05,
        tolerance: float = 1.25,
        initial_limit: Optional[int] = None,
        key: tuple[str, str] = ("", ""),
    ) -> None:
        self._key = key
        self._min_c = max(1, int(min_c))
        self._max_c = max(self._min_c, int(max_c))
        self._gradient_shrink = max(0.1, min(0.999, float(gradient_shrink)))
        self._short_alpha = max(0.05, min(0.9, float(short_alpha)))
        self._long_alpha = max(0.01, min(0.5, float(long_alpha)))
        self._tolerance = max(1.0, float(tolerance))
        start = self._max_c if initial_limit is None else max(self._min_c, min(self._max_c, int(initial_limit)))
        self._limit: float = float(start)

        self._short_rtt: Optional[float] = None
        self._long_rtt: Optional[float] = None
        self._min_rtt: Optional[float] = None
        self._last_ttft_ms: Optional[float] = None
        self._last_itl_ms: Optional[float] = None
        self._last_pressure: float = 0.0
        self._last_gradient: float = 1.0
        self._ewma_rps: float = 0.0
        self._last_sample_ts: Optional[float] = None
        self._samples: int = 0

    def configure(self, min_c: int, max_c: int, gradient_shrink: float) -> None:
        """Update bounds and shrink factor without discarding learned RTT state."""
        self._min_c = max(1, int(min_c))
        self._max_c = max(self._min_c, int(max_c))
        self._gradient_shrink = max(0.1, min(0.999, float(gradient_shrink)))
        self._limit = max(float(self._min_c), min(float(self._max_c), self._limit))

    @property
    def current_limit(self) -> int:
        return max(self._min_c, min(self._max_c, int(round(self._limit))))

    @property
    def ewma_rps(self) -> float:
        return self._ewma_rps

    @property
    def estimated_queue(self) -> float:
        """Little's Law estimate of queued/delayed work: ``lambda * excess_latency_s``."""
        if self._short_rtt is None or self._long_rtt is None or self._ewma_rps <= 0.0:
            return 0.0
        excess_ms = max(0.0, self._short_rtt - self._long_rtt)
        return self._ewma_rps * (excess_ms / 1000.0)

    def _combine_latency(self, ttft_ms: Optional[float], itl_ms: Optional[float]) -> Optional[float]:
        ttft = float(ttft_ms) if ttft_ms is not None and math.isfinite(ttft_ms) and ttft_ms > 0 else None
        itl = float(itl_ms) if itl_ms is not None and math.isfinite(itl_ms) and itl_ms > 0 else None
        if ttft is not None and itl is not None:
            return 0.7 * ttft + 0.3 * (itl * 10.0)
        if ttft is not None:
            return ttft
        if itl is not None:
            return itl * 10.0
        return None

    def record_latency(
        self,
        ttft_ms: Optional[float] = None,
        itl_ms: Optional[float] = None,
        pressure: Optional[float] = None,
    ) -> int:
        """Incorporate a latency sample and optional pressure reading; return new limit."""
        now = time.monotonic()
        if self._last_sample_ts is not None:
            dt = max(1e-3, now - self._last_sample_ts)
            inst_rps = min(10_000.0, 1.0 / dt)
            self._ewma_rps = (
                inst_rps if self._ewma_rps == 0.0 else 0.2 * inst_rps + 0.8 * self._ewma_rps
            )
        self._last_sample_ts = now
        self._samples += 1

        if ttft_ms is not None and math.isfinite(ttft_ms) and ttft_ms >= 0:
            self._last_ttft_ms = float(ttft_ms)
        if itl_ms is not None and math.isfinite(itl_ms) and itl_ms >= 0:
            self._last_itl_ms = float(itl_ms)

        if pressure is not None and math.isfinite(pressure):
            self._last_pressure = max(0.0, min(1.0, float(pressure)))

        sample_ms = self._combine_latency(ttft_ms, itl_ms)
        if sample_ms is None:
            if pressure is not None:
                return self.update_pressure(self._last_pressure)
            return self.current_limit

        if self._short_rtt is None or self._long_rtt is None:
            self._short_rtt = sample_ms
            self._long_rtt = sample_ms
            self._min_rtt = sample_ms
            self._last_gradient = 1.0
            return self.current_limit

        self._short_rtt = self._short_alpha * sample_ms + (1.0 - self._short_alpha) * self._short_rtt
        # Freeze upward drift of baseline while backend is under heavy pressure.
        if self._last_pressure < 0.85 or sample_ms < self._long_rtt:
            self._long_rtt = self._long_alpha * sample_ms + (1.0 - self._long_alpha) * self._long_rtt
        if self._min_rtt is None or sample_ms < self._min_rtt:
            self._min_rtt = sample_ms

        ratio = (self._long_rtt * self._tolerance) / max(1e-3, self._short_rtt)
        gradient = max(0.5, min(1.0, ratio))
        self._last_gradient = gradient

        if gradient < 1.0:
            # Multiplicative decrease biased by configured shrink factor.
            effective_factor = min(gradient, self._gradient_shrink) if self._last_pressure >= 0.75 else gradient
            new_limit = self._limit * effective_factor
        elif self._last_pressure >= 0.85:
            new_limit = self._limit * self._gradient_shrink
        elif self._last_pressure >= 0.65:
            new_limit = self._limit
        else:
            # Additive recovery scaled inversely by Little's Law queue excess.
            q_penalty = 1.0 / (1.0 + self.estimated_queue)
            new_limit = self._limit + max(0.5, 1.0 * q_penalty)

        self._limit = max(float(self._min_c), min(float(self._max_c), new_limit))
        return self.current_limit

    def update_pressure(self, pressure: float) -> int:
        """Adjust concurrency limit directly from normalized pressure (0..1)."""
        p = max(0.0, min(1.0, float(pressure))) if math.isfinite(pressure) else 0.0
        self._last_pressure = p

        if p >= 0.9:
            self._limit *= self._gradient_shrink
        elif p >= 0.75:
            soft_shrink = 0.5 + 0.5 * self._gradient_shrink
            self._limit *= soft_shrink
        elif p < 0.5 and self._limit < self._max_c:
            recovery = max(0.25, (0.5 - p) * 2.0)
            self._limit += recovery

        self._limit = max(float(self._min_c), min(float(self._max_c), self._limit))
        return self.current_limit

    def snapshot(self) -> dict[str, Any]:
        return {
            "backend_name": self._key[0],
            "model": self._key[1],
            "current_limit": self.current_limit,
            "raw_limit": round(self._limit, 3),
            "min_c": self._min_c,
            "max_c": self._max_c,
            "gradient_shrink": self._gradient_shrink,
            "short_rtt_ms": round(self._short_rtt, 2) if self._short_rtt is not None else None,
            "long_rtt_ms": round(self._long_rtt, 2) if self._long_rtt is not None else None,
            "min_rtt_ms": round(self._min_rtt, 2) if self._min_rtt is not None else None,
            "estimated_queue": round(self.estimated_queue, 3),
            "ewma_rps": round(self._ewma_rps, 3),
            "last_pressure": round(self._last_pressure, 4),
            "last_gradient": round(self._last_gradient, 4),
            "last_ttft_ms": round(self._last_ttft_ms, 2) if self._last_ttft_ms is not None else None,
            "last_itl_ms": round(self._last_itl_ms, 2) if self._last_itl_ms is not None else None,
            "samples": self._samples,
        }


@dataclass(order=True)
class _QueueEntry:
    effective_priority: float
    seq: int
    owner_id: str = field(compare=False)
    priority: int = field(compare=False)
    enqueued_at: float = field(compare=False)
    aging_s: float = field(compare=False)
    future: asyncio.Future[bool] = field(compare=False)
    cancelled: bool = field(default=False, compare=False)

    def aged_priority(self, now: float) -> float:
        wait_s = max(0.0, now - self.enqueued_at)
        aging = max(0.1, self.aging_s)
        return float(self.priority) - (wait_s / aging)


class FairAdmissionQueue:
    """Bounded async priority queue with aging and disconnect cancellation.

    Requests are stored in per-backend heaps ordered by ``(effective_priority, seq)``,
    where ``effective_priority = priority - wait_s / aging_s`` (lower = higher
    priority, so ``priority=1`` runs before ``priority=10`` until aging closes
    the gap).
    """

    def __init__(self) -> None:
        self._heaps: dict[tuple[str, str], list[_QueueEntry]] = {}
        self._backend_depths: dict[tuple[str, str], int] = {}
        self._owner_depths: dict[str, int] = {}
        self._seq: int = 0
        self._total_enqueued: int = 0
        self._total_admitted: int = 0
        self._total_timed_out: int = 0
        self._total_rejected: int = 0
        self._total_cancelled: int = 0

    def depth(self, key: Optional[tuple[str, str]] = None) -> int:
        if key is None:
            return sum(self._backend_depths.values())
        return self._backend_depths.get(key, 0)

    def owner_depth(self, owner_id: str) -> int:
        return self._owner_depths.get(owner_id, 0)

    def _dec_counts(self, key: tuple[str, str], owner_id: str) -> None:
        bd = self._backend_depths.get(key, 0) - 1
        if bd <= 0:
            self._backend_depths.pop(key, None)
        else:
            self._backend_depths[key] = bd

        od = self._owner_depths.get(owner_id, 0) - 1
        if od <= 0:
            self._owner_depths.pop(owner_id, None)
        else:
            self._owner_depths[owner_id] = od

    def _compact_if_needed(self, key: tuple[str, str]) -> None:
        heap = self._heaps.get(key)
        if not heap:
            self._heaps.pop(key, None)
            return
        active = self._backend_depths.get(key, 0)
        if len(heap) > max(16, active * 2):
            rebuilt = [e for e in heap if not e.cancelled and not e.future.done()]
            if rebuilt:
                heapq.heapify(rebuilt)
                self._heaps[key] = rebuilt
            else:
                self._heaps.pop(key, None)

    def notify_next(
        self,
        key: tuple[str, str],
        *,
        can_admit: Optional[Callable[[str], bool]] = None,
        on_grant: Optional[Callable[[str], None]] = None,
        max_wake: int = 1,
    ) -> int:
        """Wake up to ``max_wake`` highest-effective-priority eligible waiters.

        Recomputes aged priority across live entries before popping so long-waiting
        low-priority requests overtake newer higher-priority arrivals.
        """
        heap = self._heaps.get(key)
        if not heap:
            return 0

        now = time.monotonic()
        live: list[_QueueEntry] = []
        for entry in heap:
            if entry.cancelled or entry.future.done():
                continue
            entry.effective_priority = entry.aged_priority(now)
            live.append(entry)

        if not live:
            self._heaps.pop(key, None)
            return 0

        heapq.heapify(live)
        deferred: list[_QueueEntry] = []
        woken = 0

        while live and woken < max_wake:
            entry = heapq.heappop(live)
            if entry.cancelled or entry.future.done():
                continue
            if can_admit is not None and not can_admit(entry.owner_id):
                deferred.append(entry)
                continue
            if on_grant is not None:
                on_grant(entry.owner_id)
            self._dec_counts(key, entry.owner_id)
            entry.future.set_result(True)
            woken += 1

        remaining = deferred + live
        if remaining:
            heapq.heapify(remaining)
            self._heaps[key] = remaining
        else:
            self._heaps.pop(key, None)
        return woken

    async def enqueue_and_wait(
        self,
        key: tuple[str, str],
        owner_id: str,
        *,
        priority: int = 5,
        max_depth: int = 64,
        max_owner_queued: int = 16,
        timeout_s: float = 15.0,
        aging_s: float = 10.0,
        on_cancel_after_grant: Optional[Callable[[str], None]] = None,
    ) -> tuple[bool, float, str]:
        """Enqueue a request and await admission, timeout, or cancellation.

        Returns ``(admitted, wait_ms, reason)``. Re-raises
        ``asyncio.CancelledError`` after cleaning up queue state when the caller
        disconnects.
        """
        if max_depth <= 0 or self.depth(key) >= max_depth:
            self._total_rejected += 1
            return False, 0.0, "queue_full"
        if max_owner_queued <= 0 or self.owner_depth(owner_id) >= max_owner_queued:
            self._total_rejected += 1
            return False, 0.0, "owner_queue_full"
        if timeout_s <= 0:
            self._total_timed_out += 1
            return False, 0.0, "queue_timeout"

        loop = asyncio.get_running_loop()
        now = time.monotonic()
        self._seq += 1
        entry = _QueueEntry(
            effective_priority=float(priority),
            seq=self._seq,
            owner_id=owner_id,
            priority=priority,
            enqueued_at=now,
            aging_s=max(0.1, float(aging_s)),
            future=loop.create_future(),
        )

        heap = self._heaps.setdefault(key, [])
        heapq.heappush(heap, entry)
        self._backend_depths[key] = self._backend_depths.get(key, 0) + 1
        self._owner_depths[owner_id] = self._owner_depths.get(owner_id, 0) + 1
        self._total_enqueued += 1

        try:
            await asyncio.wait_for(entry.future, timeout=timeout_s)
            wait_ms = (time.monotonic() - now) * 1000.0
            self._total_admitted += 1
            return True, wait_ms, "queued"
        except asyncio.TimeoutError:
            wait_ms = (time.monotonic() - now) * 1000.0
            if entry.future.done() and not entry.future.cancelled() and entry.future.result():
                # Grant raced with timeout cancellation: keep slot if granted.
                self._total_admitted += 1
                return True, wait_ms, "queued"
            if not entry.cancelled:
                entry.cancelled = True
                self._dec_counts(key, owner_id)
            if not entry.future.done():
                entry.future.cancel()
            self._total_timed_out += 1
            self._compact_if_needed(key)
            return False, wait_ms, "queue_timeout"
        except asyncio.CancelledError:
            if entry.future.done() and not entry.future.cancelled():
                if on_cancel_after_grant is not None:
                    on_cancel_after_grant(owner_id)
            elif not entry.cancelled:
                entry.cancelled = True
                self._dec_counts(key, owner_id)
                if not entry.future.done():
                    entry.future.cancel()
            self._total_cancelled += 1
            self._compact_if_needed(key)
            raise

    def snapshot(self) -> dict[str, Any]:
        return {
            "total_queued": self.depth(),
            "by_backend": {f"{b}::{m}": d for (b, m), d in self._backend_depths.items()},
            "by_owner": dict(self._owner_depths),
            "total_enqueued": self._total_enqueued,
            "total_admitted": self._total_admitted,
            "total_timed_out": self._total_timed_out,
            "total_rejected": self._total_rejected,
            "total_cancelled": self._total_cancelled,
        }


@dataclass
class ThrottleDecision:
    """Outcome of a single throttle admission check."""

    action: str = "allow"
    wait_ms: float = 0.0
    pressure: float = 0.0
    reason: str = ""
    retry_after_s: int = 1
    allowed: bool = True
    should_fallback: bool = False


class ThrottleTicket:
    """In-flight slot lease tracking ``(backend_name, model)`` and ``owner_id``.

    Usable both via ``async with ticket:`` / ``with ticket:`` or manual
    ``ticket.release()`` (idempotent).
    """

    def __init__(
        self,
        backend_name: str,
        model: str,
        owner_id: str,
        on_release: Callable[["ThrottleTicket"], None],
    ) -> None:
        self.backend_name = backend_name
        self.model = model
        self.owner_id = owner_id
        self.acquired_at = time.monotonic()
        self.released = False
        self._on_release = on_release

    @property
    def key(self) -> tuple[str, str]:
        return (self.backend_name, self.model)

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        self._on_release(self)

    def __enter__(self) -> "ThrottleTicket":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()

    async def __aenter__(self) -> "ThrottleTicket":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _extract_metric(reading: Any, *names: str) -> Optional[float]:
    for name in names:
        raw: Any = None
        if isinstance(reading, dict):
            if name in reading:
                raw = reading.get(name)
        else:
            raw = getattr(reading, name, None)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            f = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            return f
    return None


def _score_threshold(val: float, soft: float, hard: float) -> tuple[float, bool]:
    """Map a single hardware metric to ``(score_0_1, is_hard_breach)``."""
    if val >= hard:
        return 1.0, True
    if soft <= 0:
        return 0.0, False
    if val < soft:
        return max(0.0, (val / soft) * 0.5), False
    span = max(1e-6, hard - soft)
    return 0.5 + 0.5 * ((val - soft) / span), False


_MAX_CONTROLLER_KEYS = 512


class ThrottleController:
    """Coordinates forecasting, Gradient2 concurrency limits, and fair queuing."""

    def __init__(self) -> None:
        self._limiters: dict[tuple[str, str], Gradient2Limiter] = {}
        self._forecasters: dict[tuple[str, str], _HoltForecaster] = {}
        self._queue = FairAdmissionQueue()
        self._inflight: dict[tuple[str, str], int] = {}
        self._owner_inflight: dict[str, int] = {}
        self._owner_max_simultaneous: dict[str, Optional[int]] = {}
        self._event_counts: dict[str, int] = {}
        self._last_pressure: dict[tuple[str, str], float] = {}
        self._last_hard_breach: dict[tuple[str, str], bool] = {}
        self._last_reasons: dict[tuple[str, str], str] = {}

    def _evict_idle_keys(self) -> None:
        if len(self._limiters) <= _MAX_CONTROLLER_KEYS and len(self._forecasters) <= _MAX_CONTROLLER_KEYS:
            return
        for k in list(self._limiters.keys()):
            if self._inflight.get(k, 0) == 0 and self._queue.depth(k) == 0:
                self._limiters.pop(k, None)
                self._forecasters.pop(k, None)
                self._last_pressure.pop(k, None)
                self._last_hard_breach.pop(k, None)
                self._last_reasons.pop(k, None)
                if len(self._limiters) <= _MAX_CONTROLLER_KEYS // 2:
                    break

    def _get_limiter(self, key: tuple[str, str], cfg: Optional[ThrottleConfig] = None) -> Gradient2Limiter:
        limiter = self._limiters.get(key)
        if limiter is None:
            self._evict_idle_keys()
            limiter = Gradient2Limiter(
                min_c=cfg.min_concurrency if cfg else 1,
                max_c=cfg.max_concurrency if cfg else 64,
                gradient_shrink=cfg.gradient_shrink if cfg else 0.85,
                key=key,
            )
            self._limiters[key] = limiter
        elif cfg is not None:
            limiter.configure(cfg.min_concurrency, cfg.max_concurrency, cfg.gradient_shrink)
        return limiter

    def _get_forecaster(self, key: tuple[str, str]) -> _HoltForecaster:
        forecaster = self._forecasters.get(key)
        if forecaster is None:
            forecaster = _HoltForecaster()
            self._forecasters[key] = forecaster
        return forecaster

    def _evaluate_pressure(
        self,
        key: tuple[str, str],
        cfg: ThrottleConfig,
        pressure_reading: Any,
    ) -> tuple[float, bool, str]:
        scores: list[tuple[float, str]] = []
        hard_breach = False

        if isinstance(pressure_reading, (int, float)) and not isinstance(pressure_reading, bool):
            p = max(0.0, min(1.0, float(pressure_reading))) if math.isfinite(pressure_reading) else 0.0
            scores.append((p, "direct_pressure"))
            if p >= 0.99:
                hard_breach = True
        elif pressure_reading is not None:
            direct = _extract_metric(pressure_reading, "pressure", "score")
            ext_reason = getattr(pressure_reading, "reason", None)
            reason_label = ext_reason if isinstance(ext_reason, str) and ext_reason else "direct_pressure"
            if direct is not None:
                p = max(0.0, min(1.0, direct))
                scores.append((p, reason_label))
                if p >= 0.99:
                    hard_breach = True
            if bool(getattr(pressure_reading, "hard_tripped", False)):
                hard_breach = True
                scores.append((max(1.0, direct or 1.0), reason_label))

            checks = (
                (_extract_metric(pressure_reading, "kv_pct", "kv_cache_pct"), cfg.soft_kv_pct, cfg.hard_kv_pct, "kv_cache"),
                (_extract_metric(pressure_reading, "vram_pct", "vram_used_pct"), cfg.soft_vram_pct, cfg.hard_vram_pct, "vram"),
                (_extract_metric(pressure_reading, "util_pct", "gpu_util_pct"), cfg.soft_util_pct, cfg.hard_util_pct, "gpu_util"),
                (_extract_metric(pressure_reading, "temp_c", "temperature_c"), cfg.soft_temp_c, cfg.hard_temp_c, "gpu_temp"),
                (_extract_metric(pressure_reading, "queue_depth", "waiting_requests"), float(cfg.soft_queue_depth), float(cfg.hard_queue_depth), "backend_queue"),
            )
            for val, soft, hard, label in checks:
                if val is None:
                    continue
                s, is_hard = _score_threshold(val, soft, hard)
                scores.append((s, f"{label}_hard" if is_hard else label))
                if is_hard:
                    hard_breach = True

        # Include local queue depth pressure as a fallback signal.
        local_q = self._queue.depth(key)
        if local_q > 0 and cfg.soft_queue_depth >= 0:
            s, is_hard = _score_threshold(float(local_q), float(cfg.soft_queue_depth), float(cfg.hard_queue_depth))
            scores.append((s, "gateway_queue_hard" if is_hard else "gateway_queue"))
            if is_hard:
                hard_breach = True

        if scores:
            best_score, reason = max(scores, key=lambda pair: pair[0])
        else:
            best_score, reason = 0.0, ""

        if cfg.forecast_enabled and scores:
            forecaster = self._get_forecaster(key)
            forecaster.observe(best_score)
            projected = forecaster.forecast(cfg.forecast_horizon_s, cfg.seasonal_weight)
            if projected > best_score and projected >= 0.5:
                best_score = projected
                reason = f"forecast:{reason}" if reason else "forecast"

        best_score = max(0.0, min(1.0, best_score))
        self._last_pressure[key] = best_score
        self._last_hard_breach[key] = hard_breach
        self._last_reasons[key] = reason
        return best_score, hard_breach, reason

    def _record_event(self, backend_name: str, model: str, action: str) -> None:
        self._event_counts[action] = self._event_counts.get(action, 0) + 1
        if _HAS_PROM and _PROM_EVENTS is not None:
            try:
                _PROM_EVENTS.labels(backend=backend_name, model=model, action=action).inc()
            except Exception:
                pass

    def _update_gauges(self, backend_name: str, model: str, pressure: float, limit: int) -> None:
        if _HAS_PROM:
            try:
                if _PROM_PRESSURE is not None:
                    _PROM_PRESSURE.labels(backend=backend_name, model=model).set(pressure)
                if _PROM_LIMIT is not None:
                    _PROM_LIMIT.labels(backend=backend_name, model=model).set(limit)
            except Exception:
                pass

    def _reserve_slot(self, key: tuple[str, str], owner_id: str) -> None:
        self._inflight[key] = self._inflight.get(key, 0) + 1
        self._owner_inflight[owner_id] = self._owner_inflight.get(owner_id, 0) + 1

    def _decrement_slot(self, key: tuple[str, str], owner_id: str) -> None:
        cur = self._inflight.get(key, 0) - 1
        if cur <= 0:
            self._inflight.pop(key, None)
        else:
            self._inflight[key] = cur

        ocur = self._owner_inflight.get(owner_id, 0) - 1
        if ocur <= 0:
            self._owner_inflight.pop(owner_id, None)
        else:
            self._owner_inflight[owner_id] = ocur

    def _can_admit_slot(self, key: tuple[str, str], owner_id: str, cfg: ThrottleConfig, hard_breach: bool) -> bool:
        limiter = self._get_limiter(key, cfg)
        cur = self._inflight.get(key, 0)
        if hard_breach and cur >= cfg.min_concurrency:
            return False
        if cur >= limiter.current_limit:
            return False
        if cfg.max_simultaneous is not None and self._owner_inflight.get(owner_id, 0) >= cfg.max_simultaneous:
            return False
        return True

    def _has_fallback(self, cfg: ThrottleConfig) -> bool:
        return bool(cfg.allow_model_fallback and (cfg.fallback_chain_id is not None or cfg.fallback_targets))

    def _can_owner_admit(self, owner_id: str) -> bool:
        cap = self._owner_max_simultaneous.get(owner_id)
        if cap is None:
            return True
        return self._owner_inflight.get(owner_id, 0) < cap

    def _drain_queue(self, key: tuple[str, str]) -> None:
        if self._queue.depth(key) <= 0:
            return
        limiter = self._limiters.get(key)
        limit = limiter.current_limit if limiter is not None else 64
        if self._last_hard_breach.get(key, False) and limiter is not None:
            limit = min(limit, limiter._min_c)
        available = max(0, limit - self._inflight.get(key, 0))
        if available <= 0:
            return
        self._queue.notify_next(
            key,
            can_admit=lambda oid: self._inflight.get(key, 0) < limit and self._can_owner_admit(oid),
            on_grant=lambda oid: self._reserve_slot(key, oid),
            max_wake=available,
        )

    def _on_ticket_release(self, ticket: ThrottleTicket) -> None:
        key = ticket.key
        self._decrement_slot(key, ticket.owner_id)
        self._drain_queue(key)

    def _make_ticket(self, backend_name: str, model: str, owner_id: str) -> ThrottleTicket:
        return ThrottleTicket(backend_name, model, owner_id, self._on_ticket_release)

    def _on_cancel_after_grant(self, key: tuple[str, str], owner_id: str) -> None:
        self._decrement_slot(key, owner_id)
        self._drain_queue(key)

    async def admit(
        self,
        backend_name: str,
        model: str,
        owner_id: str,
        cfg: ThrottleConfig,
        *,
        pressure_reading: Any = None,
    ) -> tuple[ThrottleDecision, Optional[ThrottleTicket]]:
        """Evaluate admission for a single inference request."""
        if cfg.mode == "off":
            return (
                ThrottleDecision(
                    action="allow",
                    wait_ms=0.0,
                    pressure=0.0,
                    reason="mode_off",
                    retry_after_s=0,
                    allowed=True,
                    should_fallback=False,
                ),
                None,
            )

        key = (backend_name or "", model or "")
        owner = owner_id or "anonymous"
        self._owner_max_simultaneous[owner] = cfg.max_simultaneous
        pressure, hard_breach, reason = self._evaluate_pressure(key, cfg, pressure_reading)
        limiter = self._get_limiter(key, cfg)
        limit = limiter.update_pressure(pressure)
        self._update_gauges(key[0], key[1], pressure, limit)

        if cfg.mode == "observe":
            obs_reason = f"observe:{reason}" if reason else "observe"
            self._reserve_slot(key, owner)
            self._record_event(key[0], key[1], "observe")
            return (
                ThrottleDecision(
                    action="observe",
                    wait_ms=0.0,
                    pressure=pressure,
                    reason=obs_reason,
                    retry_after_s=0,
                    allowed=True,
                    should_fallback=False,
                ),
                self._make_ticket(key[0], key[1], owner),
            )

        if hard_breach and cfg.mode == "throttle_and_fallback":
            self._record_event(key[0], key[1], "fallback")
            return (
                ThrottleDecision(
                    action="fallback",
                    wait_ms=0.0,
                    pressure=pressure,
                    reason=reason or "hard_pressure",
                    retry_after_s=1,
                    allowed=False,
                    should_fallback=True,
                ),
                None,
            )

        self._drain_queue(key)

        # _drain_queue just woke any eligible queued waiters; if a slot is still
        # open for this owner, remaining queued waiters are blocked by their own
        # per-owner caps so we can admit immediately without head-of-line blocking.
        if self._can_admit_slot(key, owner, cfg, hard_breach):
            self._reserve_slot(key, owner)
            self._record_event(key[0], key[1], "allow")
            return (
                ThrottleDecision(
                    action="allow",
                    wait_ms=0.0,
                    pressure=pressure,
                    reason=reason or "ok",
                    retry_after_s=0,
                    allowed=True,
                    should_fallback=False,
                ),
                self._make_ticket(key[0], key[1], owner),
            )

        admitted, wait_ms, q_reason = await self._queue.enqueue_and_wait(
            key,
            owner,
            priority=cfg.priority,
            max_depth=cfg.queue_max_depth,
            max_owner_queued=cfg.max_queued,
            timeout_s=cfg.queue_timeout_s,
            aging_s=cfg.queue_aging_s,
            on_cancel_after_grant=lambda oid: self._on_cancel_after_grant(key, oid),
        )
        if admitted:
            self._record_event(key[0], key[1], "queued")
            return (
                ThrottleDecision(
                    action="queued",
                    wait_ms=wait_ms,
                    pressure=pressure,
                    reason=reason or q_reason,
                    retry_after_s=0,
                    allowed=True,
                    should_fallback=False,
                ),
                self._make_ticket(key[0], key[1], owner),
            )

        retry_after = max(1, int(math.ceil(max(1.0, cfg.queue_timeout_s / 5.0))))
        if cfg.mode == "throttle_and_fallback":
            self._record_event(key[0], key[1], "fallback")
            return (
                ThrottleDecision(
                    action="fallback",
                    wait_ms=wait_ms,
                    pressure=pressure,
                    reason=q_reason,
                    retry_after_s=retry_after,
                    allowed=False,
                    should_fallback=True,
                ),
                None,
            )

        self._record_event(key[0], key[1], "reject")
        return (
            ThrottleDecision(
                action="reject",
                wait_ms=wait_ms,
                pressure=pressure,
                reason=q_reason,
                retry_after_s=retry_after,
                allowed=False,
                should_fallback=False,
            ),
            None,
        )

    def record_completion(
        self,
        backend_name: str,
        model: str,
        *,
        ttft_ms: Optional[float] = None,
        itl_ms: Optional[float] = None,
        success: bool = True,
    ) -> None:
        """Feed request completion latency/outcome back into Gradient2Limiter."""
        key = (backend_name or "", model or "")
        limiter = self._get_limiter(key)
        pressure = self._last_pressure.get(key, 0.0)
        if not success:
            pressure = max(pressure, 0.9)
        limit = limiter.record_latency(ttft_ms=ttft_ms, itl_ms=itl_ms, pressure=pressure)
        self._update_gauges(key[0], key[1], pressure, limit)

    def status_snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable operational snapshot of controller state."""
        return {
            "inflight": {f"{b}::{m}": n for (b, m), n in self._inflight.items()},
            "owner_inflight": dict(self._owner_inflight),
            "limiters": {f"{b}::{m}": lim.snapshot() for (b, m), lim in self._limiters.items()},
            "forecasters": {f"{b}::{m}": fc.snapshot() for (b, m), fc in self._forecasters.items()},
            "queue": self._queue.snapshot(),
            "events": dict(self._event_counts),
            "last_pressure": {f"{b}::{m}": round(p, 4) for (b, m), p in self._last_pressure.items()},
            "last_reasons": {f"{b}::{m}": r for (b, m), r in self._last_reasons.items()},
        }


_controller_lock = threading.Lock()
_controller_singleton: Optional[ThrottleController] = None


def get_throttle_controller() -> ThrottleController:
    """Return the process-wide ``ThrottleController`` singleton."""
    global _controller_singleton
    if _controller_singleton is None:
        with _controller_lock:
            if _controller_singleton is None:
                _controller_singleton = ThrottleController()
    return _controller_singleton


__all__ = [
    "VALID_THROTTLE_MODES",
    "OVERRIDE_KEYS",
    "THROTTLE_SETTING_KEYS",
    "ThrottleConfig",
    "validate_throttle_config",
    "throttle_config_to_dict",
    "default_throttle_config",
    "resolve_throttle_config",
    "load_throttle_config",
    "Gradient2Limiter",
    "FairAdmissionQueue",
    "ThrottleDecision",
    "ThrottleTicket",
    "ThrottleController",
    "get_throttle_controller",
]
