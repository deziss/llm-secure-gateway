"""Agent insights: robust stats, per-run anomaly detectors, DB aggregations.

insights.py is deliberately built in two halves: pure statistics/detectors that
need no I/O, and DB-backed aggregations that recompute from raw
agent_runs/agent_steps rows. Both halves are covered here; the DB half uses an
in-memory SQLite engine patched over ``database.get_session_context`` (the same
pattern as tests/test_observability_history.py, which patches the session
dependency instead of mocking queries).
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from llm_gateway import database
from llm_gateway.models import AgentRun, AgentStep
from llm_gateway.observability.insights import (
    BASELINE_MIN_N,
    LOOP_MIN_ERROR_REPEAT,
    LOOP_MIN_REPEAT,
    MIN_SAMPLE_FOR_BOARD,
    agent_baselines,
    classify_error,
    compare_run,
    detect_error_burst,
    detect_loops,
    detect_recent_anomalies,
    detect_stuck_run,
    leaderboards,
    mad_sigma,
    median,
    percentile,
    robust_ratio_flag,
    wilson_lower,
)


def _now() -> datetime:
    """Naive UTC, the same convention the models store (see models._utcnow)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _step(seq, kind="tool", tool="search", status="ok", error=None, model=None,
          dur_ms=10.0, ttft_ms=None, ts=None):
    return {"seq": seq, "kind": kind, "tool": tool, "model": model,
            "status": status, "error": error, "dur_ms": dur_ms, "ttft_ms": ttft_ms,
            "ts_dt": ts}


# --------------------------------------------------------------------------- #
# Pure statistics
# --------------------------------------------------------------------------- #
def test_median_empty_odd_and_even():
    assert median([]) is None
    assert median([3, 1, 2]) == 2          # odd: middle of the sorted list
    assert median([4, 1, 2, 3]) == 2.5     # even: mean of the two middles
    assert median([7]) == 7


def test_percentile_is_nearest_rank_and_clamped():
    assert percentile([], 0.95) is None
    values = list(range(1, 101))
    assert percentile(values, 0.95) == 95   # nearest-rank: ceil(0.95 * 100)
    assert percentile(values, 0.5) == 50
    assert percentile(values, 0.0) == 1     # q <= 0 clamps to the minimum
    assert percentile(values, 1.0) == 100   # q >= 1 clamps to the maximum
    assert percentile([5, 5, 5], 0.95) == 5


def test_mad_sigma_needs_at_least_three_values():
    assert mad_sigma([]) is None
    assert mad_sigma([1.0]) is None
    assert mad_sigma([1.0, 2.0]) is None
    # 1.4826 * MAD([1,2,3]) = 1.4826 * median([1,0,1]) = 1.4826
    assert mad_sigma([1.0, 2.0, 3.0]) == pytest.approx(1.4826)
    # A flat sample has zero spread -> sigma 0, not None.
    assert mad_sigma([2.0, 2.0, 2.0]) == pytest.approx(0.0)


def test_robust_ratio_flag_flags_extreme_outlier():
    history = [9.0 + (i % 11) * 0.2 for i in range(30)]  # stable, ~30 values
    flag = robust_ratio_flag(100.0, history)
    assert flag is not None
    assert flag["ratio"] > 2.0
    assert flag["z"] is not None and flag["z"] >= 3.5
    assert flag["median"] == pytest.approx(9.9, abs=0.6)
    # A value inside the normal band must not look like an outlier.
    inside = robust_ratio_flag(9.9, history)
    assert inside is not None
    assert inside["ratio"] == pytest.approx(1.0, rel=0.15)
    assert inside["z"] is None or inside["z"] < 3.5


def test_robust_ratio_flag_withholds_opinion():
    history = [9.0 + (i % 11) * 0.2 for i in range(30)]
    # Below the minimum sample: no opinion (which is NOT the same as "normal").
    assert robust_ratio_flag(100.0, history[:BASELINE_MIN_N - 1]) is None
    # Non-positive / missing candidate value.
    assert robust_ratio_flag(0.0, history) is None
    assert robust_ratio_flag(-3.0, history) is None
    assert robust_ratio_flag(None, history) is None
    # Empty history, and history whose values are all non-positive.
    assert robust_ratio_flag(100.0, []) is None
    assert robust_ratio_flag(100.0, [None, 0.0, -1.0] * 20) is None
    # Flat history -> no robust sigma, so the flag carries a ratio but no z.
    flat = robust_ratio_flag(8.0, [1.0] * 30)
    assert flat is not None
    assert flat["ratio"] == pytest.approx(8.0)
    assert flat["z"] is None


