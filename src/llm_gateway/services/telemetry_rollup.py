"""Tiered telemetry persistence, rollup aggregation, and query planner.

Tiers:
- 1m raw rollups: ``model_telemetry_rollups``, ``gpu_metrics_1m``, ``node_metrics_1m``
- 1h rollups:     ``model_telemetry_1h``, ``gpu_metrics_1h``, ``node_metrics_1h``
- 1d rollups:     ``model_telemetry_1d``

All 1h/1d rollups are idempotent full recomputations of closed intervals from
the tier below (``ON CONFLICT DO UPDATE SET col = excluded.col``).
Reads pick the coarsest tier covering the requested timeframe, merge any open
in-memory minutes from ``LiveStats`` / ``HardwareStats`` without writing to DB,
and cap every series at <= 300 points.
"""
from __future__ import annotations

import logging
import math
import statistics
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional

from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (
    GpuMetrics1h,
    GpuMetrics1m,
    ModelTelemetry1d,
    ModelTelemetry1h,
    ModelTelemetryRollup,
    NodeMetrics1h,
    NodeMetrics1m,
)
from ..observability.store import (
    TTFT_HIST_LEN,
    _new_ttft_hist,
    get_hardware_stats,
    get_live_stats,
    merge_histograms,
    percentile_from_hist,
)

logger = logging.getLogger(__name__)

MAX_POINTS = 300

_MODEL_SUM_INT_FIELDS = (
    "requests",
    "errors",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "delta_events",
    "ttft_count",
    "itl_count",
    "decode_n",
    "waiting_sum",
    "generating_sum",
    "samples_count",
    "server_running_sum",
    "server_waiting_sum",
    "server_scrape_count",
    "prefix_hit_count",
    "spec_accept_count",
)
_MODEL_SUM_FLOAT_FIELDS = (
    "ttft_sum_ms",
    "itl_sum_ms",
    "duration_sum_ms",
    "decode_tps_sum",
    "server_rps_sum",
    "server_tok_s_sum",
    "kv_cache_pct_sum",
    "prefix_hit_pct_sum",
    "spec_accept_pct_sum",
)

TIMEFRAME_CONFIGS: dict[str, tuple[timedelta, int, str]] = {
    "1m": (timedelta(minutes=1), 60, "1m"),
    "1h": (timedelta(hours=1), 60, "1m"),
    "6h": (timedelta(hours=6), 300, "1m"),
    "12h": (timedelta(hours=12), 3600, "1h"),
    "24h": (timedelta(hours=24), 3600, "1h"),
    "7d": (timedelta(days=7), 3600, "1h"),
    "30d": (timedelta(days=30), 86400, "1d"),
}


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _is_sqlite(session: AsyncSession) -> bool:
    try:
        bind = session.get_bind()
        return "sqlite" in getattr(getattr(bind, "dialect", None), "name", "")
    except Exception:
        return True


def _is_postgres(session: AsyncSession) -> bool:
    try:
        bind = session.get_bind()
        return getattr(getattr(bind, "dialect", None), "name", "") == "postgresql"
    except Exception:
        return False


def _insert_for(session: AsyncSession, model_cls):
    if _is_sqlite(session):
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return sqlite_insert(model_cls)
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    return pg_insert(model_cls)


def _chunk_size(session: AsyncSession, n_cols: int) -> int:
    # SQLite's default SQLITE_MAX_VARIABLE_NUMBER is 999 on older builds.
    if _is_sqlite(session):
        return max(1, 900 // max(1, n_cols))
    return 500


def _norm_hist(hist: Optional[list]) -> list[int]:
    out = _new_ttft_hist()
    if hist:
        for i in range(min(len(hist), TTFT_HIST_LEN)):
            out[i] = int(hist[i] or 0)
    return out


# --------------------------------------------------------------------------- #
# Batched 1-minute flushes
# --------------------------------------------------------------------------- #
async def flush_1m_batch(session: AsyncSession, rollups: list[dict]) -> int:
    """Multi-row upsert of pending 1-minute model telemetry buckets."""
    if not rollups:
        return 0

    bucket_times = sorted({r["bucket_time"] for r in rollups})
    existing_hists: dict[tuple[datetime, str, str], list[int]] = {}
    if bucket_times:
        res = await session.execute(
            select(
                ModelTelemetryRollup.bucket_time,
                ModelTelemetryRollup.server,
                ModelTelemetryRollup.model,
                ModelTelemetryRollup.ttft_hist,
            ).where(ModelTelemetryRollup.bucket_time.in_(bucket_times))
        )
        for bt, srv, mdl, hist in res.all():
            if hist:
                existing_hists[(bt, srv, mdl)] = _norm_hist(hist)

    prepared: list[dict] = []
    for r in rollups:
        data = {k: v for k, v in r.items() if k != "ttft_list"}
        key = (data["bucket_time"], data["server"], data["model"])
        cur_hist = _norm_hist(data.get("ttft_hist"))
        prev_hist = existing_hists.get(key)
        merged_hist = merge_histograms([prev_hist, cur_hist]) if prev_hist else cur_hist
        data["ttft_hist"] = merged_hist
        if sum(merged_hist) > 0:
            data["ttft_p50_ms"] = percentile_from_hist(merged_hist, 0.5)
            data["ttft_p90_ms"] = percentile_from_hist(merged_hist, 0.9)
        prepared.append(data)

    chunk = _chunk_size(session, len(prepared[0]))
    for i in range(0, len(prepared), chunk):
        batch = prepared[i:i + chunk]
        ins = _insert_for(session, ModelTelemetryRollup)
        stmt = ins.values(batch)
        set_clause: dict[str, Any] = {
            "server_type": stmt.excluded.server_type,
            "ttft_hist": stmt.excluded.ttft_hist,
            "ttft_p50_ms": func.coalesce(stmt.excluded.ttft_p50_ms, ModelTelemetryRollup.ttft_p50_ms),
            "ttft_p90_ms": func.coalesce(stmt.excluded.ttft_p90_ms, ModelTelemetryRollup.ttft_p90_ms),
        }
        for col in _MODEL_SUM_INT_FIELDS + _MODEL_SUM_FLOAT_FIELDS:
            set_clause[col] = getattr(ModelTelemetryRollup, col) + getattr(stmt.excluded, col)
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["bucket_time", "server", "model"],
                set_=set_clause,
            )
        )
    await session.commit()
    return len(prepared)


