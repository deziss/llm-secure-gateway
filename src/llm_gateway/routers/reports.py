"""Read-only operational reports: per-server, per-model, GPU and memory rollups + PDF.

Everything here is an aggregate over stored rollup tables -- ``model_telemetry_rollups``
for traffic, ``gpu_metrics_1m``/``gpu_metrics_1h`` for GPUs, ``node_metrics_1m``/
``node_metrics_1h`` for hosts, ``model_server`` for topology and ``spend_records`` for
cost -- plus one optional internal LLM call that writes the PDF narrative. Nothing is
written to the database and no report fails because a table is empty, a schema is
missing or a backend is dead: each section degrades to an empty list / nulls.

Documented assumptions
----------------------
* ``spend_records`` has no server column, so cost is summed exactly **per model** over
  the window and then apportioned to a ``(server, model)`` row by that row's share of
  the model's ``total_tokens`` in the same window. That is exact whenever a model is
  served by a single server, and a token-share approximation otherwise. A server's cost
  is the sum of its model rows'; the summary cost is the exact SpendRecord sum. No
  spend rows means ``null``, never ``0``.
* ``node_metrics_*`` stores memory *percentages* only and no host memory total exists
  anywhere in this database, so ``node_mem_used`` / ``node_mem_total`` are null
  ``{mib, gib, label}`` objects rather than invented totals. GPU memory is real:
  ``mem_used_mib_avg`` / ``mem_total_mib``, which are MiB by definition.
* ``p90_ttft_ms`` per row is the ``ttft_count``-weighted mean of the stored per-bucket
  p90s: an approximation of the true windowed percentile, the same trade-off the
  dashboard makes when no merged histogram is available.
* Averages over rollups are always weighted (``sample_count`` / ``ttft_count`` /
  ``requests``) -- never a naive mean of means.
* An unknown ``range`` falls back to ``24h`` instead of erroring, like the dashboard.
* ``model_server`` has no ``enabled`` column, so "configured servers" is every row.
"""
import base64
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_session, get_read_session
from ..observability.internal_llm import record_internal_llm_call, parse_json_dict
from ..models import (
    GpuMetrics1h,
    GpuMetrics1m,
    ModelServer,
    ModelTelemetryRollup,
    NodeMetrics1h,
    NodeMetrics1m,
    SpendRecord,
)
from ..services.report_pdf import Table, render_report_pdf
from .admin import require_manager
from .dashboard import _CACHE_CTRL, _cache_headers

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/reports", tags=["admin-reports"])

# range -> (window hours, hardware rollup tier). Telemetry always comes from
# model_telemetry_rollups, whatever the range is.
RANGES: Dict[str, Tuple[int, str]] = {
    "1h": (1, "1m"), "24h": (24, "1m"), "7d": (168, "1h"), "30d": (720, "1h"),
}
DEFAULT_RANGE = "24h"
GPU_MODELS = {"1m": GpuMetrics1m, "1h": GpuMetrics1h}
NODE_MODELS = {"1m": NodeMetrics1m, "1h": NodeMetrics1h}

MAX_GENERATORS = 200
MAX_REPORT_ROWS = 400          # per table; keeps a hand-written PDF bounded
LLM_TIMEOUT = 45.0
LLM_MAX_TOKENS = 500
MISSING = "—"
FILENAME_FALLBACK = "llm-gateway-report"

_WARNED: set = set()


def _now() -> datetime:
    """Naive UTC: the convention every rollup bucket in this repo uses."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class BadRange(ValueError):
    """Invalid custom range; the routes turn this into HTTP 400."""


def parse_custom_range(start: Optional[str], end: Optional[str],
                       now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    """Parse `range=custom` bounds as naive UTC.

    Accepts ``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM[:SS]`` (the T separator may be a
    space, and a trailing ``Z`` is tolerated). A date-only *end* means end-of-day;
    an end at or after *now* is clamped to *now*. The span must be between 60
    seconds and 366 days -- anything else raises BadRange with a user-readable
    message, since custom bounds come straight from form inputs.
    """
    if not start or not end:
        raise BadRange("custom range needs both start and end")
    now = now or _now()

    def _parse(raw: str, end_of_day: bool) -> datetime:
        value = raw.strip().replace(" ", "T").rstrip("Z")
        dt: Optional[datetime] = None
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            raise BadRange(f"invalid date {raw!r}; use YYYY-MM-DD or YYYY-MM-DDTHH:MM")
        if end_of_day and len(value) == 10:
            dt = dt + timedelta(days=1) - timedelta(seconds=1)
        return dt

    since = _parse(start, end_of_day=False)
    until = _parse(end, end_of_day=True)
    if until > now:
        until = now
    span = (until - since).total_seconds()
    if span < 60:
        raise BadRange("custom range must span at least 60 seconds")
    if span > 366 * 86400:
        raise BadRange("custom range must span at most 366 days")
    return since, until


def _range_label(since: datetime, until: datetime) -> str:
    return f"{since:%Y-%m-%d %H:%M} -> {until:%Y-%m-%d %H:%M} UTC"


def _finite(value: Any, ndigits: int = 2) -> Optional[float]:
    """Round for JSON; None / non-finite become null so the payload stays strict JSON."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return round(num, ndigits)


