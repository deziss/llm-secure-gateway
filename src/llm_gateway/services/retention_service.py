"""Retention cleanup service (governance & tiered observability).

Single owner of database retention across all gateway and observability tables:

* RETENTION_DAYS_AUDIT         -- AuditLog rows (0 = keep forever, default 0).
* RETENTION_DAYS_TRACES        -- AgentRun / AgentStep rows (default 90 days).
* RETENTION_DAYS_SPEND_METRICS -- SpendRecord rows (0 = keep forever, default 0).
* OBS_RETENTION_1M_DAYS        -- model_telemetry_rollups (default 7 days).
* OBS_RETENTION_1H_DAYS        -- model_telemetry_1h, gpu_metrics_1h, node_metrics_1h (default 90 days).
* OBS_RETENTION_1D_DAYS        -- model_telemetry_1d (default 400 days).
* OBS_RETENTION_GPU_1M_DAYS    -- gpu_metrics_1m, node_metrics_1m (default 3 days).
* OBS_RETENTION_INCIDENTS_DAYS -- non-firing alert_incidents (default 90 days).

Deletes happen in batches of 5000 ids at a time (SELECT ids ... LIMIT 5000 ->
DELETE ... WHERE id IN (...)), keeping transactions small and portable across
SQLite and PostgreSQL.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import config
from ..models import (
    AgentRun,
    AgentStep,
    AlertIncident,
    AuditLog,
    ContextBlob,
    ContextEvent,
    ContextSession,
    GpuMetrics1h,
    GpuMetrics1m,
    ModelTelemetry1d,
    ModelTelemetry1h,
    ModelTelemetryRollup,
    NodeMetrics1h,
    NodeMetrics1m,
    SpendRecord,
)

logger = logging.getLogger(__name__)

BATCH_SIZE = 5000


def _utcnow_naive() -> datetime:
    """Naive UTC now, matching the _utcnow convention used by the models."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _days(name: str) -> int:
    try:
        return max(0, int(getattr(config, name, 0) or 0))
    except (TypeError, ValueError):
        return 0


def validate_retention_ordering() -> None:
    """Ensure 1m/1h/1d retention windows exceed rollup build lags.

    1h rollups aggregate closed hours (up to 1h lag, require >= 1 day of 1m).
    1d rollups aggregate closed days (up to 1d lag, require >= 2 days of 1h).
    0 means keep forever (never pruned), so it always satisfies the lag rule.
    """
    d_1m = _days("OBS_RETENTION_1M_DAYS")
    d_1h = _days("OBS_RETENTION_1H_DAYS")
    d_1d = _days("OBS_RETENTION_1D_DAYS")
    if 0 < d_1m < 1:
        raise ValueError(
            f"OBS_RETENTION_1M_DAYS={d_1m} must be >= 1 so 1h rollups can build before 1m rows are pruned"
        )
    if 0 < d_1h < 2:
        raise ValueError(
            f"OBS_RETENTION_1H_DAYS={d_1h} must be >= 2 so 1d rollups can build before 1h rows are pruned"
        )
    if d_1d > 0 and d_1h > 0 and d_1d < d_1h:
        raise ValueError(
            f"OBS_RETENTION_1D_DAYS={d_1d} must be >= OBS_RETENTION_1H_DAYS={d_1h}"
        )


async def _delete_older_than(
    session: AsyncSession,
    model: Any,
    ts_col: Any,
    cutoff: datetime,
    batch_size: int = BATCH_SIZE,
    extra_where: Any = None,
) -> int:
    """Delete rows with ts_col < cutoff in id batches. Returns rows deleted."""
    pk = list(model.__table__.primary_key.columns)[0]
    deleted = 0
    while True:
        stmt = select(pk).where(ts_col < cutoff)
        if extra_where is not None:
            stmt = stmt.where(extra_where)
        result = await session.execute(stmt.limit(batch_size))
        ids = [row[0] for row in result.all()]
        if not ids:
            break
        del_result = await session.execute(delete(model).where(pk.in_(ids)))
        deleted += int(del_result.rowcount or 0)
        await session.commit()
        if len(ids) < batch_size:
            break
    return deleted


def _table_targets() -> list[tuple[str, Any, Any, int, Any]]:
    """(name, model, timestamp column, retention days, extra_where) for configured tables."""
    targets: list[tuple[str, Any, Any, int, Any]] = []

    audit_days = _days("RETENTION_DAYS_AUDIT")
    if audit_days > 0:
        targets.append(("audit_log", AuditLog, AuditLog.timestamp, audit_days, None))

    trace_days = _days("RETENTION_DAYS_TRACES")
    if trace_days > 0:
        targets.append(("agent_run", AgentRun, AgentRun.last_ts, trace_days, None))
        targets.append(("agent_step", AgentStep, AgentStep.ts, trace_days, None))

    spend_days = _days("RETENTION_DAYS_SPEND_METRICS")
    if spend_days > 0:
        targets.append(("spend_record", SpendRecord, SpendRecord.created_at, spend_days, None))

    obs_1m_days = _days("OBS_RETENTION_1M_DAYS")
    if obs_1m_days > 0:
        targets.append(("model_telemetry_rollup", ModelTelemetryRollup,
                        ModelTelemetryRollup.bucket_time, obs_1m_days, None))

    obs_1h_days = _days("OBS_RETENTION_1H_DAYS")
    if obs_1h_days > 0:
        targets.append(("model_telemetry_1h", ModelTelemetry1h,
                        ModelTelemetry1h.bucket_time, obs_1h_days, None))
        targets.append(("gpu_metrics_1h", GpuMetrics1h,
                        GpuMetrics1h.bucket_time, obs_1h_days, None))
        targets.append(("node_metrics_1h", NodeMetrics1h,
                        NodeMetrics1h.bucket_time, obs_1h_days, None))

    obs_1d_days = _days("OBS_RETENTION_1D_DAYS")
    if obs_1d_days > 0:
        targets.append(("model_telemetry_1d", ModelTelemetry1d,
                        ModelTelemetry1d.bucket_time, obs_1d_days, None))

    gpu_1m_days = _days("OBS_RETENTION_GPU_1M_DAYS")
    if gpu_1m_days > 0:
        targets.append(("gpu_metrics_1m", GpuMetrics1m,
                        GpuMetrics1m.bucket_time, gpu_1m_days, None))
        targets.append(("node_metrics_1m", NodeMetrics1m,
                        NodeMetrics1m.bucket_time, gpu_1m_days, None))

    inc_days = _days("OBS_RETENTION_INCIDENTS_DAYS")
    if inc_days > 0:
        targets.append((
            "alert_incidents",
            AlertIncident,
            func.coalesce(AlertIncident.resolved_at, AlertIncident.started_at),
            inc_days,
            AlertIncident.state != "firing",
        ))

    ctx_days = _days("CONTEXT_RETENTION_DAYS")
    if ctx_days > 0:
        targets.append(("context_events", ContextEvent, ContextEvent.created_at, ctx_days, None))
        targets.append(("context_blobs", ContextBlob, ContextBlob.created_at, ctx_days, None))
        targets.append(("context_sessions", ContextSession, ContextSession.updated_at, ctx_days, None))

    return targets