def test_wilson_lower_sorts_small_samples_below_large_ones():
    assert wilson_lower(0, 0) == 0.0
    assert wilson_lower(5, 0) == 0.0         # total <= 0 is guarded, never divides
    low = wilson_lower(3, 4)                 # raw rate 0.75, tiny sample
    high = wilson_lower(400, 500)            # raw rate 0.8, real sample
    assert 0.0 <= low <= 1.0
    assert 0.0 <= high <= 1.0
    assert low < high                        # 3/4 cannot outrank 400/500
    assert wilson_lower(9, 10) < wilson_lower(450, 500)
    assert 0.0 < wilson_lower(20, 20) < 1.0  # even a perfect board is discounted
    assert wilson_lower(0, 50) == 0.0


# --------------------------------------------------------------------------- #
# Detectors (pure: they operate on step dicts)
# --------------------------------------------------------------------------- #
def test_detect_loops_trips_at_policy_repeat():
    steps = [_step(i) for i in range(LOOP_MIN_REPEAT)]
    loop = detect_loops(steps)
    assert loop is not None
    assert loop["type"] == "loop"
    assert loop["target"] == "search"
    assert loop["kind"] == "tool"
    assert loop["count"] == LOOP_MIN_REPEAT
    assert loop["seq"] == LOOP_MIN_REPEAT - 1
    assert "search" in loop["note"]
    # A longer run of the same step is reported with its real length.
    assert detect_loops([_step(i) for i in range(8)])["count"] == 8


def test_detect_loops_below_policy_returns_none():
    assert detect_loops([_step(i) for i in range(LOOP_MIN_REPEAT - 1)]) is None
    assert detect_loops([]) is None
    # Rows arriving out of order must not break a run: ordering is by seq.
    shuffled = [_step(2), _step(0), _step(4), _step(1), _step(3)]
    assert detect_loops(shuffled)["count"] == 5


def test_detect_loops_failing_branch_trips_at_lower_n():
    steps = [_step(i, status="error", error="connection refused")
             for i in range(LOOP_MIN_ERROR_REPEAT)]
    loop = detect_loops(steps)
    assert loop is not None
    assert loop["count"] == LOOP_MIN_ERROR_REPEAT
    assert loop["consecutive_errors"] == LOOP_MIN_ERROR_REPEAT
    assert f"failing N>={LOOP_MIN_ERROR_REPEAT}" in loop["note"]
    # Two consecutive failures are still below the failing policy.
    assert detect_loops([_step(i, status="error", error="boom") for i in range(2)]) is None


def test_detect_loops_reports_failing_run_after_longer_healthy_run():
    # Masking gap fixed: a failing loop after a longer healthy run is reported.
    # 4x healthy 'fetch', then 3x failing 'push': the failing loop is the only
    # thing an operator needs, and it clears the failing policy (N>=3).
    steps = [_step(i, tool="fetch") for i in range(4)]
    steps += [_step(10 + i, tool="push", status="error", error="boom") for i in range(3)]
    loop = detect_loops(steps)
    assert loop is not None
    assert loop["target"] == "push"
    assert loop["consecutive_errors"] == LOOP_MIN_ERROR_REPEAT


def test_detect_loops_interleaving_breaks_runs():
    interleaved = []
    for i in range(10):
        interleaved.append(_step(i * 2, tool="search"))
        interleaved.append(_step(i * 2 + 1, tool="read_file"))
    assert detect_loops(interleaved) is None
    # Same for the failing branch: alternating failures never form a run.
    alternating = [_step(i, tool=("a" if i % 2 else "b"), status="error", error="boom")
                   for i in range(6)]
    assert detect_loops(alternating) is None


