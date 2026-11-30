"""Router metric notes and gateway-measured live ITL.

The dash in a KV-cache / waiting / ITL cell must either hold a number or come
with an explanation. These tests pin both halves: the notes the scraper
attaches for a production-stack router, and the live inter-token latency the
gateway derives from streaming responses so the column is not blank when the
engine reports none.
"""
from datetime import datetime

from llm_gateway.observability.collect.servers import metric_notes
from llm_gateway.observability.store import LiveStats


def test_vllm_router_metric_notes_explain_known_blanks():
    notes = metric_notes("vllm-router")
    # Exactly the cells the router cannot report get an explanation.
    assert "server_waiting" in notes
    assert "kv_cache_pct" in notes
    assert "itl_ms" in notes


def test_metric_notes_empty_for_unknown_kind():
    assert metric_notes(None) == {}
    assert metric_notes("something-new") == {}


def test_live_snapshot_reports_measured_itl():
    st = LiveStats()
    key = ("srv-1", "vllm", "qwen3.8")
    now_dt = datetime(2026, 11, 5, 12, 0, 15)

    st.dispatch(key, now=now_dt)
    st.finish(
        key,
        was_generating=True,
        success=True,
        output_tokens=101,
        decode_seconds=5.0,  # 5 s decode over 100 gaps -> 50 ms/token
        itl_ms=None,
        now=now_dt,
    )

    rows = st.snapshot()
    row = next(r for r in rows if r["model"] == "qwen3.8")
    assert row["itl_ms"] == 50.0


def test_live_snapshot_prefers_explicit_itl():
    st = LiveStats()
    key = ("srv-2", "ollama", "llama3")
    now_dt = datetime(2026, 11, 5, 12, 0, 15)

    st.dispatch(key, now=now_dt)
    st.finish(
        key,
        was_generating=True,
        success=True,
        output_tokens=50,
        decode_seconds=1.0,
        itl_ms=12.5,
        now=now_dt,
    )

    row = next(r for r in st.snapshot() if r["model"] == "llama3")
    assert row["itl_ms"] == 12.5


def test_live_itl_absent_without_streaming_traffic():
    st = LiveStats()
    key = ("srv-3", "vllm", "m")
    now_dt = datetime(2026, 11, 5, 12, 0, 15)
    st.dispatch(key, now=now_dt)
    st.finish(key, was_generating=True, success=True, output_tokens=1, now=now_dt)

    row = next(r for r in st.snapshot() if r["model"] == "m")
    # Non-streaming single-token completions have no inter-token gap to measure.
    assert row["itl_ms"] is None


def test_1s_history_summary_carries_itl():
    st = LiveStats()
    key = ("srv-4", "vllm", "m2")
    now_dt = datetime(2026, 11, 5, 12, 0, 15)
    st.dispatch(key, now=now_dt)
    st.finish(key, was_generating=True, success=True, output_tokens=21,
              decode_seconds=1.0, now=now_dt)  # 1 s over 20 gaps -> 50 ms/token

    hist = st.get_1s_history(server="srv-4", model="m2")
    summaries = [b["summary"] for b in hist if b.get("summary")]
    assert any(s.get("itl_ms") == 50.0 for s in summaries)
