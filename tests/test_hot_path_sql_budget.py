"""Regression tests for hot-path SQL budget and throttle fixes.

Asserts that:
1. A warm ``POST /v1/chat/completions`` request stays within a tight SQL
   budget (<= 3 queries, down from 16 before TTL caching).
2. All newly added hot-path caches are registered on ``cache_bus`` so
   multi-replica invalidations keep replicas coherent.
3. ``GET /admin/throttle/status`` reads ``queue.by_backend`` accurately.
4. ``admit_or_fallback`` probes fallback candidates with zero queue wait
   (``queue_timeout_s=0.0``) so saturated fallbacks are skipped immediately.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import event, select

from llm_gateway import cache_bus
from llm_gateway.context import settings as ctx_settings
from llm_gateway.database import engine, get_session_context, init_db
from llm_gateway.models import (
    APIKeyCreate,
    BackendType,
    ModelServer,
    Owner,
    OwnerPermission,
    OwnerType,
    SpendRecord,
    SystemSetting,
)
from llm_gateway.proxy_helpers import invalidate_owner_permissions
from llm_gateway.routers.throttle import _build_status_targets, admit_or_fallback
from llm_gateway.services import (
    fallback_service,
    limits_service,
    spend_service,
    throttle_service,
)
from llm_gateway.services.owner_service import (
    get_owner_block_endpoints,
    invalidate_owner_flags,
)
from llm_gateway.services.auth_service import AuthService


async def _mock_upstream(scope, receive, send):
    body = (
        b'{"id":"chatcmpl-sql-budget","object":"chat.completion",'
        b'"created":1700000000,"model":"budget-model",'
        b'"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},'
        b'"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":8,"completion_tokens":1,"total_tokens":9}}'
    )
    if scope["type"] == "http":
        while True:
            msg = await receive()
            if not msg.get("more_body", False):
                break
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def test_hot_path_caches_registered_on_cache_bus():
    from llm_gateway.services import policy_profiles

    _ = (limits_service, get_owner_block_endpoints, policy_profiles)  # ensure modules are imported for cache_bus registration
    expected = {
        "config.settings",
        "config.backends",
        "config.aliases",
        "spend.pricing",
        "spend.owner_budget",
        "spend.key_budget",
        "owner.flags",
        "owner.permissions",
        "owner.provider_keys",
        "context.project_override",
        "context.key_override",
        "throttle.project_override",
        "policy.profile",
        "limits.owner",
        "auth.key",
    }
    missing = expected - set(cache_bus.bus._caches.keys())
    assert not missing, f"Caches missing from cache_bus: {sorted(missing)}"


@pytest.mark.asyncio
async def test_warm_chat_completions_sql_budget(monkeypatch):
    from llm_gateway.main import app

    monkeypatch.setenv("SPEND_ASYNC_FLUSH", "false")
    spend_service.spend_writer.clear()
    fallback_service.invalidate_alias()
    spend_service.invalidate_pricing()
    spend_service.invalidate_owner_budget()
    spend_service.invalidate_key_budget()
    invalidate_owner_flags()
    invalidate_owner_permissions()
    ctx_settings.invalidate_project_override()
    ctx_settings.invalidate_key_override()
    throttle_service.invalidate_project_override()
    cache_bus.bus._caches["owner.provider_keys"].clear()
    cache_bus.bus._caches["config.backends"].clear()

    await init_db()
    async with get_session_context() as session:
        session.add(
            Owner(
                id="proj-sql-budget",
                type=OwnerType.PROJECT,
                name="SQL Budget Project",
                is_active=True,
                max_keys=10,
                rate_limit_rpm=1_000_000,
                rate_limit_tpm=0,
                max_concurrency=0,
            )
        )
        session.add(
            ModelServer(
                name="mock-sql-budget",
                base_url="http://mock-sql-budget",
                backend_type=BackendType.VLLM,
                models=["budget-model"],
                allowed_endpoints=["*"],
                weight=100,
            )
        )
        session.add(
            OwnerPermission(
                owner_id="proj-sql-budget",
                backend_name="mock-sql-budget",
                allowed_models=["*"],
                allowed_endpoints=["*"],
            )
        )
        for k, v in {
            "THROTTLE_MODE": "observe",
            "ENABLE_GUARDRAILS": "false",
            "GUARDRAIL_OUTPUT_ENABLED": "false",
            "DEFAULT_RATE_LIMIT_RPM": "1000000",
            "DEFAULT_RATE_LIMIT_TPM": "0",
            "DEFAULT_MAX_CONCURRENCY": "0",
            "ENABLE_AUDIT_DB": "false",
            "ENABLE_SEMANTIC_CACHE": "false",
        }.items():
            session.add(SystemSetting(key=k, value=v))
        raw_key, _ = await AuthService().create_api_key(
            session,
            APIKeyCreate(
                owner="proj-sql-budget",
                scopes=["llm:*"],
                rate_limit_rpm=1_000_000,
                rate_limit_tpm=0,
                max_concurrency=0,
            ),
        )
        await session.commit()

    orig_init = httpx.AsyncClient.__init__
    mock_transport = httpx.ASGITransport(app=_mock_upstream)

    def patched_init(self, *args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = mock_transport
        return orig_init(self, *args, **kwargs)

    queries: list[str] = []
    recording = False

    def _on_before(conn, cursor, statement, parameters, context, executemany):
        if recording:
            queries.append(" ".join(statement.split()))

    event.listen(engine.sync_engine, "before_cursor_execute", _on_before)
    try:
        httpx.AsyncClient.__init__ = patched_init
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as client:
            headers = {"x-api-key": raw_key}
            payload = {
                "model": "budget-model",
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 8,
                "stream": False,
            }
            # Warm all TTL caches.
            for _ in range(3):
                r = await client.post("/v1/chat/completions", headers=headers, json=payload)
                assert r.status_code == 200, r.text
            await asyncio.sleep(0.05)

            queries.clear()
            recording = True
            r = await client.post("/v1/chat/completions", headers=headers, json=payload)
            assert r.status_code == 200, r.text
            await asyncio.sleep(0.05)
            recording = False

        selects = [q for q in queries if q.upper().startswith("SELECT")]
        assert len(selects) == 0, f"Expected 0 warm SELECT queries ({len(selects)}): {selects}"
        assert len(queries) <= 1, f"Too many warm SQL queries ({len(queries)}): {queries}"
    finally:
        recording = False
        httpx.AsyncClient.__init__ = orig_init
        event.remove(engine.sync_engine, "before_cursor_execute", _on_before)


@pytest.mark.asyncio
async def test_warm_chat_completions_zero_sync_sql_with_async_spend(monkeypatch):
    from llm_gateway.main import app

    monkeypatch.setenv("SPEND_ASYNC_FLUSH", "true")
    spend_service.spend_writer.clear()
    fallback_service.invalidate_alias()
    spend_service.invalidate_pricing()
    spend_service.invalidate_owner_budget()
    spend_service.invalidate_key_budget()
    invalidate_owner_flags()
    invalidate_owner_permissions()
    ctx_settings.invalidate_project_override()
    ctx_settings.invalidate_key_override()
    throttle_service.invalidate_project_override()
    cache_bus.bus._caches["owner.provider_keys"].clear()
    cache_bus.bus._caches["config.backends"].clear()

    await init_db()
    owner_id = "proj-sql-zero"
    model_name = "zero-sql-model"
    async with get_session_context() as session:
        session.add(
            Owner(
                id=owner_id,
                type=OwnerType.PROJECT,
                name="Zero SQL Project",
                is_active=True,
                max_keys=10,
                rate_limit_rpm=1_000_000,
                rate_limit_tpm=0,
                max_concurrency=0,
            )
        )
        session.add(
            ModelServer(
                name="mock-sql-zero",
                base_url="http://mock-sql-zero",
                backend_type=BackendType.VLLM,
                models=[model_name],
                allowed_endpoints=["*"],
                weight=100,
            )
        )
        session.add(
            OwnerPermission(
                owner_id=owner_id,
                backend_name="mock-sql-zero",
                allowed_models=["*"],
                allowed_endpoints=["*"],
            )
        )
        raw_key, _ = await AuthService().create_api_key(
            session,
            APIKeyCreate(
                owner=owner_id,
                scopes=["llm:*"],
                rate_limit_rpm=1_000_000,
                rate_limit_tpm=0,
                max_concurrency=0,
            ),
        )
        await session.commit()

    orig_init = httpx.AsyncClient.__init__
    mock_transport = httpx.ASGITransport(app=_mock_upstream)

    def patched_init(self, *args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = mock_transport
        return orig_init(self, *args, **kwargs)

    queries: list[str] = []
    recording = False

    def _on_before(conn, cursor, statement, parameters, context, executemany):
        if recording:
            queries.append(" ".join(statement.split()))

    event.listen(engine.sync_engine, "before_cursor_execute", _on_before)
    try:
        httpx.AsyncClient.__init__ = patched_init
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as client:
            headers = {"x-api-key": raw_key}
            payload = {
                "model": model_name,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 8,
                "stream": False,
            }
            for _ in range(3):
                r = await client.post("/v1/chat/completions", headers=headers, json=payload)
                assert r.status_code == 200, r.text
            await asyncio.sleep(0.05)

            # Drain warmup spend rows before measuring the steady-state request.
            await spend_service.flush_spend_queue()

            queries.clear()
            recording = True
            r = await client.post("/v1/chat/completions", headers=headers, json=payload)
            assert r.status_code == 200, r.text
            await asyncio.sleep(0.05)
            recording = False

        assert len(queries) == 0, f"Expected 0 warm SQL queries with SPEND_ASYNC_FLUSH=true ({len(queries)}): {queries}"
        assert len(spend_service.spend_writer) == 1

        flushed = await spend_service.flush_spend_queue()
        assert flushed == 1
        assert len(spend_service.spend_writer) == 0

        async with get_session_context() as session:
            res = await session.execute(
                select(SpendRecord).where(
                    SpendRecord.owner_id == owner_id,
                    SpendRecord.model == model_name,
                )
            )
            rows = list(res.scalars().all())
        assert len(rows) == 4  # 3 warmup + 1 measured request
    finally:
        recording = False
        spend_service.spend_writer.clear()
        httpx.AsyncClient.__init__ = orig_init
        event.remove(engine.sync_engine, "before_cursor_execute", _on_before)


@pytest.mark.asyncio
async def test_owner_flags_invalidation_on_update():
    await init_db()
    owner_id = "proj-flags-cache-test"
    invalidate_owner_flags()

    async with get_session_context() as session:
        assert await get_owner_block_endpoints(session, "does-not-exist-flags") is False
        session.add(
            Owner(
                id=owner_id,
                type=OwnerType.PROJECT,
                name="Flags Cache Project",
                is_active=True,
                block_endpoints=True,
            )
        )
        await session.commit()

    async with get_session_context() as session:
        assert await get_owner_block_endpoints(session, owner_id) is True

    # Update DB directly; cache should still return True until invalidated.
    async with get_session_context() as session:
        owner = await session.get(Owner, owner_id)
        owner.block_endpoints = False
        session.add(owner)
        await session.commit()

    async with get_session_context() as session:
        assert await get_owner_block_endpoints(session, owner_id) is True

    invalidate_owner_flags(owner_id)
    async with get_session_context() as session:
        assert await get_owner_block_endpoints(session, owner_id) is False


def test_status_targets_reads_queue_by_backend():
    controller_snap = {
        "inflight": {"gpu-a::llama": 2},
        "limiters": {"gpu-a::llama": {"current_limit": 8}},
        "queue": {"by_backend": {"gpu-a::llama": 3}},
        "last_pressure": {"gpu-a::llama": 0.91},
        "last_reasons": {"gpu-a::llama": "kv"},
    }
    targets, total_inflight, total_queued, peak_pressure = _build_status_targets(
        controller_snap, {}
    )
    assert total_inflight == 2
    assert total_queued == 3
    assert peak_pressure == pytest.approx(0.91)
    assert len(targets) == 1
    assert targets[0]["queued"] == 3


@pytest.mark.asyncio
async def test_admit_or_fallback_probes_candidates_with_zero_queue_timeout():
    primary = SimpleNamespace(
        name="b-primary",
        base_url="http://b1",
        models=["m1"],
        gpu_host=None,
        gpu_indices=None,
        fallback_urls=None,
    )
    alt = SimpleNamespace(
        name="b-alt",
        base_url="http://b2",
        models=["m1"],
        gpu_host=None,
        gpu_indices=None,
        fallback_urls=None,
    )
    cfg = throttle_service.ThrottleConfig(
        mode="throttle_and_fallback",
        queue_timeout_s=15.0,
        allow_model_fallback=False,
    )
    seen_timeouts: list[tuple[str, float]] = []

    class _FakeController:
        async def admit(self, backend_name, model, owner_id, call_cfg, pressure_reading=None):
            seen_timeouts.append((backend_name, call_cfg.queue_timeout_s))
            if backend_name == "b-primary":
                return (
                    throttle_service.ThrottleDecision(
                        action="fallback", allowed=False, should_fallback=True
                    ),
                    None,
                )
            return (
                throttle_service.ThrottleDecision(
                    action="allow", allowed=True, should_fallback=False
                ),
                None,
            )

    fake_cfg_svc = MagicMock()
    fake_cfg_svc.list_backends = AsyncMock(return_value=[primary, alt])
    fake_forecaster = MagicMock()
    fake_forecaster.get_latest_snapshot.return_value = None
    fake_forecaster.get_pressure.return_value = None

    with (
        patch("llm_gateway.routers.throttle.load_throttle_config", AsyncMock(return_value=cfg)),
        patch("llm_gateway.routers.throttle.get_gpu_forecaster", return_value=fake_forecaster),
        patch("llm_gateway.routers.throttle.get_throttle_controller", return_value=_FakeController()),
        patch("llm_gateway.routers.throttle._load_owner_permissions", AsyncMock(return_value=None)),
        patch("llm_gateway.routers.throttle.build_backend_auth_headers", AsyncMock(return_value={})),
        patch("llm_gateway.observability.store.get_live_stats", return_value={}),
        patch(
            "llm_gateway.routing.gpu_aware.select_gpu_aware",
            return_value=(None, [SimpleNamespace(backend=alt, reasons={"status": "ok"})]),
        ),
    ):
        res = await admit_or_fallback(
            request=MagicMock(),
            session=AsyncMock(),
            config_service=fake_cfg_svc,
            backend=primary,
            model="m1",
            body={"model": "m1"},
            headers={},
            owner_id="proj-1",
            is_admin_ui=False,
        )

    assert res.fallback_action == "fallback_server"
    assert res.backend is alt
    assert seen_timeouts == [("b-primary", 15.0), ("b-alt", 0.0)]