def _sql_weighted_avg(old_avg, old_n, new_avg, new_n):
    total_n = old_n + new_n
    return case(
        (old_avg.is_(None), new_avg),
        (new_avg.is_(None), old_avg),
        (total_n <= 0, None),
        else_=(old_avg * old_n + new_avg * new_n) / total_n,
    )


def _sql_min(old_v, new_v):
    return case(
        (old_v.is_(None), new_v),
        (new_v.is_(None), old_v),
        (old_v < new_v, old_v),
        else_=new_v,
    )


def _sql_max(old_v, new_v):
    return case(
        (old_v.is_(None), new_v),
        (new_v.is_(None), old_v),
        (old_v > new_v, old_v),
        else_=new_v,
    )


async def flush_gpu_1m_batch(session: AsyncSession, rows: list[dict]) -> int:
    """Multi-row upsert of pending 1-minute GPU metric rollups."""
    if not rows:
        return 0
    chunk = _chunk_size(session, len(rows[0]))
    for i in range(0, len(rows), chunk):
        batch = rows[i:i + chunk]
        ins = _insert_for(session, GpuMetrics1m)
        stmt = ins.values(batch)
        old_n = GpuMetrics1m.sample_count
        new_n = stmt.excluded.sample_count
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["bucket_time", "host", "gpu_index"],
                set_={
                    "uuid": func.coalesce(stmt.excluded.uuid, GpuMetrics1m.uuid),
                    "util_min": _sql_min(GpuMetrics1m.util_min, stmt.excluded.util_min),
                    "util_avg": _sql_weighted_avg(GpuMetrics1m.util_avg, old_n, stmt.excluded.util_avg, new_n),
                    "util_max": _sql_max(GpuMetrics1m.util_max, stmt.excluded.util_max),
                    "mem_pct_min": _sql_min(GpuMetrics1m.mem_pct_min, stmt.excluded.mem_pct_min),
                    "mem_pct_avg": _sql_weighted_avg(GpuMetrics1m.mem_pct_avg, old_n, stmt.excluded.mem_pct_avg, new_n),
                    "mem_pct_max": _sql_max(GpuMetrics1m.mem_pct_max, stmt.excluded.mem_pct_max),
                    "mem_used_mib_avg": _sql_weighted_avg(GpuMetrics1m.mem_used_mib_avg, old_n, stmt.excluded.mem_used_mib_avg, new_n),
                    "mem_total_mib": func.coalesce(stmt.excluded.mem_total_mib, GpuMetrics1m.mem_total_mib),
                    "temp_min": _sql_min(GpuMetrics1m.temp_min, stmt.excluded.temp_min),
                    "temp_avg": _sql_weighted_avg(GpuMetrics1m.temp_avg, old_n, stmt.excluded.temp_avg, new_n),
                    "temp_max": _sql_max(GpuMetrics1m.temp_max, stmt.excluded.temp_max),
                    "power_min": _sql_min(GpuMetrics1m.power_min, stmt.excluded.power_min),
                    "power_avg": _sql_weighted_avg(GpuMetrics1m.power_avg, old_n, stmt.excluded.power_avg, new_n),
                    "power_max": _sql_max(GpuMetrics1m.power_max, stmt.excluded.power_max),
                    "xid_max": _sql_max(GpuMetrics1m.xid_max, stmt.excluded.xid_max),
                    "ecc_max": _sql_max(GpuMetrics1m.ecc_max, stmt.excluded.ecc_max),
                    "sample_count": old_n + new_n,
                },
            )
        )
    await session.commit()
    return len(rows)


async def flush_node_1m_batch(session: AsyncSession, rows: list[dict]) -> int:
    """Multi-row upsert of pending 1-minute node metric rollups."""
    if not rows:
        return 0
    chunk = _chunk_size(session, len(rows[0]))
    for i in range(0, len(rows), chunk):
        batch = rows[i:i + chunk]
        ins = _insert_for(session, NodeMetrics1m)
        stmt = ins.values(batch)
        old_n = NodeMetrics1m.sample_count
        new_n = stmt.excluded.sample_count
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["bucket_time", "host"],
                set_={
                    "cpu_avg": _sql_weighted_avg(NodeMetrics1m.cpu_avg, old_n, stmt.excluded.cpu_avg, new_n),
                    "cpu_max": _sql_max(NodeMetrics1m.cpu_max, stmt.excluded.cpu_max),
                    "mem_pct_avg": _sql_weighted_avg(NodeMetrics1m.mem_pct_avg, old_n, stmt.excluded.mem_pct_avg, new_n),
                    "mem_pct_max": _sql_max(NodeMetrics1m.mem_pct_max, stmt.excluded.mem_pct_max),
                    "disk_pct_avg": _sql_weighted_avg(NodeMetrics1m.disk_pct_avg, old_n, stmt.excluded.disk_pct_avg, new_n),
                    "disk_pct_max": _sql_max(NodeMetrics1m.disk_pct_max, stmt.excluded.disk_pct_max),
                    "net_rx_bps_avg": _sql_weighted_avg(NodeMetrics1m.net_rx_bps_avg, old_n, stmt.excluded.net_rx_bps_avg, new_n),
                    "net_tx_bps_avg": _sql_weighted_avg(NodeMetrics1m.net_tx_bps_avg, old_n, stmt.excluded.net_tx_bps_avg, new_n),
                    "load_1m_avg": _sql_weighted_avg(NodeMetrics1m.load_1m_avg, old_n, stmt.excluded.load_1m_avg, new_n),
                    "sample_count": old_n + new_n,
                },
            )
        )
    await session.commit()
    return len(rows)


