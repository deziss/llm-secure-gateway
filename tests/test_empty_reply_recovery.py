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


@pytest.mark.asyncio
async def test_empty_stream_is_replayed_once():
    retry = _stream_resp(_sse({"content": "Paris"}))
    fallback = AsyncMock(return_value=(retry, "http://up/v1/chat/completions", "c2"))
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", fallback):
        res = await er.retry_if_empty(client="c1", r=_stream_resp(_sse({"content": ""})), used_url="u",
                                      body=BODY, path="v1/chat/completions", model="m",
                                      backend=_backend(), headers={"authorization": "Bearer x"})
    assert res.recovered and res.headers == {er.RESPONSE_HEADER: "1"}
    assert b"Paris" in await _read(res.response)
    fallback.assert_awaited_once()
    assert json.loads(fallback.call_args.args[5]) == BODY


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
