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


def test_timestamps_are_whole_seconds_and_stable_between_polls(monkeypatch):
    import llm_gateway.observability.store as store_mod
    c = Clock(5000.25)
    wall = {"t": 1_800_000_000.6}
    monkeypatch.setattr(store_mod.time, "time", lambda: wall["t"])
    st = LiveStats(clock=c)
    st.dispatch(KEY, now=c.t)
    a = [p["timestamp"] for p in _points(st)]
    c.t += 0.3  # same monotonic second, later poll; wall clock moves with it
    wall["t"] += 0.3
    b = [p["timestamp"] for p in _points(st)]
    assert a == b and all("." not in t for t in a)


def test_merge_1s_history_sums_counts_and_fills_gauges():
    from llm_gateway.observability.store import merge_1s_history

    def m(points):
        return [{"server": "srv", "model": "m", "summary": {"peak_rps": 0.0}, "series": points}]

    ts = ["2026-12-14T10:00:00", "2026-12-14T10:00:01"]
    local = m([{"timestamp": ts[0], "requests": 1, "tok_s": 10.0, "ttft_p50_ms": 100.0, "kv_cache_pct": None},
               {"timestamp": ts[1], "requests": 0, "tok_s": 0.0, "ttft_p50_ms": None, "kv_cache_pct": None}])
    remote = m([{"timestamp": ts[0], "requests": 2, "tok_s": 5.0, "ttft_p50_ms": 300.0, "kv_cache_pct": 40.0},
                {"timestamp": ts[1], "requests": 1, "tok_s": 7.0, "ttft_p50_ms": 50.0, "kv_cache_pct": 41.0},
                {"timestamp": "2026-12-14T10:00:02", "requests": 9}])
    out = merge_1s_history(local, [remote])
    s0, s1 = out[0]["series"]
    assert len(out[0]["series"]) == 2  # the local window decides the seconds shown
    assert s0["requests"] == 3 and s0["tok_s"] == 15.0 and s0["ttft_p50_ms"] == 200.0 and s0["kv_cache_pct"] == 40.0
    assert s1["requests"] == 1 and s1["ttft_p50_ms"] == 50.0 and s1["kv_cache_pct"] == 41.0
    assert out[0]["summary"]["peak_rps"] == 3.0
    assert local[0]["series"][0]["requests"] == 1  # inputs untouched


def test_merge_adds_models_only_a_remote_served():
    from llm_gateway.observability.store import merge_1s_history
    out = merge_1s_history([], [[{"server": "s2", "model": "x", "series": []}]])
    assert [(r["server"], r["model"]) for r in out] == [("s2", "x")]
