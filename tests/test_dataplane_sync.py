"""Tests for Phase 3 control-plane Redis snapshot publisher & usage stream consumer."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from llm_gateway.auth.models import Role, User
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.models import APIKey, BackendType, ModelServer, Owner, OwnerType, SpendRecord, SystemSetting
from llm_gateway.services import dataplane_sync as dp
from llm_gateway.services import spend_service


class FakeRedis:
    """Minimal async Redis fake supporting KV, pub/sub, and Streams."""

    def __init__(self, *, busygroup: bool = False) -> None:
        self.kv: dict[str, str] = {}
        self.counters: dict[str, int] = {}
        self.published: list[tuple[str, str]] = []
        self.groups: set[tuple[str, str]] = set()
        self.busygroup = busygroup
        self.stream_batches: list[list[tuple[str, dict]]] = []
        self.acked: list[tuple[str, str, tuple[str, ...]]] = []

    async def incr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def set(self, key: str, value: str) -> bool:
        self.kv[key] = value
        return True

    async def publish(self, channel: str, payload: str) -> int:
        self.published.append((channel, payload))
        return 1

    async def xgroup_create(self, stream: str, group: str, id: str = "0", mkstream: bool = False) -> bool:
        if self.busygroup or (stream, group) in self.groups:
            raise RuntimeError("BUSYGROUP Consumer Group name already exists")
        self.groups.add((stream, group))
        return True

    async def xreadgroup(self, group: str, consumer: str, streams: dict[str, str], count: int = 200):
        if not self.stream_batches:
            return []
        stream_key = next(iter(streams.keys()))
        batch = self.stream_batches.pop(0)
        return [(stream_key, batch[:count])]

    async def xack(self, stream: str, group: str, *ids: str) -> int:
        self.acked.append((stream, group, ids))
        return len(ids)


@pytest.fixture
async def seeded_db(db_session):
    owner = Owner(id="proj:alpha", type=OwnerType.PROJECT, name="Alpha")
    db_session.add(owner)

    expires = datetime(2027, 6, 15, 12, 30, 0)
    key_hash = "A" * 64
    api_key = APIKey(
        key_hash=key_hash,
        prefix="sk-secret-raw",
        owner_id="proj:alpha",
        scopes=["llm:chat", "llm:read"],
        rate_limit_rpm=120,
        rate_limit_tpm=50000,
        max_concurrency=8,
        is_active=True,
        expires_at=expires,
    )
    db_session.add(api_key)

    servers = [
        ModelServer(
            name="vllm-ok",
            base_url="http://vllm:8000",
            backend_type=BackendType.VLLM,
            models=["llama-3"],
            weight=100,
            allowed_endpoints=["/v1/chat/completions"],
            fallback_urls=["http://vllm-2:8000"],
        ),
        ModelServer(
            name="ollama-ok",
            base_url="http://ollama:11434",
            backend_type=BackendType.OLLAMA,
            models=["qwen3"],
            weight=50,
        ),
        ModelServer(
            name="sglang-auth",
            base_url="http://sglang:30000",
            backend_type=BackendType.SGLANG,
            api_key="super-secret-upstream-key",
            models=["m1"],
        ),
        ModelServer(
            name="llamacpp-psec",
            base_url="http://llamacpp:8080",
            backend_type=BackendType.LLAMACPP,
            provider_secrets='{"aws_secret":"top-secret-json"}',
            models=["m2"],
        ),
        ModelServer(
            name="vllm-translate",
            base_url="http://vllm-t:8000",
            backend_type=BackendType.VLLM,
            translation_mode="anthropic_to_openai",
            models=["m3"],
        ),
        ModelServer(
            name="ollama-think",
            base_url="http://ollama-t:11434",
            backend_type=BackendType.OLLAMA,
            normalize_thinking=True,
            models=["m4"],
        ),
        ModelServer(
            name="anthropic-cloud",
            base_url="https://api.anthropic.com",
            backend_type=BackendType.ANTHROPIC,
            models=["claude-sonnet-4"],
        ),
    ]
    for s in servers:
        db_session.add(s)

    db_session.add(SystemSetting(key="DEFAULT_RATE_LIMIT_RPM", value="90"))
    db_session.add(SystemSetting(key="ENABLE_GUARDRAILS", value="true"))
    await db_session.commit()
    return db_session


def test_is_dataplane_sync_enabled_defaults(monkeypatch):
    monkeypatch.delenv("DATAPLANE_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert dp.is_dataplane_sync_enabled() is False

    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    assert dp.is_dataplane_sync_enabled() is True

    monkeypatch.setenv("DATAPLANE_SYNC_ENABLED", "false")
    assert dp.is_dataplane_sync_enabled() is False

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("DATAPLANE_SYNC_ENABLED", "true")
    assert dp.is_dataplane_sync_enabled() is True


@pytest.mark.asyncio
async def test_build_snapshot_redaction_and_classification(seeded_db, monkeypatch):
    monkeypatch.setenv("RUST_PROXY_ENABLED", "true")
    monkeypatch.setenv("RUST_PROXY_FALLBACK_TO_PYTHON", "false")

    snap = await dp.build_snapshot(seeded_db, version=7)
    blob = json.dumps(snap)

    # Security redaction checks
    assert "super-secret-upstream-key" not in blob
    assert "top-secret-json" not in blob
    assert "sk-secret-raw" not in blob
    assert "hashed_password" not in blob
    assert "encrypted_key" not in blob

    # Exact meta contract
    meta = snap["meta"]
    assert set(meta.keys()) == {
        "schema_version",
        "version",
        "published_at",
        "key_count",
        "route_count",
        "rust_eligible_routes",
    }
    assert meta["schema_version"] == 1
    assert meta["version"] == 7
    assert meta["published_at"].endswith("Z")
    assert meta["key_count"] == 1
    assert meta["route_count"] == 7
    assert meta["rust_eligible_routes"] == 2

    # Exact keys contract (lowercased SHA-256 hex)
    expected_hash = "a" * 64
    assert list(snap["keys"].keys()) == [expected_hash]
    key_entry = snap["keys"][expected_hash]
    assert key_entry == {
        "owner_id": "proj:alpha",
        "scopes": ["llm:chat", "llm:read"],
        "rate_limit_rpm": 120,
        "rate_limit_tpm": 50000,
        "max_concurrency": 8,
        "is_active": True,
        "expires_at": "2027-06-15T12:30:00Z",
    }

    # Exact routes classification contract
    routes_by_name = {r["name"]: r for r in snap["routes"]}
    assert routes_by_name["vllm-ok"]["requires_python"] is False
    assert routes_by_name["vllm-ok"]["reason"] is None
    assert routes_by_name["ollama-ok"]["requires_python"] is False
    assert routes_by_name["ollama-ok"]["reason"] is None
    assert routes_by_name["sglang-auth"]["requires_python"] is True
    assert routes_by_name["sglang-auth"]["reason"] == "upstream_auth"
    assert routes_by_name["llamacpp-psec"]["requires_python"] is True
    assert routes_by_name["llamacpp-psec"]["reason"] == "provider_secrets"
    assert routes_by_name["vllm-translate"]["requires_python"] is True
    assert routes_by_name["vllm-translate"]["reason"] == "protocol_translation"
    assert routes_by_name["ollama-think"]["requires_python"] is True
    assert routes_by_name["ollama-think"]["reason"] == "normalize_thinking"
    assert routes_by_name["anthropic-cloud"]["requires_python"] is True
    assert routes_by_name["anthropic-cloud"]["reason"] == "unsupported_backend_type"

    for route in snap["routes"]:
        assert set(route.keys()) == {
            "name",
            "base_url",
            "backend_type",
            "models",
            "weight",
            "allowed_endpoints",
            "fallback_urls",
            "requires_python",
            "reason",
        }

    # Exact policies contract
    policies = snap["policies"]
    assert set(policies.keys()) == {
        "schema_version",
        "max_request_bytes",
        "rust_proxy_enabled",
        "fallback_to_python",
        "passthrough_prefixes",
        "default_rate_limit_rpm",
        "guardrails_enabled",
    }
    assert policies["schema_version"] == 1
    assert policies["rust_proxy_enabled"] is True
    assert policies["fallback_to_python"] is False
    assert policies["default_rate_limit_rpm"] == 90
    assert policies["guardrails_enabled"] is True
    assert policies["passthrough_prefixes"] == [
        "/admin",
        "/auth",
        "/mcp",
        "/oauth",
        "/.well-known",
        "/api/",
        "/static",
        "/health",
        "/metrics",
        "/docs",
        "/openapi.json",
        "/favicon.ico",
    ]


def test_classify_route_openai_compat_is_rust_eligible():
    srv = SimpleNamespace(
        backend_type="openai_compat",
        api_key=None,
        provider_secrets=None,
        translation_mode="none",
        normalize_thinking=False,
    )
    bt, req_py, reason = dp._classify_route(srv)
    assert (bt, req_py, reason) == ("openai_compat", False, None)


@pytest.mark.asyncio
async def test_publish_snapshot_writes_keys_and_publishes_invalidation(seeded_db):
    fake = FakeRedis()
    snap1 = await dp.publish_snapshot(seeded_db, redis_client=fake, reason="boot")
    snap2 = await dp.publish_snapshot(seeded_db, redis_client=fake, reason="manual")

    assert snap1["meta"]["version"] == 1
    assert snap2["meta"]["version"] == 2
    assert set(fake.kv.keys()) == {"gw:dp:meta", "gw:dp:keys", "gw:dp:routes", "gw:dp:policies"}

    stored_meta = json.loads(fake.kv["gw:dp:meta"])
    assert stored_meta == snap2["meta"]
    assert len(json.loads(fake.kv["gw:dp:keys"])) == 1
    assert len(json.loads(fake.kv["gw:dp:routes"])) == 7
    assert json.loads(fake.kv["gw:dp:policies"])["schema_version"] == 1

    assert len(fake.published) == 2
    chan, payload_raw = fake.published[1]
    assert chan == "gw:dp:invalidate"
    payload = json.loads(payload_raw)
    assert payload["version"] == 2
    assert payload["reason"] == "manual"
    assert payload["published_at"].endswith("Z")

    status = dp.get_dataplane_status()
    assert status["last_version"] == 2
    assert status["last_error"] is None
    assert status["key_count"] == 1
    assert status["route_count"] == 7
    assert status["rust_eligible_routes"] == 2


@pytest.mark.asyncio
async def test_consume_usage_stream_persists_spend_and_skips_malformed(db_session, monkeypatch):
    monkeypatch.setenv("SPEND_ASYNC_FLUSH", "false")
    before_total = dp.get_dataplane_status()["usage_events_consumed"]

    fake = FakeRedis(busygroup=True)  # verifies BUSYGROUP is ignored cleanly
    fake.stream_batches.append(
        [
            (
                "1-0",
                {
                    "owner_id": "proj:alpha",
                    "api_key_hash": "B" * 64,
                    "model": "gpt-4o-mini",
                    "provider": "openai",
                    "input_tokens": "1000",
                    "output_tokens": "500",
                    "cached_tokens": "200",
                    "status": "200",
                    "ts": "2026-12-24T09:00:00Z",
                },
            ),
            (
                "2-0",
                {
                    "owner_id": "proj:alpha",
                    "model": "gpt-4o-mini",
                    "provider": "openai",
                    "input_tokens": "not-an-int",
                    "output_tokens": "10",
                },
            ),
            (
                "3-0",
                {
                    "owner_id": "",
                    "model": "gpt-4o-mini",
                    "provider": "openai",
                    "input_tokens": "1",
                    "output_tokens": "1",
                },
            ),
            (
                "4-0",
                {
                    b"owner_id": b"proj:beta",
                    b"api_key_hash": b"",
                    b"model": b"llama-3",
                    b"provider": b"vllm",
                    b"input_tokens": b"250",
                    b"output_tokens": b"100",
                    b"cached_tokens": b"0",
                    b"status": b"200",
                    b"ts": b"2026-12-24T09:00:01Z",
                },
            ),
        ]
    )

    consumed = await dp.consume_usage_stream(fake, batch_size=200, session=db_session)
    assert consumed == 2
    assert fake.acked == [("gw:dp:usage", "gw-billing", ("1-0", "2-0", "3-0", "4-0"))]
    assert dp.get_dataplane_status()["usage_events_consumed"] == before_total + 2

    res = await db_session.execute(select(SpendRecord).order_by(SpendRecord.id.asc()))
    rows = list(res.scalars().all())
    assert len(rows) == 2
    assert rows[0].owner_id == "proj:alpha"
    assert rows[0].api_key_hash == "b" * 64
    assert rows[0].input_tokens == 1000
    assert rows[0].output_tokens == 500
    assert rows[0].cost_usd > 0
    assert rows[1].owner_id == "proj:beta"
    assert rows[1].api_key_hash is None
    assert rows[1].input_tokens == 250
    assert rows[1].output_tokens == 100
    assert rows[1].cost_usd == 0.0


@pytest.mark.asyncio
async def test_consume_usage_stream_uses_enqueue_when_async_flush_enabled(db_session, monkeypatch):
    monkeypatch.setenv("SPEND_ASYNC_FLUSH", "true")
    spend_service.spend_writer.clear()
    try:
        fake = FakeRedis()
        fake.stream_batches.append(
            [
                (
                    "10-0",
                    {
                        "owner_id": "proj:async",
                        "api_key_hash": "c" * 64,
                        "model": "gpt-4o-mini",
                        "provider": "openai",
                        "input_tokens": "500",
                        "output_tokens": "100",
                        "cached_tokens": "0",
                        "status": "200",
                        "ts": "2026-12-24T09:05:00Z",
                    },
                )
            ]
        )
        consumed = await dp.consume_usage_stream(fake, session=db_session)
        assert consumed == 1
        assert len(spend_service.spend_writer) == 1
        assert fake.acked == [("gw:dp:usage", "gw-billing", ("10-0",))]
    finally:
        spend_service.spend_writer.clear()


@pytest.mark.asyncio
async def test_dataplane_sync_loop_follower_noop_and_cancels_cleanly(monkeypatch):
    monkeypatch.setenv("DATAPLANE_SYNC_ENABLED", "true")
    monkeypatch.setenv("DATAPLANE_USAGE_POLL_S", "0.1")
    fake = FakeRedis()

    with (
        patch("llm_gateway.observability.leader.is_leader", return_value=False),
        patch.object(dp, "get_redis_client", return_value=fake),
    ):
        task = asyncio.create_task(dp.dataplane_sync_loop())
        await asyncio.sleep(0.15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert fake.kv == {}
    assert fake.published == []


@pytest.mark.asyncio
async def test_admin_dataplane_rbac_and_endpoints(seeded_db, monkeypatch):
    from llm_gateway.main import app

    fake = FakeRedis()
    fake.stream_batches.append(
        [
            (
                "99-0",
                {
                    "owner_id": "proj:alpha",
                    "api_key_hash": "d" * 64,
                    "model": "llama-3",
                    "provider": "vllm",
                    "input_tokens": "10",
                    "output_tokens": "20",
                    "cached_tokens": "0",
                    "status": "200",
                    "ts": "2026-12-24T09:10:00Z",
                },
            )
        ]
    )

    async def _override_session():
        yield seeded_db

    async def _fake_get_redis():
        return fake

    monkeypatch.setattr(dp, "get_redis_client", _fake_get_redis)
    monkeypatch.setattr("llm_gateway.routers.dataplane.get_redis_client", _fake_get_redis)
    monkeypatch.setenv("SPEND_ASYNC_FLUSH", "false")

    app.dependency_overrides[get_session] = _override_session
    try:
        transport = ASGITransport(app=app)
        csrf = "test-csrf-token"
        headers = {"x-csrf-token": csrf}
        cookies = {"csrf_token": csrf}
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
            headers=headers,
            cookies=cookies,
        ) as client:
            # 401 when unauthenticated
            app.dependency_overrides.pop(current_active_user, None)
            for method, path in (
                ("GET", "/admin/dataplane/status"),
                ("POST", "/admin/dataplane/sync"),
                ("POST", "/admin/dataplane/consume-usage"),
            ):
                r = await client.request(method, path)
                assert r.status_code == 401, f"{method} {path} returned {r.status_code}"

            # 403 for non-admin (viewer, developer, and manager)
            for role in (Role.VIEWER, Role.DEVELOPER, Role.MANAGER):
                non_admin = User(
                    email=f"{role.value}@example.com",
                    hashed_password="x",
                    is_active=True,
                    is_superuser=False,
                    role=role,
                )
                app.dependency_overrides[current_active_user] = lambda u=non_admin: u
                for method, path in (
                    ("GET", "/admin/dataplane/status"),
                    ("POST", "/admin/dataplane/sync"),
                    ("POST", "/admin/dataplane/consume-usage"),
                ):
                    r = await client.request(method, path)
                    assert r.status_code == 403, f"{role} {method} {path} returned {r.status_code}"

            # 200 for admin
            admin_user = User(
                email="admin@example.com",
                hashed_password="x",
                is_active=True,
                is_superuser=True,
                role=Role.ADMIN,
            )
            app.dependency_overrides[current_active_user] = lambda: admin_user

            r_sync = await client.post("/admin/dataplane/sync")
            assert r_sync.status_code == 200
            meta = r_sync.json()
            assert meta["schema_version"] == 1
            assert meta["key_count"] == 1
            assert meta["route_count"] == 7
            assert meta["rust_eligible_routes"] == 2

            r_status = await client.get("/admin/dataplane/status")
            assert r_status.status_code == 200
            st = r_status.json()
            assert st["last_version"] == meta["version"]
            assert st["route_count"] == 7
            assert st["rust_eligible_routes"] == 2

            r_consume = await client.post("/admin/dataplane/consume-usage")
            assert r_consume.status_code == 200
            assert r_consume.json() == {"consumed": 1}
    finally:
        app.dependency_overrides.clear()