# --------------------------------------------------------------------------- #
# Tiered Rollup Builder (1m -> 1h -> 1d)
# --------------------------------------------------------------------------- #
def _aggregate_model_rows(rows: list[Any], bucket_fn) -> list[dict]:
    groups: dict[tuple[datetime, str, str], dict] = {}
    for r in rows:
        bt = bucket_fn(r.bucket_time)
        key = (bt, r.server, r.model)
        g = groups.get(key)
        if g is None:
            g = {
                "bucket_time": bt,
                "server": r.server,
                "server_type": r.server_type,
                "model": r.model,
                "ttft_hist": _new_ttft_hist(),
                "_p50_pairs": [],
                "_p90_pairs": [],
            }
            for col in _MODEL_SUM_INT_FIELDS:
                g[col] = 0
            for col in _MODEL_SUM_FLOAT_FIELDS:
                g[col] = 0.0
            groups[key] = g
        for col in _MODEL_SUM_INT_FIELDS:
            g[col] += int(getattr(r, col, 0) or 0)
        for col in _MODEL_SUM_FLOAT_FIELDS:
            g[col] += float(getattr(r, col, 0.0) or 0.0)
        r_hist = getattr(r, "ttft_hist", None)
        if r_hist:
            g["ttft_hist"] = merge_histograms([g["ttft_hist"], r_hist])
        cnt = int(getattr(r, "ttft_count", 0) or 0)
        p50 = getattr(r, "ttft_p50_ms", None)
        p90 = getattr(r, "ttft_p90_ms", None)
        if p50 is not None and cnt > 0:
            g["_p50_pairs"].append((float(p50), cnt))
        if p90 is not None and cnt > 0:
            g["_p90_pairs"].append((float(p90), cnt))

    out: list[dict] = []
    for g in groups.values():
        p50_pairs = g.pop("_p50_pairs")
        p90_pairs = g.pop("_p90_pairs")
        hist = g["ttft_hist"]
        if sum(hist) > 0:
            g["ttft_p50_ms"] = percentile_from_hist(hist, 0.5)
            g["ttft_p90_ms"] = percentile_from_hist(hist, 0.9)
        else:
            d50 = sum(c for _, c in p50_pairs)
            d90 = sum(c for _, c in p90_pairs)
            g["ttft_p50_ms"] = round(sum(v * c for v, c in p50_pairs) / d50, 2) if d50 else None
            g["ttft_p90_ms"] = round(sum(v * c for v, c in p90_pairs) / d90, 2) if d90 else None
        out.append(g)
    return out


async def _upsert_model_tier(session: AsyncSession, model_cls: Any, rows: list[dict]) -> int:
    if not rows:
        return 0
    chunk = _chunk_size(session, len(rows[0]))
    for i in range(0, len(rows), chunk):
        batch = rows[i:i + chunk]
        ins = _insert_for(session, model_cls)
        stmt = ins.values(batch)
        set_cols = {
            k: getattr(stmt.excluded, k)
            for k in batch[0]
            if k not in ("bucket_time", "server", "model")
        }
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["bucket_time", "server", "model"],
                set_=set_cols,
            )
        )
    return len(rows)


def _aggregate_gpu_rows(rows: list[Any], bucket_fn) -> list[dict]:
    groups: dict[tuple[datetime, str, int], dict] = {}
    for r in rows:
        bt = bucket_fn(r.bucket_time)
        key = (bt, r.host, int(r.gpu_index))
        n = max(1, int(getattr(r, "sample_count", 0) or 0))
        g = groups.get(key)
        if g is None:
            g = {
                "bucket_time": bt,
                "host": r.host,
                "gpu_index": int(r.gpu_index),
                "uuid": r.uuid,
                "util_min": None, "util_max": None, "_u_sum": 0.0, "_u_n": 0,
                "mem_pct_min": None, "mem_pct_max": None, "_m_sum": 0.0, "_m_n": 0,
                "_mu_sum": 0.0, "_mu_n": 0, "mem_total_mib": None,
                "temp_min": None, "temp_max": None, "_t_sum": 0.0, "_t_n": 0,
                "power_min": None, "power_max": None, "_p_sum": 0.0, "_p_n": 0,
                "xid_max": None, "ecc_max": None,
                "sample_count": 0,
            }
            groups[key] = g
        if r.uuid:
            g["uuid"] = r.uuid
        if r.mem_total_mib is not None:
            g["mem_total_mib"] = r.mem_total_mib
        for min_f, max_f, avg_f, sk, ck in (
            ("util_min", "util_max", "util_avg", "_u_sum", "_u_n"),
            ("mem_pct_min", "mem_pct_max", "mem_pct_avg", "_m_sum", "_m_n"),
            ("temp_min", "temp_max", "temp_avg", "_t_sum", "_t_n"),
            ("power_min", "power_max", "power_avg", "_p_sum", "_p_n"),
        ):
            vmin = getattr(r, min_f, None)
            vmax = getattr(r, max_f, None)
            vavg = getattr(r, avg_f, None)
            if vmin is not None:
                g[min_f] = vmin if g[min_f] is None else min(g[min_f], vmin)
            if vmax is not None:
                g[max_f] = vmax if g[max_f] is None else max(g[max_f], vmax)
            if vavg is not None:
                g[sk] += float(vavg) * n
                g[ck] += n
        if r.mem_used_mib_avg is not None:
            g["_mu_sum"] += float(r.mem_used_mib_avg) * n
            g["_mu_n"] += n
        if r.xid_max is not None:
            g["xid_max"] = int(r.xid_max) if g["xid_max"] is None else max(g["xid_max"], int(r.xid_max))
        if r.ecc_max is not None:
            g["ecc_max"] = int(r.ecc_max) if g["ecc_max"] is None else max(g["ecc_max"], int(r.ecc_max))
        g["sample_count"] += int(getattr(r, "sample_count", 0) or 0)

    out = []
    for g in groups.values():
        g["util_avg"] = round(g.pop("_u_sum") / g.pop("_u_n"), 3) if g["_u_n"] else (g.pop("_u_sum"), g.pop("_u_n"), None)[2]
        g["mem_pct_avg"] = round(g.pop("_m_sum") / g.pop("_m_n"), 3) if g["_m_n"] else (g.pop("_m_sum"), g.pop("_m_n"), None)[2]
        g["mem_used_mib_avg"] = round(g.pop("_mu_sum") / g.pop("_mu_n"), 3) if g["_mu_n"] else (g.pop("_mu_sum"), g.pop("_mu_n"), None)[2]
        g["temp_avg"] = round(g.pop("_t_sum") / g.pop("_t_n"), 3) if g["_t_n"] else (g.pop("_t_sum"), g.pop("_t_n"), None)[2]
        g["power_avg"] = round(g.pop("_p_sum") / g.pop("_p_n"), 3) if g["_p_n"] else (g.pop("_p_sum"), g.pop("_p_n"), None)[2]
        out.append(g)
    return out


