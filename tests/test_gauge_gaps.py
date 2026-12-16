"""Gauges the engine never reports read as "no data", not 0 (scrape -> rollup -> history)."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from llm_gateway.models import ModelTelemetryRollup
from llm_gateway.observability.api import _downsample_rollups
from llm_gateway.observability.store import LiveStats, gauge_average
from llm_gateway.services.telemetry_rollup import (
    _aggregate_model_rows,
    _summarize_model_buckets,
)

T0 = datetime(2026, 12, 1, 10, 0, 0)


def _row(**kw):
    """Minimal rollup-shaped row; every field the summarisers read defaults to 0."""
    base = dict(
        bucket_time=T0, server="srv", server_type="vllm-router", model="m",
        requests=0, errors=0, prompt_tokens=0, completion_tokens=0, total_tokens=0,
        ttft_count=0, ttft_p50_ms=None, ttft_p90_ms=None, ttft_hist=None,
        itl_count=0, itl_sum_ms=0.0, decode_n=0, decode_tps_sum=0.0,
        waiting_sum=0, generating_sum=0, samples_count=0,
        server_rps_sum=0.0, server_tok_s_sum=0.0,
        server_running_sum=0, server_waiting_sum=0, server_scrape_count=0,
        server_running_count=0, server_waiting_count=0, kv_cache_count=0,
        kv_cache_pct_sum=0.0, prefix_hit_pct_sum=0.0, prefix_hit_count=0,
        spec_accept_pct_sum=0.0, spec_accept_count=0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_gauge_average_counts_and_legacy_fallback():
    rows = [
        _row(kv_cache_pct_sum=40.0, kv_cache_count=1, server_scrape_count=1),
        _row(kv_cache_pct_sum=60.0, kv_cache_count=1, server_scrape_count=2),
    ]
    assert gauge_average(rows, "kv_cache_pct_sum", "kv_cache_count") == 50.0
    # Legacy row: no count, sum divided by scrape count.
    legacy = [_row(kv_cache_pct_sum=45.0, server_scrape_count=10)]
    assert gauge_average(legacy, "kv_cache_pct_sum", "kv_cache_count") == 4.5
    # Never reported: no count, no sum -> None, even with scrapes.
    silent = [_row(server_scrape_count=10)]
    assert gauge_average(silent, "kv_cache_pct_sum", "kv_cache_count") is None
    # Mixed legacy + new rows combine per row.
    mixed = [
        _row(kv_cache_pct_sum=45.0, server_scrape_count=10),
        _row(kv_cache_pct_sum=30.0, kv_cache_count=3, server_scrape_count=3),
    ]
    assert gauge_average(mixed, "kv_cache_pct_sum", "kv_cache_count") == pytest.approx(75.0 / 13, abs=0.01)


def test_store_router_case_kv_none_stays_none():
    st = LiveStats()
    for _ in range(3):
        st.record_server_scrape(
            "router", "vllm-router", "m",
            server_running=2, server_waiting=None, kv_cache_pct=None, now=T0,
        )
    (r,) = st.get_minute_rollups()
    assert r["server_scrape_count"] == 3
    assert r["kv_cache_count"] == 0 and r["kv_cache_pct_sum"] == 0.0
    assert r["server_waiting_count"] == 0 and r["server_waiting_sum"] == 0
    assert r["server_running_count"] == 3 and r["server_running_sum"] == 6

    rows = [ModelTelemetryRollup(**{**r, "bucket_time": T0, "ttft_hist": r["ttft_hist"]})]
    summary, series = _downsample_rollups(rows, T0, T0.replace(minute=5), 60, 300.0)
    assert series[0]["kv_cache_pct"] is None
    assert series[0]["server_waiting"] is None
    assert series[0]["server_running"] == 2
    assert summary["kv_cache_pct_avg"] is None
    assert summary["server_waiting_avg"] is None


def test_store_mixed_scrapes_average_only_reported_samples():
    st = LiveStats()
    st.record_server_scrape("s", "vllm", "m", kv_cache_pct=40.0, now=T0)
    st.record_server_scrape("s", "vllm", "m", kv_cache_pct=None, now=T0)
    (r,) = st.get_minute_rollups()
    assert r["server_scrape_count"] == 2
    assert r["kv_cache_count"] == 1
    summary, series = _summarize_model_buckets(
        [_row(**{k: v for k, v in r.items() if k != "ttft_hist"}, ttft_hist=None)],
        T0, T0.replace(minute=5), 60, 300.0,
    )
    assert series[0]["kv_cache_pct"] == 40.0  # not 20.0
    assert summary["kv_cache_pct_avg"] == 40.0


def test_rollup_tiers_sum_gauge_counts():
    rows = [
        _row(bucket_time=T0, server_running_sum=6, server_running_count=3, server_scrape_count=3),
        _row(bucket_time=T0.replace(minute=1), server_running_sum=4, server_running_count=2,
             server_scrape_count=2),
    ]
    (agg,) = _aggregate_model_rows(rows, lambda t: t.replace(minute=0))
    assert agg["server_running_count"] == 5
    assert agg["server_running_sum"] == 10
    summary, _ = _summarize_model_buckets(
        [SimpleNamespace(**{**agg, "ttft_hist": None})], T0, T0.replace(minute=5), 60, 300.0,
    )
    assert summary["server_running_avg"] == 2.0
    assert summary["kv_cache_pct_avg"] is None
