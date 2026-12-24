"""Tests for 3-state automated provider verification and CustomProviderTransport."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from llm_gateway.providers.adapters import CustomProviderTransport, adapter_kind, make_transport
from llm_gateway.providers.verify import VerificationStore, verify_provider


@pytest.mark.asyncio
async def test_verify_provider_models_and_inference_ok():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "demo-model"}]})
        if req.method == "POST" and req.url.path.endswith("/chat/completions"):
            body = json.loads(req.content)
            assert body["model"] == "demo-model"
            return httpx.Response(
                200,
                json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}]},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rec = await verify_provider(
            "openai",
            api_key="sk-test",
            base_url="https://api.example.com/v1",
            client=client,
            record=False,
        )
    assert rec.status == "verified"
    assert rec.models_ok is True
    assert rec.models_count == 1
    assert rec.inference_ok is True
    assert rec.tested_model == "demo-model"
    assert rec.checked_at is not None
    assert rec.latency_ms is not None


@pytest.mark.asyncio
async def test_verify_provider_models_ok_but_inference_fails_is_failed():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "demo-model"}]})
        if req.method == "POST" and req.url.path.endswith("/chat/completions"):
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rec = await verify_provider(
            "openai",
            api_key="sk-test",
            base_url="https://api.example.com/v1",
            client=client,
            record=False,
        )
    assert rec.status == "failed"
    assert rec.models_ok is True
    assert rec.inference_ok is False
    assert "500" in (rec.error or "")


@pytest.mark.asyncio
async def test_verify_provider_missing_key_is_unverified():
    rec = await verify_provider(
        "openai",
        api_key=None,
        base_url="https://api.example.com/v1",
        record=False,
    )
    assert rec.status == "unverified"
    assert rec.checked_at is not None


def test_verification_store_snapshot_uses_three_states():
    store = VerificationStore()
    snap = store.snapshot()
    assert len(snap) == 117
    assert {r["status"] for r in snap}.issubset({"verified", "unverified", "failed"})


@pytest.mark.asyncio
async def test_custom_provider_transport_non_openai_generate():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "custom-7b"}]})
        if req.method == "POST" and req.url.path == "/api/generate":
            payload = json.loads(req.content)
            assert payload["model"] == "custom-7b"
            assert "Hello" in payload["prompt"]
            return httpx.Response(200, json={"data": {"text": "Hi from custom API"}})
        return httpx.Response(404)

    backend = SimpleNamespace(
        name="my-custom",
        backend_type="custom",
        provider_id=None,
        base_url="https://custom.example.com",
        api_key="tok-123",
        models=["custom-7b"],
        provider_config={
            "adapter_protocol": "custom_http",
            "request_path": "/api/generate",
            "prompt_field": "prompt",
            "model_field": "model",
            "response_text_path": "data.text",
            "models_path": "/api/tags",
            "models_list_path": "models",
            "models_id_field": "name",
        },
        provider_secrets={},
    )
    assert adapter_kind(backend) == "custom_http"
    transport = make_transport(backend, inner=httpx.MockTransport(handler))
    assert isinstance(transport, CustomProviderTransport)

    async with httpx.AsyncClient(transport=transport, base_url="https://custom.example.com") as client:
        # 1) /v1/models
        mr = await client.get("/v1/models")
        assert mr.status_code == 200
        assert mr.json()["data"][0]["id"] == "custom-7b"

        # 2) non-streaming chat completion
        cr = await client.post(
            "/v1/chat/completions",
            json={"model": "custom-7b", "messages": [{"role": "user", "content": "Hello"}]},
        )
        assert cr.status_code == 200
        assert cr.json()["choices"][0]["message"]["content"] == "Hi from custom API"

        # 3) streaming SSE wrapping
        sr = await client.post(
            "/v1/chat/completions",
            json={"model": "custom-7b", "stream": True, "messages": [{"role": "user", "content": "Hello"}]},
        )
        assert sr.status_code == 200
        assert "Hi from custom API" in sr.text
        assert "[DONE]" in sr.text

    await transport.aclose()