def _aggregate_node_rows(rows: list[Any], bucket_fn) -> list[dict]:
    groups: dict[tuple[datetime, str], dict] = {}
    for r in rows:
        bt = bucket_fn(r.bucket_time)
        key = (bt, r.host)
        n = max(1, int(getattr(r, "sample_count", 0) or 0))
        g = groups.get(key)
        if g is None:
            g = {
                "bucket_time": bt, "host": r.host,
                "_cpu_s": 0.0, "_cpu_n": 0, "cpu_max": None,
                "_mem_s": 0.0, "_mem_n": 0, "mem_pct_max": None,
                "_dsk_s": 0.0, "_dsk_n": 0, "disk_pct_max": None,
                "_rx_s": 0.0, "_rx_n": 0,
                "_tx_s": 0.0, "_tx_n": 0,
                "_ld_s": 0.0, "_ld_n": 0,
                "sample_count": 0,
            }
            groups[key] = g
        for avg_f, max_f, sk, ck in (
            ("cpu_avg", "cpu_max", "_cpu_s", "_cpu_n"),
            ("mem_pct_avg", "mem_pct_max", "_mem_s", "_mem_n"),
            ("disk_pct_avg", "disk_pct_max", "_dsk_s", "_dsk_n"),
        ):
            vavg = getattr(r, avg_f, None)
            vmax = getattr(r, max_f, None)
            if vavg is not None:
                g[sk] += float(vavg) * n
                g[ck] += n
            if vmax is not None:
                g[max_f] = vmax if g[max_f] is None else max(g[max_f], vmax)
        for avg_f, sk, ck in (
            ("net_rx_bps_avg", "_rx_s", "_rx_n"),
            ("net_tx_bps_avg", "_tx_s", "_tx_n"),
            ("load_1m_avg", "_ld_s", "_ld_n"),
        ):
            vavg = getattr(r, avg_f, None)
            if vavg is not None:
                g[sk] += float(vavg) * n
                g[ck] += n
        g["sample_count"] += int(getattr(r, "sample_count", 0) or 0)

    out = []
    for g in groups.values():
        g["cpu_avg"] = round(g.pop("_cpu_s") / g.pop("_cpu_n"), 3) if g["_cpu_n"] else (g.pop("_cpu_s"), g.pop("_cpu_n"), None)[2]
        g["mem_pct_avg"] = round(g.pop("_mem_s") / g.pop("_mem_n"), 3) if g["_mem_n"] else (g.pop("_mem_s"), g.pop("_mem_n"), None)[2]
        g["disk_pct_avg"] = round(g.pop("_dsk_s") / g.pop("_dsk_n"), 3) if g["_dsk_n"] else (g.pop("_dsk_s"), g.pop("_dsk_n"), None)[2]
        g["net_rx_bps_avg"] = round(g.pop("_rx_s") / g.pop("_rx_n"), 3) if g["_rx_n"] else (g.pop("_rx_s"), g.pop("_rx_n"), None)[2]
        g["net_tx_bps_avg"] = round(g.pop("_tx_s") / g.pop("_tx_n"), 3) if g["_tx_n"] else (g.pop("_tx_s"), g.pop("_tx_n"), None)[2]
        g["load_1m_avg"] = round(g.pop("_ld_s") / g.pop("_ld_n"), 3) if g["_ld_n"] else (g.pop("_ld_s"), g.pop("_ld_n"), None)[2]
        out.append(g)
    return out


# Late data (agent spool replay, slow flushes) can land in buckets the job
# already built; rebuilding this far behind the watermark picks it up.
_HOUR_LOOKBACK = timedelta(hours=3)
_DAY_LOOKBACK = timedelta(days=2)


async def _rebuild_select(
    sess: AsyncSession, src_cls: Any, dst_cls: Any, closed_until: datetime, lookback: timedelta,
) -> Any:
    """Source rows for the closed buckets that need (re)building.

    Starts at the target tier's watermark minus ``lookback`` rather than the
    whole retained history: re-aggregating every run is O(retention) work, and
    a bucket whose early children were already pruned would be overwritten
    with a partial total.
    """
    stmt = select(src_cls).where(src_cls.bucket_time < closed_until)
    wm = await _tier_watermark(sess, dst_cls)
    if wm is not None:
        stmt = stmt.where(src_cls.bucket_time >= wm - lookback)
    return stmt


async def run_rollup_once(
    session: Optional[AsyncSession] = None,
    now: Optional[datetime] = None,
) -> dict[str, int]:
    """Idempotently build closed 1h and 1d rollups from the tiers below."""
    now_dt = now or _utcnow_naive()
    cur_hour = now_dt.replace(minute=0, second=0, microsecond=0)
    cur_day = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)

    async def _run(sess: AsyncSession) -> dict[str, int]:
        counts = {"model_1h": 0, "model_1d": 0, "gpu_1h": 0, "node_1h": 0}

        # 1. Model 1m -> 1h
        m1_rows = (
            await sess.execute(await _rebuild_select(
                sess, ModelTelemetryRollup, ModelTelemetry1h, cur_hour, _HOUR_LOOKBACK))
        ).scalars().all()
        if m1_rows:
            agg_1h = _aggregate_model_rows(m1_rows, lambda dt: dt.replace(minute=0, second=0, microsecond=0))
            counts["model_1h"] = await _upsert_model_tier(sess, ModelTelemetry1h, agg_1h)

        # 2. Model 1h -> 1d
        h1_rows = (
            await sess.execute(await _rebuild_select(
                sess, ModelTelemetry1h, ModelTelemetry1d, cur_day, _DAY_LOOKBACK))
        ).scalars().all()
        if h1_rows:
            agg_1d = _aggregate_model_rows(h1_rows, lambda dt: dt.replace(hour=0, minute=0, second=0, microsecond=0))
            counts["model_1d"] = await _upsert_model_tier(sess, ModelTelemetry1d, agg_1d)

        # 3. GPU 1m -> 1h
        g1_rows = (
            await sess.execute(await _rebuild_select(
                sess, GpuMetrics1m, GpuMetrics1h, cur_hour, _HOUR_LOOKBACK))
        ).scalars().all()
        if g1_rows:
            g_agg = _aggregate_gpu_rows(g1_rows, lambda dt: dt.replace(minute=0, second=0, microsecond=0))
            chunk = _chunk_size(sess, len(g_agg[0]))
            for i in range(0, len(g_agg), chunk):
                batch = g_agg[i:i + chunk]
                ins = _insert_for(sess, GpuMetrics1h)
                stmt = ins.values(batch)
                set_cols = {k: getattr(stmt.excluded, k) for k in batch[0] if k not in ("bucket_time", "host", "gpu_index")}
                await sess.execute(stmt.on_conflict_do_update(index_elements=["bucket_time", "host", "gpu_index"], set_=set_cols))
            counts["gpu_1h"] = len(g_agg)

        # 4. Node 1m -> 1h
        n1_rows = (
            await sess.execute(await _rebuild_select(
                sess, NodeMetrics1m, NodeMetrics1h, cur_hour, _HOUR_LOOKBACK))
        ).scalars().all()
        if n1_rows:
            n_agg = _aggregate_node_rows(n1_rows, lambda dt: dt.replace(minute=0, second=0, microsecond=0))
            chunk = _chunk_size(sess, len(n_agg[0]))
            for i in range(0, len(n_agg), chunk):
                batch = n_agg[i:i + chunk]
                ins = _insert_for(sess, NodeMetrics1h)
                stmt = ins.values(batch)
                set_cols = {k: getattr(stmt.excluded, k) for k in batch[0] if k not in ("bucket_time", "host")}
                await sess.execute(stmt.on_conflict_do_update(index_elements=["bucket_time", "host"], set_=set_cols))
            counts["node_1h"] = len(n_agg)

        await sess.commit()
        return counts

    if session is not None:
        return await _run(session)
    from ..database import get_session_context

    async with get_session_context() as sess:
        return await _run(sess)


