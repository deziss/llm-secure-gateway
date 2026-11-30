"""Agent-run attribution: header/body signals plus the opt-in per-key fallback."""
import os
from datetime import datetime, timedelta, timezone

from llm_gateway.observability.agents import (
    RUN_IDLE_COMPLETE_S,
    _effective_status,
    extract_run_context,
)


def _hdrs(**kw):
    return {k.replace("_", "-").lower(): v for k, v in kw.items()}


def test_no_signals_no_owner_returns_none(monkeypatch):
    monkeypatch.delenv("AGENT_RUN_FALLBACK_KEYS", raising=False)
    assert extract_run_context({}, {"messages": []}) is None


def test_no_signals_anon_owner_still_none_even_with_fallback(monkeypatch):
    monkeypatch.setenv("AGENT_RUN_FALLBACK_KEYS", "true")
    # Fallback needs a known API-key owner; anonymous stays unattributed.
    assert extract_run_context({}, {"messages": []}, agent_name="cursor",
                               owner_id=None) is None


def test_body_user_signal_groups_run():
    ctx = extract_run_context({}, {"user": "u-123"}, agent_name="cursor", owner_id="k1")
    assert ctx is not None
    assert ctx["session_key"] == "u-123"
    assert ctx["agent"] == "cursor"
    # deterministic
    ctx2 = extract_run_context({}, {"user": "u-123"}, agent_name="cursor", owner_id="k1")
    assert ctx2["run_id"] == ctx["run_id"]


def test_header_session_and_agent_signal():
    ctx = extract_run_context(
        _hdrs(x_llm_gateway_session_id="s-9", x_llm_gateway_agent="aider"),
        {}, owner_id="k1")
    assert ctx["session_key"] == "s-9"
    assert ctx["agent"] == "aider"


def test_legacy_deziss_headers_still_accepted():
    ctx = extract_run_context(_hdrs(x_deziss_session_id="s-9", x_deziss_agent="aider"),
                              {}, owner_id="k1")
    assert ctx is not None
    assert ctx["session_key"] == "s-9"
    assert ctx["agent"] == "aider"
    # canonical headers win when both spellings are present
    ctx2 = extract_run_context(
        _hdrs(x_deziss_run_id="legacy-run", x_llm_gateway_run_id="new-run"),
        {}, owner_id="k1")
    assert ctx2["run_id"] == "new-run"


def test_fallback_disabled_no_session_returns_none(monkeypatch):
    monkeypatch.delenv("AGENT_RUN_FALLBACK_KEYS", raising=False)
    ctx = extract_run_context({}, {"messages": []}, agent_name="cline", owner_id="alice")
    assert ctx is None


def test_fallback_enabled_folds_into_per_key_run(monkeypatch):
    monkeypatch.setenv("AGENT_RUN_FALLBACK_KEYS", "true")
    monkeypatch.setenv("AGENT_RUN_FALLBACK_WINDOW_MIN", "60")
    ctx = extract_run_context({}, {"messages": []}, agent_name="generic", owner_id="alice")
    assert ctx is not None
    assert ctx["agent"] == "generic"  # undetected clients keep the "generic" label
    assert ctx["session_key"].startswith("key:alice:")
    # stable within the same window
    ctx2 = extract_run_context({}, {"messages": []}, agent_name="generic", owner_id="alice")
    assert ctx2["run_id"] == ctx["run_id"]
    # different owners -> different runs
    ctx3 = extract_run_context({}, {"messages": []}, agent_name="generic", owner_id="bob")
    assert ctx3["run_id"] != ctx["run_id"]


def test_effective_status_completes_idle_active_runs():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    fresh = now - timedelta(seconds=10)
    stale = now - timedelta(seconds=RUN_IDLE_COMPLETE_S + 10)
    assert _effective_status("active", fresh) == "active"
    assert _effective_status("active", stale) == "completed"
    assert _effective_status("failed", stale) == "failed"
    assert _effective_status("completed", fresh) == "completed"