def _ratio(numer: Any, denom: Any, ndigits: int = 4) -> Optional[float]:
    try:
        if not denom:
            return None
        return _finite(float(numer or 0) / float(denom), ndigits)
    except (TypeError, ValueError):
        return None


def _mem(mib: Any) -> Dict[str, Any]:
    """Memory as {mib, gib, label}: GiB with 2 decimals at >=1024 MiB, else MiB."""
    value = _finite(mib, 1)
    if value is None:
        return {"mib": None, "gib": None, "label": MISSING}
    gib = round(value / 1024.0, 2)
    label = f"{gib:.2f} GiB" if value >= 1024 else f"{value:.0f} MiB"
    return {"mib": value, "gib": gib, "label": label}


def _no_mem() -> Dict[str, Any]:
    return _mem(None)


def _weighted(pairs: Sequence[Tuple[Any, Any]]) -> Optional[float]:
    """sample_count-weighted mean of (value, weight); null when nothing is weighable."""
    num = den = 0.0
    for value, weight in pairs:
        if value is None or not weight:
            continue
        try:
            num += float(value) * float(weight)
            den += float(weight)
        except (TypeError, ValueError):
            continue
    return _finite(num / den, 2) if den else None


async def _rows(session: AsyncSession, statement, section: str, scalars: bool = False) -> list:
    """Run one read-only query; degrade to [] when a table or schema is absent.

    A fresh install (or a database predating the rollup migrations) must still get a
    complete report envelope, so any failure logs once per section, rolls the
    transaction back and yields no rows -- mirroring dashboard._rollup_rows.
    """
    try:
        result = await session.execute(statement)
        return list(result.scalars().all() if scalars else result.all())
    except Exception:
        if section not in _WARNED:
            _WARNED.add(section)
            logger.warning(
                "reports: %s query failed; that section will be empty. If this database "
                "predates the rollup migrations, run the migration job "
                "(scripts/migrate.py / `alembic upgrade head`).", section, exc_info=True,
            )
        try:
            await session.rollback()
        except Exception:
            pass
        return []


# ── data assembly ─────────────────────────────────────────────────────────
async def _telemetry_rows(session: AsyncSession, since: datetime, until: datetime) -> list:
    stmt = select(ModelTelemetryRollup).where(
        ModelTelemetryRollup.bucket_time >= since,
        ModelTelemetryRollup.bucket_time < until,
    )
    return await _rows(session, stmt, "model_telemetry_rollups", scalars=True)


async def _gpu_rows(session: AsyncSession, tier: str, since: datetime,
                    until: datetime) -> list:
    model = GPU_MODELS[tier]
    stmt = select(model).where(model.bucket_time >= since, model.bucket_time < until)
    return await _rows(session, stmt, f"gpu_metrics_{tier}", scalars=True)


async def _node_rows(session: AsyncSession, tier: str, since: datetime,
                     until: datetime) -> list:
    model = NODE_MODELS[tier]
    stmt = select(model).where(model.bucket_time >= since, model.bucket_time < until)
    return await _rows(session, stmt, f"node_metrics_{tier}", scalars=True)


async def _server_rows(session: AsyncSession) -> list:
    return await _rows(session, select(ModelServer), "model_server", scalars=True)


async def _spend_by_model(session: AsyncSession, since: datetime,
                          until: datetime) -> Dict[str, float]:
    """Exact SUM(cost_usd) per model over the window (SpendRecord has no server column)."""
    stmt = (
        select(SpendRecord.model, func.sum(SpendRecord.cost_usd))
        .where(SpendRecord.created_at >= since, SpendRecord.created_at < until)
        .group_by(SpendRecord.model)
    )
    out: Dict[str, float] = {}
    for model_name, total in await _rows(session, stmt, "spend_records"):
        value = _finite(total, 6)
        if model_name and value is not None:
            out[model_name] = value
    return out