# --------------------------------------------------------------------------- #
# Query Planner (Tier selection + Postgres date_bin + in-memory open minutes)
# --------------------------------------------------------------------------- #
def _dict_to_ns(d: dict) -> SimpleNamespace:
    return SimpleNamespace(**d)


async def _fetch_model_tier(
    session: AsyncSession,
    model_cls: Any,
    since: datetime,
    until: Optional[datetime],
    server: Optional[str],
    model: Optional[str],
    bin_seconds: Optional[int] = None,
    origin: Optional[datetime] = None,
) -> list[Any]:
    if bin_seconds and origin and _is_postgres(session):
        tbl = model_cls.__table__
        bin_col = func.date_bin(
            text(f"make_interval(secs => {int(bin_seconds)})"),
            tbl.c.bucket_time,
            origin,
        ).label("bucket_time")
        cols = [
            bin_col,
            tbl.c.server,
            func.max(tbl.c.server_type).label("server_type"),
            tbl.c.model,
            func.json_agg(tbl.c.ttft_hist).label("ttft_hists"),
            func.max(tbl.c.ttft_p50_ms).label("ttft_p50_ms"),
            func.max(tbl.c.ttft_p90_ms).label("ttft_p90_ms"),
        ]
        for c in _MODEL_SUM_INT_FIELDS + _MODEL_SUM_FLOAT_FIELDS:
            cols.append(func.coalesce(func.sum(getattr(tbl.c, c)), 0).label(c))
        stmt = select(*cols).where(tbl.c.bucket_time >= since)
        if until is not None:
            stmt = stmt.where(tbl.c.bucket_time < until)
        if server:
            stmt = stmt.where(tbl.c.server == server)
        if model:
            stmt = stmt.where(tbl.c.model == model)
        stmt = stmt.group_by(bin_col, tbl.c.server, tbl.c.model).order_by(bin_col.asc())
        res = (await session.execute(stmt)).mappings().all()
        out = []
        for row in res:
            d = dict(row)
            hists = d.pop("ttft_hists", None) or []
            merged = merge_histograms([h for h in hists if h])
            d["ttft_hist"] = merged
            if sum(merged) > 0:
                d["ttft_p50_ms"] = percentile_from_hist(merged, 0.5)
                d["ttft_p90_ms"] = percentile_from_hist(merged, 0.9)
            out.append(_dict_to_ns(d))
        return out

    stmt = select(model_cls).where(model_cls.bucket_time >= since)
    if until is not None:
        stmt = stmt.where(model_cls.bucket_time < until)
    if server:
        stmt = stmt.where(model_cls.server == server)
    if model:
        stmt = stmt.where(model_cls.model == model)
    stmt = stmt.order_by(model_cls.bucket_time.asc())
    return list((await session.execute(stmt)).scalars().all())


_TIER_SLACK_S = 3600  # "6h"/"7d" windows end at now+1min; don't let that bump the tier


def _pick_tier(span_s: float, bin_seconds: Optional[int]) -> str:
    """Coarsest tier whose resolution still fits the requested bins.

    A 1h row cannot be split into 5-minute bins (it would land whole in one
    bin and inflate the rate), so the bin size caps the tier as well as the span.
    """
    if span_s <= 6 * 3600 + _TIER_SLACK_S or (bin_seconds is not None and bin_seconds < 3600):
        return "1m"
    if span_s <= 7 * 86400 + _TIER_SLACK_S or (bin_seconds is not None and bin_seconds < 86400):
        return "1h"
    return "1d"


async def _tier_watermark(session: AsyncSession, cls: Any) -> Optional[datetime]:
    """Latest bucket the rollup job has built for ``cls`` (None = never built)."""
    return (await session.execute(select(func.max(cls.bucket_time)))).scalar()


async def _tier_segments(
    session: AsyncSession,
    tier: str,
    since: datetime,
    until: Optional[datetime],
    cur_hour: datetime,
    cur_day: datetime,
    m1_cls: Any,
    h1_cls: Any,
    d1_cls: Optional[Any],
) -> list[tuple[Any, datetime, Optional[datetime]]]:
    """Split [since, until) into (tier, start, end) reads, coarse first.

    Each coarse tier is read only up to its watermark (the last bucket the
    rollup job built), and the finer tier fills the rest. That way a closed
    hour the job has not rolled up yet (or a rollup outage) still shows its
    1m data instead of reading as zero.
    """
    segments: list[tuple[Any, datetime, Optional[datetime]]] = []
    cursor = since
    plan: list[tuple[Any, timedelta, datetime]] = []
    if tier == "1d" and d1_cls is not None:
        plan.append((d1_cls, timedelta(days=1), cur_day))
    if tier in ("1d", "1h"):
        plan.append((h1_cls, timedelta(hours=1), cur_hour))
    for cls, step, closed_until in plan:
        wm = await _tier_watermark(session, cls)
        if wm is None:
            continue
        end = min(closed_until, wm + step)
        if until is not None:
            end = min(end, until)
        if cursor < end:
            segments.append((cls, cursor, end))
            cursor = end
    if until is None or cursor < until:
        segments.append((m1_cls, cursor, until))
    return segments


