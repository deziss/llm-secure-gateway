"""Prefix-cache and speculative-decoding efficiency surfacing.

"If a model was deployed with prefix caching / speculative decoding, is it
paying off?" is answered here: the scraper turns raw engine counters into
cumulative and windowed ratios, the poller rolls the windowed ratio into
minute history, and metric_notes explains every dash. These tests pin the
math, the notes, and the rollup averaging.
"""
import asyncio

import pytest

from llm_gateway.observability.collect import servers
from llm_gateway.observability.collect.servers import (
    NOTE_PREFIX_DISABLED,
    NOTE_PREFIX_IDLE,
    NOTE_PREFIX_ON_NO_COUNTERS,
    NOTE_SPEC_ON_NO_COUNTERS,
    NOTE_PREFIX_UNSUPPORTED,
    NOTE_SPEC_NO_TRAFFIC,
    NOTE_SPEC_OFF,
    metric_notes,
)
from llm_gateway.observability.store import LiveStats


class _Resp:
    status_code = 200

    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self):
        pass


class _Client:
    """Minimal stand-in for httpx.AsyncClient returning canned bodies per URL."""

    def __init__(self, body):
        self._body = body

    async def get(self, url, headers=None):
        body = self._body(url) if callable(self._body) else self._body
        return _Resp(body)


ENGINE_BASE = """vllm:num_requests_running{model_name="qwen"} 2
vllm:kv_cache_usage_perc{model_name="qwen"} 0.42
vllm:generation_tokens_total{model_name="qwen"} 5000
vllm:request_success_total{model_name="qwen"} 10
"""

ENGINE_EFF1 = ENGINE_BASE + """vllm:prefix_cache_queries_total{model_name="qwen"} 1000
vllm:prefix_cache_hits_total{model_name="qwen"} 350
vllm:spec_decode_num_drafts_total{model_name="qwen"} 100
vllm:spec_decode_num_draft_tokens_total{model_name="qwen"} 300
vllm:spec_decode_num_accepted_tokens_total{model_name="qwen"} 120
"""

ENGINE_EFF2 = (ENGINE_EFF1
               .replace('prefix_cache_queries_total{model_name="qwen"} 1000',
                        'prefix_cache_queries_total{model_name="qwen"} 2000')
               .replace('prefix_cache_hits_total{model_name="qwen"} 350',
                        'prefix_cache_hits_total{model_name="qwen"} 950')
               .replace('spec_decode_num_drafts_total{model_name="qwen"} 100',
                        'spec_decode_num_drafts_total{model_name="qwen"} 200')
               .replace('spec_decode_num_draft_tokens_total{model_name="qwen"} 300',
                        'spec_decode_num_draft_tokens_total{model_name="qwen"} 700')
               .replace('spec_decode_num_accepted_tokens_total{model_name="qwen"} 120',
                        'spec_decode_num_accepted_tokens_total{model_name="qwen"} 320'))


@pytest.fixture(autouse=True)
def _clear_scrape_state():
    servers._eff_prev.clear()
    servers._prev_series.clear()
    servers._prev_counters.clear()
    yield
    servers._eff_prev.clear()
    servers._prev_series.clear()
    servers._prev_counters.clear()


def _scrape(body, target, now):
    return asyncio.run(servers.scrape_server(_Client(body), target, now=now))


_VLLM_TARGET = {"name": "s1", "base_url": "http://x:8000", "server_type": "vllm", "models": ["qwen"]}


def test_plain_engine_cumulative_and_windowed_ratios():
    first = _scrape(ENGINE_EFF1, _VLLM_TARGET, 100.0)
    assert first["status"] == "ok"
    m = first["model_stats"]["qwen"]
    assert m["eff_prefix_counters"] is True
    assert m["eff_prefix_hit_pct"] == 35.0          # 350/1000 since start
    assert m["eff_prefix_hit_pct_win"] is None      # no previous scrape to diff
    assert m["eff_spec_enabled"] is True
    assert m["eff_spec_accept_pct"] == 40.0         # 120/300
    assert m["eff_spec_tokens_per_draft"] == 2.2    # 1 + 120/100
    # Server-level totals carry the same figures.
    assert first["eff_prefix_hit_pct"] == 35.0
    assert first["eff_spec_accept_pct"] == 40.0

    second = _scrape(ENGINE_EFF2, _VLLM_TARGET, 160.0)
    m2 = second["model_stats"]["qwen"]
    assert m2["eff_prefix_hit_pct"] == 47.5          # 950/2000
    assert m2["eff_prefix_hit_pct_win"] == 60.0      # (950-350)/(2000-1000)
    assert m2["eff_prefix_queries_win"] == 1000.0
    assert m2["eff_spec_accept_pct"] == pytest.approx(45.7)  # 320/700
    assert m2["eff_spec_accept_pct_win"] == 50.0     # 200/400
    assert m2["eff_spec_drafts_win"] == 100.0
    # Window beats cumulative for mean acceptance length once traffic moved.
    assert m2["eff_spec_tokens_per_draft"] == 3.0    # 1 + 200/100 (window)


