"""Tests for separated Kubernetes health probes: startup, live, ready."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient


class _FailingSessionCM:
    async def __aenter__(self):
        raise RuntimeError("postgres unavailable")

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _HealthySessionCM:
    async def __aenter__(self):
        session = AsyncMock()
        session.execute = AsyncMock(return_value=MagicMock())
        return session

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.fixture
async def raw_client():
    """Unauthenticated HTTP client mimicking Kubernetes kubelet probes."""
    from llm_gateway.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_health_startup_returns_200(raw_client):
    resp = await raw_client.get("/health/startup")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "probe": "startup"}


@pytest.mark.asyncio
async def test_health_live_returns_200_when_db_and_redis_fail(raw_client, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://unreachable:6379/0")
    with patch("llm_gateway.database._async_session", return_value=_FailingSessionCM()):
        resp = await raw_client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "probe": "live"}


@pytest.mark.asyncio
async def test_health_ready_returns_200_when_healthy_without_redis(raw_client, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "")
    with patch("llm_gateway.database._async_session", return_value=_HealthySessionCM()):
        resp = await raw_client.get("/health/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["probe"] == "ready"
    assert body["checks"]["database"]["status"] == "up"
    assert body["checks"]["redis"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_health_ready_returns_503_when_db_fails(raw_client, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "")
    with patch("llm_gateway.database._async_session", return_value=_FailingSessionCM()):
        resp = await raw_client.get("/health/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["probe"] == "ready"
    assert body["checks"]["database"]["status"] == "down"
    assert body["checks"]["database"]["error"] == "RuntimeError"
    assert body["checks"]["redis"]["status"] == "skipped"


@pytest.mark.asyncio
async def test_health_ready_checks_redis_when_configured(raw_client, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")

    mock_redis = AsyncMock()
    mock_redis.ping = AsyncMock(return_value=True)
    mock_redis.aclose = AsyncMock()

    with (
        patch("llm_gateway.database._async_session", return_value=_HealthySessionCM()),
        patch("redis.asyncio.from_url", return_value=mock_redis),
    ):
        resp = await raw_client.get("/health/ready")

    assert resp.status_code == 200
    body = resp.json()
    assert body["checks"]["database"]["status"] == "up"
    assert body["checks"]["redis"]["status"] == "up"
    mock_redis.ping.assert_awaited_once()
    mock_redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_health_ready_returns_503_when_redis_fails(raw_client, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")

    mock_redis = AsyncMock()
    mock_redis.ping = AsyncMock(side_effect=ConnectionError("redis down"))
    mock_redis.aclose = AsyncMock()

    with (
        patch("llm_gateway.database._async_session", return_value=_HealthySessionCM()),
        patch("redis.asyncio.from_url", return_value=mock_redis),
    ):
        resp = await raw_client.get("/health/ready")

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["database"]["status"] == "up"
    assert body["checks"]["redis"]["status"] == "down"
    assert body["checks"]["redis"]["error"] == "ConnectionError"


@pytest.mark.asyncio
async def test_existing_health_endpoint_preserved(raw_client):
    with patch("llm_gateway.database._async_session", return_value=_HealthySessionCM()):
        resp = await raw_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "service": "llm-gateway", "database": "up"}
