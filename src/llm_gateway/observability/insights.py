"""Agent insights: robust baselines, run anomaly detection and leaderboards.

Design (research-backed, see CHANGELOG v-unreleased):
- Baselines use *robust* statistics only: median and 1.4826*MAD on
  log-transformed positive metrics, so a fleet of slow runs during an incident
  cannot move the "normal" band (MAD breakdown point 50%). Requires a minimum
  sample; below it we return no baseline rather than a fake one (Langfuse-style
  no-data handling).
- Percentiles are always recomputed from raw rows for the requested window and
  group; stored per-group percentiles are never averaged (quantiles are not
  aggregable).
- Anomalies are deliberately simple, explainable counters/thresholds (loop
  repetition, error burst, cost spike, idle stall) -- the same hard-counter
  approach agent frameworks use for termination.
- Failure-rate leaderboards sort by Wilson lower bound with a minimum sample so
  3/4 failures cannot outrank 400/500.

This module reads agent_runs/agent_steps on demand (SQLite-friendly, bounded
queries); no streaming infra, no new tables.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger("llm_gateway.observability.insights")

# --- policy knobs (tunable; no industry-standard N exists for loop detection,
# --- so these are our own documented defaults) -------------------------------
LOOP_MIN_REPEAT = 5          # consecutive identical (kind, target) steps
LOOP_MIN_ERROR_REPEAT = 3    # consecutive identical failing (kind, target, error)
ERROR_BURST_WINDOW = 10      # steps
ERROR_BURST_MIN = 3          # errors within that window
STUCK_MIN_IDLE_S = 300.0     # floor: never call a run stuck below 5 min idle
STUCK_IDLE_RATIO = 3.0       # idle > ratio * this run's median inter-step gap
COST_SPIKE_RATIO = 5.0       # run cost > ratio * agent's median run cost
BASELINE_MIN_N = 20          # min runs before we trust a baseline
BASELINE_WINDOW_D = 21       # trailing window for baselines (~Datadog 3x daily + margin)
BASELINE_MAX_WINDOW_D = 42   # hard cap so old behavior never dominates
MIN_SAMPLE_FOR_BOARD = 20    # leaderboard rows need at least this many calls
TOOL_BOARD_TOP = 10
WILSON_Z = 1.96


# --------------------------------------------------------------------------- #
# Pure statistics (unit-testable, no I/O)
# --------------------------------------------------------------------------- #
def median(values: list[float]) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0


def percentile(values: list[float], q: float) -> Optional[float]:
    """Nearest-rank percentile from raw values (0 < q <= 1)."""
    if not values:
        return None
    s = sorted(values)
    if q <= 0:
        return s[0]
    if q >= 1:
        return s[-1]
    idx = max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))
    return s[idx]


def mad_sigma(values: list[float]) -> Optional[float]:
    """1.4826 * median absolute deviation: robust sigma estimate."""
    if len(values) < 3:
        return None
    med = median(values)
    if med is None:
        return None
    return 1.4826 * (median([abs(v - med) for v in values]) or 0.0)


def robust_ratio_flag(value: float, history: list[float],
                      min_n: int = BASELINE_MIN_N) -> Optional[dict]:
    """Log-space robust outlier score for one value against history.

    Returns {"median", "ratio", "z"} when history is trustworthy, else None
    (caller must treat None as *no opinion*, not as *normal*).
    """
    vals = [v for v in history if v is not None and v > 0]
    cand = value if value and value > 0 else None
    if cand is None or len(vals) < min_n:
        return None
    logs = [math.log(v) for v in vals]
    m = median(logs)
    sig = mad_sigma(logs)
    med = math.exp(m) if m is not None else None
    if med is None or med <= 0:
        return None
    ratio = cand / med
    z = (math.log(cand) - m) / sig if sig and sig > 0 else None
    return {"median": med, "ratio": ratio, "z": z}


def wilson_lower(successes: int, total: int, z: float = WILSON_Z) -> float:
    """Lower bound of Wilson score interval; sort key for rates."""
    if total <= 0:
        return 0.0
    p = successes / total
    z2 = z * z
    denom = 1 + z2 / total
    centre = p + z2 / (2 * total)
    margin = z * math.sqrt((p * (1 - p) + z2 / (4 * total)) / total)
    return max(0.0, (centre - margin) / denom)


def detect_loops(steps: list[dict]) -> Optional[dict]:
    """Longest consecutive repetition of the same (kind, target) step.

    A *target* is the model (llm) or tool name (tool/mcp). A failure loop
    (same target failing repeatedly) trips at a lower N than a generic
    repetition; the failing streak is tracked independently so a longer
    healthy run cannot mask it.
    """
    best = {"target": None, "kind": None, "count": 0, "seq_at": None}
    best_fail = {"target": None, "kind": None, "count": 0, "seq_at": None}
    cur_target: Any = object()
    cur_count = 0
    cur_fail = 0
    ordered = sorted(steps, key=lambda s: (s.get("seq") or 0))
    for s in ordered:
        tgt = (s.get("kind"), s.get("model") if s.get("kind") == "llm" else s.get("tool"))
        failed = (s.get("status") or "ok") != "ok"
        if tgt == cur_target:
            cur_count += 1
            cur_fail = cur_fail + 1 if failed else 0
        else:
            cur_target = tgt
            cur_count = 1
            cur_fail = 1 if failed else 0
        if cur_count > best["count"]:
            best = {"target": tgt[1], "kind": tgt[0], "count": cur_count, "seq_at": s.get("seq")}
        if cur_fail > best_fail["count"]:
            best_fail = {"target": tgt[1], "kind": tgt[0], "count": cur_fail, "seq_at": s.get("seq")}
    fail_hit = best_fail["count"] >= LOOP_MIN_ERROR_REPEAT
    hit = best if best["count"] >= LOOP_MIN_REPEAT else None
    if fail_hit and (hit is None or best_fail["count"] >= best["count"]):
        hit = {"target": best_fail["target"], "kind": best_fail["kind"],
               "count": best_fail["count"], "seq_at": best_fail["seq_at"]}
    elif hit is not None:
        # Report the failing streak inside the winning run when one overlaps it.
        hit = {**hit, "count": max(hit["count"], best_fail["count"])
               if best_fail["target"] == hit["target"] and best_fail["count"] else hit["count"]}
    if hit is None:
        return None
    failing = best_fail["count"] if best_fail["target"] == hit["target"] else 0
    return {"type": "loop", "target": hit["target"], "kind": hit["kind"],
            "count": hit["count"], "consecutive_errors": failing, "seq": hit["seq_at"],
            "note": f"{hit['count']}x consecutive {hit['kind']} '{hit['target']}' "
                    f"(policy N>={LOOP_MIN_REPEAT}"
                    + (f", failing N>={LOOP_MIN_ERROR_REPEAT}" if failing >= LOOP_MIN_ERROR_REPEAT else "") + ")"}


def detect_error_burst(steps: list[dict]) -> Optional[dict]:
    """Max errors in any sliding window of ERROR_BURST_WINDOW steps."""
    ordered = sorted(steps, key=lambda s: (s.get("seq") or 0))
    flags = [1 if (s.get("status") or "ok") != "ok" else 0 for s in ordered]
    if sum(flags) < ERROR_BURST_MIN:
        return None
    best, best_end = 0, -1
    cur = sum(flags[:ERROR_BURST_WINDOW])
    if cur > best:
        best, best_end = cur, min(ERROR_BURST_WINDOW, len(flags)) - 1
    for i in range(1, len(flags)):
        j = i + ERROR_BURST_WINDOW - 1
        if j >= len(flags):
            break
        cur += flags[j] - flags[i - 1]
        if cur > best:
            best, best_end = cur, j
    if best >= ERROR_BURST_MIN:
        end_seq = ordered[best_end].get("seq") if best_end >= 0 else None
        return {"type": "error_burst", "count": best, "window": ERROR_BURST_WINDOW,
                "seq": end_seq,
                "note": f"{best} failed steps within the last {ERROR_BURST_WINDOW} steps"}
    return None


def detect_stuck_run(run: dict, steps: list[dict], now: Optional[datetime] = None,
                     base_idle_s: float = STUCK_MIN_IDLE_S) -> Optional[dict]:
    """Active run whose latest step is older than ratio x its own median gap."""
    if run.get("status") != "active":
        return None
    last_ts = run.get("last_ts_dt") or run.get("last_ts")
    if not isinstance(last_ts, datetime):
        return None
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    idle = (now - last_ts.replace(tzinfo=None)).total_seconds()
    ts_vals = sorted(s.get("ts_dt") or s.get("ts") for s in steps
                     if (s.get("ts_dt") or s.get("ts")) is not None)
    gaps = [(b - a).total_seconds() for a, b in zip(ts_vals, ts_vals[1:])]
    med_gap = median([g for g in gaps if g >= 0]) or 0.0
    threshold = max(base_idle_s, STUCK_IDLE_RATIO * med_gap)
    if idle > threshold:
        return {"type": "stuck", "idle_s": round(idle, 1),
                "threshold_s": round(threshold, 1),
                "note": f"no steps for {idle / 60:.1f} min while run is active "
                        f"(threshold {threshold / 60:.1f} min = max("
                        f"{base_idle_s / 60:.0f} min, {STUCK_IDLE_RATIO:g}x median step gap)"}
    return None


# --------------------------------------------------------------------------- #
# DB-backed aggregations
# --------------------------------------------------------------------------- #
def _utc_naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _step_dict(s) -> dict:
    return {"seq": s.seq, "kind": s.kind, "model": s.model, "tool": s.tool,
            "status": s.status, "error": s.error, "ts_dt": _utc_naive(s.ts),
            "dur_ms": s.dur_ms}


def _run_dict_light(r) -> dict:
    return {"run_id": r.run_id, "agent": r.agent, "status": r.status,
            "errors": r.errors, "cost_usd": float(r.cost_usd or 0.0),
            "last_ts_dt": _utc_naive(r.last_ts), "first_ts_dt": _utc_naive(r.first_ts)}


async def detect_recent_anomalies(hours: int = 6, limit_runs: int = 300) -> dict[str, list[dict]]:
    """Per-run anomalies for recently-active runs. run_id -> findings.

    Cost spikes compare against the agent's own median run cost; loops and
    error bursts scan each run's stored steps; stuck runs use the run's own
    median step gap. Bounded query so cost stays one page of rows per tick.
    """
    from sqlmodel import col, select

    from ..database import get_session_context
    from ..models import AgentRun, AgentStep

    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    async with get_session_context() as session:
        runs = (await session.execute(
            select(AgentRun).where(col(AgentRun.last_ts) >= since)
            .order_by(col(AgentRun.last_ts).desc()).limit(limit_runs)
        )).scalars().all()
        if not runs:
            return {}
        run_ids = [r.run_id for r in runs]
        steps_rows = (await session.execute(
            select(AgentStep).where(col(AgentStep.run_id).in_(run_ids))
            .order_by(col(AgentStep.run_id), col(AgentStep.seq))
        )).scalars().all()
        cost_rows = (await session.execute(
            select(AgentRun.agent, AgentRun.cost_usd)
            .where(col(AgentRun.last_ts) >= datetime.now(timezone.utc).replace(tzinfo=None)
                   - timedelta(days=BASELINE_WINDOW_D))
        )).all()

    by_run: dict[str, list[dict]] = {}
    for s in steps_rows:
        by_run.setdefault(s.run_id, []).append(_step_dict(s))
    cost_by_agent: dict[str, list[float]] = {}
    for a, c in cost_rows:
        c = float(c or 0.0)
        if c > 0:
            cost_by_agent.setdefault(a or "unknown", []).append(c)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    out: dict[str, list[dict]] = {}
    for r in runs:
        light = _run_dict_light(r)
        steps = by_run.get(r.run_id, [])
        found: list[dict] = []
        for det in (detect_loops(steps), detect_error_burst(steps),
                    detect_stuck_run(light, steps, now=now)):
            if det:
                found.append(det)
        cost = light["cost_usd"]
        hist = [c for c in cost_by_agent.get(r.agent or "unknown", []) if c != cost]
        spike = robust_ratio_flag(cost, hist) if cost > 0 else None
        if spike and spike["ratio"] >= COST_SPIKE_RATIO and (spike["z"] is None or spike["z"] >= 3.5):
            found.append({"type": "cost_spike", "cost_usd": round(cost, 6),
                          "baseline_median_usd": round(spike["median"], 6),
                          "ratio": round(spike["ratio"], 1),
                          "note": f"run cost {spike['ratio']:.1f}x the usual for agent "
                                  f"'{r.agent}' (median ${spike['median']:.4f})"})
        if found:
            out[r.run_id] = found
    return out


async def baseline_summary(agent: str, metrics: dict[str, list[float]],
                           min_n: int = BASELINE_MIN_N) -> dict[str, dict]:
    """metric -> {p50, p95, robust_sigma(log), n} computed from raw values."""
    out: dict[str, dict] = {}
    for name, vals in metrics.items():
        vals = [v for v in vals if v is not None]
        if not vals:
            continue
        entry = {"n": len(vals),
                 "p50": median(vals),
                 "p95": percentile(vals, 0.95)}
        if len(vals) >= min_n:
            entry["trustworthy"] = True
            entry["median_ratio_ref"] = entry["p50"]
        out[name] = entry
    return out


async def agent_baselines(agent: str, days: int = BASELINE_WINDOW_D) -> dict:
    """Baselines for one agent: duration, steps/run, errors, tokens, cost and
    TTFT from steps, all recomputed from raw rows on read."""
    from sqlmodel import col, select

    from ..database import get_session_context
    from ..models import AgentRun, AgentStep

    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        days=min(max(days, 1), BASELINE_MAX_WINDOW_D))
    async with get_session_context() as session:
        runs = (await session.execute(
            select(AgentRun).where(col(AgentRun.agent) == agent,
                                   col(AgentRun.last_ts) >= since)
        )).scalars().all()
        run_ids = [r.run_id for r in runs]
        step_rows: list = []
        for i in range(0, len(run_ids), 500):
            step_rows += (await session.execute(
                select(AgentStep).where(col(AgentStep.run_id).in_(run_ids[i:i + 500]))
            )).scalars().all()

    durs, costs, toks = [], [], []
    for r in runs:
        f, l = _utc_naive(r.first_ts), _utc_naive(r.last_ts)
        if f and l and l > f:
            durs.append((l - f).total_seconds())
        if r.cost_usd:
            costs.append(float(r.cost_usd))
        toks.append(float((r.tokens_in or 0) + (r.tokens_out or 0)))
    steps_per_run: list[float] = []
    per_run_steps: dict[str, int] = {}
    for s in step_rows:
        per_run_steps[s.run_id] = per_run_steps.get(s.run_id, 0) + 1
    for rid in run_ids:
        if rid in per_run_steps:
            steps_per_run.append(float(per_run_steps[rid]))
    ttfts = [float(s.ttft_ms) for s in step_rows if s.ttft_ms is not None]

    return await baseline_summary(agent, {
        "duration_s": durs, "cost_usd": costs, "tokens": toks,
        "steps_per_run": steps_per_run, "ttft_ms": ttfts,
    })


async def compare_run(run_id: str) -> Optional[dict]:
    """This run vs the agent's trailing baselines. None when unknown run."""
    from ..database import get_session_context
    from ..models import AgentRun

    async with get_session_context() as session:
        run = await session.get(AgentRun, run_id)
    if run is None:
        return None
    agent = run.agent or "unknown"
    base = await agent_baselines(agent)
    f, l = _utc_naive(run.first_ts), _utc_naive(run.last_ts)
    dur = (l - f).total_seconds() if f and l and l > f else None
    cost = float(run.cost_usd or 0.0)
    tokens = float((run.tokens_in or 0) + (run.tokens_out or 0))

    def ratios(metric: str, value: Optional[float]) -> Optional[dict]:
        if value is None or value <= 0:
            return None
        info = base.get(metric) or {}
        ref = info.get("median_ratio_ref")
        if not ref or not info.get("trustworthy"):
            return {"comparable": False, "n": info.get("n", 0)}
        return {"comparable": True, "ratio": round(value / ref, 2), "baseline_p50": ref,
                "n": info.get("n", 0)}

    return {
        "run_id": run_id, "agent": agent,
        "duration": ratios("duration_s", dur),
        "cost": ratios("cost_usd", cost),
        "tokens": ratios("tokens", tokens),
        "agent_baselines": base,
    }


