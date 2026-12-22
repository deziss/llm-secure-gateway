"""Short-horizon GPU & server pressure forecaster for adaptive throttling.

Combines:
1. Live Holt's Double Exponential Smoothing (``HoltDES``) with time-aware step
   scaling over poller snapshots (server KV cache, queue depth, ITL, throughput,
   and GPU util/VRAM/temperature).
2. Historical seasonal baselines built from ``GpuMetrics1h`` grouped by
   ``(gpu_host, gpu_index, weekday, hour)`` (median / p90).

The forecaster is intentionally fail-safe: when historical data or optional
engine metrics are absent, it gracefully degrades to available live signals.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..models import GpuMetrics1h

logger = logging.getLogger(__name__)

# Metrics tracked on servers (and per-model model_stats) and GPUs.
_SERVER_METRIC_BOUNDS: dict[str, tuple[float | None, float | None]] = {
    "kv_cache_pct": (0.0, 100.0),
    "waiting": (0.0, None),
    "itl_ms": (0.0, None),
    "gen_tok_s": (0.0, None),
}
_GPU_METRIC_BOUNDS: dict[str, tuple[float | None, float | None]] = {
    "util_pct": (0.0, 100.0),
    "mem_pct": (0.0, 100.0),
    "temp_c": (0.0, None),
}

_ALL_PRESSURE_KEYS = (
    "kv_cache_pct",
    "mem_pct",
    "util_pct",
    "waiting",
    "temp_c",
    "itl_ms",
    "gen_tok_s",
)

_MAX_RETRY_AFTER_S = 60
_DEFAULT_HORIZON_S = 30.0
_DEFAULT_SEASONAL_WEIGHT = 0.25


def _num(value: Any) -> float | None:
    """Parse a finite float or return ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _first_num(data: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        v = _num(data.get(k))
        if v is not None:
            return v
    return None


def _clamp(value: float, lo: float | None, hi: float | None) -> float:
    if lo is not None and value < lo:
        value = lo
    if hi is not None and value > hi:
        value = hi
    return value


def _percentile(values: list[float], pct: float) -> float | None:
    """Linear-interpolation percentile matching numpy's default method."""
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    pos = (len(xs) - 1) * (pct / 100.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def _cfg_val(cfg: Any, names: tuple[str, ...], default: float) -> float:
    """Read a numeric config field from a dict or object with fallback names."""
    if cfg is None:
        return default
    for name in names:
        raw = cfg.get(name) if isinstance(cfg, dict) else getattr(cfg, name, None)
        val = _num(raw)
        if val is not None:
            return val
    return default


def _metric_pressure(
    value: float | None,
    soft: float,
    hard: float,
    soft_score: float,
    hard_score: float,
) -> float:
    """Map a single metric reading onto ``[0.0, 1.0]`` against soft/hard thresholds."""
    if value is None:
        return 0.0
    v = max(0.0, value)
    if hard <= soft:
        return hard_score if v >= hard else 0.0
    if v <= soft:
        return (v / soft) * soft_score if soft > 0 else 0.0
    if v <= hard:
        return soft_score + ((v - soft) / (hard - soft)) * (hard_score - soft_score)
    excess = (v - hard) / max(1.0, hard * 0.1)
    return min(1.0, hard_score + (1.0 - hard_score) * min(1.0, excess))


def _max_or_none(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def _round_opt(value: float | None, digits: int = 3) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


class HoltDES:
    """Holt's Double Exponential Smoothing with time-aware step scaling.

    Trend is stored in units per second so variable scrape intervals
    (e.g. 2 s GPU fast-poll vs 5 s server poll or delayed ticks) stay consistent.
    """

    def __init__(
        self,
        alpha: float = 0.35,
        beta: float = 0.15,
        *,
        min_value: float | None = 0.0,
        max_value: float | None = None,
        max_dt_s: float = 300.0,
    ) -> None:
        self.alpha = max(1e-6, min(1.0, float(alpha)))
        self.beta = max(0.0, min(1.0, float(beta)))
        self.min_value = min_value
        self.max_value = max_value
        self.max_dt_s = max(1.0, float(max_dt_s))
        self._level: float | None = None
        self._trend: float = 0.0
        self._last_ts: float | None = None
        self._last_value: float | None = None
        self._count: int = 0

    def _bound(self, value: float) -> float:
        return _clamp(value, self.min_value, self.max_value)

    @property
    def trend_per_s(self) -> float:
        """Current smoothed slope in metric units per second."""
        return self._trend

    @property
    def level(self) -> float | None:
        return self._level

    @property
    def last_value(self) -> float | None:
        return self._last_value

    @property
    def last_ts(self) -> float | None:
        return self._last_ts

    @property
    def count(self) -> int:
        return self._count

    def update(self, value: float, ts: float | None = None) -> None:
        """Ingest one observation at timestamp ``ts`` (seconds)."""
        v = _num(value)
        if v is None:
            return
        v = self._bound(v)
        now_ts = _num(ts)
        if now_ts is None:
            now_ts = time.time()

        if self._level is None or self._last_ts is None:
            self._level = v
            self._trend = 0.0
            self._last_ts = now_ts
            self._last_value = v
            self._count = 1
            return

        dt = now_ts - self._last_ts
        if dt > self.max_dt_s:
            # Long gap: smooth level toward the new sample and reset stale trend.
            self._level = self._bound(self.alpha * v + (1.0 - self.alpha) * self._level)
            self._trend = 0.0
        elif dt > 0.0:
            predicted = self._level + self._trend * dt
            new_level = self._bound(self.alpha * v + (1.0 - self.alpha) * predicted)
            inst_trend = (new_level - self._level) / dt
            self._trend = self.beta * inst_trend + (1.0 - self.beta) * self._trend
            self._level = new_level
        else:
            # Equal or slightly out-of-order timestamp: update level without dividing by dt.
            self._level = self._bound(self.alpha * v + (1.0 - self.alpha) * self._level)

        self._last_ts = max(self._last_ts, now_ts)
        self._last_value = v
        self._count += 1

    def forecast(self, horizon_s: float = 30.0) -> float | None:
        """Project the smoothed series ``horizon_s`` seconds ahead."""
        if self._level is None:
            return None
        h = max(0.0, float(horizon_s))
        return self._bound(self._level + self._trend * h)


@dataclass(frozen=True)
class SeasonalSlot:
    """Historical hourly distribution for one ``(gpu_host, gpu_index, weekday, hour)``."""

    util_median: float | None = None
    util_p90: float | None = None
    mem_p90: float | None = None
    temp_p90: float | None = None
    samples: int = 0

    def to_dict(self) -> dict[str, float | int | None]:
        return {
            "util_median": _round_opt(self.util_median, 2),
            "util_p90": _round_opt(self.util_p90, 2),
            "mem_p90": _round_opt(self.mem_p90, 2),
            "temp_p90": _round_opt(self.temp_p90, 2),
            "samples": self.samples,
        }


@dataclass
class PressureReading:
    """Combined current, forecasted, and seasonal pressure evaluation."""

    score: float
    reason: str
    soft_tripped: bool
    hard_tripped: bool
    current: dict[str, float | None] = field(default_factory=dict)
    forecast: dict[str, float | None] = field(default_factory=dict)
    seasonal: dict[str, float | None] = field(default_factory=dict)


def estimate_retry_after_s(queue_depth: int, ewma_rps: float) -> int:
    """Estimate a bounded ``Retry-After`` delay (seconds) from queue depth and throughput."""
    depth = max(0, int(queue_depth))
    if depth == 0:
        return 1
    rps = _num(ewma_rps)
    if rps is None or rps <= 0.0:
        return max(1, min(_MAX_RETRY_AFTER_S, depth))
    return max(1, min(_MAX_RETRY_AFTER_S, int(math.ceil(depth / rps))))


def _gpu_mem_pct(gpu_row: dict[str, Any]) -> float | None:
    pct = _first_num(gpu_row, "mem_util_pct", "mem_pct")
    if pct is not None:
        return _clamp(pct, 0.0, 100.0)
    used = _num(gpu_row.get("mem_used_mib"))
    total = _num(gpu_row.get("mem_total_mib"))
    if used is not None and total is not None and total > 0.0:
        return _clamp((used / total) * 100.0, 0.0, 100.0)
    return None


def _extract_server_metrics(data: dict[str, Any]) -> dict[str, float | None]:
    return {
        "kv_cache_pct": _num(data.get("kv_cache_pct")),
        "waiting": _num(data.get("waiting")),
        "itl_ms": _num(data.get("itl_ms")),
        "gen_tok_s": _first_num(data, "gen_tok_s", "out_tok_s"),
    }


def _extract_gpu_metrics(gpu_row: dict[str, Any]) -> dict[str, float | None]:
    return {
        "util_pct": _num(gpu_row.get("util_pct")),
        "mem_pct": _gpu_mem_pct(gpu_row),
        "temp_c": _num(gpu_row.get("temp_c")),
    }


class GpuForecaster:
    """Maintains live DES trackers and hourly seasonal baselines across servers and GPUs."""

    def __init__(self, alpha: float = 0.35, beta: float = 0.15) -> None:
        self._alpha = alpha
        self._beta = beta
        self._server_trackers: dict[str, dict[str, HoltDES]] = {}
        self._model_trackers: dict[tuple[str, str], dict[str, HoltDES]] = {}
        self._gpu_trackers: dict[tuple[str, int], dict[str, HoltDES]] = {}
        self._server_gpu_map: dict[str, tuple[str | None, list[int] | None]] = {}
        self._seasonal: dict[tuple[str, int, int, int], SeasonalSlot] = {}
        self._last_ingest_ts: float | None = None
        self._seasonal_refreshed_at: float | None = None
        self._seasonal_lookback_days: int = 14

    def _new_tracker(self, bounds: tuple[float | None, float | None]) -> HoltDES:
        lo, hi = bounds
        return HoltDES(alpha=self._alpha, beta=self._beta, min_value=lo, max_value=hi)

    def _update_group(
        self,
        store: dict[Any, dict[str, HoltDES]],
        key: Any,
        values: dict[str, float | None],
        bounds_map: dict[str, tuple[float | None, float | None]],
        ts: float,
    ) -> None:
        trackers = store.get(key)
        for metric, val in values.items():
            if val is None:
                continue
            if trackers is None:
                trackers = {}
                store[key] = trackers
            tracker = trackers.get(metric)
            if tracker is None:
                tracker = self._new_tracker(bounds_map[metric])
                trackers[metric] = tracker
            tracker.update(val, ts=ts)

    def ingest_snapshot(self, snapshot: dict, *, now: float | None = None) -> None:
        """Update live ``HoltDES`` trackers from a ``poller.get_snapshot()``-shaped dict."""
        if not isinstance(snapshot, dict):
            return
        ts = float(now) if now is not None else time.time()

        for srv in snapshot.get("servers") or []:
            if not isinstance(srv, dict):
                continue
            srv_name = srv.get("name")
            if not srv_name:
                continue
            srv_name = str(srv_name)
            raw_host = srv.get("gpu_host")
            raw_indices = srv.get("gpu_indices")
            gpu_host = str(raw_host) if raw_host else None
            gpu_indices: list[int] | None = None
            if isinstance(raw_indices, (list, tuple)):
                parsed: list[int] = []
                for idx in raw_indices:
                    try:
                        parsed.append(int(idx))
                    except (TypeError, ValueError):
                        continue
                gpu_indices = parsed
            self._server_gpu_map[srv_name] = (gpu_host, gpu_indices)

            self._update_group(
                self._server_trackers,
                srv_name,
                _extract_server_metrics(srv),
                _SERVER_METRIC_BOUNDS,
                ts,
            )
            model_stats = srv.get("model_stats")
            if isinstance(model_stats, dict):
                for model_name, mstat in model_stats.items():
                    if not model_name or not isinstance(mstat, dict):
                        continue
                    self._update_group(
                        self._model_trackers,
                        (srv_name, str(model_name)),
                        _extract_server_metrics(mstat),
                        _SERVER_METRIC_BOUNDS,
                        ts,
                    )

        # Optional top-level model_stats ({backend_name: {model_name: stats}}) support.
        top_model_stats = snapshot.get("model_stats")
        if isinstance(top_model_stats, dict):
            for srv_name, by_model in top_model_stats.items():
                if not srv_name or not isinstance(by_model, dict):
                    continue
                for model_name, mstat in by_model.items():
                    if not model_name or not isinstance(mstat, dict):
                        continue
                    self._update_group(
                        self._model_trackers,
                        (str(srv_name), str(model_name)),
                        _extract_server_metrics(mstat),
                        _SERVER_METRIC_BOUNDS,
                        ts,
                    )

        for host in snapshot.get("gpu_hosts") or []:
            if not isinstance(host, dict):
                continue
            host_name = host.get("name")
            if not host_name:
                continue
            host_name = str(host_name)
            for gpu_row in host.get("gpus") or []:
                if not isinstance(gpu_row, dict):
                    continue
                raw_idx = gpu_row.get("index")
                try:
                    gpu_idx = int(raw_idx)
                except (TypeError, ValueError):
                    continue
                self._update_group(
                    self._gpu_trackers,
                    (host_name, gpu_idx),
                    _extract_gpu_metrics(gpu_row),
                    _GPU_METRIC_BOUNDS,
                    ts,
                )

        self._last_ingest_ts = ts

    async def refresh_seasonal_baselines(
        self,
        session: AsyncSession,
        *,
        lookback_days: int = 14,
    ) -> int:
        """Load ``GpuMetrics1h`` and rebuild ``(host, gpu_index, weekday, hour)`` baselines.

        Fail-safe: returns ``0`` when history is empty or if the query fails.
        """
        days = max(1, int(lookback_days))
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
        try:
            stmt = select(GpuMetrics1h).where(GpuMetrics1h.bucket_time >= cutoff)
            rows = (await session.execute(stmt)).scalars().all()
        except Exception as exc:
            logger.warning("gpu_forecaster: failed to refresh seasonal baselines: %s", exc)
            return 0

        if not rows:
            self._seasonal = {}
            self._seasonal_lookback_days = days
            self._seasonal_refreshed_at = time.time()
            return 0

        buckets: dict[tuple[str, int, int, int], dict[str, list[float]]] = {}
        for row in rows:
            bt = getattr(row, "bucket_time", None)
            if bt is None:
                continue
            key = (str(row.host), int(row.gpu_index), bt.weekday(), bt.hour)
            acc = buckets.setdefault(
                key,
                {"util_avg": [], "util_peak": [], "mem_peak": [], "temp_peak": []},
            )
            u_avg = _num(row.util_avg)
            u_max = _num(row.util_max)
            m_val = _num(row.mem_pct_max)
            if m_val is None:
                m_val = _num(row.mem_pct_avg)
            t_val = _num(row.temp_max)
            if t_val is None:
                t_val = _num(row.temp_avg)

            if u_avg is not None:
                acc["util_avg"].append(_clamp(u_avg, 0.0, 100.0))
            if u_max is not None:
                acc["util_peak"].append(_clamp(u_max, 0.0, 100.0))
            elif u_avg is not None:
                acc["util_peak"].append(_clamp(u_avg, 0.0, 100.0))
            if m_val is not None:
                acc["mem_peak"].append(_clamp(m_val, 0.0, 100.0))
            if t_val is not None:
                acc["temp_peak"].append(max(0.0, t_val))

        new_seasonal: dict[tuple[str, int, int, int], SeasonalSlot] = {}
        for key, acc in buckets.items():
            samples = max(
                len(acc["util_avg"]),
                len(acc["util_peak"]),
                len(acc["mem_peak"]),
                len(acc["temp_peak"]),
            )
            new_seasonal[key] = SeasonalSlot(
                util_median=_percentile(acc["util_avg"], 50.0),
                util_p90=_percentile(acc["util_peak"], 90.0),
                mem_p90=_percentile(acc["mem_peak"], 90.0),
                temp_p90=_percentile(acc["temp_peak"], 90.0),
                samples=samples,
            )

        self._seasonal = new_seasonal
        self._seasonal_lookback_days = days
        self._seasonal_refreshed_at = time.time()
        return len(new_seasonal)

    def _resolve_server_and_gpus(
        self,
        backend_name: str,
        model: str,
        gpu_host: str | None,
        gpu_indices: list[int] | None,
        snapshot: dict | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None, list[int], list[dict[str, Any]]]:
        srv_row: dict[str, Any] | None = None
        mstat_row: dict[str, Any] | None = None
        snap_gpu_rows: list[dict[str, Any]] = []

        if isinstance(snapshot, dict):
            for s in snapshot.get("servers") or []:
                if isinstance(s, dict) and str(s.get("name")) == backend_name:
                    srv_row = s
                    ms = s.get("model_stats")
                    if isinstance(ms, dict) and isinstance(ms.get(model), dict):
                        mstat_row = ms[model]
                    break
            if mstat_row is None:
                top_ms = snapshot.get("model_stats")
                if isinstance(top_ms, dict) and isinstance(top_ms.get(backend_name), dict):
                    cand = top_ms[backend_name].get(model)
                    if isinstance(cand, dict):
                        mstat_row = cand

        mapped_host, mapped_indices = self._server_gpu_map.get(backend_name, (None, None))
        host = gpu_host
        if not host and srv_row and srv_row.get("gpu_host"):
            host = str(srv_row["gpu_host"])
        if not host:
            host = mapped_host

        indices: list[int] | None = None
        if gpu_indices is not None:
            indices = [int(i) for i in gpu_indices]
        elif srv_row and isinstance(srv_row.get("gpu_indices"), (list, tuple)):
            indices = []
            for i in srv_row["gpu_indices"]:
                try:
                    indices.append(int(i))
                except (TypeError, ValueError):
                    continue
        elif mapped_indices is not None:
            indices = list(mapped_indices)

        if host and isinstance(snapshot, dict):
            host_row = next(
                (
                    h
                    for h in (snapshot.get("gpu_hosts") or [])
                    if isinstance(h, dict) and str(h.get("name")) == host
                ),
                None,
            )
            if host_row:
                all_gpus = [g for g in (host_row.get("gpus") or []) if isinstance(g, dict)]
                if indices is not None:
                    wanted = set(indices)
                    snap_gpu_rows = [
                        g for g in all_gpus
                        if _num(g.get("index")) is not None and int(g["index"]) in wanted
                    ]
                else:
                    snap_gpu_rows = all_gpus
                    if indices is None:
                        indices = [
                            int(g["index"])
                            for g in all_gpus
                            if _num(g.get("index")) is not None
                        ]

        if host and indices is None:
            seen_idx = {idx for (h, idx) in self._gpu_trackers if h == host}
            seen_idx |= {idx for (h, idx, _wd, _hr) in self._seasonal if h == host}
            indices = sorted(seen_idx)

        return srv_row, mstat_row, host, (indices or []), snap_gpu_rows

    def get_pressure(
        self,
        backend_name: str,
        model: str,
        *,
        gpu_host: str | None = None,
        gpu_indices: list[int] | None = None,
        snapshot: dict | None = None,
        cfg: Any = None,
        now: datetime | None = None,
    ) -> PressureReading:
        """Compute blended current + forecast + seasonal pressure for ``(backend_name, model)``."""
        forecast_enabled = True
        if cfg is not None:
            raw_fe = cfg.get("forecast_enabled") if isinstance(cfg, dict) else getattr(cfg, "forecast_enabled", None)
            if raw_fe is not None:
                forecast_enabled = bool(raw_fe)
        horizon_s = max(0.0, _cfg_val(cfg, ("forecast_horizon_s", "horizon_s"), _DEFAULT_HORIZON_S))
        seasonal_w = _clamp(
            _cfg_val(cfg, ("seasonal_weight",), _DEFAULT_SEASONAL_WEIGHT),
            0.0,
            1.0,
        )
        soft_score = _clamp(_cfg_val(cfg, ("soft_score", "soft_threshold"), 0.70), 0.0, 1.0)
        hard_score = _clamp(_cfg_val(cfg, ("hard_score", "hard_threshold"), 0.90), soft_score, 1.0)

        thresholds = {
            "kv_cache_pct": (
                _cfg_val(cfg, ("soft_kv_pct", "kv_soft_pct", "soft_kv_cache_pct", "kv_cache_soft_pct"), 75.0),
                _cfg_val(cfg, ("hard_kv_pct", "kv_hard_pct", "hard_kv_cache_pct", "kv_cache_hard_pct"), 90.0),
            ),
            "mem_pct": (
                _cfg_val(cfg, ("mem_soft_pct", "soft_mem_pct", "soft_vram_pct", "vram_soft_pct"), 85.0),
                _cfg_val(cfg, ("mem_hard_pct", "hard_mem_pct", "hard_vram_pct", "vram_hard_pct"), 95.0),
            ),
            "util_pct": (
                _cfg_val(cfg, ("util_soft_pct", "soft_util_pct", "soft_gpu_util_pct", "gpu_util_soft_pct"), 85.0),
                _cfg_val(cfg, ("util_hard_pct", "hard_util_pct", "hard_gpu_util_pct", "gpu_util_hard_pct"), 97.0),
            ),
            "waiting": (
                _cfg_val(cfg, ("waiting_soft", "soft_waiting", "soft_queue_depth", "queue_soft"), 8.0),
                _cfg_val(cfg, ("waiting_hard", "hard_waiting", "hard_queue_depth", "queue_hard"), 24.0),
            ),
            "temp_c": (
                _cfg_val(cfg, ("temp_soft_c", "soft_temp_c"), 80.0),
                _cfg_val(cfg, ("temp_hard_c", "hard_temp_c"), 88.0),
            ),
        }

        srv_row, mstat_row, host, indices, snap_gpu_rows = self._resolve_server_and_gpus(
            backend_name,
            model,
            gpu_host,
            gpu_indices,
            snapshot,
        )

        # Current values: prefer model_stats over server-level, and live snapshot over tracker cache.
        current: dict[str, float | None] = {k: None for k in _ALL_PRESSURE_KEYS}
        forecast: dict[str, float | None] = {k: None for k in _ALL_PRESSURE_KEYS}

        m_trackers = self._model_trackers.get((backend_name, model)) or {}
        s_trackers = self._server_trackers.get(backend_name) or {}

        snap_m = _extract_server_metrics(mstat_row) if mstat_row else {}
        snap_s = _extract_server_metrics(srv_row) if srv_row else {}
        for metric in _SERVER_METRIC_BOUNDS:
            cur_val = snap_m.get(metric)
            if cur_val is None:
                cur_val = snap_s.get(metric)
            tr = m_trackers.get(metric) or s_trackers.get(metric)
            if cur_val is None and tr is not None:
                cur_val = tr.last_value
            fc_val = tr.forecast(horizon_s) if (forecast_enabled and tr is not None) else None
            current[metric] = _round_opt(cur_val, 3)
            forecast[metric] = _round_opt(fc_val, 3)

        # GPU metrics aggregated conservatively with max across backing GPUs.
        gpu_cur_lists: dict[str, list[float | None]] = {m: [] for m in _GPU_METRIC_BOUNDS}
        gpu_fc_lists: dict[str, list[float | None]] = {m: [] for m in _GPU_METRIC_BOUNDS}
        if snap_gpu_rows:
            for g in snap_gpu_rows:
                gm = _extract_gpu_metrics(g)
                for m in _GPU_METRIC_BOUNDS:
                    gpu_cur_lists[m].append(gm.get(m))
        if host:
            for idx in indices:
                g_trackers = self._gpu_trackers.get((host, idx)) or {}
                for m in _GPU_METRIC_BOUNDS:
                    tr = g_trackers.get(m)
                    if tr is not None:
                        if not snap_gpu_rows:
                            gpu_cur_lists[m].append(tr.last_value)
                        if forecast_enabled:
                            gpu_fc_lists[m].append(tr.forecast(horizon_s))

        for m in _GPU_METRIC_BOUNDS:
            current[m] = _round_opt(_max_or_none(gpu_cur_lists[m]), 3)
            forecast[m] = _round_opt(_max_or_none(gpu_fc_lists[m]), 3)

        # Seasonal lookup for current weekday/hour (naive UTC to match GpuMetrics1h.bucket_time).
        ref_dt = now if now is not None else datetime.now(timezone.utc)
        if ref_dt.tzinfo is not None:
            ref_dt = ref_dt.astimezone(timezone.utc)
        wd, hr = ref_dt.weekday(), ref_dt.hour
        slots: list[SeasonalSlot] = []
        if host:
            for idx in indices:
                slot = self._seasonal.get((host, idx, wd, hr))
                if slot is not None and slot.samples > 0:
                    slots.append(slot)

        seasonal: dict[str, float | None] = {
            "util_median": _round_opt(_max_or_none([s.util_median for s in slots]), 3) if slots else None,
            "util_p90": _round_opt(_max_or_none([s.util_p90 for s in slots]), 3) if slots else None,
            "mem_p90": _round_opt(_max_or_none([s.mem_p90 for s in slots]), 3) if slots else None,
            "temp_p90": _round_opt(_max_or_none([s.temp_p90 for s in slots]), 3) if slots else None,
            "samples": float(max(s.samples for s in slots)) if slots else None,
        }

        # Evaluate max(current, forecast) pressure per thresholded metric.
        live_scores: dict[str, tuple[float, float | None, str]] = {}
        any_live_data = False
        for metric, (soft_thr, hard_thr) in thresholds.items():
            cur_v = current.get(metric)
            fc_v = forecast.get(metric)
            if cur_v is None and fc_v is None:
                continue
            any_live_data = True
            if cur_v is not None and fc_v is not None:
                if fc_v > cur_v:
                    eff_v, src = fc_v, "forecast"
                else:
                    eff_v, src = cur_v, "current"
            elif cur_v is not None:
                eff_v, src = cur_v, "current"
            else:
                eff_v, src = fc_v, "forecast"
            p = _metric_pressure(eff_v, soft_thr, hard_thr, soft_score, hard_score)
            live_scores[metric] = (p, eff_v, src)

        top_metric = ""
        live_score = 0.0
        top_val: float | None = None
        top_src = ""
        if live_scores:
            top_metric, (live_score, top_val, top_src) = max(
                live_scores.items(),
                key=lambda item: item[1][0],
            )

        # Seasonal baseline pressure.
        seasonal_components = {
            "util_p90": _metric_pressure(
                seasonal["util_p90"], thresholds["util_pct"][0], thresholds["util_pct"][1], soft_score, hard_score
            ),
            "mem_p90": _metric_pressure(
                seasonal["mem_p90"], thresholds["mem_pct"][0], thresholds["mem_pct"][1], soft_score, hard_score
            ),
            "temp_p90": _metric_pressure(
                seasonal["temp_p90"], thresholds["temp_c"][0], thresholds["temp_c"][1], soft_score, hard_score
            ),
        }
        top_seasonal_key, seasonal_score = max(
            seasonal_components.items(),
            key=lambda item: item[1],
        )

        # Blend seasonal risk without ever letting calm history mask a live overload.
        if slots and seasonal_w > 0.0 and seasonal_score > 0.0:
            blended = (1.0 - seasonal_w) * live_score + seasonal_w * seasonal_score
            score = min(1.0, max(live_score, blended))
        else:
            score = min(1.0, live_score)

        soft_tripped = score >= soft_score
        hard_tripped = score >= hard_score

        if not any_live_data and not slots:
            reason = "no_telemetry"
        elif slots and seasonal_w > 0.0 and score > live_score and seasonal_score > 0.0:
            s_val = seasonal.get(top_seasonal_key)
            if top_metric:
                reason = f"{top_metric}={top_val:.1f} ({top_src}) + seasonal_{top_seasonal_key}={s_val:.1f}"
            else:
                reason = f"seasonal_{top_seasonal_key}={s_val:.1f}"
        elif top_metric and score > 0.0:
            reason = f"{top_metric}={top_val:.1f} ({top_src})"
        else:
            reason = "healthy"

        return PressureReading(
            score=round(score, 4),
            reason=reason,
            soft_tripped=soft_tripped,
            hard_tripped=hard_tripped,
            current=current,
            forecast=forecast,
            seasonal=seasonal,
        )

    def forecasts_snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of per-GPU and per-server forecasts."""
        now_dt = datetime.now(timezone.utc)
        wd, hr = now_dt.weekday(), now_dt.hour

        def _summarize(trackers: dict[str, HoltDES], keys: tuple[str, ...]) -> dict[str, dict[str, float | None]]:
            return {
                "current": {k: _round_opt(trackers[k].last_value) if k in trackers else None for k in keys},
                "forecast_30s": {k: _round_opt(trackers[k].forecast(_DEFAULT_HORIZON_S)) if k in trackers else None for k in keys},
                "trend_per_s": {k: _round_opt(trackers[k].trend_per_s, 4) if k in trackers else None for k in keys},
            }

        server_keys = tuple(_SERVER_METRIC_BOUNDS.keys())
        gpu_keys = tuple(_GPU_METRIC_BOUNDS.keys())

        servers_out: dict[str, Any] = {}
        all_servers = set(self._server_trackers.keys()) | set(self._server_gpu_map.keys()) | {
            s for (s, _m) in self._model_trackers
        }
        for srv_name in sorted(all_servers):
            summary = _summarize(self._server_trackers.get(srv_name) or {}, server_keys)
            gpu_host, gpu_indices = self._server_gpu_map.get(srv_name, (None, None))
            models_out: dict[str, Any] = {}
            for (s, m), m_tr in sorted(self._model_trackers.items()):
                if s == srv_name:
                    models_out[m] = _summarize(m_tr, server_keys)
            servers_out[srv_name] = {
                **summary,
                "gpu_host": gpu_host,
                "gpu_indices": gpu_indices,
                "models": models_out,
            }

        gpus_out: dict[str, Any] = {}
        all_gpus = set(self._gpu_trackers.keys()) | {(h, i) for (h, i, _w, _h) in self._seasonal}
        for host, idx in sorted(all_gpus):
            slot = self._seasonal.get((host, idx, wd, hr))
            gpus_out[f"{host}:{idx}"] = {
                "host": host,
                "index": idx,
                **_summarize(self._gpu_trackers.get((host, idx)) or {}, gpu_keys),
                "seasonal_now": slot.to_dict() if slot is not None else None,
            }

        return {
            "updated_at": _round_opt(self._last_ingest_ts, 3),
            "seasonal_refreshed_at": _round_opt(self._seasonal_refreshed_at, 3),
            "seasonal_lookback_days": self._seasonal_lookback_days,
            "seasonal_slot_count": len(self._seasonal),
            "servers": servers_out,
            "gpus": gpus_out,
        }


_forecaster: GpuForecaster | None = None


def get_gpu_forecaster() -> GpuForecaster:
    """Return the process-wide ``GpuForecaster`` singleton."""
    global _forecaster
    if _forecaster is None:
        _forecaster = GpuForecaster()
    return _forecaster