def _telemetry_models(telemetry: list) -> List[Dict[str, Any]]:
    """One row per (server, model), with sums folded into rates and averages."""
    grouped: Dict[tuple, Dict[str, Any]] = {}
    for row in telemetry:
        key = (row.server or "unknown", row.model or "unknown")
        acc = grouped.setdefault(key, {
            "requests": 0, "errors": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "ttft_sum_ms": 0.0, "ttft_count": 0,
            "duration_sum_ms": 0.0, "decode_tps_sum": 0.0, "decode_n": 0,
            "p90_num": 0.0, "p90_den": 0.0,
        })
        acc["requests"] += int(row.requests or 0)
        acc["errors"] += int(row.errors or 0)
        acc["prompt_tokens"] += int(row.prompt_tokens or 0)
        acc["completion_tokens"] += int(row.completion_tokens or 0)
        acc["total_tokens"] += int(row.total_tokens or 0)
        acc["ttft_sum_ms"] += float(row.ttft_sum_ms or 0)
        acc["ttft_count"] += int(row.ttft_count or 0)
        acc["duration_sum_ms"] += float(row.duration_sum_ms or 0)
        acc["decode_tps_sum"] += float(row.decode_tps_sum or 0)
        acc["decode_n"] += int(row.decode_n or 0)
        if row.ttft_p90_ms is not None and row.ttft_count:
            acc["p90_num"] += float(row.ttft_p90_ms) * int(row.ttft_count)
            acc["p90_den"] += int(row.ttft_count)

    out: List[Dict[str, Any]] = []
    for (server, model), acc in grouped.items():
        requests = acc["requests"]
        out.append({
            "server": server,
            "model": model,
            "requests": requests,
            "errors": acc["errors"],
            "error_rate": _ratio(acc["errors"], requests),
            "prompt_tokens": acc["prompt_tokens"],
            "completion_tokens": acc["completion_tokens"],
            "total_tokens": acc["total_tokens"],
            "cost_usd": None,
            "avg_ttft_ms": _ratio(acc["ttft_sum_ms"], acc["ttft_count"], 1),
            "p90_ttft_ms": _ratio(acc["p90_num"], acc["p90_den"], 1),
            "avg_duration_ms": _ratio(acc["duration_sum_ms"], requests, 1),
            "decode_tps": _ratio(acc["decode_tps_sum"], acc["decode_n"], 2),
            "_ttft_sum_ms": acc["ttft_sum_ms"],
            "_ttft_count": acc["ttft_count"],
            "_duration_sum_ms": acc["duration_sum_ms"],
        })
    out.sort(key=lambda r: (-r["requests"], r["server"], r["model"]))
    return out


def _apportion_costs(models: List[Dict[str, Any]], spend: Dict[str, float]) -> None:
    """Give each (server, model) row its share of that model's exact windowed cost."""
    per_model: Dict[str, List[Dict[str, Any]]] = {}
    for row in models:
        per_model.setdefault(row["model"], []).append(row)
    for model_name, rows in per_model.items():
        cost = spend.get(model_name)
        total_tokens = sum(r["total_tokens"] for r in rows)
        if cost is None or total_tokens <= 0:
            continue
        for row in rows:
            row["cost_usd"] = _finite(cost * row["total_tokens"] / total_tokens, 6)