def test_counter_reset_yields_no_window():
    _scrape(ENGINE_EFF2, _VLLM_TARGET, 100.0)
    after_reset = _scrape(ENGINE_EFF1, _VLLM_TARGET, 160.0)  # counters went backwards
    m = after_reset["model_stats"]["qwen"]
    assert m["eff_prefix_hit_pct"] == 35.0     # cumulative still sane
    assert m["eff_prefix_hit_pct_win"] is None  # window refused across reset


def test_engine_without_counters_and_spec_off_explains_dashes():
    stat = _scrape(ENGINE_BASE, _VLLM_TARGET, 100.0)
    assert stat["status"] == "ok"
    assert stat["eff_prefix_counters"] is None
    assert stat["eff_prefix_hit_pct"] is None
    assert stat["eff_spec_enabled"] is None
    notes = stat["metric_notes"]
    assert notes["eff_prefix_hit_pct"] == NOTE_PREFIX_UNSUPPORTED
    assert notes["eff_spec_accept_pct"] == NOTE_SPEC_OFF


def test_prefix_counters_present_but_idle():
    body = (ENGINE_BASE + 'vllm:prefix_cache_queries_total{model_name="qwen"} 0\n'
            'vllm:prefix_cache_hits_total{model_name="qwen"} 0\n')
    stat = _scrape(body, _VLLM_TARGET, 100.0)
    assert stat["eff_prefix_counters"] is True
    assert stat["eff_prefix_hit_pct"] is None      # no lookups yet
    assert stat["metric_notes"]["eff_prefix_hit_pct"] == NOTE_PREFIX_IDLE


def test_spec_enabled_but_no_accept_ratio_yet():
    body = ENGINE_BASE + 'vllm:spec_decode_num_drafts_total{model_name="qwen"} 5\n'
    stat = _scrape(body, _VLLM_TARGET, 100.0)
    assert stat["eff_spec_enabled"] is True
    assert stat["eff_spec_accept_pct"] is None
    assert stat["metric_notes"]["eff_spec_accept_pct"] == NOTE_SPEC_NO_TRAFFIC


ROUTER_BODY = """vllm:healthy_pods_total{server="http://qwen.internal:8000"} 1
vllm:num_incoming_requests_total{model="qwen-2.5"} 50
vllm:num_requests_running{server="http://qwen.internal:8000"} 2
vllm:output_tokens_total{server="http://qwen.internal:8000"} 400
vllm:gpu_prefix_cache_hit_rate{server="http://qwen.internal:8000"} 0.42
vllm:prefix_cache_queries_total{server="http://qwen.internal:8000"} 1000
vllm:prefix_cache_hits_total{server="http://qwen.internal:8000"} 400
"""


def test_router_per_engine_and_model_efficiency():
    stat = _scrape(ROUTER_BODY, {"name": "r1", "base_url": "http://r:8000",
                                 "server_type": "vllm", "models": ["qwen-2.5"]}, 100.0)
    assert stat["status"] == "ok"
    assert stat["kind"] == "vllm-router"
    eng = stat["engines"][0]
    assert eng["eff_prefix_hit_pct"] == 40.0     # counters win; gauge only backs them up
    assert eng["eff_prefix_hit_pct_win"] is None
    m = stat["model_stats"]["qwen-2.5"]
    assert m["eff_prefix_hit_pct"] == 40.0       # counters summed over its engines
    assert m["eff_prefix_counters"] is True
    assert m["eff_spec_enabled"] is None
    assert stat["metric_notes"]["eff_spec_accept_pct"] == NOTE_SPEC_OFF


