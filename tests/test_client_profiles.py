"""Per-client-agent output profiles: detection, validation, request shaping."""
import json

import pytest

from llm_gateway.services import client_profiles as cp
from llm_gateway.services.agent_detector import detect_client, detect_coding_agent


@pytest.mark.parametrize("ua,agent", [
    ("codex_cli_rs/0.46.0 (Linux 6.8; x86_64) xterm", "codex"),
    ("GeminiCLI/0.9.0 (linux; x64)", "gemini-cli"),
    ("Mozilla/5.0 antigravity/1.11.2 Chrome/138", "antigravity"),
    ("claude-cli/2.0.14 (external, cli)", "claude-code"),
    ("OpenAI/Python 1.109.1", "openai-sdk"),
    ("opencode/0.15.2 ai-sdk/5", "opencode"),
    ("openclaw/1.0.3", "openclaw"),
    ("GitHubCopilotChat/0.31.0", "copilot"),
    ("ChatGPT/1.2025.300 (Mac OS X)", "chatgpt"),
    ("Cline/3.2.0", "cline"),
    ("aider/0.80.0", "aider"),
    ("curl/8.5.0", "generic"),
])
def test_detection(ua, agent):
    assert detect_coding_agent(ua)[0] == agent


def test_explicit_header_wins():
    assert detect_client({"x-llm-gateway-client": "Codex/1.2", "user-agent": "OpenAI/Python 1.0"}) == ("codex", "1.2")


def test_profiles_off_by_default_and_recommended_prefilled():
    p = cp.effective("copilot", {}, None)
    assert p["enabled"] is False and p["thinking"] == "strip"
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "store": True}
    assert cp.apply_request(body, p) == (body, [])


def test_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        cp.validate({"codex": {"thinking": "explode"}}, partial=True)
    with pytest.raises(ValueError):
        cp.validate({"nope": {"enabled": True}}, partial=True)
    with pytest.raises(ValueError):
        cp.validate({"codex": {"drop_params": ["messages"]}}, partial=True)
    with pytest.raises(ValueError):
        cp.validate({"codex": {"max_output_tokens": 0}}, partial=True)
    assert cp.parse_setting("{not json") == {}


def test_project_overrides_global_field_by_field():
    g = cp.validate({"codex": {"enabled": True, "concise": True}}, partial=True)
    proj = cp.validate({"codex": {"concise": False, "max_output_tokens": 2000}}, partial=True)
    p = cp.effective("codex", g, proj)
    assert p["enabled"] is True and p["concise"] is False and p["max_output_tokens"] == 2000
    assert p["thinking"] == "reasoning_field"  # recommended default kept


def test_apply_openai_shapes_body():
    p = {**cp.default_profile("codex"), "enabled": True, "concise": True, "max_output_tokens": 1000}
    body = {"model": "m", "stream": True, "store": True, "metadata": {"a": 1}, "max_tokens": 4000,
            "messages": [{"role": "system", "content": "you are codex"}, {"role": "user", "content": "hi"}]}
    out, applied = cp.apply_request(body, p, style="openai")
    assert "store" not in out and "metadata" not in out
    assert out["stream_options"] == {"include_usage": True}
    assert cp.CONCISE_INSTRUCTION in out["messages"][0]["content"]
    assert out["max_tokens"] == 1000
    assert body["max_tokens"] == 4000 and "store" in body  # input untouched
    assert "concise" in applied and "stream_usage" in applied


def test_apply_openai_adds_system_and_cap_when_missing():
    p = {**cp.default_profile("generic"), "enabled": True, "concise": True, "max_output_tokens": 500}
    out, _ = cp.apply_request({"messages": [{"role": "user", "content": "hi"}]}, p)
    assert out["messages"][0] == {"role": "system", "content": cp.CONCISE_INSTRUCTION}
    assert out["max_tokens"] == 500
    # idempotent
    again, _ = cp.apply_request(out, p)
    assert sum(1 for m in again["messages"] if m["role"] == "system") == 1


def test_apply_anthropic_style():
    p = {**cp.default_profile("claude-code"), "enabled": True, "concise": True, "max_output_tokens": 800}
    body = {"model": "m", "max_tokens": 32000, "system": [{"type": "text", "text": "sys"}],
            "messages": [{"role": "user", "content": "hi"}]}
    out, _ = cp.apply_request(body, p, style="anthropic")
    assert out["system"][-1]["text"] == cp.CONCISE_INSTRUCTION
    assert out["max_tokens"] == 800
    assert "stream_options" not in out


def test_stream_flags():
    on = {"enabled": True}
    assert cp.stream_flags({**on, "thinking": "passthrough"}, False) == (False, False)
    assert cp.stream_flags({**on, "thinking": "reasoning_field"}, False) == (True, False)
    assert cp.stream_flags({**on, "thinking": "strip"}, False) == (True, True)
    assert cp.stream_flags({"enabled": False, "thinking": "strip"}, True) == (True, False)


def test_catalog_lists_requested_clients():
    ids = {c["id"] for c in cp.catalog()}
    assert {"claude-code", "codex", "gemini-cli", "antigravity", "copilot", "chatgpt",
            "opencode", "openclaw", "openai-sdk"} <= ids