def _gpus(rows: list) -> List[Dict[str, Any]]:
    grouped: Dict[tuple, Dict[str, Any]] = {}
    for row in rows:
        key = (row.host, int(row.gpu_index or 0))
        acc = grouped.setdefault(key, {
            "uuid": row.uuid, "samples": 0, "util": [], "util_max": None,
            "mem_used": [], "mem_pct": [], "mem_total": None, "temp": [], "power": [],
        })
        weight = int(row.sample_count or 0)
        acc["samples"] += weight
        if row.uuid and not acc["uuid"]:
            acc["uuid"] = row.uuid
        acc["util"].append((row.util_avg, weight))
        acc["mem_used"].append((row.mem_used_mib_avg, weight))
        acc["mem_pct"].append((row.mem_pct_avg, weight))
        acc["temp"].append((row.temp_avg, weight))
        acc["power"].append((row.power_avg, weight))
        if row.util_max is not None:
            acc["util_max"] = max(acc["util_max"] or 0.0, float(row.util_max))
        if row.mem_total_mib is not None:
            acc["mem_total"] = max(acc["mem_total"] or 0.0, float(row.mem_total_mib))

    out: List[Dict[str, Any]] = []
    for (host, gpu_index), acc in grouped.items():
        out.append({
            "host": host,
            "gpu_index": gpu_index,
            "uuid": acc["uuid"] or MISSING,
            "util_avg_pct": _weighted(acc["util"]),
            "util_max_pct": _finite(acc["util_max"], 2),
            "mem_used": _mem(_weighted(acc["mem_used"])),
            "mem_total": _mem(acc["mem_total"]),
            "mem_pct_avg": _weighted(acc["mem_pct"]),
            "temp_avg_c": _weighted(acc["temp"]),
            "power_avg_w": _weighted(acc["power"]),
            "samples": acc["samples"],
        })
    out.sort(key=lambda r: (str(r["host"]), r["gpu_index"]))
    return out


def _nodes(rows: list) -> List[Dict[str, Any]]:
    grouped: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        acc = grouped.setdefault(row.host, {
            "samples": 0, "cpu": [], "mem_pct": [], "disk": [], "load": [],
        })
        weight = int(row.sample_count or 0)
        acc["samples"] += weight
        acc["cpu"].append((row.cpu_avg, weight))
        acc["mem_pct"].append((row.mem_pct_avg, weight))
        acc["disk"].append((row.disk_pct_avg, weight))
        acc["load"].append((row.load_1m_avg, weight))

    out: List[Dict[str, Any]] = []
    for host, acc in grouped.items():
        out.append({
            "host": host,
            "cpu_avg_pct": _weighted(acc["cpu"]),
            # node memory totals are not stored in this database (see module docstring)
            "mem_used": _no_mem(),
            "mem_total": _no_mem(),
            "mem_pct_avg": _weighted(acc["mem_pct"]),
            "disk_pct_avg": _weighted(acc["disk"]),
            "load_1m_avg": _weighted(acc["load"]),
            "samples": acc["samples"],
        })
    out.sort(key=lambda r: str(r["host"]))
    return out


def _gpu_subset(all_gpus: List[Dict[str, Any]], host: Optional[str],
                indices: Any) -> List[Dict[str, Any]]:
    """GPUs belonging to one server: its pinned indices, or every GPU of its host."""
    if not host:
        return []
    rows = [g for g in all_gpus if g["host"] == host]
    if isinstance(indices, (list, tuple)):
        try:
            pinned = {int(i) for i in indices}
        except (TypeError, ValueError):
            return rows
        rows = [g for g in rows if g["gpu_index"] in pinned]
    return rows


def _blend_mem(gpus: List[Dict[str, Any]], field: str) -> Dict[str, Any]:
    """sample_count-weighted MiB blend of several GPU rows."""
    return _mem(_weighted([(g[field]["mib"], g["samples"]) for g in gpus]))


def _sum_mem(gpus: List[Dict[str, Any]], field: str) -> Dict[str, Any]:
    """Sum of a per-GPU MiB figure; null when no GPU reports it."""
    values = [g[field]["mib"] for g in gpus if g[field]["mib"] is not None]
    return _mem(sum(values)) if values else _no_mem()


