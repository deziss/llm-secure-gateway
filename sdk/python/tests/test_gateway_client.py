"""Unit tests for the official LLM Secure Gateway Python SDK."""
from __future__ import annotations

import builtins
import json
import sys
from typing import Any

import httpx
import pytest

import deziss_gateway
import llm_gateway_sdk
from llm_gateway_sdk import (
    AsyncGateway,
    ChatCompletionChunk,
    DezissRun,
    Gateway,
    GatewayAuthError,
    GatewayError,
    GatewayRateLimitError,
    GatewayRun,
    GatewayTimeoutError,
    UsageStats,
    agent_run,
    context_headers,
    current_run,
    run_headers,
)


def _json_response(
    status_code: int,
    payload: Any,
    headers: dict[str, str] | None = None,
    request: httpx.Request | None = None,
) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        json=payload,
        headers=headers or {},
        request=request,
    )


def test_backward_compat_core_and_deziss_namespace():
    assert deziss_gateway.Gateway is Gateway
    assert deziss_gateway.AsyncGateway is AsyncGateway
    assert deziss_gateway.GatewayRun is GatewayRun
    assert deziss_gateway.DezissRun is DezissRun
    assert deziss_gateway.agent_run is agent_run
    assert deziss_gateway.GatewayError is GatewayError
    assert deziss_gateway.GatewayAuthError is GatewayAuthError
    assert deziss_gateway.GatewayRateLimitError is GatewayRateLimitError
    assert deziss_gateway.GatewayTimeoutError is GatewayTimeoutError
    assert deziss_gateway.ChatCompletionChunk is ChatCompletionChunk
    assert deziss_gateway.UsageStats is UsageStats
    assert llm_gateway_sdk.__version__ == "0.2.0"

    assert current_run() is None
    assert run_headers({"x-custom": "1"}) == {"x-custom": "1"}

    with agent_run("researcher", run_id="run-123", session_id="sess-1") as run:
        assert isinstance(run, GatewayRun)
        assert run.headers == {
            "x-llm-gateway-run-id": "run-123",
            "x-llm-gateway-agent": "researcher",
            "x-llm-gateway-session-id": "sess-1",
        }
        assert dict(run) == run.headers
        run.handoff("writer")
        assert run["x-llm-gateway-agent"] == "writer"
        assert run["x-llm-gateway-parent-agent"] == "researcher"
        child = run.child("verifier")
        assert child.run_id != run.run_id
        assert child.parent_agent == "writer"
        assert child.session_id == "sess-1"
    assert current_run() is None


