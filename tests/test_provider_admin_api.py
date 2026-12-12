"""Admin API for provider presets: GET /admin/backends/providers, create/update with
provider fields, secret masking and merge, adapter health and model sync. Fake keys only."""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel

from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.models import LLMBackend
from llm_gateway.providers import adapters
from llm_gateway.routers import backends
from llm_gateway.services.config_service import _backends_cache


@pytest.fixture
async def db_sess():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


@pytest.fixture
def fake_aws(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        if req.url.path == "/foundation-models":
            return httpx.Response(200, json={"modelSummaries": [{"modelId": "amazon.nova-lite-v1:0"},
                                                                {"modelId": "amazon.titan-embed-text-v2:0"}]})
        return httpx.Response(404, json={"message": "nope"})

    monkeypatch.setattr(adapters, "INNER_TRANSPORT_FACTORY", lambda: httpx.MockTransport(handler))
    return seen


def _client(session):
    app = FastAPI()
    app.include_router(backends.router)
    app.include_router(backends.servers_router)
    user = SimpleNamespace(id="u1", email="u1@test.local", role=Role.ADMIN, is_superuser=True)
    app.dependency_overrides[current_active_user] = lambda: user

    async def _get_sess():
        yield session

    app.dependency_overrides[get_session] = _get_sess
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://gateway.local")


@pytest.mark.asyncio
async def test_providers_endpoint_lists_catalog(db_sess):
    async with _client(db_sess) as ac:
        r = await ac.get("/admin/backends/providers")
        r2 = await ac.get("/admin/servers/providers")
    assert r.status_code == 200 and r2.status_code == 200
    data = r.json()
    ids = {p["id"] for p in data["providers"]}
    assert {"bedrock", "vertex", "azure-openai", "mistral", "openrouter"} <= ids
    bedrock = next(p for p in data["providers"] if p["id"] == "bedrock")
    assert bedrock["auth_styles"] == ["sigv4", "bearer"]
    assert any(f["name"] == "aws_secret_access_key" and f["target"] == "secret" for f in bedrock["fields"])


@pytest.mark.asyncio
async def test_create_bedrock_masks_secrets_and_discovers_models(db_sess, fake_aws):
    _backends_cache.clear()
    async with _client(db_sess) as ac:
        r = await ac.post("/admin/backends", json={
            "name": "bed", "base_url": "", "backend_type": "custom", "provider_id": "bedrock",
            "provider_config": {"region": "eu-west-1", "aws_access_key_id": "AKIDEXAMPLE",
                                "aws_secret_access_key": "fake-secret-in-config"},
            "provider_secrets": {"aws_session_token": "fake-session"},
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["base_url"] == "https://bedrock-runtime.eu-west-1.amazonaws.com"
        assert body["backend_type"] == "bedrock"
        assert "aws_secret_access_key" not in body["provider_config"]
        assert json.loads(body["provider_secrets"]) == {"aws_secret_access_key": "********",
                                                        "aws_session_token": "********"}
        assert "fake-secret" not in r.text and "fake-session" not in r.text
        assert body["models"] == ["amazon.nova-lite-v1:0", "amazon.titan-embed-text-v2:0"]
        assert fake_aws[-1].headers["authorization"].startswith("AWS4-HMAC-SHA256")
        assert fake_aws[-1].headers["x-amz-security-token"] == "fake-session"

        # masked values keep the stored secret, empty deletes, new replaces
        r = await ac.patch("/admin/backends/bed", json={"provider_secrets": {
            "aws_secret_access_key": "********", "aws_session_token": ""}})
        assert r.status_code == 200, r.text
        stored = await db_sess.get(LLMBackend, "bed")
        await db_sess.refresh(stored)
        assert json.loads(stored.provider_secrets) == {"aws_secret_access_key": "fake-secret-in-config"}

        r = await ac.patch("/admin/backends/bed", json={"provider_config": {
            "region": "eu-west-1", "aws_access_key_id": "AKIDEXAMPLE", "auth_style": "nope"}})
        assert r.status_code == 422

        h = await ac.get("/admin/backends/bed/health")
        assert h.json()["status"] == "healthy" and h.json()["checked_path"] == "models"
        s = await ac.post("/admin/backends/bed/sync-models")
        assert s.status_code == 200 and s.json()["count"] == 2


@pytest.mark.asyncio
async def test_unknown_provider_and_missing_template_value(db_sess):
    async with _client(db_sess) as ac:
        r = await ac.post("/admin/backends", json={"name": "x", "base_url": "", "provider_id": "nope"})
        assert r.status_code == 422
        r = await ac.post("/admin/backends", json={"name": "y", "base_url": "", "provider_id": "azure-openai"})
        assert r.status_code == 422 and "resource" in r.text


@pytest.mark.asyncio
async def test_plain_backend_unchanged(db_sess):
    _backends_cache.clear()
    async with _client(db_sess) as ac:
        r = await ac.post("/admin/backends", json={"name": "plain", "base_url": "localhost:9",
                                                   "backend_type": "vllm", "models": ["m"]})
    assert r.status_code == 200
    assert r.json()["provider_id"] is None and r.json()["provider_secrets"] is None