def _servers(configs: list, models: List[Dict[str, Any]], all_gpus: List[Dict[str, Any]],
             nodes: List[Dict[str, Any]], telemetry: list) -> List[Dict[str, Any]]:
    types: Dict[str, str] = {}
    for row in telemetry:
        if row.server and row.server_type:
            types.setdefault(row.server, str(row.server_type))
    by_model: Dict[str, List[Dict[str, Any]]] = {}
    for row in models:
        by_model.setdefault(row["server"], []).append(row)

    config_by_name = {c.name: c for c in configs if c.name}
    names = set(config_by_name) | set(by_model) | set(types)
    node_by_host = {n["host"]: n for n in nodes}

    out: List[Dict[str, Any]] = []
    for name in sorted(names):
        rows = by_model.get(name, [])
        config = config_by_name.get(name)
        gpu_host = getattr(config, "gpu_host", None)
        gpus = _gpu_subset(all_gpus, gpu_host, getattr(config, "gpu_indices", None))
        node = node_by_host.get(gpu_host) if gpu_host else None
        requests = sum(r["requests"] for r in rows)
        errors = sum(r["errors"] for r in rows)
        costs = [r["cost_usd"] for r in rows if r["cost_usd"] is not None]
        ttft_sum = sum(r["_ttft_sum_ms"] for r in rows)
        ttft_count = sum(r["_ttft_count"] for r in rows)
        duration_sum = sum(r["_duration_sum_ms"] for r in rows)
        server_type = types.get(name)
        if not server_type and config is not None:
            value = getattr(config, "server_type", None) or getattr(config, "backend_type", None)
            server_type = str(getattr(value, "value", value)) if value is not None else None
        out.append({
            "server": name,
            "server_type": server_type,
            "requests": requests,
            "errors": errors,
            "error_rate": _ratio(errors, requests),
            "total_tokens": sum(r["total_tokens"] for r in rows),
            "cost_usd": _finite(sum(costs), 6) if costs else None,
            "avg_ttft_ms": _ratio(ttft_sum, ttft_count, 1),
            "avg_duration_ms": _ratio(duration_sum, requests, 1),
            "gpu_util_avg_pct": _weighted([(g["util_avg_pct"], g["samples"]) for g in gpus]),
            "gpu_mem_used": _blend_mem(gpus, "mem_used") if gpus else _no_mem(),
            "gpu_mem_total": _sum_mem(gpus, "mem_total") if gpus else _no_mem(),
            "node_mem_used": node["mem_used"] if node else _no_mem(),
            "node_mem_total": node["mem_total"] if node else _no_mem(),
        })
    out.sort(key=lambda r: (-r["requests"], r["server"]))
    return out


def _generators(configs: list) -> List[Dict[str, str]]:
    """Every (server, model) pair the gateway could narrate with, sorted and capped."""
    pairs = set()
    for config in configs:
        for model in (config.models or []):
            if config.name and model:
                pairs.add((config.name, str(model)))
    return [{"server": s, "model": m} for s, m in sorted(pairs)][:MAX_GENERATORS]


def _summary(range_key: str, now: datetime, servers: List[Dict[str, Any]],
             models: List[Dict[str, Any]], all_gpus: List[Dict[str, Any]],
             nodes: List[Dict[str, Any]], spend: Dict[str, float]) -> Dict[str, Any]:
    requests = sum(s["requests"] for s in servers)
    errors = sum(s["errors"] for s in servers)
    ttft_sum = sum(r["_ttft_sum_ms"] for r in models)
    ttft_count = sum(r["_ttft_count"] for r in models)
    duration_sum = sum(r["_duration_sum_ms"] for r in models)
    costs = [c for c in spend.values() if c is not None]
    return {
        "range": range_key,
        "generated_at": now.isoformat(),
        "requests": requests,
        "errors": errors,
        "error_rate": _ratio(errors, requests),
        "total_tokens": sum(s["total_tokens"] for s in servers),
        "prompt_tokens": sum(m["prompt_tokens"] for m in models),
        "completion_tokens": sum(m["completion_tokens"] for m in models),
        "cost_usd": _finite(sum(costs), 6) if costs else None,
        "avg_ttft_ms": _ratio(ttft_sum, ttft_count, 1),
        "avg_duration_ms": _ratio(duration_sum, requests, 1),
        "servers": len(servers),
        "models": len({m["model"] for m in models}),
        "gpu_util_avg_pct": _weighted([(g["util_avg_pct"], g["samples"]) for g in all_gpus]),
        "gpu_mem_used": _blend_mem(all_gpus, "mem_used") if all_gpus else _no_mem(),
        "gpu_mem_total": _sum_mem(all_gpus, "mem_total") if all_gpus else _no_mem(),
        "node_mem_used": _no_mem(),
        "node_mem_total": _no_mem(),
        "node_cpu_avg_pct": _weighted([(n["cpu_avg_pct"], n["samples"]) for n in nodes]),
    }


def _drop_privates(models: List[Dict[str, Any]]) -> None:
    for row in models:
        for key in [k for k in row if k.startswith("_")]:
            del row[key]