async def run_retention_cleanup(
    session_factory: Optional[Callable[[], AsyncSession]] = None,
    *,
    session: Optional[AsyncSession] = None,
) -> dict[str, int]:
    """Delete rows older than the configured retention windows."""
    now = _utcnow_naive()
    counts: dict[str, int] = {}
    try:
        if session is not None:
            counts = await _cleanup_with_session(session, now)
        else:
            factory = session_factory
            if factory is None:
                from ..database import get_session_context

                factory = get_session_context
            async with factory() as sess:
                counts = await _cleanup_with_session(sess, now)
    finally:
        _emit_audit(counts)
    return counts


async def _cleanup_with_session(session: AsyncSession, now: datetime) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name, model, ts_col, days, extra_where in _table_targets():
        cutoff = now - timedelta(days=days)
        try:
            counts[name] = await _delete_older_than(
                session, model, ts_col, cutoff, extra_where=extra_where
            )
        except Exception:  # one bad table shouldn't stop the others
            try:
                await session.rollback()
            except Exception:
                pass
            logger.exception("retention: cleanup failed for %s", name)
            counts[name] = 0
    # MCP OAuth (2.6.0): one-time values and refresh tokens a day past expiry
    # (kept that long so a replayed code / rotated token is still recognised).
    # Always on; reported only when something was deleted.
    try:
        from ..mcp.models import McpOAuthRefreshToken, McpOAuthTransient

        cutoff = now - timedelta(days=1)
        for name, model in (("mcp_oauth_transients", McpOAuthTransient),
                            ("mcp_oauth_refresh_tokens", McpOAuthRefreshToken)):
            n = await _delete_older_than(session, model, model.expires_at, cutoff)
            if n:
                counts[name] = n
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        logger.exception("retention: MCP OAuth cleanup failed")
    return counts


def _emit_audit(counts: dict[str, int]) -> None:
    """Log + governance audit event. Must never raise."""
    total = sum(counts.values())
    logger.info("retention cleanup: %d rows deleted (%s)", total, counts)
    if total == 0:
        return
    try:
        from ..audit import get_audit_logger

        get_audit_logger().log(
            "retention_cleanup",
            "system",
            "retention_cleanup",
            "allow",
            metadata={"deleted": counts, "total": total},
        )
    except Exception:  # pragma: no cover - audit must never break cleanup
        logger.debug("retention: audit emit failed", exc_info=True)


async def retention_loop() -> None:
    """Periodic retention cleanup task (started from the app lifespan)."""
    try:
        validate_retention_ordering()
    except ValueError as exc:
        # Misordered windows would prune a tier before the next one is built
        # from it. Log loudly but keep running: dying here would stop every
        # other table (audit, traces, spend) from ever being pruned again.
        logger.error("retention: %s; tiered pruning may drop data before it is rolled up", exc)
    interval = max(3600, int(getattr(config, "RETENTION_INTERVAL_SECONDS", 21600)))
    logger.info(
        "retention loop started (interval=%ss, audit=%sd, traces=%sd, spend=%sd, "
        "obs_1m=%sd, obs_1h=%sd, obs_1d=%sd, gpu_1m=%sd, incidents=%sd)",
        interval,
        _days("RETENTION_DAYS_AUDIT"),
        _days("RETENTION_DAYS_TRACES"),
        _days("RETENTION_DAYS_SPEND_METRICS"),
        _days("OBS_RETENTION_1M_DAYS"),
        _days("OBS_RETENTION_1H_DAYS"),
        _days("OBS_RETENTION_1D_DAYS"),
        _days("OBS_RETENTION_GPU_1M_DAYS"),
        _days("OBS_RETENTION_INCIDENTS_DAYS"),
    )
    while True:
        try:
            await retention_tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("retention: cleanup run failed")
        await asyncio.sleep(interval)


async def retention_tick() -> bool:
    """One retention iteration. Runs cleanup only on the cluster leader.

    Followers return False without touching the database, so N replicas do not
    run the same deletes concurrently. Returns True when cleanup ran.
    """
    from ..observability import leader

    if not await leader.try_acquire_leader():
        logger.debug("retention: not leader, skipping cleanup")
        return False
    await run_retention_cleanup()
    return True