async def query_model_rows_for_range(
    session: AsyncSession,
    since: datetime,
    until: Optional[datetime] = None,
    server: Optional[str] = None,
    model: Optional[str] = None,
    now: Optional[datetime] = None,
    bin_seconds: Optional[int] = None,
    origin: Optional[datetime] = None,
) -> list[Any]:
    """Read model telemetry for [since, until) from the best tier + open in-memory minutes."""
    now_dt = now or _utcnow_naive()
    cur_hour = now_dt.replace(minute=0, second=0, microsecond=0)
    cur_day = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    span_s = max(0.0, ((until or now_dt) - since).total_seconds())

    tier = _pick_tier(span_s, bin_seconds)
    rows: list[Any] = []
    for cls, seg_start, seg_end in await _tier_segments(
        session, tier, since, until, cur_hour, cur_day,
        ModelTelemetryRollup, ModelTelemetry1h, ModelTelemetry1d,
    ):
        rows.extend(await _fetch_model_tier(
            session, cls, seg_start, seg_end, server, model,
            bin_seconds=bin_seconds, origin=origin,
        ))

    # Merge un-flushed in-memory open minutes without touching DB
    open_mins = get_live_stats().snapshot_open_minutes(server=server, model=model, since=since)
    for m in open_mins:
        bt = m["bucket_time"]
        if until is not None and bt >= until:
            continue
        rows.append(_dict_to_ns(m))

    rows.sort(key=lambda r: r.bucket_time)
    return rows


