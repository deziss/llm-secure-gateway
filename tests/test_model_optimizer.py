"""Tests for Pillar 2: Intelligent Model Optimization (`AI Cost & Capacity Optimizer`)."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from llm_gateway import cache_bus
from llm_gateway.auth.models import Role, User
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.middleware import CSRFMiddleware
from llm_gateway.models import (
    BackendType,
    LLMBackend,
    ModelPricing,
    Owner,
    OwnerPermission,
    OwnerType,
    SpendRecord,
    SystemSetting,
)
from llm_gateway.observability.store import LiveStats
from llm_gateway.proxy_helpers import clear_model_quarantine, quarantine_model
from llm_gateway.routers.optimizer import router as optimizer_router
from llm_gateway.routing.model_optimizer import (
    OPTIMIZER_POLICY_CACHE_BUS_NAME,
    OPTIMIZER_POLICY_SETTING_KEY,
    ModelMetadata,
    OptimizerPolicy,
    OptimizerWeights,
    ProjectOptimizerOverride,
    estimate_prompt_tokens,
    format_optimizer_header,
    invalidate_optimizer_policy,
    load_optimizer_policy,
    save_optimizer_policy,
    select_optimal_model_and_backend,
)


@pytest.fixture(autouse=True)
def _reset_optimizer_cache():
    from llm_gateway.proxy_helpers import invalidate_owner_permissions
    from llm_gateway.routing.cost_aware import invalidate_pricing_cache
    from llm_gateway.services.config_service import _backends_cache, _settings_cache
    from llm_gateway.services.spend_service import invalidate_key_budget, invalidate_owner_budget, invalidate_pricing

    def _clear():
        invalidate_optimizer_policy()
        invalidate_pricing_cache()
        invalidate_owner_permissions()
        invalidate_pricing()
        invalidate_owner_budget()
        invalidate_key_budget()
        _backends_cache.clear()
        _settings_cache.clear()

    _clear()
    yield
    _clear()


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def _make_backend(
    name: str,
    backend_type: BackendType,
    models: list[str],
    *,
    base_url: str | None = None,
    weight: int = 100,
    model_options: dict | None = None,
) -> LLMBackend:
    return LLMBackend(
        name=name,
        base_url=base_url or f"http://{name}.local:8000",
        backend_type=backend_type,
        models=models,
        weight=weight,
        model_options=model_options or {},
    )


def test_estimate_prompt_tokens_text_and_multimodal():
    text_body = {
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "a" * 400},
        ]
    }
    toks = estimate_prompt_tokens(text_body)
    assert toks >= 100

    multimodal_body = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this image."},
                    {"type": "image_url", "image_url": {"url": "https://example.com/a.png", "detail": "high"}},
                    {"type": "image_url", "image_url": {"url": "https://example.com/b.png", "detail": "low"}},
                ],
            }
        ],
        "tools": [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}],
    }
    mm_toks = estimate_prompt_tokens(multimodal_body)
    # 512 (high) + 85 (low) + text + tools + framing
    assert mm_toks > 600

    # 150K token prompt (~600k chars)
    large_body = {"messages": [{"role": "user", "content": "x" * 600_000}]}
    assert estimate_prompt_tokens(large_body) >= 150_000


@pytest.mark.asyncio
async def test_presets_cost_latency_quality_and_custom():
    local_b = _make_backend("ollama-local", BackendType.OLLAMA, ["llama3:8b"])
    fast_b = _make_backend("openai-fast", BackendType.OPENAI, ["gpt-4o-mini"])
    hq_b = _make_backend("anthropic-hq", BackendType.ANTHROPIC, ["claude-opus-4"])
    backends = [local_b, fast_b, hq_b]

    pricing_map = {
        ("gpt-4o-mini", "openai"): (0.15, 0.60),
        ("claude-opus-4", "anthropic"): (15.0, 75.0),
    }
    policy = OptimizerPolicy(
        model_metadata={
            "llama3:8b": ModelMetadata(quality_tier=2, max_context_tokens=32_768),
            "gpt-4o-mini": ModelMetadata(quality_tier=3, max_context_tokens=128_000),
            "claude-opus-4": ModelMetadata(quality_tier=5, max_context_tokens=200_000),
        }
    )
    latencies = {
        "ollama-local": 1.8,
        "openai-fast": 0.12,
        "anthropic-hq": 2.4,
    }
    snapshot = {
        "servers": [
            {"name": "ollama-local", "status": "ok", "kv_cache_pct": 25.0, "waiting": 0},
            {"name": "openai-fast", "status": "ok", "waiting": 0},
            {"name": "anthropic-hq", "status": "ok", "waiting": 0},
        ]
    }
    body = {"messages": [{"role": "user", "content": "Explain distributed consensus step by step."}]}

    def _lat(b, _m):
        return latencies[b.name]

    # 1. cost_first -> picks $0.00 local model
    res_cost = await select_optimal_model_and_backend(
        backends=backends,
        body=body,
        policy=policy,
        preset="cost_first",
        pricing_map=pricing_map,
        snapshot=snapshot,
        get_latencies=_lat,
        get_inflight=lambda _b, _m: 0,
    )
    assert res_cost.model == "llama3:8b"
    assert res_cost.backend_name == "ollama-local"
    assert res_cost.estimated_cost_usd == 0.0
    assert "model=llama3:8b" in format_optimizer_header(res_cost)

    # 2. latency_first -> picks fastest backend (openai-fast, 0.12s)
    res_lat = await select_optimal_model_and_backend(
        backends=backends,
        body=body,
        policy=policy,
        preset="latency_first",
        pricing_map=pricing_map,
        snapshot=snapshot,
        get_latencies=_lat,
        get_inflight=lambda _b, _m: 0,
    )
    assert res_lat.model == "gpt-4o-mini"
    assert res_lat.backend_name == "openai-fast"

    # 3. quality_first -> picks highest quality_tier (claude-opus-4, tier 5)
    res_qual = await select_optimal_model_and_backend(
        backends=backends,
        body=body,
        policy=policy,
        preset="quality_first",
        pricing_map=pricing_map,
        snapshot=snapshot,
        get_latencies=_lat,
        get_inflight=lambda _b, _m: 0,
    )
    assert res_qual.model == "claude-opus-4"
    assert res_qual.backend_name == "anthropic-hq"

    # 4. custom weights heavily favoring capacity -> picks saturated vs idle replica
    vllm_busy = _make_backend("vllm-busy", BackendType.VLLM, ["qwen-32b"])
    vllm_idle = _make_backend("vllm-idle", BackendType.VLLM, ["qwen-32b"])
    cap_snapshot = {
        "servers": [
            {"name": "vllm-busy", "status": "ok", "kv_cache_pct": 96.0, "waiting": 20},
            {"name": "vllm-idle", "status": "ok", "kv_cache_pct": 10.0, "waiting": 0},
        ]
    }
    res_cap = await select_optimal_model_and_backend(
        backends=[vllm_busy, vllm_idle],
        body={"messages": [{"role": "user", "content": "hi"}]},
        weights=(0.0, 0.0, 0.0, 1.0),
        snapshot=cap_snapshot,
        get_latencies=lambda _b, _m: 0.5,
        get_inflight=lambda _b, _m: 0,
    )
    assert res_cap.backend_name == "vllm-idle"
    assert res_cap.preset == "custom"


@pytest.mark.asyncio
async def test_latency_first_uses_livestats():
    b_slow = _make_backend("srv-slow", BackendType.VLLM, ["m1"])
    b_fast = _make_backend("srv-fast", BackendType.VLLM, ["m1"])
    stats = LiveStats(clock=lambda: 15.0)
    stats.dispatch(("srv-slow", "vllm", "m1"), now=10.0)
    stats.first_token(("srv-slow", "vllm", "m1"), now=13.5, ttft=3.5)
    stats.finish(("srv-slow", "vllm", "m1"), was_generating=True, success=True, now=14.0)

    stats.dispatch(("srv-fast", "vllm", "m1"), now=10.0)
    stats.first_token(("srv-fast", "vllm", "m1"), now=10.1, ttft=0.1)
    stats.finish(("srv-fast", "vllm", "m1"), was_generating=True, success=True, now=10.3)

    res = await select_optimal_model_and_backend(
        backends=[b_slow, b_fast],
        body={"messages": [{"role": "user", "content": "ping"}]},
        preset="latency_first",
        snapshot={"servers": []},
        live_stats=stats,
    )
    assert res.backend_name == "srv-fast"
    assert res.candidates[0].avg_latency_s == pytest.approx(0.1, abs=0.01)


@pytest.mark.asyncio
async def test_context_window_tools_and_vision_exclusions():
    small_b = _make_backend("vllm-32k", BackendType.VLLM, ["llama-32k"])
    big_b = _make_backend("cloud-200k", BackendType.ANTHROPIC, ["claude-200k"])
    no_tools_b = _make_backend("no-tools", BackendType.OPENAI, ["plain-chat"])

    policy = OptimizerPolicy(
        preset="cost_first",
        model_metadata={
            "llama-32k": ModelMetadata(quality_tier=3, max_context_tokens=32_768, supports_tools=True, supports_vision=False),
            "claude-200k": ModelMetadata(quality_tier=5, max_context_tokens=200_000, supports_tools=True, supports_vision=True),
            "plain-chat": ModelMetadata(quality_tier=4, max_context_tokens=200_000, supports_tools=False, supports_vision=False),
        },
    )
    pricing_map = {
        ("claude-200k", "anthropic"): (3.0, 15.0),
        ("plain-chat", "openai"): (0.5, 1.5),
    }

    # 150K prompt (~600k chars) must exclude 32K local model even under cost_first
    res_150k = await select_optimal_model_and_backend(
        backends=[small_b, big_b],
        body={"messages": [{"role": "user", "content": "A" * 600_000}]},
        policy=policy,
        pricing_map=pricing_map,
        snapshot={},
    )
    assert res_150k.model == "claude-200k"
    assert any(
        e.model == "llama-32k" and (e.exclusion_reason or "").startswith("context_window_exceeded")
        for e in res_150k.excluded
    )

    # Tools + Vision required: excludes no-tools and llama-32k (no vision)
    res_mm_tools = await select_optimal_model_and_backend(
        backends=[small_b, no_tools_b, big_b],
        body={
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Inspect this"},
                        {"type": "image_url", "image_url": {"url": "https://example.com/img.png"}},
                    ],
                }
            ],
            "tools": [{"type": "function", "function": {"name": "get_weather"}}],
        },
        policy=policy,
        pricing_map=pricing_map,
        snapshot={},
    )
    assert res_mm_tools.model == "claude-200k"
    reasons = {e.model: e.exclusion_reason for e in res_mm_tools.excluded}
    assert reasons["llama-32k"] == "vision_unsupported"
    assert reasons["plain-chat"] == "tools_unsupported"


@pytest.mark.asyncio
async def test_budget_ceiling_steers_to_local_zero_cost_model(db_session):
    local_b = _make_backend("ollama-free", BackendType.OLLAMA, ["qwen-local"])
    paid_b = _make_backend("openai-paid", BackendType.OPENAI, ["gpt-4o"])
    db_session.add(local_b)
    db_session.add(paid_b)
    db_session.add(
        ModelPricing(
            model="gpt-4o",
            provider="openai",
            input_cost_per_1m=5.0,
            output_cost_per_1m=15.0,
        )
    )
    # Tenant has $1.00 monthly budget and already spent $0.999 -> $0.001 remaining
    db_session.add(Owner(id="proj-tight", type=OwnerType.PROJECT, name="Tight Budget", monthly_budget_usd=1.00))
    db_session.add(
        SpendRecord(
            owner_id="proj-tight",
            model="gpt-4o",
            provider="openai",
            input_tokens=1000,
            output_tokens=1000,
            cost_usd=0.999,
        )
    )
    await db_session.commit()

    # Even with quality_first, gpt-4o estimated cost (~$0.0077) > $0.001 remaining -> steers to $0.00 local
    policy = OptimizerPolicy(
        preset="quality_first",
        model_metadata={
            "qwen-local": ModelMetadata(quality_tier=2),
            "gpt-4o": ModelMetadata(quality_tier=5),
        },
    )
    res = await select_optimal_model_and_backend(
        session=db_session,
        body={"messages": [{"role": "user", "content": "Solve this hard problem"}], "max_tokens": 512},
        owner_id="proj-tight",
        policy=policy,
        snapshot={},
    )
    assert res.model == "qwen-local"
    assert res.backend_name == "ollama-free"
    assert res.estimated_cost_usd == 0.0
    assert any(
        e.model == "gpt-4o" and (e.exclusion_reason or "").startswith("budget_ceiling_exceeded")
        for e in res.excluded
    )


@pytest.mark.asyncio
async def test_quarantine_unhealthy_and_permission_exclusion(db_session):
    b_unhealthy = _make_backend("vllm-down", BackendType.VLLM, ["m-best"])
    b_quar = _make_backend("vllm-quar", BackendType.VLLM, ["m-bad", "m-good"])
    b_denied = _make_backend("vllm-denied", BackendType.VLLM, ["m-secret"])
    backends = [b_unhealthy, b_quar, b_denied]

    db_session.add(Owner(id="proj-perm", type=OwnerType.PROJECT, name="Perm Proj"))
    db_session.add(OwnerPermission(owner_id="proj-perm", backend_name="vllm-down", allowed_models=["*"]))
    db_session.add(OwnerPermission(owner_id="proj-perm", backend_name="vllm-quar", allowed_models=["*"]))
    await db_session.commit()

    quarantine_model("vllm-quar", "m-bad", 60, "503 overloaded")
    try:
        snapshot = {
            "servers": [
                {"name": "vllm-down", "status": "down"},
                {"name": "vllm-quar", "status": "ok"},
                {"name": "vllm-denied", "status": "ok"},
            ]
        }
        res = await select_optimal_model_and_backend(
            session=db_session,
            backends=backends,
            body={"messages": [{"role": "user", "content": "hello"}]},
            owner_id="proj-perm",
            snapshot=snapshot,
        )
        assert res.backend_name == "vllm-quar"
        assert res.model == "m-good"

        excluded_map = {(e.backend_name, e.model): e.exclusion_reason for e in res.excluded}
        assert excluded_map[("vllm-down", "m-best")] == "unhealthy:down"
        assert excluded_map[("vllm-quar", "m-bad")] == "quarantined"
        assert excluded_map[("vllm-denied", "m-secret")] == "permission_denied"
    finally:
        clear_model_quarantine("vllm-quar", "m-bad")


@pytest.mark.asyncio
async def test_policy_persistence_cache_bus_and_project_override(db_session):
    policy = OptimizerPolicy(
        preset="balanced",
        model_metadata={"gpt-4o": ModelMetadata(quality_tier=5, max_context_tokens=128_000)},
        project_overrides={
            "proj-a": ProjectOptimizerOverride(
                preset="cost_first",
                excluded_models=["gpt-4o"],
            )
        },
    )
    await save_optimizer_policy(db_session, policy)

    row = await db_session.get(SystemSetting, OPTIMIZER_POLICY_SETTING_KEY)
    assert row is not None
    assert "cost_first" in row.value

    loaded_global = await load_optimizer_policy(db_session)
    assert loaded_global.preset == "balanced"

    loaded_proj = await load_optimizer_policy(db_session, owner_id="proj-a")
    assert loaded_proj.preset == "cost_first"
    assert "gpt-4o" in loaded_proj.excluded_models

    # Simulate remote replica cache invalidation over cache_bus
    applied = cache_bus.bus.apply(
        json.dumps({"cache": OPTIMIZER_POLICY_CACHE_BUS_NAME, "key": None, "origin": "remote-replica"})
    )
    assert applied is True
    loaded_after = await load_optimizer_policy(db_session)
    assert loaded_after.preset == "balanced"


def _build_optimizer_test_app(session: AsyncSession, user: User | SimpleNamespace) -> FastAPI:
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.include_router(optimizer_router)

    async def _override_session():
        yield session

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[current_active_user] = lambda: user
    return app


@pytest.mark.asyncio
async def test_optimizer_api_rbac_csrf_validation_and_simulate(db_session, monkeypatch):
    admin = SimpleNamespace(id=uuid.uuid4(), email="admin@test.local", role=Role.ADMIN, is_superuser=True)
    mgr_id = str(uuid.uuid4())
    manager = SimpleNamespace(id=mgr_id, email="mgr@test.local", role=Role.MANAGER, is_superuser=False)
    viewer = SimpleNamespace(id=uuid.uuid4(), email="viewer@test.local", role=Role.VIEWER, is_superuser=False)

    db_session.add(Owner(id="proj-own", type=OwnerType.PROJECT, name="Owned", user_id=mgr_id))
    db_session.add(Owner(id="proj-other", type=OwnerType.PROJECT, name="Other", user_id="someone-else"))
    db_session.add(_make_backend("local-ollama", BackendType.OLLAMA, ["llama3:8b"]))
    db_session.add(_make_backend("cloud-openai", BackendType.OPENAI, ["gpt-4o"]))
    db_session.add(ModelPricing(model="gpt-4o", provider="openai", input_cost_per_1m=2.5, output_cost_per_1m=10.0))
    await db_session.commit()

    audit_events = []

    class _FakeAudit:
        def log(self, event_type, user_arg, resource, decision, metadata=None, ip_address=None):
            audit_events.append((event_type, user_arg, resource, decision, metadata))

    import llm_gateway.audit as audit_mod
    monkeypatch.setattr(audit_mod, "get_audit_logger", lambda: _FakeAudit())

    # 1. Unauthenticated -> 401
    unauth_app = FastAPI()
    unauth_app.add_middleware(CSRFMiddleware)
    unauth_app.include_router(optimizer_router)
    async with AsyncClient(transport=ASGITransport(app=unauth_app), base_url="http://test") as ac:
        r_unauth = await ac.get("/admin/optimizer/policy")
        assert r_unauth.status_code == 401

    # 2. Viewer -> 403 on GET /policy, PUT /policy, POST /simulate
    viewer_app = _build_optimizer_test_app(db_session, viewer)
    csrf = "csrf-secret-123"
    async with AsyncClient(
        transport=ASGITransport(app=viewer_app),
        base_url="http://test",
        cookies={"csrf_token": csrf},
    ) as vc:
        assert (await vc.get("/admin/optimizer/policy")).status_code == 403
        assert (
            await vc.put("/admin/optimizer/policy", json={"preset": "cost_first"}, headers={"X-CSRF-Token": csrf})
        ).status_code == 403
        assert (
            await vc.post("/admin/optimizer/simulate", json={"messages": [{"role": "user", "content": "hi"}]}, headers={"X-CSRF-Token": csrf})
        ).status_code == 403

    # 3. Manager -> GET /policy 200, POST /simulate 200, PUT /policy 403, other owner -> 403
    mgr_app = _build_optimizer_test_app(db_session, manager)
    async with AsyncClient(
        transport=ASGITransport(app=mgr_app),
        base_url="http://test",
        cookies={"csrf_token": csrf},
    ) as mc:
        r_get = await mc.get("/admin/optimizer/policy")
        assert r_get.status_code == 200
        assert r_get.json()["preset"] == "balanced"

        # CSRF rejection without X-CSRF-Token on POST /simulate
        r_csrf_fail = await mc.post(
            "/admin/optimizer/simulate",
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_csrf_fail.status_code == 403

        # Valid CSRF on POST /simulate
        r_sim = await mc.post(
            "/admin/optimizer/simulate",
            json={
                "messages": [{"role": "user", "content": "hi"}],
                "preset": "cost_first",
                "owner_id": "proj-own",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert r_sim.status_code == 200
        sim_data = r_sim.json()
        assert sim_data["selected"]["model"] == "llama3:8b"
        assert len(sim_data["candidates"]) == 2

        # Manager blocked from accessing unowned project
        r_other_get = await mc.get("/admin/optimizer/policy?owner_id=proj-other")
        assert r_other_get.status_code == 403
        r_other_sim = await mc.post(
            "/admin/optimizer/simulate",
            json={"messages": [{"role": "user", "content": "hi"}], "owner_id": "proj-other"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_other_sim.status_code == 403

        # Manager blocked from PUT /policy -> 403
        r_put_mgr = await mc.put(
            "/admin/optimizer/policy",
            json={"preset": "cost_first"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_put_mgr.status_code == 403

    # 4. Admin -> CSRF enforced on PUT /policy, invalid weights -> 422, valid PUT -> 200 + audited
    admin_app = _build_optimizer_test_app(db_session, admin)
    async with AsyncClient(
        transport=ASGITransport(app=admin_app),
        base_url="http://test",
        cookies={"csrf_token": csrf},
    ) as ac:
        # Missing CSRF header -> 403
        assert (await ac.put("/admin/optimizer/policy", json={"preset": "cost_first"})).status_code == 403
        # Mismatched CSRF header -> 403
        assert (
            await ac.put(
                "/admin/optimizer/policy",
                json={"preset": "cost_first"},
                headers={"X-CSRF-Token": "wrong"},
            )
        ).status_code == 403

        # Invalid negative weights -> 422
        r_neg = await ac.put(
            "/admin/optimizer/policy",
            json={"preset": "custom", "w_cost": -0.5, "w_latency": 0.5, "w_quality": 0.5, "w_capacity": 0.5},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_neg.status_code == 422

        # All-zero weights -> 422
        r_zero = await ac.put(
            "/admin/optimizer/policy",
            json={"preset": "custom", "w_cost": 0, "w_latency": 0, "w_quality": 0, "w_capacity": 0},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_zero.status_code == 422

        # Invalid preset -> 422
        r_bad_preset = await ac.put(
            "/admin/optimizer/policy",
            json={"preset": "magic_mode"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_bad_preset.status_code == 422

        # Valid update with custom weights + model_metadata
        r_ok = await ac.put(
            "/admin/optimizer/policy",
            json={
                "preset": "custom",
                "weights": {"w_cost": 0.6, "w_latency": 0.2, "w_quality": 0.1, "w_capacity": 0.1},
                "model_metadata": {
                    "gpt-4o": {"quality_tier": 5, "max_context_tokens": 128000, "supports_tools": True, "supports_vision": True}
                },
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["preset"] == "custom"
        assert body["effective_weights"]["w_cost"] == pytest.approx(0.6)
        assert body["model_metadata"]["gpt-4o"]["quality_tier"] == 5

        assert any(ev[0] == "optimizer_policy_updated" and ev[1] == "admin@test.local" for ev in audit_events)


@pytest.mark.asyncio
async def test_resolve_auto_model_and_middleware_header():
    from unittest.mock import AsyncMock
    from llm_gateway.database import get_session_context, init_db
    from llm_gateway.middleware import SpendBasisMiddleware
    from llm_gateway.routing.model_optimizer import (
        OptimizerPolicy,
        invalidate_optimizer_policy,
        resolve_auto_model,
        save_optimizer_policy,
    )

    invalidate_optimizer_policy()
    await init_db()
    async with get_session_context() as session:
        await save_optimizer_policy(session, OptimizerPolicy(enabled=True, preset="cost_first"))

    b_local = LLMBackend(name="vllm-opt", base_url="http://vllm-opt:8000", backend_type=BackendType.VLLM, models=["qwen-local"], weight=100)
    b_paid = LLMBackend(name="openai-opt", base_url="https://api.openai.com/v1", backend_type=BackendType.OPENAI, models=["gpt-4o"], weight=100)
    fake_cfg = SimpleNamespace(list_backends=AsyncMock(return_value=[b_paid, b_local]))

    app = FastAPI()
    app.add_middleware(SpendBasisMiddleware)

    @app.post("/v1/chat/completions")
    async def _handler(request: Request):
        async with get_session_context() as session:
            body = await request.json()
            chosen_m, chosen_b = await resolve_auto_model(
                request=request,
                session=session,
                config_service=fake_cfg,
                model=body["model"],
                body=body,
            )
            return JSONResponse({"model": chosen_m, "backend": chosen_b})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert r.status_code == 200
    assert r.json() == {"model": "qwen-local", "backend": "vllm-opt"}
    hdr = r.headers.get("x-gateway-optimizer", "")
    assert "model=qwen-local" in hdr
    assert "backend=vllm-opt" in hdr
    assert "preset=cost_first" in hdr
    invalidate_optimizer_policy()