def test_missing_httpx_raises_clear_importerror(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "httpx" or name.startswith("httpx."):
            raise ImportError("No module named 'httpx'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setitem(sys.modules, "httpx", None)
    monkeypatch.setattr(builtins, "__import__", fake_import)

    # Importing the module/package must still work cleanly without httpx.
    assert Gateway is not None
    assert AsyncGateway is not None

    with pytest.raises(ImportError, match="llm-gateway-sdk\\[http\\]"):
        Gateway(base_url="http://gateway.test", api_key="sk-test")

    with pytest.raises(ImportError, match="llm-gateway-sdk\\[http\\]"):
        AsyncGateway(base_url="http://gateway.test", api_key="sk-test")


def test_env_fallbacks_and_url_normalization(monkeypatch):
    monkeypatch.delenv("LLM_GATEWAY_BASE_URL", raising=False)
    monkeypatch.delenv("DEZISS_BASE_URL", raising=False)
    with pytest.raises(ValueError, match="LLM_GATEWAY_BASE_URL"):
        Gateway()

    monkeypatch.setenv("LLM_GATEWAY_BASE_URL", "http://gateway.local:6130/v1/")
    monkeypatch.setenv("LLM_GATEWAY_API_KEY", "sk-env-secret")

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json_response(200, {"object": "list", "data": [{"id": "gpt-4o"}]})

    client = Gateway(transport=httpx.MockTransport(handler))
    try:
        models = client.models.list()
    finally:
        client.close()

    assert len(seen) == 1
    assert str(seen[0].url) == "http://gateway.local:6130/v1/models"
    assert seen[0].headers["authorization"] == "Bearer sk-env-secret"
    assert models.data[0].id == "gpt-4o"
    assert models["data"][0]["id"] == "gpt-4o"


def test_chat_completion_non_streaming_and_gateway_metadata():
    captured_headers: dict[str, str] = {}
    captured_body: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return _json_response(
            200,
            {
                "id": "chatcmpl-1",
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello from gateway!"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 8,
                    "total_tokens": 20,
                    "completion_tokens_details": {"reasoning_tokens": 3},
                },
            },
            headers={
                "X-Request-Id": "req-abc",
                "X-Gateway-Spend-Basis": "estimated_usd=0.001250; headroom_usd=9.998750; basis=estimate+inflight",
                "X-Gateway-Optimizer": '{"applied": true, "mode": "trim"}',
                "X-Gateway-Context-Mode": "compact",
                "X-Gateway-Context-Epoch": "2",
                "X-Gateway-Context-Tokens-Saved": "450",
                "X-Gateway-Context-Lossy": "false",
            },
        )

    with Gateway(
        base_url="http://gateway.test",
        api_key="sk-123",
        default_headers={"x-custom-default": "abc"},
        transport=httpx.MockTransport(handler),
    ) as client:
        with client.agent_run("analyst", run_id="run-xyz", session_id="sess-9") as run:
            run.handoff("responder")
            resp = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": "Hi"}],
                extra_headers={"x-extra": "override"},
                temperature=0.2,
            )

    assert captured_body["model"] == "gpt-4o-mini"
    assert captured_body["stream"] is False
    assert captured_body["temperature"] == 0.2
    assert captured_headers["authorization"] == "Bearer sk-123"
    assert captured_headers["x-custom-default"] == "abc"
    assert captured_headers["x-extra"] == "override"
    assert captured_headers["x-llm-gateway-run-id"] == "run-xyz"
    assert captured_headers["x-llm-gateway-agent"] == "responder"
    assert captured_headers["x-llm-gateway-parent-agent"] == "analyst"
    assert captured_headers["x-llm-gateway-session-id"] == "sess-9"

    # Attribute and dict-like access
    assert resp.choices[0].message.content == "Hello from gateway!"
    assert resp["choices"][0]["message"]["content"] == "Hello from gateway!"
    assert isinstance(resp.usage, UsageStats)
    assert resp.usage.prompt_tokens == 12
    assert resp.usage.completion_tokens == 8
    assert resp.usage.total_tokens == 20
    assert resp.usage.reasoning_tokens == 3
    assert resp["usage"]["total_tokens"] == 20

    # Gateway metadata
    assert resp.headers["x-request-id"] == "req-abc"
    assert resp.spend_basis == {
        "estimated_usd": 0.00125,
        "headroom_usd": 9.99875,
        "basis": "estimate+inflight",
    }
    assert resp.optimizer == {"applied": True, "mode": "trim"}
    assert resp.run_id == "run-xyz"
    assert resp.compaction == {
        "mode": "compact",
        "epoch": 2,
        "tokens_saved": 450,
        "lossy": False,
    }


def test_chat_completion_streaming_sse():
    sse_payload = (
        b":keepalive\n\n"
        b": another comment\n"
        b'data: {"id":"c1","choices":[{"index":0,"delta":{"role":"assistant","content":"Hel"}}]}\n\n'
        b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n'
        b'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\n'
        b"data: [DONE]\n\n"
        b'data: {"id":"ignored-after-done","choices":[{"index":0,"delta":{"content":"!"}}]}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=sse_payload,
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    with Gateway(
        base_url="http://gateway.test",
        api_key="sk-1",
        transport=httpx.MockTransport(handler),
    ) as client:
        stream = client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": "Say hello"}],
            stream=True,
        )
        chunks = list(stream)

    assert len(chunks) == 3
    assert all(isinstance(c, ChatCompletionChunk) for c in chunks)
    assert chunks[0].choices[0].delta.content == "Hel"
    assert chunks[1]["choices"][0]["delta"]["content"] == "lo"
    assert chunks[2].usage is not None
    assert chunks[2].usage.total_tokens == 7
    assert chunks[2].raw["id"] == "c1"