def _summarize_model_buckets(
    rows: list[Any],
    start_time: datetime,
    end_time: datetime,
    bucket_interval_s: int,
    total_seconds: float,
) -> tuple[dict, list[dict]]:
    if end_time <= start_time:
        end_time = start_time + timedelta(seconds=bucket_interval_s)

    binned: dict[int, list[Any]] = {}
    for r in rows:
        idx = int((r.bucket_time - start_time).total_seconds() // bucket_interval_s)
        if idx >= 0:
            binned.setdefault(idx, []).append(r)

    num_buckets = max(1, min(MAX_POINTS, int(math.ceil((end_time - start_time).total_seconds() / bucket_interval_s))))
    points = []

    for i in range(num_buckets):
        b_start = start_time + timedelta(seconds=i * bucket_interval_s)
        b_rows = binned.get(i, [])

        reqs = sum(int(r.requests or 0) for r in b_rows)
        errs = sum(int(r.errors or 0) for r in b_rows)
        prom_tok = sum(int(r.prompt_tokens or 0) for r in b_rows)
        comp_tok = sum(int(r.completion_tokens or 0) for r in b_rows)
        tot_tok = sum(int(r.total_tokens or 0) for r in b_rows)

        rps = round(reqs / bucket_interval_s, 3)
        tok_s = round(comp_tok / bucket_interval_s, 2)

        b_hist = merge_histograms([getattr(r, "ttft_hist", None) for r in b_rows])
        if sum(b_hist) > 0:
            p50 = percentile_from_hist(b_hist, 0.5)
            p90 = percentile_from_hist(b_hist, 0.9)
        else:
            ttft_w = sum(r.ttft_count for r in b_rows if r.ttft_p50_ms is not None and r.ttft_count > 0)
            p50 = round(sum(r.ttft_p50_ms * r.ttft_count for r in b_rows if r.ttft_p50_ms is not None and r.ttft_count > 0) / ttft_w, 1) if ttft_w > 0 else (
                round(statistics.mean([r.ttft_p50_ms for r in b_rows if r.ttft_p50_ms is not None]), 1) if any(r.ttft_p50_ms is not None for r in b_rows) else None
            )
            p90 = round(sum(r.ttft_p90_ms * r.ttft_count for r in b_rows if r.ttft_p90_ms is not None and r.ttft_count > 0) / ttft_w, 1) if ttft_w > 0 else (
                round(statistics.mean([r.ttft_p90_ms for r in b_rows if r.ttft_p90_ms is not None]), 1) if any(r.ttft_p90_ms is not None for r in b_rows) else None
            )

        itl_cnt = sum(int(r.itl_count or 0) for r in b_rows)
        itl = round(sum(float(r.itl_sum_ms or 0) for r in b_rows) / itl_cnt, 1) if itl_cnt > 0 else None

        sc = sum(int(r.server_scrape_count or 0) for r in b_rows)
        s_run = round(sum(float(r.server_running_sum or 0) for r in b_rows) / sc, 2) if sc > 0 else None
        s_wait = round(sum(float(r.server_waiting_sum or 0) for r in b_rows) / sc, 2) if sc > 0 else None
        kv = round(sum(float(r.kv_cache_pct_sum or 0) for r in b_rows) / sc, 2) if sc > 0 else None
        pfx_c = sum(int(r.prefix_hit_count or 0) for r in b_rows)
        pfx = round(sum(float(r.prefix_hit_pct_sum or 0) for r in b_rows) / pfx_c, 2) if pfx_c > 0 else None
        spec_c = sum(int(r.spec_accept_count or 0) for r in b_rows)
        spec = round(sum(float(r.spec_accept_pct_sum or 0) for r in b_rows) / spec_c, 2) if spec_c > 0 else None

        samp = sum(int(r.samples_count or 0) for r in b_rows)
        wait_avg = round(sum(int(r.waiting_sum or 0) for r in b_rows) / samp, 2) if samp > 0 else 0
        gen_avg = round(sum(int(r.generating_sum or 0) for r in b_rows) / samp, 2) if samp > 0 else 0

        points.append({
            "timestamp": b_start.isoformat() + "Z",
            "requests": reqs,
            "errors": errs,
            "prompt_tokens": prom_tok,
            "completion_tokens": comp_tok,
            "tokens": tot_tok,
            "rps": rps,
            "tok_s": tok_s,
            "ttft_p50_ms": p50,
            "ttft_p90_ms": p90,
            "itl_ms": itl,
            "server_running": s_run,
            "server_waiting": s_wait,
            "kv_cache_pct": kv,
            "eff_prefix_hit_pct": pfx,
            "eff_spec_accept_pct": spec,
            "waiting": wait_avg,
            "generating": gen_avg,
        })

    tot_reqs = sum(int(r.requests or 0) for r in rows)
    tot_errs = sum(int(r.errors or 0) for r in rows)
    err_rate = round((tot_errs / tot_reqs) * 100, 2) if tot_reqs > 0 else 0.0
    tot_tokens = sum(int(r.total_tokens or 0) for r in rows)
    tot_comp_tokens = sum(int(r.completion_tokens or 0) for r in rows)

    avg_rps = round(tot_reqs / total_seconds, 3) if total_seconds > 0 else 0.0
    peak_rps = round(max((p["rps"] for p in points), default=0.0), 3)

    tot_dec_sum = sum(float(r.decode_tps_sum or 0) for r in rows)
    tot_dec_n = sum(int(r.decode_n or 0) for r in rows)
    tok_s_decode = round(tot_dec_sum / tot_dec_n, 2) if tot_dec_n > 0 else None
    tok_s_throughput = round(tot_comp_tokens / total_seconds, 2) if total_seconds > 0 else 0.0

    all_hist = merge_histograms([getattr(r, "ttft_hist", None) for r in rows])
    if sum(all_hist) > 0:
        ttft_p50_ms = percentile_from_hist(all_hist, 0.5)
        ttft_p90_ms = percentile_from_hist(all_hist, 0.9)
    else:
        all_ttft_w = sum(r.ttft_count for r in rows if r.ttft_p50_ms is not None and r.ttft_count > 0)
        ttft_p50_ms = round(sum(r.ttft_p50_ms * r.ttft_count for r in rows if r.ttft_p50_ms is not None and r.ttft_count > 0) / all_ttft_w, 1) if all_ttft_w > 0 else (
            round(statistics.mean([r.ttft_p50_ms for r in rows if r.ttft_p50_ms is not None]), 1) if any(r.ttft_p50_ms is not None for r in rows) else None
        )
        ttft_p90_ms = round(sum(r.ttft_p90_ms * r.ttft_count for r in rows if r.ttft_p90_ms is not None and r.ttft_count > 0) / all_ttft_w, 1) if all_ttft_w > 0 else (
            round(statistics.mean([r.ttft_p90_ms for r in rows if r.ttft_p90_ms is not None]), 1) if any(r.ttft_p90_ms is not None for r in rows) else None
        )

    all_itl_cnt = sum(int(r.itl_count or 0) for r in rows)
    itl_ms = round(sum(float(r.itl_sum_ms or 0) for r in rows) / all_itl_cnt, 1) if all_itl_cnt > 0 else None

    all_sc = sum(int(r.server_scrape_count or 0) for r in rows)
    server_rps = round(sum(float(r.server_rps_sum or 0) for r in rows) / all_sc, 2) if all_sc > 0 else None
    server_tok_s = round(sum(float(r.server_tok_s_sum or 0) for r in rows) / all_sc, 2) if all_sc > 0 else None
    server_running_avg = round(sum(float(r.server_running_sum or 0) for r in rows) / all_sc, 2) if all_sc > 0 else None
    server_waiting_avg = round(sum(float(r.server_waiting_sum or 0) for r in rows) / all_sc, 2) if all_sc > 0 else None
    kv_cache_pct_avg = round(sum(float(r.kv_cache_pct_sum or 0) for r in rows) / all_sc, 2) if all_sc > 0 else None
    pfx_avg_c = sum(int(r.prefix_hit_count or 0) for r in rows)
    prefix_hit_avg = round(sum(float(r.prefix_hit_pct_sum or 0) for r in rows) / pfx_avg_c, 2) if pfx_avg_c > 0 else None
    spec_avg_c = sum(int(r.spec_accept_count or 0) for r in rows)
    spec_accept_avg = round(sum(float(r.spec_accept_pct_sum or 0) for r in rows) / spec_avg_c, 2) if spec_avg_c > 0 else None

    summary = {
        "avg_rps": avg_rps,
        "peak_rps": peak_rps,
        "total_requests": tot_reqs,
        "errors": tot_errs,
        "error_rate_pct": err_rate,
        "tok_s_decode": tok_s_decode,
        "tok_s_throughput": tok_s_throughput,
        "total_tokens": tot_tokens,
        "ttft_p50_ms": ttft_p50_ms,
        "ttft_p90_ms": ttft_p90_ms,
        "itl_ms": itl_ms,
        "server_rps": server_rps,
        "server_tok_s": server_tok_s,
        "server_running_avg": server_running_avg,
        "server_waiting_avg": server_waiting_avg,
        "kv_cache_pct_avg": kv_cache_pct_avg,
        "eff_prefix_hit_pct_avg": prefix_hit_avg,
        "eff_spec_accept_pct_avg": spec_accept_avg,
    }
    return summary, points


async def query_model_history(
    session: AsyncSession,
    timeframe: str,
    server: Optional[str] = None,
    model: Optional[str] = None,
    now: Optional[datetime] = None,
    configured_servers: Optional[list[dict]] = None,
    server_notes: Optional[dict[str, dict]] = None,
) -> dict:
    """Tiered query planner for /admin/observability/history."""
    duration, bucket_interval_s, tier = TIMEFRAME_CONFIGS.get(timeframe, TIMEFRAME_CONFIGS["1h"])
    now_dt = now or _utcnow_naive()
    now_min = now_dt.replace(second=0, microsecond=0)
    if tier == "1d":
        end_time = now_min.replace(hour=0, minute=0) + timedelta(days=1)
        start_time = end_time - duration
    elif tier == "1h":
        end_time = now_min.replace(minute=0) + timedelta(hours=1)
        start_time = end_time - duration
    else:
        start_time = now_min - duration
        end_time = now_min + (timedelta(minutes=1) if timeframe == "1m" else timedelta(0))

    total_seconds = max(float(bucket_interval_s), duration.total_seconds())
    rows = await query_model_rows_for_range(
        session,
        since=start_time,
        until=now_min + timedelta(minutes=1),
        server=server,
        model=model,
        now=now_dt,
        bin_seconds=bucket_interval_s,
        origin=start_time,
    )

    by_model: dict[tuple[str, str, str], list[Any]] = {}
    for r in rows:
        key = (r.server, r.server_type, r.model)
        by_model.setdefault(key, []).append(r)

    for srv in configured_servers or []:
        s_name = srv.get("name")
        s_type = srv.get("server_type") or srv.get("kind", "unknown")
        for mdl in srv.get("models", []):
            if (server is None or server == s_name) and (model is None or model == mdl):
                by_model.setdefault((s_name, s_type, mdl), [])

    notes_map = server_notes or {}
    result_models = []
    for (s_name, s_type, mdl), m_rows in sorted(by_model.items()):
        summary, series = _summarize_model_buckets(
            m_rows,
            start_time=start_time,
            end_time=end_time if end_time > start_time else start_time + timedelta(seconds=bucket_interval_s),
            bucket_interval_s=bucket_interval_s,
            total_seconds=total_seconds,
        )
        result_models.append({
            "server": s_name,
            "server_type": s_type,
            "model": mdl,
            "summary": summary,
            "series": series,
            "metric_notes": notes_map.get(s_name, {}),
            **summary,
        })

    return {
        "timeframe": timeframe,
        "tier": tier,
        "start_time": start_time.isoformat() + "Z",
        "end_time": now_dt.isoformat() + "Z",
        "bucket_interval_s": bucket_interval_s,
        "models": result_models,
    }


async def query_gpu_history(
    session: AsyncSession,
    timeframe: str,
    host: Optional[str] = None,
    gpu_index: Optional[int] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Tiered query planner for GPU & Node historical metrics."""
    duration, bucket_interval_s, tier = TIMEFRAME_CONFIGS.get(timeframe, TIMEFRAME_CONFIGS["1h"])
    if tier == "1d":
        bucket_interval_s = 3600 * 4  # 30d -> 180 points (<=300) from 1h table
    now_dt = now or _utcnow_naive()
    now_min = now_dt.replace(second=0, microsecond=0)
    cur_hour = now_dt.replace(minute=0, second=0, microsecond=0)
    if duration.total_seconds() > 6 * 3600:
        end_time = cur_hour + timedelta(hours=1)
        start_time = end_time - duration
    else:
        start_time = now_min - duration
        end_time = now_min + (timedelta(minutes=1) if timeframe == "1m" else timedelta(0))

    async def _fetch_gpu(model_cls, since, until):
        stmt = select(model_cls).where(model_cls.bucket_time >= since)
        if until is not None:
            stmt = stmt.where(model_cls.bucket_time < until)
        if host:
            stmt = stmt.where(model_cls.host == host)
        if gpu_index is not None:
            stmt = stmt.where(model_cls.gpu_index == gpu_index)
        return list((await session.execute(stmt.order_by(model_cls.bucket_time.asc()))).scalars().all())

    async def _fetch_node(model_cls, since, until):
        stmt = select(model_cls).where(model_cls.bucket_time >= since)
        if until is not None:
            stmt = stmt.where(model_cls.bucket_time < until)
        if host:
            stmt = stmt.where(model_cls.host == host)
        return list((await session.execute(stmt.order_by(model_cls.bucket_time.asc()))).scalars().all())

    span_s = duration.total_seconds()
    if span_s <= 6 * 3600:
        gpu_rows = await _fetch_gpu(GpuMetrics1m, start_time, end_time + timedelta(minutes=1))
        node_rows = await _fetch_node(NodeMetrics1m, start_time, end_time + timedelta(minutes=1))
        used_tier = "1m"
    else:
        tail_end = end_time + timedelta(minutes=1)
        cur_day = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        gpu_rows = []
        for cls, a, b in await _tier_segments(
            session, "1h", start_time, tail_end, cur_hour, cur_day,
            GpuMetrics1m, GpuMetrics1h, None,
        ):
            gpu_rows.extend(await _fetch_gpu(cls, a, b))
        node_rows = []
        for cls, a, b in await _tier_segments(
            session, "1h", start_time, tail_end, cur_hour, cur_day,
            NodeMetrics1m, NodeMetrics1h, None,
        ):
            node_rows.extend(await _fetch_node(cls, a, b))
        used_tier = "1h"

    open_gpus, open_nodes = get_hardware_stats().snapshot_open_hw(host=host, gpu_index=gpu_index, since=start_time)
    for g in open_gpus:
        gpu_rows.append(_dict_to_ns(g))
    for n in open_nodes:
        node_rows.append(_dict_to_ns(n))

    num_buckets = max(1, min(MAX_POINTS, int(math.ceil(max(bucket_interval_s, (end_time - start_time).total_seconds()) / bucket_interval_s))))

    gpu_by_key: dict[tuple[str, int], list[Any]] = {}
    for r in gpu_rows:
        gpu_by_key.setdefault((r.host, int(r.gpu_index)), []).append(r)

    gpus_out = []
    for (g_host, g_idx), rows in sorted(gpu_by_key.items()):
        binned: dict[int, list[Any]] = {}
        for r in rows:
            idx = int((r.bucket_time - start_time).total_seconds() // bucket_interval_s)
            if 0 <= idx < num_buckets:
                binned.setdefault(idx, []).append(r)
        series = []
        for i in range(num_buckets):
            b_start = start_time + timedelta(seconds=i * bucket_interval_s)
            b_rows = binned.get(i, [])
            if not b_rows:
                series.append({"timestamp": b_start.isoformat() + "Z", "sample_count": 0})
                continue
            agg = _aggregate_gpu_rows(b_rows, lambda _dt, bs=b_start: bs)[0]
            agg.pop("bucket_time", None)
            agg.pop("host", None)
            agg.pop("gpu_index", None)
            agg.pop("uuid", None)
            agg["timestamp"] = b_start.isoformat() + "Z"
            series.append(agg)
        uuid = next((r.uuid for r in rows if getattr(r, "uuid", None)), None)
        gpus_out.append({"host": g_host, "gpu_index": g_idx, "uuid": uuid, "series": series})

    node_by_host: dict[str, list[Any]] = {}
    for r in node_rows:
        node_by_host.setdefault(r.host, []).append(r)

    nodes_out = []
    for n_host, rows in sorted(node_by_host.items()):
        binned = {}
        for r in rows:
            idx = int((r.bucket_time - start_time).total_seconds() // bucket_interval_s)
            if 0 <= idx < num_buckets:
                binned.setdefault(idx, []).append(r)
        series = []
        for i in range(num_buckets):
            b_start = start_time + timedelta(seconds=i * bucket_interval_s)
            b_rows = binned.get(i, [])
            if not b_rows:
                series.append({"timestamp": b_start.isoformat() + "Z", "sample_count": 0})
                continue
            agg = _aggregate_node_rows(b_rows, lambda _dt, bs=b_start: bs)[0]
            agg.pop("bucket_time", None)
            agg.pop("host", None)
            agg["timestamp"] = b_start.isoformat() + "Z"
            series.append(agg)
        nodes_out.append({"host": n_host, "series": series})

    return {
        "timeframe": timeframe,
        "tier": used_tier,
        "start_time": start_time.isoformat() + "Z",
        "end_time": now_dt.isoformat() + "Z",
        "bucket_interval_s": bucket_interval_s,
        "gpus": gpus_out,
        "nodes": nodes_out,
    }
