"""Tool-call loop circuit breaker (services/loop_guard)."""
import json

import pytest

from llm_gateway.services import loop_guard as lg

CFG = lg.LoopConfig(enabled=True, warn_at=3, break_at=6, window=20)


def _oa_turn(i, name, args, result):
    cid = f"call_{i}"
    return [
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": cid, "type": "function",
                         "function": {"name": name, "arguments": json.dumps(args)}}]},
        {"role": "tool", "tool_call_id": cid, "content": result},
    ]


def _oa_body(turns, stream=False):
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "fix governor"}]
    for i, (name, args, result) in enumerate(turns):
        msgs += _oa_turn(i, name, args, result)
    return {"model": "qwen3-coder-next", "messages": msgs, "stream": stream}


def _an_body(turns):
    msgs = [{"role": "user", "content": "fix governor"}]
    for i, (name, args, result) in enumerate(turns):
        tid = f"toolu_{i}"
        msgs.append({"role": "assistant", "content": [
            {"type": "text", "text": "looking"},
            {"type": "tool_use", "id": tid, "name": name, "input": args}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": result}]})
    return {"model": "m", "messages": msgs}


FIND = ("file_search", {"query": "**/governor.rs"}, "No files found")


def test_no_trip_below_warn_threshold():
    assert lg.inspect(_oa_body([FIND, FIND]), CFG).action == "none"


def test_warn_at_three_identical_calls():
    v = lg.inspect(_oa_body([FIND] * 3), CFG)
    assert v.action == "warn" and v.tool == "file_search" and v.repeats == 3 and v.same_result
    assert v.headers[lg.HEADER].startswith("warned")


def test_break_at_six_identical_calls():
    v = lg.inspect(_oa_body([FIND] * 6), CFG)
    assert v.action == "break"


def test_argument_key_order_and_whitespace_do_not_matter():
    a = ("read", {"path": "a.rs", "start": 1}, "x")
    b = ("read", {"start": 1, "path": "a.rs"}, "x")
    body = _oa_body([a, b])
    body["messages"] += _oa_turn(9, "read", None, "x")
    body["messages"][-2]["tool_calls"][0]["function"]["arguments"] = ' { "path":"a.rs", "start": 1 } '
    assert lg.inspect(body, CFG).repeats == 3


def test_interleaved_repeats_still_count():
    other = ("read_terminal", {"shellId": "19347"}, "running...")
    turns = [FIND, other, FIND, ("list_dir", {"p": "."}, "src"), FIND]
    v = lg.inspect(_oa_body(turns), CFG)
    assert v.action == "warn" and v.tool == "file_search"


def test_polling_with_changing_result_gets_twice_the_room():
    polls = [("read_terminal", {"shellId": "19347"}, f"line {i}") for i in range(5)]
    assert lg.inspect(_oa_body(polls), CFG).action == "none"  # 5 * 1/2 = 2.5
    assert lg.inspect(_oa_body([("read_terminal", {"shellId": "19347"}, f"l{i}") for i in range(6)]), CFG).action == "warn"
    polls = [("read_terminal", {"shellId": "19347"}, f"line {i}") for i in range(12)]
    v = lg.inspect(_oa_body(polls), CFG)
    assert v.action == "break" and not v.same_result


def test_only_newest_call_is_judged():
    turns = [FIND] * 6 + [("edit", {"f": "a"}, "ok")]
    assert lg.inspect(_oa_body(turns), CFG).action == "none"


def test_new_user_message_resets_the_run():
    body = _oa_body([FIND] * 5)
    body["messages"].append({"role": "user", "content": "try again"})
    body["messages"] += _oa_turn(99, *FIND)
    assert lg.inspect(body, CFG).action == "none"


def test_ignored_when_last_message_is_not_a_tool_result():
    body = _oa_body([FIND] * 6)
    body["messages"].append({"role": "assistant", "content": "done"})
    assert lg.inspect(body, CFG).action == "none"


def test_window_limits_how_far_back_repeats_count():
    filler = [("read", {"i": i}, "x") for i in range(25)]
    turns = [FIND] * 4 + filler + [FIND]
    assert lg.inspect(_oa_body(turns), CFG).action == "none"


def test_disabled_config():
    assert lg.inspect(_oa_body([FIND] * 9), lg.LoopConfig(enabled=False)).action == "none"


def test_warning_note_appended_to_last_tool_result_only():
    body = _oa_body([FIND] * 3)
    v = lg.inspect(body, CFG)
    out = lg.apply_warning(body, v)
    assert out["messages"][-1]["content"].startswith("No files found")
    assert lg.NOTE_PREFIX in out["messages"][-1]["content"]
    assert lg.NOTE_PREFIX not in body["messages"][-1]["content"]  # input untouched
    assert all(m.get("role") != "system" for m in out["messages"][2:])


def test_note_does_not_change_the_result_fingerprint():
    body = _oa_body([FIND] * 3)
    warned = lg.apply_warning(body, lg.inspect(body, CFG))
    warned["messages"] += _oa_turn(50, *FIND)
    v = lg.inspect(warned, CFG)
    assert v.repeats == 4 and v.same_result


def test_parallel_calls_in_newest_turn():
    body = _oa_body([FIND] * 2)
    body["messages"].append({"role": "assistant", "content": None, "tool_calls": [
        {"id": "p1", "function": {"name": "list_dir", "arguments": "{}"}},
        {"id": "p2", "function": {"name": FIND[0], "arguments": json.dumps(FIND[1])}}]})
    body["messages"] += [{"role": "tool", "tool_call_id": "p1", "content": "src"},
                         {"role": "tool", "tool_call_id": "p2", "content": FIND[2]}]
    v = lg.inspect(body, CFG)
    assert v.action == "warn" and v.tool == "file_search"


def test_anthropic_shape():
    assert lg.inspect(_an_body([FIND] * 2), CFG, anthropic=True).action == "none"
    v = lg.inspect(_an_body([FIND] * 3), CFG, anthropic=True)
    assert v.action == "warn"
    out = lg.apply_warning(_an_body([FIND] * 3), v, anthropic=True)
    blk = out["messages"][-1]["content"][-1]
    assert blk["type"] == "tool_result" and lg.NOTE_PREFIX in blk["content"]
    assert lg.inspect(_an_body([FIND] * 6), CFG, anthropic=True).action == "break"


def test_list_content_gets_text_part():
    body = _oa_body([FIND] * 3)
    body["messages"][-1]["content"] = [{"type": "text", "text": "No files found"}]
    out = lg.apply_warning(body, lg.inspect(body, CFG))
    assert out["messages"][-1]["content"][-1]["text"].startswith(lg.NOTE_PREFIX)


def test_openai_break_reply_shapes():
    v = lg.inspect(_oa_body([FIND] * 6), CFG)
    r = lg.openai_reply("m", v)
    assert r["choices"][0]["finish_reason"] == "stop"
    assert "tool_calls" not in r["choices"][0]["message"]
    assert "file_search" in r["choices"][0]["message"]["content"]
    frames = b"".join(lg.openai_sse("m", v)).decode().split("\n\n")
    assert frames[-2] == "data: [DONE]"
    last = json.loads(frames[-3][len("data: "):])
    assert last["choices"][0]["finish_reason"] == "stop"


def test_anthropic_sse_events():
    v = lg.inspect(_an_body([FIND] * 6), CFG, anthropic=True)
    raw = b"".join(lg.anthropic_sse("m", v)).decode()
    names = [ln.split(": ", 1)[1] for ln in raw.splitlines() if ln.startswith("event: ")]
    assert names == ["message_start", "content_block_start", "content_block_delta",
                     "content_block_stop", "message_delta", "message_stop"]


class _Req:
    def __init__(self, headers=None):
        self.headers = headers or {}


class _Cfg:
    def __init__(self, values=None):
        self.values = values or {}

    async def get_setting(self, session, key, default=""):
        return self.values.get(key, default)


@pytest.mark.asyncio
async def test_guard_breaks_with_streaming_response():
    body = _oa_body([FIND] * 6, stream=True)
    out, v, resp = await lg.guard(body, request=_Req(), session=None, config_service=_Cfg(),
                                  model="m", owner_id="o")
    assert resp is not None and resp.media_type == "text/event-stream"
    assert resp.headers[lg.HEADER].startswith("broken")


@pytest.mark.asyncio
async def test_guard_header_opt_out_and_settings():
    body = _oa_body([FIND] * 6)
    _, v, resp = await lg.guard(body, request=_Req({lg.HEADER: "off"}), session=None,
                                config_service=_Cfg(), model="m", owner_id="o")
    assert resp is None and not v.tripped
    _, v, resp = await lg.guard(body, request=_Req(), session=None,
                                config_service=_Cfg({"LOOP_GUARD_ENABLED": "false"}),
                                model="m", owner_id="o")
    assert resp is None and not v.tripped
    out, v, resp = await lg.guard(body, request=_Req(), session=None,
                                  config_service=_Cfg({"LOOP_GUARD_BREAK_AT": "10"}),
                                  model="m", owner_id="o")
    assert resp is None and v.action == "warn" and lg.NOTE_PREFIX in out["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_break_at_never_below_warn_at():
    cfg = await lg.load_config(None, _Cfg({"LOOP_GUARD_WARN_AT": "5", "LOOP_GUARD_BREAK_AT": "2"}))
    assert cfg.warn_at == 5 and cfg.break_at == 6


# ── wired into the chat-completions proxy ────────────────────────────────

@pytest.mark.asyncio
async def test_proxy_answers_looping_agent_without_calling_upstream():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch

    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from llm_gateway.routers.proxy import proxy_request
    from llm_gateway.services import cache_service as cs

    req = MagicMock(spec=Request)
    req.method = "POST"
    req.url = "http://localhost:8000/v1/chat/completions"
    req.query_params = {}
    req.headers = {"user-agent": "pytest", "authorization": "Bearer sk-test"}
    req.state = MagicMock()
    req.state.user = MagicMock()
    req.state.user.owner_id = "owner-loop"
    req.state.user.key_hash = "khash"
    req.json = AsyncMock(return_value=_oa_body([FIND] * 6))

    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.scalars.return_value.first.return_value = None
    result.scalars.return_value.all.return_value = []
    result.scalar_one_or_none.return_value = None
    result.scalar.return_value = None
    session.execute.return_value = result

    backend = MagicMock()
    backend.name = "b"
    backend.backend_type.value = "openai"
    backend.base_url = "http://upstream"
    backend.fallback_urls = []

    no_upstream = MagicMock(side_effect=AssertionError("upstream must not be called"))
    ctx = SimpleNamespace(reject=None, action="none", report={})
    with patch("llm_gateway.routers.proxy.apply_rate_limit", AsyncMock()), \
         patch("llm_gateway.services.spend_service.check_budget", AsyncMock()), \
         patch("llm_gateway.routers.proxy.get_target_backend", AsyncMock(return_value=backend)), \
         patch("llm_gateway.routers.proxy.check_owner_permissions", AsyncMock()), \
         patch("llm_gateway.routers.proxy.build_backend_auth_headers", AsyncMock(return_value={})), \
         patch("llm_gateway.services.context_recovery_dispatch.compress_oversized_body",
               AsyncMock(side_effect=lambda **kw: (kw["body"], None, {}))), \
         patch("llm_gateway.services.context_recovery_dispatch.preflight_context",
               AsyncMock(return_value=ctx)), \
         patch("llm_gateway.proxy_helpers._get_client", no_upstream), \
         patch.object(cs, "lookup", AsyncMock(return_value=cs.CacheLookup(key=None, hit=None, headers={}))):
        resp = await proxy_request("v1/chat/completions", req, config_service=_Cfg(), session=session)

    data = json.loads(resp.body)
    assert data["choices"][0]["finish_reason"] == "stop"
    assert "loop guard" in data["choices"][0]["message"]["content"]
    assert resp.headers[lg.HEADER].startswith("broken")
    no_upstream.assert_not_called()