async def build_report(session: AsyncSession, range_key: Optional[str],
                       now: Optional[datetime] = None,
                       custom_start: Optional[str] = None,
                       custom_end: Optional[str] = None) -> Dict[str, Any]:
    """Assemble the whole report envelope for a range (unknown range -> 24h).

    ``range=custom`` reads ``custom_start``/``custom_end`` (see parse_custom_range)
    and picks the hardware tier from the span length, mirroring the Observability
    charts: spans up to 6 h use the 1-minute hardware rollups, longer ones the 1 h.
    Raises BadRange for an unusable custom window.
    """
    now = now or _now()
    if range_key == "custom":
        since, until = parse_custom_range(custom_start, custom_end, now=now)
        hours = max((until - since).total_seconds() / 3600.0, 1e-6)
        tier = "1m" if hours <= 6 else "1h"
        label = _range_label(since, until)
    else:
        key = range_key if range_key in RANGES else DEFAULT_RANGE
        hours, tier = RANGES[key]
        since, until = now - timedelta(hours=hours), now
        label = key

    telemetry = await _telemetry_rows(session, since, until)
    gpu_rows = await _gpu_rows(session, tier, since, until)
    node_rows = await _node_rows(session, tier, since, until)
    configs = await _server_rows(session)
    spend = await _spend_by_model(session, since, until)

    models = _telemetry_models(telemetry)
    _apportion_costs(models, spend)
    gpus = _gpus(gpu_rows)
    nodes = _nodes(node_rows)
    server_rows = _servers(configs, models, gpus, nodes, telemetry)
    summary = _summary(label if range_key == "custom" else key, now, server_rows,
                       models, gpus, nodes, spend)
    _drop_privates(models)

    return {
        "summary": summary,
        "period_start": since.isoformat(),
        "period_end": until.isoformat(),
        "servers": server_rows,
        "models": models[:MAX_REPORT_ROWS],
        "gpus": gpus[:MAX_REPORT_ROWS],
        "nodes": nodes[:MAX_REPORT_ROWS],
        "generators": _generators(configs),
    }


@router.get("/data")
async def report_data(
    range: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    request: Request = None,
    response: Response = None,
    session: AsyncSession = Depends(get_read_session),
    user=Depends(require_manager),
):
    """Report data for ``range`` (1h/24h/7d/30d, default 24h; unknown -> 24h).

    ``range=custom`` uses ``start``/``end`` (``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM``,
    naive UTC); an unusable window returns 400.
    """
    try:
        payload = await build_report(session, range, custom_start=start, custom_end=end)
    except BadRange as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    cached = _cache_headers(payload, response, request, _CACHE_CTRL)
    return cached if cached is not None else payload


# ── PDF ───────────────────────────────────────────────────────────────────
class GeneratorRef(BaseModel):
    server: str
    model: str


class PdfRequest(BaseModel):
    range: Optional[str] = DEFAULT_RANGE
    start: Optional[str] = None
    end: Optional[str] = None
    generator: Optional[GeneratorRef] = None
    title: Optional[str] = None


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None or value == "":
        return MISSING
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return f"{value:,.2f}{suffix}" if isinstance(value, float) else f"{value:,}{suffix}"
    return f"{value}{suffix}"


def _pct(value: Optional[float]) -> str:
    return MISSING if value is None else f"{value * 100:.2f}%"


def _label(mem: Optional[Dict[str, Any]]) -> str:
    return (mem or {}).get("label") or MISSING