def test_router_gauge_only_fallback():
    body = """vllm:healthy_pods_total{server="http://qwen.internal:8000"} 1
vllm:num_requests_running{server="http://qwen.internal:8000"} 1
vllm:output_tokens_total{server="http://qwen.internal:8000"} 10
vllm:gpu_prefix_cache_hit_rate{server="http://qwen.internal:8000"} 0.55
"""
    stat = _scrape(body, {"name": "r2", "base_url": "http://r:8000",
                          "server_type": "vllm", "models": ["qwen-2.5"]}, 100.0)
    assert stat["eff_prefix_hit_pct"] == 55.0
    assert stat["eff_prefix_counters"] is True
    assert "eff_prefix_hit_pct" not in stat["metric_notes"]


def test_metric_notes_backwards_compatible_without_stat():
    notes = metric_notes("vllm")   # old call shape still works
    assert notes.get("itl_ms")


def test_rollup_averages_use_their_own_counts():
    """Engines that never report prefix/spec figures must not dilute the mean."""
    from llm_gateway.observability.collect.poller import _first_num

    assert _first_num({"eff_prefix_hit_pct_win": None, "eff_prefix_hit_pct": 30.0},
                      "eff_prefix_hit_pct_win", "eff_prefix_hit_pct") == 30.0
    assert _first_num({"eff_prefix_hit_pct_win": 60.0, "eff_prefix_hit_pct": 30.0},
                      "eff_prefix_hit_pct_win", "eff_prefix_hit_pct") == 60.0

    st = LiveStats()
    # Minute A: one vLLM scrape with a hit ratio, one ollama scrape without.
    st.record_server_scrape("vl", "vllm", "qwen", kv_cache_pct=50.0,
                            prefix_hit_pct=80.0, now=1_765_000_000.0)
    st.record_server_scrape("ol", "ollama", "llama", kv_cache_pct=None,
                            prefix_hit_pct=None, now=1_765_000_000.0)
    rows = {r["server"]: r for r in st.get_minute_rollups()}
    assert rows["vl"]["prefix_hit_pct_sum"] == 80.0
    assert rows["vl"]["prefix_hit_count"] == 1
    assert rows["ol"]["prefix_hit_count"] == 0
    assert rows["ol"]["server_scrape_count"] == 1  # scrape count keeps its old meaning


def test_deploy_flags_from_agent_sharpen_the_efficiency_notes():
    """What the agent read off the command line turns a hedged note into a statement of fact."""
    no_counters = {"eff_prefix_counters": None, "eff_prefix_hit_pct": None, "eff_spec_enabled": None}
    on = metric_notes("vllm", no_counters, {"deploy_prefix_caching": True, "deploy_spec_decode": True})
    assert on["eff_prefix_hit_pct"] == NOTE_PREFIX_ON_NO_COUNTERS
    assert on["eff_spec_accept_pct"] == NOTE_SPEC_ON_NO_COUNTERS

    off = metric_notes("vllm", no_counters, {"deploy_prefix_caching": False})
    assert off["eff_prefix_hit_pct"] == NOTE_PREFIX_DISABLED
    assert off["eff_spec_accept_pct"] == NOTE_SPEC_OFF  # unknown speculation keeps the old wording

    unknown = metric_notes("vllm", no_counters, {"deploy_prefix_caching": None})
    assert unknown["eff_prefix_hit_pct"] == NOTE_PREFIX_UNSUPPORTED
    # Counters published means the command line has nothing left to explain.
    running = {"eff_prefix_counters": True, "eff_prefix_hit_pct": None, "eff_spec_enabled": True}
    idle = metric_notes("vllm", running, {"deploy_prefix_caching": False, "deploy_spec_decode": True})
    assert idle["eff_prefix_hit_pct"] == NOTE_PREFIX_IDLE
    assert idle["eff_spec_accept_pct"] == NOTE_SPEC_NO_TRAFFIC
    assert metric_notes("vllm") == metric_notes("vllm", None, None)


def test_router_kv_cache_when_exposed():
    body = """vllm:healthy_pods_total{server="http://qwen.internal:8000"} 1
vllm:num_requests_running{server="http://qwen.internal:8000"} 2
vllm:num_requests_waiting{server="http://qwen.internal:8000"} 1
vllm:kv_cache_usage_perc{server="http://qwen.internal:8000"} 0.375
"""
    stat = _scrape(body, {"name": "r3", "base_url": "http://r:8000",
                          "server_type": "vllm", "models": ["qwen-2.5"]}, 100.0)
    assert stat["kv_cache_pct"] == 37.5
    assert stat["waiting"] == 1
    assert stat["engines"][0]["kv_cache_pct"] == 37.5
    assert stat["model_stats"]["qwen-2.5"]["kv_cache_pct"] == 37.5
