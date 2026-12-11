import pytest
from llm_gateway.observability.internal_llm import record_internal_llm_call
from llm_gateway.observability.traces import RequestTrace


@pytest.fixture
def fresh_buffer(monkeypatch):
    """Isolate from other tests: swap in an empty trace ring buffer."""
    from llm_gateway.observability import traces as traces_mod

    buf = traces_mod.TraceRingBuffer(capacity=50)
    monkeypatch.setattr(traces_mod, "_global_trace_buffer", buf)
    return buf


def test_records_internal_trace_with_usage_tokens(fresh_buffer):
    record_internal_llm_call(
        component="vision", model="llava-1.6", provider="openai", status_code=200,
        duration_ms=412.5,
        response={"usage": {"prompt_tokens": 300, "completion_tokens": 45,
                            "total_tokens": 345}},
    )
    traces = fresh_buffer.get_all()
    assert len(traces) == 1
    t = traces[0]
    assert t.kind == "internal"
    assert t.model == "llava-1.6"
    assert t.input_tokens == 300 and t.output_tokens == 45 and t.total_tokens == 345
    assert t.status_code == 200
    assert t.request_id.startswith("gw-")


def test_never_raises_on_garbage_input(fresh_buffer):
    record_internal_llm_call(component="audio_bridge", model=None, response="not-a-dict")
    record_internal_llm_call(component="reports_narration", model=1, duration_ms=None,
                             response={"usage": "junk"}, status_code=None)
    record_internal_llm_call(component="context_recovery", model="m",
                             response={"usage": {"prompt_tokens": "x",
                                                 "total_tokens": None}})
    assert len(fresh_buffer.get_all()) == 3


def test_phase_named_after_component(fresh_buffer):
    record_internal_llm_call(component="empty_reply_recovery", model="gpt-4o",
                             duration_ms=1500.0, status_code=502,
                             error_type="RuntimeError")
    t = fresh_buffer.get_all()[0]
    assert t.kind == "internal"
    assert list(t.phases.keys()) == ["gateway.empty_reply_recovery"]
    assert t.phases["gateway.empty_reply_recovery"] == pytest.approx(1.5)
    assert t.error_type == "RuntimeError"