def _tables(report: Dict[str, Any]) -> List[Table]:
    s = report["summary"]
    kpis = Table("Summary", [
        ("requests", 1, "r"), ("errors", 1, "r"), ("error rate", 1, "r"),
        ("tokens", 1.4, "r"), ("cost USD", 1.1, "r"), ("avg TTFT ms", 1.1, "r"),
        ("avg dur ms", 1.1, "r"),
    ], [[_fmt(s["requests"]), _fmt(s["errors"]), _pct(s["error_rate"]),
         _fmt(s["total_tokens"]), _fmt(s["cost_usd"]), _fmt(s["avg_ttft_ms"]),
         _fmt(s["avg_duration_ms"])]])
    servers = Table("Servers", [
        ("server", 2, "l"), ("type", 1.2, "l"), ("req", 1, "r"), ("err", 1, "r"),
        ("rate", 1, "r"), ("tokens", 1.3, "r"), ("cost USD", 1.1, "r"),
        ("TTFT ms", 1.1, "r"), ("GPU util", 1.1, "r"), ("GPU mem used / total", 2.2, "l"),
    ], [[r["server"], r["server_type"] or MISSING, _fmt(r["requests"]), _fmt(r["errors"]),
         _pct(r["error_rate"]), _fmt(r["total_tokens"]), _fmt(r["cost_usd"]),
         _fmt(r["avg_ttft_ms"]), _fmt(r["gpu_util_avg_pct"], "%"),
         f"{_label(r['gpu_mem_used'])} / {_label(r['gpu_mem_total'])}"]
        for r in report["servers"]])
    models = Table("Models", [
        ("server", 1.6, "l"), ("model", 2.6, "l"), ("req", 1, "r"), ("err", 1, "r"),
        ("rate", 1, "r"), ("prompt", 1.2, "r"), ("compl", 1.2, "r"), ("tokens", 1.2, "r"),
        ("cost USD", 1.1, "r"), ("TTFT ms", 1.1, "r"), ("p90 ms", 1.1, "r"), ("tok/s", 1, "r"),
    ], [[r["server"], r["model"], _fmt(r["requests"]), _fmt(r["errors"]),
         _pct(r["error_rate"]), _fmt(r["prompt_tokens"]), _fmt(r["completion_tokens"]),
         _fmt(r["total_tokens"]), _fmt(r["cost_usd"]), _fmt(r["avg_ttft_ms"]),
         _fmt(r["p90_ttft_ms"]), _fmt(r["decode_tps"])]
        for r in report["models"]])
    gpus = Table("GPUs", [
        ("host", 1.8, "l"), ("gpu", 0.6, "r"), ("util avg", 1, "r"), ("util max", 1, "r"),
        ("mem used", 1.4, "l"), ("mem total", 1.4, "l"), ("mem %", 1, "r"),
        ("temp C", 1, "r"), ("power W", 1, "r"),
    ], [[g["host"], g["gpu_index"], _fmt(g["util_avg_pct"], "%"), _fmt(g["util_max_pct"], "%"),
         _label(g["mem_used"]), _label(g["mem_total"]), _fmt(g["mem_pct_avg"], "%"),
         _fmt(g["temp_avg_c"]), _fmt(g["power_avg_w"])]
        for g in report["gpus"]])
    nodes = Table("Nodes (memory totals are not stored; percentages only)", [
        ("host", 2, "l"), ("cpu %", 1, "r"), ("mem used", 1.5, "l"), ("mem total", 1.5, "l"),
        ("mem %", 1, "r"), ("disk %", 1, "r"), ("load 1m", 1, "r"),
    ], [[n["host"], _fmt(n["cpu_avg_pct"], "%"), _label(n["mem_used"]),
         _label(n["mem_total"]), _fmt(n["mem_pct_avg"], "%"), _fmt(n["disk_pct_avg"], "%"),
         _fmt(n["load_1m_avg"])]
        for n in report["nodes"]])
    return [kpis, servers, models, gpus, nodes]


def _metrics_digest(report: Dict[str, Any]) -> str:
    """Compact facts for the narrative model, so it has no room to invent numbers."""
    s = report["summary"]
    lines = [
        f"Window: {s['range']}  generated: {s['generated_at']}",
        (f"Traffic: {s['requests']} requests, {s['errors']} errors ({_pct(s['error_rate'])}), "
         f"{s['total_tokens']} tokens ({s['prompt_tokens']} prompt / "
         f"{s['completion_tokens']} completion), cost {s['cost_usd']} USD, "
         f"{s['servers']} servers, {s['models']} distinct models."),
        f"Performance: avg TTFT {s['avg_ttft_ms']} ms, avg duration {s['avg_duration_ms']} ms.",
        (f"Hardware: GPU utilisation avg {s['gpu_util_avg_pct']}%, GPU memory "
         f"{_label(s['gpu_mem_used'])} used of {_label(s['gpu_mem_total'])}, node CPU avg "
         f"{s['node_cpu_avg_pct']}%. Node memory totals are not recorded."),
    ]
    top = report["models"][:5]
    if top:
        lines.append("Top models: " + "; ".join(
            f"{m['model']} on {m['server']} ({m['requests']} req"
            + (f", {m['cost_usd']} USD" if m["cost_usd"] is not None else "") + ")"
            for m in top))
    for gpu in [g for g in report["gpus"] if (g["util_avg_pct"] or 0) >= 85][:5]:
        lines.append(
            f"Busy GPU: {gpu['host']}#{gpu['gpu_index']} at {gpu['util_avg_pct']}% average "
            f"utilisation, {_label(gpu['mem_used'])} used, {gpu['temp_avg_c']} C.")
    for gpu in [g for g in report["gpus"] if (g["mem_pct_avg"] or 0) >= 90][:5]:
        lines.append(
            f"Memory pressure: {gpu['host']}#{gpu['gpu_index']} at {gpu['mem_pct_avg']}% of "
            f"{_label(gpu['mem_total'])}.")
    return "\n".join(lines)


