"""Tests for tool_name_guard and the context stub guard (gateway_context_retrieve)."""
from __future__ import annotations

import json

import httpx
import pytest

from llm_gateway.context.compactor import format_epoch_message
from llm_gateway.context.tool_clear import clear_stale_tool_results, has_context_retrieve_tool
from llm_gateway.services.tool_name_guard import (
    RESPONSE_HEADER,
    allowed_tool_names,
    guard_response,
    match_tool_name,
    repair_tool_calls_in_payload,
)


def test_allowed_and_match_tool_names():
    openai_body = {
        "tools": [
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "function", "function": {"name": "run_in_terminal"}},
        ]
    }
    allowed = allowed_tool_names(openai_body)
    assert allowed == ["read_file", "run_in_terminal"]
    assert match_tool_name("read_file", allowed) == "read_file"
    assert match_tool_name("readFile", allowed) == "read_file"
    assert match_tool_name("run-in-terminal", allowed) == "run_in_terminal"
    assert match_tool_name("nonexistent_tool", allowed) is None

    # Ambiguous normalization MUST NOT guess.
    assert match_tool_name("readfile", ["read_file", "ReadFile"]) is None


def test_repair_openai_and_anthropic_payloads():
    body = {
        "tools": [
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "function", "function": {"name": "bash"}},
        ]
    }
    oai = {
        "choices": [{
            "message": {
                "role": "assistant",
                "tool_calls": [
                    {"id": "1", "function": {"name": "readFile", "arguments": "{}"}},
                    {"id": "2", "function": {"name": "made_up_tool", "arguments": "{}"}},
                ],
            }
        }]
    }
    rep = repair_tool_calls_in_payload(oai, body, model="qwen")
    assert rep.aliased == [("readFile", "read_file")]
    assert rep.invalid == ["made_up_tool"]
    assert oai["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read_file"
    assert rep.headers() == {RESPONSE_HEADER: "aliased:1;invalid:made_up_tool"}

    anth_body = {"tools": [{"name": "run_in_terminal", "input_schema": {}}]}
    anth = {"content": [{"type": "tool_use", "id": "tu_1", "name": "runInTerminal", "input": {}}]}
    rep2 = repair_tool_calls_in_payload(anth, anth_body, model="qwen")
    assert rep2.aliased == [("runInTerminal", "run_in_terminal")]
    assert anth["content"][0]["name"] == "run_in_terminal"


@pytest.mark.asyncio
async def test_guard_response_rewrites_json_and_skips_stream():
    body = {"stream": False, "tools": [{"type": "function", "function": {"name": "read_file"}}]}
    payload = {
        "choices": [{
            "message": {
                "role": "assistant",
                "tool_calls": [{"id": "c1", "function": {"name": "Read-File", "arguments": "{}"}}],
            }
        }]
    }
    resp = httpx.Response(
        200,
        headers={"content-type": "application/json"},
        content=json.dumps(payload).encode("utf-8"),
        request=httpx.Request("POST", "http://vllm/v1/chat/completions"),
    )
    rebuilt, rep = await guard_response(r=resp, body=body, model="qwen")
    assert rep.aliased == [("Read-File", "read_file")]
    parsed = json.loads(await rebuilt.aread())
    assert parsed["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read_file"

    # Streaming requests are untouched.
    sresp = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: {}\n\n")
    out, srep = await guard_response(r=sresp, body={**body, "stream": True}, model="qwen")
    assert out is sresp and not srep.modified and not srep.invalid


def test_context_stub_only_mentions_retrieve_tool_when_declared():
    assert has_context_retrieve_tool([]) is False
    assert has_context_retrieve_tool([{"type": "function", "function": {"name": "bash"}}]) is False
    assert has_context_retrieve_tool([{"type": "function", "function": {"name": "gateway_context_retrieve"}}]) is True
    assert has_context_retrieve_tool([{"name": "gateway_context_retrieve"}]) is True

    big = "output line\n" * 300
    messages = [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": big},
    ]

    without = clear_stale_tool_results(
        messages, owner_id="t1", session_id="s1", min_bytes=512, keep_recent_pairs=0,
        allow_retrieve_tool=False,
    )
    assert "gateway_context_retrieve" not in without.messages[1]["content"]
    assert "original output omitted to save context" in without.messages[1]["content"]

    with_tool = clear_stale_tool_results(
        messages, owner_id="t1", session_id="s1", min_bytes=512, keep_recent_pairs=0,
        allow_retrieve_tool=True,
    )
    assert "gateway_context_retrieve" in with_tool.messages[1]["content"]

    ep_without = format_epoch_message(1, {"objective": "x", "ref_ids": ["ctx_1"]}, allow_retrieve_tool=False)
    assert "gateway_context_retrieve" not in ep_without["content"]
    ep_with = format_epoch_message(1, {"objective": "x", "ref_ids": ["ctx_1"]}, allow_retrieve_tool=True)
    assert "gateway_context_retrieve" in ep_with["content"]