def test_embeddings_and_report_step():
    calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append((request.url.path, body, dict(request.headers)))
        if request.url.path == "/v1/embeddings":
            return _json_response(
                200,
                {
                    "object": "list",
                    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
                    "model": "text-embedding-3-small",
                    "usage": {"prompt_tokens": 2, "total_tokens": 2},
                },
            )
        if request.url.path == "/v1/agents/steps":
            if body.get("name") == "fail_step":
                return _json_response(500, {"detail": "step store unavailable"})
            return _json_response(200, {"ok": True, "step_id": "step-1"})
        return _json_response(404, {"detail": "not found"})

    with Gateway(
        base_url="http://gateway.test",
        api_key="sk-1",
        max_retries=0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with client.agent_run("tool-runner", run_id="run-step-1", session_id="s-1"):
            emb = client.embeddings.create(model="text-embedding-3-small", input="hello")
            assert emb.data[0].embedding == [0.1, 0.2]
            assert emb.usage.prompt_tokens == 2

            res = client.report_step(
                "web_search", kind="tool", duration_ms=15.5, status="ok", metadata={"q": "x"}
            )
            assert res == {"ok": True, "step_id": "step-1"}

            # Best-effort returns None by default on failure
            failed = client.report_step("fail_step")
            assert failed is None

            # Raises when raise_on_error=True
            with pytest.raises(GatewayError) as exc_info:
                client.report_step("fail_step", raise_on_error=True)
            assert exc_info.value.status_code == 500

    assert calls[0][0] == "/v1/embeddings"
    assert calls[0][2]["x-llm-gateway-run-id"] == "run-step-1"
    assert calls[1][0] == "/v1/agents/steps"
    assert calls[1][1] == {
        "name": "web_search",
        "kind": "tool",
        "duration_ms": 15.5,
        "status": "ok",
        "run_id": "run-step-1",
        "agent": "tool-runner",
        "session_id": "s-1",
        "metadata": {"q": "x"},
    }


def test_retries_backoff_retry_after_and_no_retry_mid_stream(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("llm_gateway_sdk.client.time.sleep", lambda s: sleeps.append(s))

    attempts = 0

    def retry_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("transient connect error", request=request)
        if attempts == 2:
            return _json_response(
                429,
                {"error": {"message": "slow down", "code": "rate_limit"}},
                headers={"Retry-After": "1.5"},
                request=request,
            )
        if attempts == 3:
            return _json_response(529, {"detail": "overloaded"}, request=request)
        return _json_response(
            200,
            {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}]},
            request=request,
        )

    with Gateway(
        base_url="http://gateway.test",
        api_key="sk-1",
        max_retries=3,
        transport=httpx.MockTransport(retry_handler),
    ) as client:
        resp = client.chat.completions.create(
            model="gpt-4o", messages=[{"role": "user", "content": "retry test"}]
        )
        assert resp.choices[0].message.content == "ok"

    assert attempts == 4
    assert len(sleeps) == 3
    assert sleeps[1] == 1.5  # Retry-After honored exactly

    # Verify streaming errors AFTER 200 headers are NOT retried
    stream_attempts = 0

    class MidStreamFail(httpx.SyncByteStream):
        def __iter__(self):
            yield b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'
            raise httpx.ReadError("connection dropped mid-stream")

    def mid_stream_handler(request: httpx.Request) -> httpx.Response:
        nonlocal stream_attempts
        stream_attempts += 1
        return httpx.Response(200, stream=MidStreamFail(), request=request)

    with Gateway(
        base_url="http://gateway.test",
        api_key="sk-1",
        max_retries=3,
        transport=httpx.MockTransport(mid_stream_handler),
    ) as client:
        stream = client.chat.completions.create(
            model="gpt-4o", messages=[{"role": "user", "content": "stream"}], stream=True
        )
        first = next(iter(stream))
        assert first.choices[0].delta.content == "hi"
        with pytest.raises(httpx.ReadError):
            next(iter(stream))
    assert stream_attempts == 1


