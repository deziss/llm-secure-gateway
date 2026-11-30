"""Tests for the LLM Secure Gateway SDK header contract (sdk/python)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))

from llm_gateway_sdk import (  # noqa: E402
    DezissRun,
    GatewayRun,
    agent_run,
    current_run,
    new_run_id,
    run_headers,
)

# Env var names the SDK reads in agent_run(); cleared per test for isolation.
_RUN_ENV = ("LLM_GATEWAY_RUN_ID", "DEZISS_RUN_ID")
_SESSION_ENV = ("LLM_GATEWAY_SESSION_ID", "DEZISS_SESSION_ID")


def _clear_env(monkeypatch):
    for name in _RUN_ENV + _SESSION_ENV:
        monkeypatch.delenv(name, raising=False)


def test_headers_match_gateway_contract():
    with agent_run("researcher", run_id="r-1", session_id="s-1") as run:
        assert run.headers == {
            "x-llm-gateway-run-id": "r-1",
            "x-llm-gateway-agent": "researcher",
            "x-llm-gateway-session-id": "s-1",
        }
        assert current_run() is run
        assert run_headers({"Authorization": "x"})["Authorization"] == "x"


def test_all_four_headers_present_after_handoff():
    with agent_run("researcher", run_id="r-1", session_id="s-1") as run:
        run.handoff("writer")
        assert set(run.headers) == {
            "x-llm-gateway-run-id",
            "x-llm-gateway-agent",
            "x-llm-gateway-parent-agent",
            "x-llm-gateway-session-id",
        }


def test_handoff_updates_headers_and_history():
    run = GatewayRun(run_id="r", agent="a")
    run.handoff("b")
    assert run.headers["x-llm-gateway-agent"] == "b"
    assert run.headers["x-llm-gateway-parent-agent"] == "a"
    assert run.history == [{"from": "a", "to": "b"}]


def test_child_shares_session_with_new_run_id():
    parent = GatewayRun(run_id="r1", agent="orchestrator", session_id="s")
    kid = parent.child("worker")
    assert kid.run_id != parent.run_id
    assert kid.session_id == "s" and kid.parent_agent == "orchestrator"
    assert kid.headers["x-llm-gateway-parent-agent"] == "orchestrator"
    assert kid.headers["x-llm-gateway-session-id"] == "s"


def test_no_active_run_yields_empty_headers():
    assert current_run() is None
    assert run_headers() == {}


def test_mapping_ducktype_for_openai_extra_headers():
    run = GatewayRun(run_id="r", agent="a")
    assert dict(run.items())["x-llm-gateway-run-id"] == "r"
    assert run["x-llm-gateway-agent"] == "a"
    assert set(run.keys()) == {"x-llm-gateway-run-id", "x-llm-gateway-agent"}
    assert new_run_id().startswith("run-")


def test_agent_run_reads_new_env_vars(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("LLM_GATEWAY_RUN_ID", "r-env")
    monkeypatch.setenv("LLM_GATEWAY_SESSION_ID", "s-env")
    with agent_run("worker") as run:
        assert run.run_id == "r-env"
        assert run.session_id == "s-env"
        assert run.headers["x-llm-gateway-run-id"] == "r-env"
        assert run.headers["x-llm-gateway-session-id"] == "s-env"


def test_legacy_env_vars_still_honoured(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("DEZISS_RUN_ID", "r-legacy")
    monkeypatch.setenv("DEZISS_SESSION_ID", "s-legacy")
    with agent_run("worker") as run:
        assert run.run_id == "r-legacy"
        assert run.session_id == "s-legacy"


def test_new_env_vars_win_over_legacy(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("LLM_GATEWAY_RUN_ID", "r-new")
    monkeypatch.setenv("DEZISS_RUN_ID", "r-legacy")
    monkeypatch.setenv("LLM_GATEWAY_SESSION_ID", "s-new")
    monkeypatch.setenv("DEZISS_SESSION_ID", "s-legacy")
    with agent_run("worker") as run:
        assert run.run_id == "r-new"
        assert run.session_id == "s-new"


def test_explicit_args_win_over_env(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("LLM_GATEWAY_RUN_ID", "r-env")
    monkeypatch.setenv("LLM_GATEWAY_SESSION_ID", "s-env")
    with agent_run("worker", run_id="r-explicit", session_id="s-explicit") as run:
        assert run.run_id == "r-explicit"
        assert run.session_id == "s-explicit"


def test_deziss_run_alias_still_works():
    assert DezissRun is GatewayRun
    run = DezissRun(run_id="r", agent="a")
    assert isinstance(run, GatewayRun)
    assert run.headers["x-llm-gateway-run-id"] == "r"


def test_current_run_reset_after_context_manager():
    with agent_run("worker", run_id="r-1") as run:
        assert current_run() is run
    assert current_run() is None
    assert run_headers() == {}


def test_set_default_base_url_uses_new_env_var(monkeypatch):
    from llm_gateway_sdk import set_default_base_url

    monkeypatch.delenv("LLM_GATEWAY_BASE_URL", raising=False)
    set_default_base_url("http://gateway:6130/v1")
    assert os.environ["LLM_GATEWAY_BASE_URL"] == "http://gateway:6130/v1"