def test_detect_loops_groups_llm_steps_by_model():
    steps = [_step(i, kind="llm", tool=None, model="qwen3.8") for i in range(5)]
    loop = detect_loops(steps)
    assert loop is not None
    assert loop["kind"] == "llm"
    assert loop["target"] == "qwen3.8"
    # The same tool name under a different kind is a different target.
    mixed = [_step(i, kind=kind, tool="search") for i, kind in enumerate(["tool", "mcp"] * 4)]
    assert detect_loops(mixed) is None


def test_detect_error_burst_counts_errors_in_sliding_window():
    steps = [_step(0, status="error"), _step(1), _step(2, status="error"),
             _step(3), _step(4, status="error")]
    burst = detect_error_burst(steps)
    assert burst is not None
    assert burst["type"] == "error_burst"
    assert burst["count"] >= 3
    assert burst["window"] == 10
    assert burst["seq"] == 4
    # 12 consecutive failures saturate at the window size.
    assert detect_error_burst([_step(i, status="error") for i in range(12)])["count"] == 10


def test_detect_error_burst_needs_minimum_errors():
    assert detect_error_burst([_step(0, status="error"), _step(1),
                               _step(2, status="error")]) is None
    assert detect_error_burst([_step(i) for i in range(10)]) is None
    assert detect_error_burst([]) is None
    # "cancelled" counts as a failure ...
    assert detect_error_burst([_step(i, status="cancelled") for i in range(3)])["count"] == 3
    # ... and 3 errors spread wider than the window are not a burst.
    spread = [_step(0, status="error"), _step(1, status="error")]
    spread += [_step(i) for i in range(2, 38)]
    spread.append(_step(38, status="error"))
    assert detect_error_burst(spread) is None


def _steps_with_gaps(n=10, gap_s=5.0, base=None):
    base = base or _now()
    return [_step(i, ts=base - timedelta(seconds=(n - i) * gap_s)) for i in range(n)]


def test_detect_stuck_run_flags_long_idle_active_run():
    now = _now()
    steps = _steps_with_gaps(10, gap_s=5.0, base=now)
    run = {"status": "active", "last_ts_dt": now - timedelta(minutes=10)}
    stuck = detect_stuck_run(run, steps, now=now)
    assert stuck is not None
    assert stuck["type"] == "stuck"
    assert stuck["idle_s"] == pytest.approx(600.0, abs=1.0)
    # threshold is the 5 min floor: 3x a 5 s median gap is far below it
    assert stuck["threshold_s"] == pytest.approx(300.0, abs=1.0)
    # A run with genuinely slow steps scales its own threshold (3x 200 s = 600 s).
    slow = _steps_with_gaps(8, gap_s=200.0, base=now)
    assert detect_stuck_run({"status": "active",
                             "last_ts_dt": now - timedelta(seconds=500)}, slow, now=now) is None
    assert detect_stuck_run({"status": "active",
                             "last_ts_dt": now - timedelta(seconds=700)}, slow, now=now) is not None


def test_detect_stuck_run_leaves_healthy_and_finished_runs_alone():
    now = _now()
    steps = _steps_with_gaps(10, gap_s=5.0, base=now)
    # Idle 60 s: above the median gap but below the 5 min floor.
    assert detect_stuck_run({"status": "active",
                             "last_ts_dt": now - timedelta(seconds=60)}, steps, now=now) is None
    # Only active runs can be stuck.
    for status in ("completed", "failed", None):
        assert detect_stuck_run({"status": status,
                                 "last_ts_dt": now - timedelta(hours=2)}, steps, now=now) is None
    # No usable timestamp -> no opinion.
    assert detect_stuck_run({"status": "active"}, steps, now=now) is None
    assert detect_stuck_run({"status": "active", "last_ts_dt": "not-a-datetime"},
                            steps, now=now) is None
    # Active run with no steps at all: the 5 min floor still applies.
    idle_long = detect_stuck_run({"status": "active",
                                  "last_ts_dt": now - timedelta(minutes=10)}, [], now=now)
    assert idle_long is not None and idle_long["threshold_s"] == pytest.approx(300.0)