@pytest.mark.parametrize(
    "status,exc_cls",
    [
        (401, GatewayAuthError),
        (403, GatewayAuthError),
        (429, GatewayRateLimitError),
        (408, GatewayTimeoutError),
        (504, GatewayTimeoutError),
        (500, GatewayError),
    ],
)
def test_typed_http_exceptions_and_metadata(status, exc_cls):
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            status,
            {
                "error": {"message": "boom", "code": "err_code", "reasoning_tokens": 9},
            },
            headers={
                "X-Request-Id": "req-err-1",
                "X-Gateway-Spend-Basis": "estimated_usd=0.01; basis=estimate",
                "X-Gateway-Optimizer": "bypassed",
            },
            request=request,
        )

    with Gateway(
        base_url="http://gateway.test",
        api_key="sk-1",
        max_retries=0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(exc_cls) as exc_info:
            client.chat.completions.create(
                model="gpt-4o", messages=[{"role": "user", "content": "fail"}]
            )

    err = exc_info.value
    assert err.status_code == status
    assert err.code == "err_code"
    assert err.request_id == "req-err-1"
    assert err.spend_basis == {"estimated_usd": 0.01, "basis": "estimate"}
    assert err.optimizer == "bypassed"
    assert err.reasoning_tokens == 9
    assert isinstance(err.body, dict)


def test_transport_timeout_raises_gateway_timeout_error(monkeypatch):
    monkeypatch.setattr("llm_gateway_sdk.client.time.sleep", lambda s: None)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with Gateway(
        base_url="http://gateway.test",
        api_key="sk-1",
        max_retries=1,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(GatewayTimeoutError):
            client.models.list()


@pytest.mark.asyncio
async def test_async_gateway_full_flow(monkeypatch):
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("llm_gateway_sdk.client.asyncio.sleep", no_sleep)

    attempts = 0
    seen_headers: list[dict[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        seen_headers.append(dict(request.headers))
        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                sse = (
                    b":keepalive\n\n"
                    b'data: {"id":"ac1","choices":[{"index":0,"delta":{"content":"async-"}}]}\n\n'
                    b'data: {"id":"ac1","choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
                    b"data: [DONE]\n\n"
                )
                return httpx.Response(200, content=sse, request=request)
            attempts += 1
            if attempts == 1:
                return _json_response(503, {"detail": "retry me"}, request=request)
            return _json_response(
                200,
                {
                    "id": "ac0",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                },
                request=request,
            )
        if request.url.path == "/v1/embeddings":
            return _json_response(200, {"data": [{"embedding": [0.5]}]}, request=request)
        if request.url.path == "/v1/models":
            return _json_response(200, {"data": [{"id": "claude-sonnet"}]}, request=request)
        if request.url.path == "/v1/agents/steps":
            return _json_response(200, {"ok": True}, request=request)
        return _json_response(404, {"detail": "not found"}, request=request)

    async with AsyncGateway(
        base_url="http://gateway.test",
        api_key="sk-async",
        max_retries=2,
        transport=httpx.MockTransport(handler),
    ) as client:
        with client.agent_run("async-agent", run_id="run-a1", session_id="sess-a1"):
            resp = await client.chat.completions.create(
                model="gpt-4o", messages=[{"role": "user", "content": "hi"}]
            )
            assert resp.choices[0].message.content == "done"
            assert resp.run_id == "run-a1"

            chunks1 = [
                c
                async for c in await client.chat.completions.create(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "stream"}],
                    stream=True,
                )
            ]
            assert "".join(c.choices[0].delta.content or "" for c in chunks1) == "async-ok"

            chunks2 = [
                c
                async for c in client.chat.completions.stream(
                    model="gpt-4o",
                    messages=[{"role": "user", "content": "stream2"}],
                )
            ]
            assert "".join(c.choices[0].delta.content or "" for c in chunks2) == "async-ok"

            emb = await client.embeddings.create(model="embed", input="x")
            assert emb.data[0].embedding == [0.5]

            models = await client.models.list()
            assert models.data[0].id == "claude-sonnet"

            step = await client.report_step("async_tool", duration_ms=5.0)
            assert step == {"ok": True}

    assert attempts == 2
    assert all(h["x-llm-gateway-run-id"] == "run-a1" for h in seen_headers)
    assert all(h["x-llm-gateway-agent"] == "async-agent" for h in seen_headers)


def test_context_headers_and_effective_policy_sync():
    assert context_headers() == {}
    assert context_headers(agent="coder", context_profile="compact-fast") == {
        "X-Gateway-Agent": "coder",
        "X-Gateway-Context-Profile": "compact-fast",
    }
    assert deziss_gateway.context_headers is context_headers

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/chat/completions":
            return _json_response(
                200,
                {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}]},
            )
        if request.url.path == "/admin/context/effective":
            return _json_response(
                200,
                {
                    "effective": {"mode": "compact", "keep_recent_turns": 12},
                    "sources": {"mode": "global", "keep_recent_turns": "agent"},
                },
            )
        return _json_response(404, {"detail": "not found"})

    with Gateway(
        base_url="http://gateway.test/v1",
        api_key="sk-admin",
        transport=httpx.MockTransport(handler),
    ) as client:
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
            agent="coding-agent",
            context_profile="deep-compact",
        )
        assert resp.choices[0].message.content == "ok"

        policy = client.context.effective(
            owner_id="proj-1",
            key_prefix="sk-p1",
            user_id="u-1",
            agent_id="coding-agent",
        )
        assert policy["effective"]["mode"] == "compact"
        assert policy["sources"]["keep_recent_turns"] == "agent"

    chat_req = seen[0]
    assert chat_req.headers["x-gateway-agent"] == "coding-agent"
    assert chat_req.headers["x-gateway-context-profile"] == "deep-compact"
    chat_body = json.loads(chat_req.content.decode("utf-8"))
    assert "agent" not in chat_body
    assert "context_profile" not in chat_body

    policy_req = seen[1]
    assert policy_req.url.path == "/admin/context/effective"
    assert dict(policy_req.url.params) == {
        "owner_id": "proj-1",
        "key_prefix": "sk-p1",
        "user_id": "u-1",
        "agent_id": "coding-agent",
    }


@pytest.mark.asyncio
async def test_context_headers_and_effective_policy_async():
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/chat/completions":
            return _json_response(
                200,
                {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}]},
            )
        return _json_response(200, {"effective": {"mode": "hybrid"}, "sources": {"mode": "agent"}})

    async with AsyncGateway(
        base_url="http://gateway.test/v1",
        api_key="sk-admin",
        transport=httpx.MockTransport(handler),
    ) as client:
        await client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
            agent="research-agent",
            context_profile="hybrid-long",
        )
        policy = await client.context.effective(owner_id="proj-2", agent_id="research-agent")
        assert policy["effective"]["mode"] == "hybrid"

    assert seen[0].headers["x-gateway-agent"] == "research-agent"
    assert seen[0].headers["x-gateway-context-profile"] == "hybrid-long"
    assert seen[1].url.path == "/admin/context/effective"
    assert dict(seen[1].url.params) == {"owner_id": "proj-2", "agent_id": "research-agent"}
