"""End to end: /v1/chat/completions and /v1/messages through a native adapter.

The real proxy core, auth headers, fallback wrapper and pooled client run; only
the adapter's inner transport is an httpx.MockTransport standing in for Bedrock.
Fake credentials only.
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from llm_gateway import proxy_helpers as ph
from llm_gateway.models import BackendType, LLMBackend
from llm_gateway.providers import adapters
from llm_gateway.providers.eventstream import encode_message


def _events(*pairs):
    return b"".join(encode_message({":event-type": et, ":content-type": "application/json",
                                    ":message-type": "event"}, json.dumps(p).encode()) for et, p in pairs)


CONVERSE_STREAM = _events(
    ("messageStart", {"role": "assistant"}),
    ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Hi "}}),
    ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "there"}}),
    ("messageStop", {"stopReason": "end_turn"}),
    ("metadata", {"usage": {"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}}),
)
CONVERSE = {"output": {"message": {"role": "assistant", "content": [{"text": "Hi there"}]}},
            "stopReason": "end_turn", "usage": {"inputTokens": 3, "outputTokens": 2, "totalTokens": 5}}


class FakeBedrock:
    def __init__(self):
        self.requests = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.path.endswith("/converse-stream"):
            # chunked oddly on purpose: frames split across chunk boundaries
            chunks = [CONVERSE_STREAM[i:i + 11] for i in range(0, len(CONVERSE_STREAM), 11)]
            return httpx.Response(200, headers={"content-type": "application/vnd.amazon.eventstream"},
                                  stream=httpx.ByteStream(b"".join(chunks)))
        return httpx.Response(200, json=CONVERSE)


@pytest.fixture
def fake_bedrock(monkeypatch):
    fake = FakeBedrock()
    monkeypatch.setattr(adapters, "INNER_TRANSPORT_FACTORY", lambda: httpx.MockTransport(fake))
    ph._backend_clients.clear()
    ph._model_quarantines.clear()
    yield fake
    ph._backend_clients.clear()
    ph._model_quarantines.clear()


def _backend():
    return LLMBackend(name="bedrock-test", base_url="https://bedrock-runtime.us-east-1.amazonaws.com",
                      backend_type=BackendType.BEDROCK, provider_id="bedrock",
                      provider_config={"aws_access_key_id": "AKIDEXAMPLE"},
                      provider_secrets=json.dumps({"aws_secret_access_key": "fake-secret"}),
                      models=["amazon.nova-lite-v1:0"], allowed_endpoints=["*"])


def _request(body):
    request = MagicMock()
    request.method = "POST"
    request.json = AsyncMock(return_value=body)
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    request.query_params = {}
    request.headers = {"authorization": "Bearer gateway-client-key", "content-type": "application/json"}
    request.client = MagicMock(host="203.0.113.9")
    request.url = MagicMock(path="/v1/chat/completions")
    request.state = MagicMock(spec=["user", "spend_hold", "concurrency_acquired", "concurrency_key"])
    request.state.user = MagicMock(owner_id="e2e-owner", key_hash="e2e-hash", max_concurrency=None)
    request.state.spend_hold = None
    request.state.concurrency_acquired = False
    request.state.concurrency_key = None
    return request


def _session_and_config():
    session = AsyncMock()
    row = MagicMock()
    row.scalars.return_value.first.return_value = None
    row.scalars.return_value.all.return_value = []
    row.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=row)
    config = AsyncMock()

    async def get_setting(_s, key, default="false"):
        if key in ("ENABLE_BUDGET_ENFORCEMENT", "ENABLE_SPEND_TRACKING"):
            return "false"
        return default

    config.get_setting = AsyncMock(side_effect=get_setting)
    return session, config


def _patches(backend):
    owner_service = MagicMock(get_decrypted_key=AsyncMock(return_value=None))
    return [
        patch("llm_gateway.routers.proxy.apply_rate_limit", AsyncMock()),
        patch("llm_gateway.routers.proxy.get_target_backend", AsyncMock(return_value=backend)),
        patch("llm_gateway.routers.proxy.check_owner_permissions", AsyncMock()),
        patch("llm_gateway.routers.proxy.record_routed_url", MagicMock()),
        patch("llm_gateway.services.get_owner_service", return_value=owner_service),
        patch("llm_gateway.services.prompt_validation_service.validate_prompt",
              AsyncMock(return_value={"ok": True})),
        patch("llm_gateway.services.context_recovery_dispatch.compress_oversized_body",
              AsyncMock(side_effect=lambda **kw: (kw["body"], None, {}))),
        patch("llm_gateway.proxy_helpers.output_guardrail_kwargs", AsyncMock(return_value={})),
        patch("llm_gateway.proxy_helpers.output_pii_kwargs", AsyncMock(return_value={})),
    ]


async def _run(coro_factory, backend):
    from contextlib import ExitStack

    with ExitStack() as stack:
        for p in _patches(backend):
            stack.enter_context(p)
        resp = await coro_factory()
        body = b""
        if hasattr(resp, "body_iterator"):
            async for chunk in resp.body_iterator:
                body += chunk if isinstance(chunk, bytes) else chunk.encode()
        else:
            body = resp.body
        return resp, body.decode()


def _assert_signed(fake):
    req = fake.requests[-1]
    assert req.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "gateway-client-key" not in json.dumps(dict(req.headers))


@pytest.mark.asyncio
async def test_chat_completions_non_stream_through_bedrock(fake_bedrock):
    from llm_gateway.routers.proxy import _proxy_request_core

    backend = _backend()
    body = {"model": "amazon.nova-lite-v1:0", "messages": [{"role": "user", "content": "hello"}]}
    session, config = _session_and_config()
    resp, text = await _run(lambda: _proxy_request_core("v1/chat/completions", _request(body), config, session), backend)
    assert resp.status_code == 200, text
    data = json.loads(text)
    assert data["choices"][0]["message"]["content"] == "Hi there"
    assert data["usage"]["total_tokens"] == 5
    assert fake_bedrock.requests[-1].url.raw_path == b"/model/amazon.nova-lite-v1%3A0/converse"
    _assert_signed(fake_bedrock)


@pytest.mark.asyncio
async def test_chat_completions_stream_through_bedrock(fake_bedrock):
    from llm_gateway.routers.proxy import _proxy_request_core

    backend = _backend()
    body = {"model": "amazon.nova-lite-v1:0", "stream": True,
            "messages": [{"role": "user", "content": "hello"}]}
    session, config = _session_and_config()
    resp, text = await _run(lambda: _proxy_request_core("v1/chat/completions", _request(body), config, session), backend)
    assert resp.status_code == 200
    contents = [json.loads(line[6:])["choices"][0]["delta"].get("content", "")
                for line in text.split("\n\n") if line.startswith("data: {") and '"choices":[{' in line]
    assert "".join(contents) == "Hi there"
    assert text.rstrip().endswith("data: [DONE]")
    assert fake_bedrock.requests[-1].url.path.endswith("/converse-stream")
    _assert_signed(fake_bedrock)


@pytest.mark.asyncio
async def test_messages_endpoint_through_bedrock(fake_bedrock):
    from llm_gateway.routers.proxy import anthropic_messages_endpoint

    backend = _backend()
    body = {"model": "amazon.nova-lite-v1:0", "max_tokens": 50,
            "messages": [{"role": "user", "content": "hello"}]}
    request = _request(body)
    request.url = "http://localhost/v1/messages"
    session, config = _session_and_config()
    with patch("llm_gateway.routers.proxy.record_request_metrics", MagicMock()):
        resp, text = await _run(lambda: anthropic_messages_endpoint(request, config_service=config, session=session),
                                backend)
    assert resp.status_code == 200, text
    data = json.loads(text)
    assert data["type"] == "message"
    assert "Hi there" in json.dumps(data["content"])
    sent = json.loads(fake_bedrock.requests[-1].content)
    assert sent["messages"][0]["content"] == [{"text": "hello"}]
    assert sent["inferenceConfig"]["maxTokens"] == 50
    _assert_signed(fake_bedrock)