def test_classify_error_taxonomy():
    assert classify_error("Context deadline exceeded") == "timeout"
    assert classify_error("Request timed out after 30s") == "timeout"
    assert classify_error("HTTP 429 Too Many Requests") == "rate_limit"
    assert classify_error("rate limit exceeded") == "rate_limit"
    assert classify_error("invalid api key provided") == "auth"
    assert classify_error("503 Service Unavailable") == "upstream_5xx"
    assert classify_error("Model is overloaded") == "upstream_5xx"
    assert classify_error("request aborted by user") == "cancelled"
    assert classify_error("connection reset by peer") == "connection"
    # No text at all is "unknown"; unrecognised text is "other", never a guess.
    assert classify_error(None) == "unknown"
    assert classify_error("") == "unknown"
    assert classify_error("weird failure") == "other"


# --------------------------------------------------------------------------- #
# DB-backed aggregations
# --------------------------------------------------------------------------- #
@pytest.fixture
async def insights_db(monkeypatch):
    """In-memory SQLite patched over the session source insights.py uses.

    insights.py imports ``get_session_context`` inside each function body, so
    patching the attribute on llm_gateway.database is what the module resolves
    at call time. StaticPool pins every session to one shared in-memory DB.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:",
                                 poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(database, "get_session_context", lambda: factory())

    session = factory()
    yield session
    await session.close()
    await engine.dispose()


async def _seed(insights_db, *rows):
    for row in rows:
        insights_db.add(row)
    await insights_db.commit()


def _fleet_runs(agent, n, cost, now, tokens=1000, status="completed", prefix="ok"):
    """n ordinary 60-second runs, so the agent has a trustworthy baseline."""
    return [AgentRun(run_id=f"{prefix}-{i}", agent=agent, status=status,
                     requests=4, errors=0, tokens_in=tokens // 2,
                     tokens_out=tokens // 2, cost_usd=cost,
                     first_ts=now - timedelta(seconds=120),
                     last_ts=now - timedelta(seconds=60))
            for i in range(n)]


async def test_agent_baselines_recomputes_from_raw_rows(insights_db):
    now = _now()
    await _seed(insights_db, *_fleet_runs("cursor", BASELINE_MIN_N, 0.02, now))
    for i in range(3):
        insights_db.add(AgentStep(run_id=f"ok-{i}", seq=i, kind="tool", tool="grep",
                                  status="ok", dur_ms=100.0,
                                  ts=now - timedelta(seconds=30)))
    for i in range(2):
        insights_db.add(AgentStep(run_id=f"ok-{i}", seq=10 + i, kind="llm",
                                  model="qwen3.8", status="ok", dur_ms=900.0,
                                  ttft_ms=120.0 + i, ts=now - timedelta(seconds=30)))
    await insights_db.commit()

    base = await agent_baselines("cursor")
    assert set(base) == {"duration_s", "cost_usd", "tokens", "steps_per_run", "ttft_ms"}
    assert base["cost_usd"]["n"] == BASELINE_MIN_N
    assert base["cost_usd"]["trustworthy"] is True
    assert base["cost_usd"]["p50"] == pytest.approx(0.02)
    assert base["duration_s"]["p50"] == pytest.approx(60.0)
    # Only 3 runs carry steps -> steps_per_run stays untrusted, no flag set.
    assert base["steps_per_run"]["n"] == 3
    assert "trustworthy" not in base["steps_per_run"]
    # TTFT only appears once llm steps carry it.
    assert base["ttft_ms"]["n"] == 2
    assert base["ttft_ms"]["p50"] == pytest.approx(120.5)
    # An agent with no rows gets an empty summary, not fake baselines.
    assert await agent_baselines("no-such-agent") == {}


async def test_compare_run_reports_outlier_cost_vs_agent_median(insights_db):
    now = _now()
    await _seed(insights_db, *_fleet_runs("aider", 24, 0.01, now))
    await _seed(insights_db,
                AgentRun(run_id="rich-1", agent="aider", status="completed",
                         requests=9, errors=0, tokens_in=4000, tokens_out=1000,
                         cost_usd=1.0, first_ts=now - timedelta(seconds=200),
                         last_ts=now - timedelta(seconds=10)),
                # A thin-history agent: baselines exist but cannot be trusted.
                *_fleet_runs("cline", 3, 0.03, now, prefix="thin"))

    comparison = await compare_run("rich-1")
    assert comparison is not None
    assert comparison["run_id"] == "rich-1"
    assert comparison["agent"] == "aider"
    cost = comparison["cost"]
    assert cost["comparable"] is True
    assert cost["ratio"] >= 5.0
    assert cost["baseline_p50"] == pytest.approx(0.01)
    assert cost["n"] == 25
    assert comparison["duration"]["comparable"] is True
    assert comparison["tokens"]["comparable"] is True
    # Baselines ride along for the UI.
    assert comparison["agent_baselines"]["cost_usd"]["trustworthy"] is True

    # Below the minimum sample the run is reported as *not comparable*.
    thin = await compare_run("thin-0")
    assert thin is not None
    assert thin["cost"]["comparable"] is False
    assert thin["cost"]["n"] == 3
    # Unknown run -> None, not an empty dict.
    assert await compare_run("does-not-exist") is None


async def test_leaderboards_trusted_tool_row_and_wasted_spend(insights_db):
    now = _now()
    calls = []
    for i in range(MIN_SAMPLE_FOR_BOARD + 2):
        calls.append(AgentStep(run_id="tool-run", seq=i, kind="tool", tool="web_search",
                               agent="cursor", status="ok", dur_ms=50.0 + i,
                               ts=now - timedelta(seconds=200)))
    for i in range(3):
        calls.append(AgentStep(run_id="tool-run", seq=100 + i, kind="tool",
                               tool="rare_tool", agent="cursor", status="ok",
                               dur_ms=10.0, ts=now - timedelta(seconds=150)))
    await _seed(insights_db, *calls)
    # One healthy run plus one failed run that still burned money.
    await _seed(insights_db,
                AgentRun(run_id="tool-run", agent="cursor", status="completed",
                         requests=25, errors=0, tokens_in=100, tokens_out=100,
                         cost_usd=0.10, owner_id="key-a",
                         first_ts=now - timedelta(seconds=300),
                         last_ts=now - timedelta(seconds=20)),
                AgentRun(run_id="dead-run", agent="cursor", status="failed",
                         requests=5, errors=5, tokens_in=500, tokens_out=500,
                         cost_usd=0.40, owner_id="key-a",
                         first_ts=now - timedelta(seconds=400),
                         last_ts=now - timedelta(seconds=200)))

    board = await leaderboards(hours=24)
    assert board["window_h"] == 24
    row = next((t for t in board["tools"] if t["tool"] == "web_search"), None)
    assert row is not None, f"trusted tool missing from {board['tools']}"
    assert row["calls"] == MIN_SAMPLE_FOR_BOARD + 2
    assert row["success_rate"] == 1.0
    assert row["wilson_lb"] > 0.0
    assert row["p50_ms"] is not None and row["p95_ms"] >= row["p50_ms"]
    assert row["top_error"] is None
    # Under-sampled tools roll into an "Others" row instead of being ranked.
    others = [t for t in board["tools"] if t["tool"].startswith("Others")]
    assert others and others[0]["calls"] == 3 and others[0]["success_rate"] is None
    assert sum(t["share_pct"] for t in board["tools"]) == pytest.approx(100.0, abs=0.5)

    totals = board["totals"]
    assert totals["runs"] == 2
    assert totals["cost_usd"] == pytest.approx(0.50)
    assert totals["wasted_spend_usd"] > 0
    assert totals["wasted_spend_usd"] == pytest.approx(0.40)

    spend_owner = {r["key"]: r for r in board["spend_by_owner"]}
    assert spend_owner["key-a"]["wasted_spend_usd"] == pytest.approx(0.40)
    assert spend_owner["key-a"]["cost_per_completed_run_usd"] == pytest.approx(0.50)


async def test_detect_recent_anomalies_finds_loop_stuck_and_cost_spike(insights_db):
    # Nothing recent -> nothing to say.
    assert await detect_recent_anomalies(hours=6) == {}

    now = _now()
    await _seed(insights_db, *_fleet_runs("cursor", 22, 0.01, now, prefix="fleet"))

    loop_steps = [AgentStep(run_id="loop-run", seq=i, kind="tool", tool="search",
                            agent="cursor", status="ok", dur_ms=20.0,
                            ts=now - timedelta(seconds=300 - i * 5))
                  for i in range(6)]
    stuck_steps = [AgentStep(run_id="stuck-run", seq=i, kind="llm", model="qwen3.8",
                             agent="cursor", status="ok", dur_ms=200.0,
                             ts=now - timedelta(seconds=600 - i * 5))
                   for i in range(5)]
    await _seed(insights_db,
                AgentRun(run_id="loop-run", agent="cursor", status="completed",
                         requests=6, errors=0, tokens_in=0, tokens_out=0,
                         cost_usd=0.0, first_ts=now - timedelta(seconds=300),
                         last_ts=now - timedelta(seconds=250)),
                AgentRun(run_id="stuck-run", agent="cursor", status="active",
                         requests=3, errors=0, tokens_in=10, tokens_out=10,
                         cost_usd=0.001, first_ts=now - timedelta(seconds=600),
                         last_ts=now - timedelta(seconds=600)),
                AgentRun(run_id="spike-run", agent="cursor", status="completed",
                         requests=20, errors=0, tokens_in=9000, tokens_out=9000,
                         cost_usd=5.0, first_ts=now - timedelta(seconds=180),
                         last_ts=now - timedelta(seconds=60)),
                AgentRun(run_id="healthy-run", agent="cursor", status="completed",
                         requests=2, errors=0, tokens_in=10, tokens_out=10,
                         cost_usd=0.011, first_ts=now - timedelta(seconds=90),
                         last_ts=now - timedelta(seconds=30)),
                AgentRun(run_id="old-run", agent="cursor", status="completed",
                         requests=1, errors=0, cost_usd=0.01,
                         first_ts=now - timedelta(days=30),
                         last_ts=now - timedelta(days=30)),
                *(loop_steps + stuck_steps))

    findings = await detect_recent_anomalies(hours=6)
    types_by_run = {rid: {f["type"] for f in found} for rid, found in findings.items()}
    assert "loop" in types_by_run.get("loop-run", set())
    assert "stuck" in types_by_run.get("stuck-run", set())
    assert "cost_spike" in types_by_run.get("spike-run", set())
    # A normal run and a run outside the window produce no findings at all.
    assert "healthy-run" not in findings
    assert "old-run" not in findings

    loop = next(f for f in findings["loop-run"] if f["type"] == "loop")
    assert loop["target"] == "search" and loop["count"] == 6
    spike = next(f for f in findings["spike-run"] if f["type"] == "cost_spike")
    assert spike["ratio"] >= 5.0
    assert spike["baseline_median_usd"] == pytest.approx(0.01, abs=0.005)


async def test_detect_recent_anomalies_surfaces_repeated_failing_step(insights_db):
    now = _now()
    failing = [AgentStep(run_id="fail-run", seq=i, kind="tool", tool="deploy",
                         agent="cursor", status="error", error="429 Too Many Requests",
                         dur_ms=15.0, ts=now - timedelta(seconds=90 - i * 5))
               for i in range(LOOP_MIN_ERROR_REPEAT)]
    await _seed(insights_db,
                AgentRun(run_id="fail-run", agent="cursor", status="active",
                         requests=3, errors=3, tokens_in=0, tokens_out=0,
                         cost_usd=0.0, first_ts=now - timedelta(seconds=100),
                         last_ts=now - timedelta(seconds=10)),
                *failing)

    findings = await detect_recent_anomalies(hours=6)
    found = findings["fail-run"]
    loop = next(f for f in found if f["type"] == "loop")
    assert loop["target"] == "deploy"
    assert loop["consecutive_errors"] == LOOP_MIN_ERROR_REPEAT
    burst = next(f for f in found if f["type"] == "error_burst")
    assert burst["count"] == LOOP_MIN_ERROR_REPEAT
    # Zero-cost run: no cost_spike opinion is invented.
    assert all(f["type"] != "cost_spike" for f in found)
