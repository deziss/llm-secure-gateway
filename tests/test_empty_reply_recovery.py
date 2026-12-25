"""Empty 200 replies (no text, no tool calls) are replayed once, then reported."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from llm_gateway.services import empty_reply_recovery as er
from llm_gateway.services.context_recovery_dispatch import _BufferedStream


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for c in self.chunks:
            yield c

    async def aclose(self):
        self.closed = True


def _sse(*deltas, usage=True):
    out = []
    for d in deltas:
        out.append(b"data: " + json.dumps({"choices": [{"index": 0, "delta": d}]}).encode() + b"\n\n")
    if usage:
        out.append(b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":0}}\n\n')
    out.append(b"data: [DONE]\n\n")
    return out


def _stream_resp(chunks, status=200):
    return httpx.Response(status, headers={"content-type": "text/event-stream"}, stream=_Chunks(chunks))


def _json_resp(data, status=200):
    return httpx.Response(status, headers={"content-type": "application/json"},
                          stream=_BufferedStream(json.dumps(data).encode()))


async def _read(r):
    return b"".join([c async for c in r.aiter_raw()])


BODY = {"model": "qwen3-coder-next", "messages": [{"role": "user", "content": "hi"}], "stream": True}
EMPTY_JSON = {"choices": [{"index": 0, "message": {"role": "assistant", "content": ""},
                           "finish_reason": "stop"}]}
OK_JSON = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                        "finish_reason": "stop"}]}


def test_message_is_empty():
    assert er.message_is_empty(EMPTY_JSON)
    assert er.message_is_empty({"choices": [{"message": {"content": None, "reasoning_content": "hmm"}}]})
    assert not er.message_is_empty(OK_JSON)
    assert not er.message_is_empty({"choices": [{"message": {"content": None, "tool_calls": [{"id": "1"}]}}]})
    assert not er.message_is_empty({"error": {"message": "x"}})
    assert not er.message_is_empty({"choices": []})


def test_applies_only_to_chat_completions():
    assert er.applies("v1/chat/completions", BODY, 200)
    assert not er.applies("v1/messages", BODY, 200)
    assert not er.applies("v1/chat/completions", BODY, 400)
    assert not er.applies("v1/embeddings", {"input": "x"}, 200)
    assert not er.applies("v1/chat/completions", {**BODY, "n": 2}, 200)


@pytest.mark.asyncio
async def test_inspect_stream_with_text_passes_through_unchanged():
    chunks = _sse({"role": "assistant"}, {"content": "Hel"}, {"content": "lo"})
    r = _stream_resp(chunks)
    empty, out = await er.inspect(r, streaming=True)
    assert not empty
    assert await _read(out) == b"".join(chunks)


@pytest.mark.asyncio
async def test_inspect_stream_tool_call_is_usable():
    chunks = _sse({"role": "assistant"}, {"tool_calls": [{"index": 0, "id": "c1",
                                                         "function": {"name": "ls", "arguments": ""}}]})
    empty, out = await er.inspect(_stream_resp(chunks), streaming=True)
    assert not empty and await _read(out) == b"".join(chunks)


@pytest.mark.asyncio
async def test_inspect_stream_empty_and_reasoning_only():
    empty, out = await er.inspect(_stream_resp(_sse({"role": "assistant"}, {"content": ""})), True)
    assert empty
    assert b"[DONE]" in await _read(out)
    empty, _ = await er.inspect(_stream_resp(_sse({"reasoning_content": "thinking..."})), True)
    assert empty


@pytest.mark.asyncio
async def test_long_reasoning_is_released_without_waiting():
    long = {"reasoning_content": "x" * (er.REASONING_PEEK_CHARS + 1)}
    chunks = _sse(long, {"content": ""})
    empty, out = await er.inspect(_stream_resp(chunks), True)
    assert not empty  # released: no longer judged
    assert await _read(out) == b"".join(chunks)


@pytest.mark.asyncio
async def test_inspect_split_sse_lines():
    raw = b"".join(_sse({"content": "hi"}))
    chunks = [raw[i:i + 7] for i in range(0, len(raw), 7)]
    empty, out = await er.inspect(_stream_resp(chunks), True)
    assert not empty and await _read(out) == raw


@pytest.mark.asyncio
async def test_inspect_skips_compressed_bodies():
    r = httpx.Response(200, headers={"content-encoding": "gzip"}, stream=_Chunks([b"\x1f\x8b"]))
    empty, out = await er.inspect(r, True)
    assert not empty and out is r


def _backend():
    b = MagicMock()
    b.name = "neysa160"
    return b


def _events(raw: bytes):
    return [json.loads(line[5:]) for line in raw.split(b"\n")
            if line.startswith(b"data:") and line[5:].strip() != b"[DONE]"]


@pytest.mark.asyncio
async def test_empty_stream_is_replayed_once_as_json_and_served_as_sse():
    fallback = AsyncMock(return_value=(_json_resp({
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Paris"},
                     "finish_reason": "stop"}]}), "http://up/v1/chat/completions", "c2"))
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_stream_resp(_sse({"content": ""})), used_url="u",
                                      body=BODY, path="v1/chat/completions", model="m",
                                      backend=_backend(), headers={"authorization": "Bearer x"})
    assert res.recovered and res.headers == {er.RESPONSE_HEADER: "1"}
    assert res.response.headers["content-type"] == "text/event-stream"
    raw = await _read(res.response)
    assert raw.endswith(b"data: [DONE]\n\n")
    deltas = [c["delta"] for e in _events(raw) for c in e["choices"]]
    assert {"content": "Paris"} in deltas
    fallback.assert_awaited_once()
    sent = json.loads(fallback.call_args.args[5])
    assert sent["stream"] is False and sent["temperature"] == er.REPLAY_MIN_TEMPERATURE
    assert sent["messages"] == BODY["messages"]


@pytest.mark.asyncio
async def test_empty_twice_returns_clear_error():
    fallback = AsyncMock(return_value=(_json_resp(EMPTY_JSON), "u2", "c2"))
    body = {**BODY, "stream": False}
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_json_resp(EMPTY_JSON), used_url="u", body=body,
                                      path="v1/chat/completions", model="qwen3-coder-next",
                                      backend=_backend(), headers={})
    assert res.response.status_code == 502
    err = json.loads(await _read(res.response))["error"]
    assert err["code"] == er.ERROR_CODE and "qwen3-coder-next" in err["message"]
    assert "finish_reason=stop" in err["message"]
    assert res.headers == {er.RESPONSE_HEADER: "empty"}


@pytest.mark.asyncio
async def test_good_reply_is_not_replayed():
    fallback = AsyncMock()
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_json_resp(OK_JSON), used_url="u",
                                      body={**BODY, "stream": False}, path="v1/chat/completions",
                                      model="m", backend=_backend(), headers={})
    assert not res.recovered
    assert json.loads(await _read(res.response)) == OK_JSON
    fallback.assert_not_called()


@pytest.mark.asyncio
async def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("EMPTY_REPLY_RETRY", "false")
    res = await er.retry_if_empty(client="c1", r=_json_resp(EMPTY_JSON), used_url="u",
                                  body={**BODY, "stream": False}, path="v1/chat/completions",
                                  model="m", backend=_backend(), headers={})
    assert res is None


TOOLS = [{"type": "function", "function": {"name": "read_file", "parameters": {
    "type": "object", "properties": {"filePath": {"type": "string"}, "startLine": {"type": "integer"}}}}}]
TBODY = {**BODY, "tools": TOOLS}


def test_xml_tool_call_text_is_converted():
    text = ("Let me read it.\n<tool_call>\n<function=read_file>\n<parameter=filePath>\n/a b.py\n"
            "</parameter>\n<parameter=startLine>\n3\n</parameter>\n</function>\n</tool_call>")
    calls, rest = er.extract_text_tool_calls(text, TBODY)
    assert rest == "Let me read it."
    assert calls[0]["function"]["name"] == "read_file"
    assert json.loads(calls[0]["function"]["arguments"]) == {"filePath": "/a b.py", "startLine": 3}


def test_hermes_tool_call_text_is_converted():
    text = '<tool_call>\n{"name": "read_file", "arguments": {"filePath": "x"}}\n</tool_call>'
    calls, rest = er.extract_text_tool_calls(text, TBODY)
    assert rest == "" and json.loads(calls[0]["function"]["arguments"]) == {"filePath": "x"}


def test_unknown_tool_or_no_tools_is_left_alone():
    text = "<tool_call>\n<function=rm_rf>\n</function>\n</tool_call>"
    assert er.extract_text_tool_calls(text, TBODY) == ([], text)
    assert er.extract_text_tool_calls("<function=read_file></function>", BODY)[0] == []
    assert er.extract_text_tool_calls("plain answer", TBODY) == ([], "plain answer")


def test_replay_body_salts_only_vllm():
    vllm = MagicMock()
    vllm.backend_type = MagicMock(value="vllm")
    other = MagicMock()
    other.backend_type = MagicMock(value="openai")
    body = {**BODY, "temperature": 0.9, "stream_options": {"include_usage": True}}
    a, b = er.replay_body(body, vllm), er.replay_body(body, other)
    assert a["cache_salt"] and "cache_salt" not in b
    assert a["temperature"] == 0.9 and "stream_options" not in a and a["stream"] is False
    assert er.replay_body(body, vllm)["cache_salt"] != a["cache_salt"]


@pytest.mark.asyncio
async def test_replay_with_text_tool_call_becomes_tool_calls_stream():
    reply = {"id": "x", "choices": [{"index": 0, "finish_reason": "stop", "message": {
        "role": "assistant", "content": "<tool_call>\n<function=read_file>\n<parameter=filePath>\n"
                                        "a.py\n</parameter>\n</function>\n</tool_call>"}}],
             "usage": {"prompt_tokens": 9, "completion_tokens": 4}}
    fallback = AsyncMock(return_value=(_json_resp(reply), "u2", "c2"))
    body = {**TBODY, "stream_options": {"include_usage": True}}
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_stream_resp(_sse({"content": ""})), used_url="u",
                                      body=body, path="v1/chat/completions", model="m",
                                      backend=_backend(), headers={})
    events = _events(await _read(res.response))
    tc = [d["tool_calls"][0] for e in events for c in e["choices"] for d in [c["delta"]] if "tool_calls" in d]
    assert tc[0]["function"]["name"] == "read_file" and tc[0]["index"] == 0
    assert any(c.get("finish_reason") == "tool_calls" for e in events for c in e["choices"])
    assert events[-1]["usage"]["completion_tokens"] == 4


@pytest.mark.asyncio
async def test_reasoning_only_twice_is_served_as_answer():
    first = _sse({"reasoning_content": "The image shows a file tree."})
    second = {"choices": [{"index": 0, "finish_reason": "stop", "message": {
        "role": "assistant", "content": None, "reasoning_content": "A file tree."}}]}
    fallback = AsyncMock(return_value=(_json_resp(second), "u2", "c2"))
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_stream_resp(first), used_url="u", body=BODY,
                                      path="v1/chat/completions", model="m", backend=_backend(),
                                      headers={})
    assert res.headers == {er.RESPONSE_HEADER: "salvaged"}
    deltas = [c["delta"] for e in _events(await _read(res.response)) for c in e["choices"]]
    assert {"content": "A file tree."} in deltas


@pytest.mark.asyncio
async def test_reasoning_cut_by_length_is_not_served():
    second = {"choices": [{"index": 0, "finish_reason": "length", "message": {
        "role": "assistant", "content": None, "reasoning_content": "half a thou"}}],
              "usage": {"completion_tokens": 50}}
    fallback = AsyncMock(return_value=(_json_resp(second), "u2", "c2"))
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_json_resp(EMPTY_JSON), used_url="u",
                                      body={**BODY, "stream": False}, path="v1/chat/completions",
                                      model="m", backend=_backend(), headers={})
    assert res.response.status_code == 502
    msg = json.loads(await _read(res.response))["error"]["message"]
    assert "finish_reason=length" in msg and "completion_tokens=50" in msg


class _Slow(httpx.AsyncByteStream):
    """Yields chunks with a delay before each one."""

    def __init__(self, chunks, delay):
        self.chunks, self.delay = chunks, delay

    async def __aiter__(self):
        import asyncio
        for c in self.chunks:
            await asyncio.sleep(self.delay)
            yield c

    async def aclose(self):
        pass


def _slow_resp(chunks, delay):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Slow(chunks, delay))


@pytest.fixture
def _fast_timers(monkeypatch):
    monkeypatch.setenv("EMPTY_REPLY_HOLD_S", "0.05")
    monkeypatch.setenv("EMPTY_REPLY_KEEPALIVE_S", "0.05")
    monkeypatch.setenv("EMPTY_REPLY_PEEK_MAX_S", "10")


@pytest.mark.asyncio
async def test_slow_empty_stream_sends_keepalives_then_replay(_fast_timers):
    fallback = AsyncMock(return_value=(_json_resp(OK_JSON), "u2", "c2"))
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_slow_resp(_sse({"content": ""}), 0.08),
                                      used_url="u", body=BODY, path="v1/chat/completions",
                                      model="m", backend=_backend(), headers={})
        raw = await _read(res.response)
    assert er.KEEPALIVE_BYTES in raw
    deltas = [c["delta"] for e in _events(raw) for c in e["choices"]]
    assert {"content": "hello"} in deltas
    fallback.assert_awaited_once()


@pytest.mark.asyncio
async def test_slow_good_stream_passes_through_after_keepalives(_fast_timers):
    chunks = _sse({"content": "hi there"})
    fallback = AsyncMock()
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_slow_resp(chunks, 0.08), used_url="u",
                                      body=BODY, path="v1/chat/completions", model="m",
                                      backend=_backend(), headers={})
        raw = await _read(res.response)
    assert raw.replace(er.KEEPALIVE_BYTES, b"") == b"".join(chunks)
    fallback.assert_not_called()


@pytest.mark.asyncio
async def test_undecided_stream_released_after_peek_max(monkeypatch):
    monkeypatch.setenv("EMPTY_REPLY_HOLD_S", "0.05")
    monkeypatch.setenv("EMPTY_REPLY_KEEPALIVE_S", "0.05")
    monkeypatch.setenv("EMPTY_REPLY_PEEK_MAX_S", "0.2")
    chunks = [b'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'] * 6 + _sse({"content": "late"})
    fallback = AsyncMock()
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_slow_resp(chunks, 0.06), used_url="u",
                                      body=BODY, path="v1/chat/completions", model="m",
                                      backend=_backend(), headers={})
        raw = await _read(res.response)
    assert raw.replace(er.KEEPALIVE_BYTES, b"") == b"".join(chunks)
    fallback.assert_not_called()


@pytest.mark.asyncio
async def test_slow_replay_error_becomes_sse_error_event(_fast_timers):
    err = httpx.Response(500, headers={"content-type": "application/json"},
                         stream=_BufferedStream(b'{"error":{"message":"boom","type":"server_error"}}'))
    fallback = AsyncMock(return_value=(err, "u2", "c2"))
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_slow_resp(_sse({"content": ""}), 0.08),
                                      used_url="u", body=BODY, path="v1/chat/completions",
                                      model="m", backend=_backend(), headers={})
        raw = await _read(res.response)
    assert res.response.status_code == 200
    assert b'"boom"' in raw and b'"error"' in raw and raw.endswith(b"data: [DONE]\n\n")


def test_replay_budget_capped_near_first_attempt():
    first = er._Empty()
    first.completion_tokens = 240
    rb = er.replay_body({**BODY, "max_tokens": 32000}, _backend(), first)
    assert rb["max_tokens"] == er.REPLAY_MIN_MAX_TOKENS
    first.completion_tokens = 5000
    assert er.replay_body({**BODY, "max_tokens": 32000}, _backend(), first)["max_tokens"] == 10000
    assert er.replay_body({**BODY, "max_tokens": 100}, _backend(), first)["max_tokens"] == 100
    assert "max_tokens" not in er.replay_body(BODY, _backend(), None)


@pytest.mark.asyncio
async def test_thinking_exhaustion_finish_reason_length_skips_replay_json():
    """Thinking models hitting max_tokens with finish_reason=length must return 200 without replay/502."""
    truncated = {
        "id": "cmp-1",
        "choices": [{
            "index": 0,
            "finish_reason": "length",
            "message": {"role": "assistant", "content": None, "reasoning_content": "step 1: analyze..."},
        }],
        "usage": {"prompt_tokens": 100, "completion_tokens": 800, "completion_tokens_details": {"reasoning_tokens": 800}},
    }
    fallback = AsyncMock()
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(
            client="c1",
            r=_json_resp(truncated),
            used_url="u",
            body={**BODY, "stream": False, "max_tokens": 800},
            path="v1/chat/completions",
            model="qwen3.8-flash-next",
            backend=_backend(),
            headers={},
        )
    fallback.assert_not_called()
    assert res.response.status_code == 200
    assert res.headers == {er.RESPONSE_HEADER: "truncated-reasoning"}
    payload = json.loads(await _read(res.response))
    assert payload["choices"][0]["message"]["reasoning_content"] == "step 1: analyze..."


@pytest.mark.asyncio
async def test_thinking_exhaustion_finish_reason_length_skips_replay_stream():
    chunks = [
        b'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{"reasoning_content":"short think"}}]}\n\n',
        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"length"}],"usage":{"completion_tokens":800}}\n\n',
        b"data: [DONE]\n\n",
    ]
    fallback = AsyncMock()
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(
            client="c1",
            r=_stream_resp(chunks),
            used_url="u",
            body={**BODY, "stream": True, "max_tokens": 800},
            path="v1/chat/completions",
            model="qwen3.8-flash-next",
            backend=_backend(),
            headers={},
        )
    fallback.assert_not_called()
    assert res.response.status_code == 200
    assert await _read(res.response) == b"".join(chunks)


@pytest.mark.asyncio
async def test_reasoning_tokens_surfaced_in_502_error():
    second = {
        "choices": [{"index": 0, "finish_reason": "length", "message": {"role": "assistant", "content": None, "reasoning_content": "partial"}}],
        "usage": {"completion_tokens": 200, "completion_tokens_details": {"reasoning_tokens": 200}},
    }
    fallback = AsyncMock(return_value=(_json_resp(second), "u2", "c2"))
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(
            client="c1",
            r=_json_resp(EMPTY_JSON),
            used_url="u",
            body={**BODY, "stream": False},
            path="v1/chat/completions",
            model="qwen3-coder-next",
            backend=_backend(),
            headers={},
        )
    assert res.response.status_code == 502
    msg = json.loads(await _read(res.response))["error"]["message"]
    assert "reasoning_tokens=200" in msg
    assert "raise max_tokens" in msg


def test_default_peek_max_handles_slow_long_context_prefill(monkeypatch):
    monkeypatch.delenv("EMPTY_REPLY_PEEK_MAX_S", raising=False)
    assert er.peek_max_seconds() >= 90.0


@pytest.mark.asyncio
async def test_think_tag_only_stream_is_replayed_with_thinking_disabled():
    assert er.message_is_empty({"choices": [{"message": {"role": "assistant", "content": "<think>only internal thoughts</think>"}}]})
    assert not er.message_is_empty({"choices": [{"message": {"role": "assistant", "content": "<think>thoughts</think>\nSummary text"}}]})

    vllm_backend = MagicMock()
    vllm_backend.name = "neysa160"
    vllm_backend.backend_type = MagicMock(value="vllm")

    first = _sse({"role": "assistant"}, {"content": "<th"}, {"content": "ink>hidden reasoning</think>"})
    fallback = AsyncMock(return_value=(_json_resp({
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Compacted summary"}, "finish_reason": "stop"}]
    }), "u2", "c2"))

    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(
            client="c1",
            r=_stream_resp(first),
            used_url="u",
            body=BODY,
            path="v1/chat/completions",
            model="qwen3-coder-next",
            backend=vllm_backend,
            headers={},
        )
    fallback.assert_awaited_once()
    sent_body = json.loads(fallback.call_args.args[5])
    assert sent_body["chat_template_kwargs"] == {"enable_thinking": False}
    deltas = [c["delta"] for e in _events(await _read(res.response)) for c in e["choices"]]
    assert {"content": "Compacted summary"} in deltas