async def _narrative(session: AsyncSession, gen: GeneratorRef,
                     report: Dict[str, Any]) -> Optional[str]:
    """Ask one of the gateway's own models for the narrative. None on any failure."""
    try:
        from ..services import get_config_service

        backend = await get_config_service().get_backend(session, gen.server)
        if not backend or not backend.base_url:
            logger.info("reports: generator backend %s is not configured; table-only PDF",
                        gen.server)
            return None
        prompt = (
            "You are writing the narrative section of an operations report for an LLM "
            "gateway. Use only the metrics below and never invent numbers. Write 2-4 "
            "short plain-text paragraphs: what happened, what is noteworthy (errors, "
            "latency, GPU or memory pressure) and what to do next. No markdown, no "
            "bullet lists, no headings.\n\n" + _metrics_digest(report)
        )
        t0, status, parsed, err = time.perf_counter(), 0, None, None
        try:
            async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
                resp = await client.post(
                    f"{backend.base_url.rstrip('/')}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {backend.api_key or ''}",
                             "Content-Type": "application/json"},
                    json={"model": gen.model,
                          "messages": [{"role": "user", "content": prompt}],
                          "max_tokens": LLM_MAX_TOKENS, "stream": False},
                )
            status = resp.status_code
            parsed = parse_json_dict(resp.content)
        except Exception as exc:  # noqa: BLE001 - trace the call, then degrade below
            err = type(exc).__name__
            raise
        finally:
            record_internal_llm_call(
                component="reports_narration", model=gen.model, server=gen.server,
                status_code=status, duration_ms=(time.perf_counter() - t0) * 1000.0,
                response=parsed, error_type=err)
        if resp.status_code != 200:
            logger.info("reports: generator %s/%s returned HTTP %s; table-only PDF",
                        gen.server, gen.model, resp.status_code)
            return None
        content = resp.json().get("choices", [{}])[0].get("message", {}).get("content")
        return str(content or "").strip() or None
    except Exception as exc:  # a dead or slow backend must never fail the download
        logger.info("reports: narrative generation failed (%s); table-only PDF", exc)
        return None


def _filename(title: Optional[str], range_key: str) -> str:
    slug = "".join(ch if ch.isalnum() else "-" for ch in (title or "").strip().lower())
    slug = "-".join(part for part in slug.split("-") if part)[:60]
    return f"{slug or FILENAME_FALLBACK}-{range_key}.pdf"


@router.post("/pdf")
async def report_pdf(
    body: PdfRequest,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
):
    """Render the report as a PDF, optionally narrated by a configured generator.

    Any narrative failure (unknown backend, timeout, non-200, malformed or empty
    reply) degrades to a table-only PDF with ``generated_by: null`` -- never a 500.
    """
    key = body.range if body.range in RANGES or body.range == "custom" else DEFAULT_RANGE
    try:
        report = await build_report(session, key, custom_start=body.start, custom_end=body.end)
    except BadRange as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    generated_by = None
    narrative = None
    if body.generator is not None:
        pair = (body.generator.server, body.generator.model)
        known = {(g["server"], g["model"]) for g in report["generators"]}
        if pair not in known:
            available = ", ".join(sorted(f"{s}/{m}" for s, m in known)) or "none configured"
            raise HTTPException(
                status_code=400,
                detail=(f"Unknown generator {pair[0]}/{pair[1]}. "
                        f"Configured generators: {available}"),
            )
        narrative = await _narrative(session, body.generator, report)
        if narrative:
            generated_by = f"{pair[0]}/{pair[1]}"

    title = (body.title or "").strip() or "LLM Gateway Report"
    span_label = report["summary"].get("range") or key
    meta = [
        f"Range: {span_label}    Generated: {report['summary']['generated_at']}",
        (f"Narrative: {generated_by}" if generated_by else
         "Narrative: none (tables built from stored metrics)"),
    ]
    pdf = render_report_pdf(title, meta, narrative, _tables(report))
    return {
        "filename": _filename(body.title, key),
        "bytes": base64.b64encode(pdf).decode("ascii"),
        "content_type": "application/pdf",
        "generated_by": generated_by,
        "mode": "llm" if narrative else "table",
    }
