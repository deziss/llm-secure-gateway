"""Per-second (1s) history: TTFT at first token, ITL, forward-filled server gauges, real tok/s."""
from llm_gateway.observability.store import GAUGE_STALE_S, LiveStats


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


KEY = ("srv", "vllm", "m")


def _points(st):
    return st.get_1s_history(server="srv", model="m")[0]["series"]


def test_ttft_lands_in_first_token_second_not_finish_second():
    c = Clock()
    st = LiveStats(clock=c)
    st.dispatch(KEY, now=c.t)
    c.t += 2.0
    st.first_token(KEY, now=c.t, ttft=2.0)
    first_sec = int(c.t)
    c.t += 20.0
    st.finish(KEY, was_generating=True, success=True, output_tokens=100, ttft=2.0,
              decode_seconds=20.0, ttft_recorded_live=True, now=c.t)
    pts = _points(st)
    with_ttft = [p for p in pts if p["ttft_p50_ms"] is not None]
    assert len(with_ttft) == 1
    assert with_ttft[0]["sec_offset"] == first_sec - int(c.t)
    assert with_ttft[0]["ttft_p50_ms"] == 2000.0 and with_ttft[0]["ttft_avg_ms"] == 2000.0
    assert pts[-1]["itl_ms"] is not None
    assert pts[-1]["tok_s"] == 100.0


def test_finish_without_live_ttft_still_records_it():
    c = Clock()
    st = LiveStats(clock=c)
    st.dispatch(KEY, now=c.t)
    st.finish(KEY, was_generating=False, success=True, ttft=0.5, now=c.t)
    assert _points(st)[-1]["ttft_p50_ms"] == 500.0


def test_server_gauges_forward_fill_and_go_stale():
    c = Clock()
    st = LiveStats(clock=c)
    st.dispatch(KEY, now=c.t)
    st.record_server_scrape("srv", "vllm", "m", server_running=3, server_waiting=1, kv_cache_pct=42.0)
    scrape_sec = int(c.t)
    c.t += 5
    pts = _points(st)
    filled = [p for p in pts if p["kv_cache_pct"] is not None]
    assert filled and filled[0]["sec_offset"] == scrape_sec - int(c.t)
    assert pts[-1]["kv_cache_pct"] == 42.0 and pts[-1]["server_running"] == 3
    c.t += GAUGE_STALE_S + 1
    st.dispatch(KEY, now=c.t)
    assert _points(st)[-1]["kv_cache_pct"] is None


def test_router_without_kv_keeps_kv_none():
    c = Clock()
    st = LiveStats(clock=c)
    st.dispatch(KEY, now=c.t)
    st.record_server_scrape("srv", "vllm", "m", server_running=2, server_waiting=None, kv_cache_pct=None)
    p = _points(st)[-1]
    assert p["server_running"] == 2 and p["kv_cache_pct"] is None and p["server_waiting"] is None