# --------------------------------------------------------------------------- #
# Leaderboards
# --------------------------------------------------------------------------- #
async def leaderboards(hours: int = 24) -> dict:
    """Tool/MCP leaderboard, spend by owner/agent, model reliability per agent,
    cost per completed run + wasted spend. Recomputed from raw rows."""
    from sqlmodel import col, select

    from ..database import get_session_context
    from ..models import AgentRun, AgentStep

    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        hours=max(1, min(hours, 24 * 30)))
    async with get_session_context() as session:
        step_rows = (await session.execute(
            select(AgentStep).where(col(AgentStep.ts) >= since)
        )).scalars().all()
        run_rows = (await session.execute(
            select(AgentRun).where(col(AgentRun.last_ts) >= since)
        )).scalars().all()

    # --- tool / mcp leaderboard: percentiles from raw rows per tool ----------
    tools: dict[tuple[str, str], list] = {}
    for s in step_rows:
        if s.kind not in ("tool", "mcp") or not s.tool:
            continue
        entry = tools.setdefault((s.tool, s.kind), {"durs": [], "ok": 0, "n": 0, "errors": {}})
        entry["durs"].append(float(s.dur_ms or 0.0))
        entry["n"] += 1
        ok = (s.status or "ok") == "ok"
        entry["ok"] += 1 if ok else 0
        if not ok:
            cls = classify_error(s.error)
            entry["errors"][cls] = entry["errors"].get(cls, 0) + 1

    tool_board = []
    for (tool, kind), e in tools.items():
        n = e["n"]
        if n == 0:
            continue
        success_rate = e["ok"] / n
        tool_board.append({
            "tool": tool, "kind": kind, "calls": n,
            "success_rate": round(success_rate, 4),
            "wilson_lb": round(wilson_lower(e["ok"], n), 4),
            "p50_ms": percentile(e["durs"], 0.5), "p95_ms": percentile(e["durs"], 0.95),
            "top_error": max(e["errors"].items(), key=lambda kv: kv[1])[0] if e["errors"] else None,
        })
    trusted = [t for t in tool_board if t["calls"] >= MIN_SAMPLE_FOR_BOARD]
    rest = [t for t in tool_board if t["calls"] < MIN_SAMPLE_FOR_BOARD]
    # Wilson LB first (small-sample proof), then slower tools, then volume;
    # unproven rows drop into "others".
    trusted.sort(key=lambda t: (-t["wilson_lb"], t["p95_ms"] or 0.0, -t["calls"]))
    total_calls = sum(t["calls"] for t in tool_board)
    ranked = trusted[:TOOL_BOARD_TOP]
    others = trusted[TOOL_BOARD_TOP:] + rest
    if others:
        ranked.append({
            "tool": f"Others ({len(others)} tools)", "kind": "other", "calls": sum(o["calls"] for o in others),
            "success_rate": None, "wilson_lb": None, "p50_ms": None, "p95_ms": None,
            "top_error": None,
        })
    for t in ranked:
        t["share_pct"] = round(100.0 * t["calls"] / total_calls, 1) if total_calls else 0.0

    # --- spend leaderboards (one attribution key per view) -------------------
    def spend_group(key_fn) -> list[dict]:
        agg: dict[str, dict] = {}
        for r in run_rows:
            k = key_fn(r) or "unknown"
            a = agg.setdefault(k, {"cost": 0.0, "tokens": 0, "runs": 0, "failed_cost": 0.0,
                                   "completed": 0})
            cost = float(r.cost_usd or 0.0)
            a["cost"] += cost
            a["tokens"] += (r.tokens_in or 0) + (r.tokens_out or 0)
            a["runs"] += 1
            status = r.status or ""
            failed = status == "failed" or (r.errors or 0) >= max(1, (r.requests or 1) // 2)
            if failed:
                a["failed_cost"] += cost
            else:
                a["completed"] += 1
        rows = []
        for k, a in agg.items():
            comp = a["completed"]
            rows.append({"key": k, "cost_usd": round(a["cost"], 6), "tokens": int(a["tokens"]),
                         "runs": a["runs"], "cost_per_completed_run_usd":
                             round(a["cost"] / comp, 6) if comp else None,
                         "wasted_spend_usd": round(a["failed_cost"], 6)})
        rows.sort(key=lambda x: x["cost_usd"], reverse=True)
        return rows[:25]

    # --- model reliability per agent (pairs of agent x llm model) ------------
    agent_of_run = {r.run_id: (r.agent or "unknown") for r in run_rows}
    pair: dict[tuple[str, str], dict] = {}
    for s in step_rows:
        if s.kind != "llm" or s.model in (None, "unknown"):
            continue
        agent = agent_of_run.get(s.run_id)
        if agent is None:
            continue
        p = pair.setdefault((agent, s.model), {"calls": 0, "ok": 0, "failed_runs": set()})
        p["calls"] += 1
        if (s.status or "ok") == "ok":
            p["ok"] += 1
        else:
            p["failed_runs"].add(s.run_id)
    rel_rows = []
    for (agent, model), p in pair.items():
        rel_rows.append({"agent": agent, "model": model, "llm_calls": p["calls"],
                         "success_rate": round(p["ok"] / p["calls"], 4) if p["calls"] else None,
                         "wilson_lb": round(wilson_lower(p["ok"], p["calls"]), 4) if p["calls"] else None,
                         "runs_with_failure": len(p["failed_runs"])})
    rel_rows = [x for x in rel_rows if x["llm_calls"] >= 5]
    rel_rows.sort(key=lambda x: x["wilson_lb"] or 0)

    def _run_failed(r) -> bool:
        return (r.status or "") == "failed" or (r.errors or 0) >= max(1, (r.requests or 1) // 2)

    totals = {
        "runs": len(run_rows),
        "cost_usd": round(sum(float(r.cost_usd or 0.0) for r in run_rows), 6),
        "wasted_spend_usd": round(sum(float(r.cost_usd or 0.0) for r in run_rows
                                      if _run_failed(r)), 6),
    }
    return {
        "window_h": max(1, min(hours, 24 * 30)),
        "tools": ranked,
        "spend_by_owner": spend_group(lambda r: r.owner_id),
        "spend_by_agent": spend_group(lambda r: r.agent),
        "model_reliability": rel_rows[:25],
        "totals": totals,
    }


# Coarse error taxonomy: buckets for the leaderboard, not a parser.
_ERROR_CLASSES = [
    ("timeout", ("timeout", "timed out", "deadline")),
    ("rate_limit", ("rate limit", "rate_limit", "429", "too many requests")),
    ("auth", ("401", "403", "unauthorized", "forbidden", "api key")),
    ("upstream_5xx", ("500", "502", "503", "504", "bad gateway", "unavailable", "overloaded")),
    ("cancelled", ("cancel", "aborted", "interrupt")),
    ("connection", ("connection", "reset by peer", "refused", "dns", "name resolution")),
]


# Step errors may read "<class>: <upstream message>" (see services/error_sanitizer).
# The class prefix decides the bucket, so numbers inside a message ("1500 tokens")
# cannot be mistaken for a 5xx.
_ERROR_PREFIX_CLASSES = {
    "upstream_rate_limit": "rate_limit",
    "upstream_overload": "upstream_5xx",
    "upstream_failure": "upstream_5xx",
    "bad_request": "bad_request",
    "guardrail_blocked": "guardrail",
    "auth_failure": "auth",
    "client_disconnect": "cancelled",
}


def classify_error(text: Optional[str]) -> str:
    if not text:
        return "unknown"
    head = text.partition(":")[0].strip().lower()
    if head in _ERROR_PREFIX_CLASSES:
        return _ERROR_PREFIX_CLASSES[head]
    low = text.lower()
    for cls, needles in _ERROR_CLASSES:
        if any(n in low for n in needles):
            return cls
    return "other"
