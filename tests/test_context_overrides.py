"""Tests for 3-tier context overrides (Global -> Project -> API Key) and project enrichment."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from llm_gateway.auth.models import Role
from llm_gateway.context.manager import prepare_context
from llm_gateway.context.settings import (
    load_context_config,
    resolve_effective_context_config,
    validate_context_override,
)
from llm_gateway.context.store import ContextStore
from llm_gateway.models import (
    APIKey,
    ContextBlob,
    ContextEvent,
    ContextSession,
    Owner,
    OwnerType,
    PolicyProfile,
    SystemSetting,
)
from llm_gateway.routers import context as ctx_router


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        tables = [
            Owner.__table__,
            APIKey.__table__,
            SystemSetting.__table__,
            PolicyProfile.__table__,
            ContextSession.__table__,
            ContextBlob.__table__,
            ContextEvent.__table__,
        ]
        await conn.run_sync(lambda c: SQLModel.metadata.create_all(c, tables=tables))
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


class _FakeConfigService:
    async def get_setting(self, session, key: str, default=None):
        row = await session.get(SystemSetting, key)
        return row.value if row is not None else default


def test_validate_context_override_rules():
    assert validate_context_override(None) is None
    assert validate_context_override({}) is None
    assert validate_context_override({"mode": None, "summary_model": "   "}) is None

    cleaned = validate_context_override({
        "mode": " COMPACT ",
        "isolate_agents": False,
        "compact_trigger_pct": 75,
        "target_pct": 50,
        "summary_model": "qwen-mini",
        "blob_min_bytes": None,
    })
    assert cleaned == {
        "mode": "compact",
        "isolate_agents": False,
        "compact_trigger_pct": 75,
        "target_pct": 50,
        "summary_model": "qwen-mini",
    }

    for bad in (
        {"unknown_key": 1},
        {"mode": "invalid_mode"},
        {"isolate_agents": "maybe"},
        {"compact_trigger_pct": 10},
        {"blob_min_bytes": True},
        {"summary_model": "x" * 257},
    ):
        with pytest.raises(ValueError):
            validate_context_override(bad)


@pytest.mark.asyncio
async def test_three_tier_resolution_and_legacy_policy_fallback(db_session):
    cfg_svc = _FakeConfigService()
    db_session.add(SystemSetting(key="CONTEXT_MEMORY_MODE", value="off"))
    db_session.add(SystemSetting(key="CONTEXT_COMPACT_TRIGGER_PCT", value="65"))
    db_session.add(SystemSetting(key="CONTEXT_TARGET_PCT", value="45"))

    # Owner with legacy PolicyProfile mode only
    db_session.add(Owner(id="own-legacy", type=OwnerType.PROJECT, name="Legacy Proj", user_id="u1"))
    db_session.add(PolicyProfile(owner_id="own-legacy", client_profiles={"_context_memory_mode": "observe"}))

    # Owner with project override + key with tighter override
    db_session.add(
        Owner(
            id="own-prod",
            type=OwnerType.PROJECT,
            name="NuHire",
            user_id="u1",
            context_config={"mode": "compact", "target_pct": 50},
        )
    )
    db_session.add(
        APIKey(
            key_hash="hash-k1",
            prefix="sk-gw-k1",
            owner_id="own-prod",
            scopes=["chat"],
            context_config={"compact_trigger_pct": 80, "isolate_agents": False},
        )
    )
    await db_session.commit()

    legacy_res = await resolve_effective_context_config(cfg_svc, db_session, owner_id="own-legacy")
    assert legacy_res["effective"]["mode"] == "observe"
    assert legacy_res["sources"]["mode"] == "legacy_policy"

    eff = await resolve_effective_context_config(cfg_svc, db_session, owner_id="own-prod", key_hash="hash-k1")
    assert eff["effective"]["mode"] == "compact"
    assert eff["sources"]["mode"] == "project"
    assert eff["effective"]["target_pct"] == 50
    assert eff["sources"]["target_pct"] == "project"
    assert eff["effective"]["compact_trigger_pct"] == 80
    assert eff["sources"]["compact_trigger_pct"] == "api_key"
    assert eff["effective"]["isolate_agents"] is False
    assert eff["sources"]["isolate_agents"] == "api_key"
    assert eff["sources"]["keep_recent_turns"] == "global"

    # load_context_config matches resolve_effective_context_config
    loaded = await load_context_config(cfg_svc, db_session, owner_id="own-prod", key_hash="hash-k1")
    assert loaded.mode == "compact"
    assert loaded.target_pct == 50
    assert loaded.compact_trigger_pct == 80
    assert loaded.isolate_agents is False


@pytest.mark.asyncio
async def test_admin_api_enrichment_overrides_and_rbac(db_session, monkeypatch):
    admin = SimpleNamespace(id="u-adm", role=Role.ADMIN, is_superuser=True, email="adm@example.com")
    mgr1 = SimpleNamespace(id="u-mgr1", role=Role.MANAGER, is_superuser=False, email="m1@example.com")
    mgr2 = SimpleNamespace(id="u-mgr2", role=Role.MANAGER, is_superuser=False, email="m2@example.com")

    db_session.add(Owner(id="p1", type=OwnerType.PROJECT, name="Alpha Project", user_id="u-mgr1"))
    db_session.add(Owner(id="p2", type=OwnerType.PROJECT, name="Beta Project", user_id="u-mgr2"))
    db_session.add(APIKey(key_hash="h-a1", prefix="sk-alpha1", owner_id="p1", scopes=["chat"]))
    db_session.add(APIKey(key_hash="h-b1", prefix="sk-beta1", owner_id="p2", scopes=["chat"]))
    await db_session.commit()

    store = ContextStore()
    await store.upsert_session_state(
        "p1", "sess-1", model="qwen", max_context_tokens=10000, current_tokens=500, api_key_prefix="sk-alpha1", db=db_session
    )
    await store.upsert_session_state(
        "deleted-own", "sess-2", model="qwen", max_context_tokens=10000, current_tokens=300, db=db_session
    )

    import importlib
    cfg_mod = importlib.import_module("llm_gateway.services.config_service")
    monkeypatch.setattr(cfg_mod, "get_config_service", lambda: _FakeConfigService())

    # Admin sees both sessions enriched (deleted owner has project_name=None)
    listed = await ctx_router.list_context_sessions(owner_id=None, limit=50, session=db_session, user=admin)
    by_id = {s["session_id"]: s for s in listed["sessions"]}
    assert by_id["sess-1"]["project_name"] == "Alpha Project"
    assert by_id["sess-1"]["owner_type"] == "project"
    assert by_id["sess-1"]["api_key_prefix"] == "sk-alpha1"
    assert by_id["sess-2"]["project_name"] is None
    assert by_id["sess-2"]["owner_id"] == "deleted-own"

    detail = await ctx_router.get_context_session("sess-1", owner_id="p1", session=db_session, user=mgr1)
    assert detail["session"]["project_name"] == "Alpha Project"
    assert detail["session"]["api_key_prefix"] == "sk-alpha1"

    # Manager 1 can update own project & key, blocked from manager 2's project & key
    res_p = await ctx_router.put_project_context_config(
        "p1", ctx_router.ContextOverrideIn(config={"mode": "compact", "target_pct": 40}), session=db_session, user=mgr1
    )
    assert res_p["effective"]["mode"] == "compact"
    assert res_p["project_name"] == "Alpha Project"

    res_k = await ctx_router.put_key_context_config(
        "sk-alpha1", ctx_router.ContextOverrideIn(config={"compact_trigger_pct": 72}), session=db_session, user=mgr1
    )
    assert res_k["effective"]["compact_trigger_pct"] == 72
    assert res_k["prefix"] == "sk-alpha1"

    with pytest.raises(HTTPException) as exc_p:
        await ctx_router.put_project_context_config(
            "p2", ctx_router.ContextOverrideIn(config={"mode": "observe"}), session=db_session, user=mgr1
        )
    assert exc_p.value.status_code == 403

    with pytest.raises(HTTPException) as exc_k:
        await ctx_router.put_key_context_config(
            "sk-beta1", ctx_router.ContextOverrideIn(config={"mode": "observe"}), session=db_session, user=mgr1
        )
    assert exc_k.value.status_code == 403

    # Invalid payload -> 422
    with pytest.raises(HTTPException) as exc_bad:
        await ctx_router.put_project_context_config(
            "p1", ctx_router.ContextOverrideIn(config={"mode": "bogus"}), session=db_session, user=mgr1
        )
    assert exc_bad.value.status_code == 422

    # /overrides is scoped per manager
    ov_m1 = await ctx_router.list_context_overrides(session=db_session, user=mgr1)
    assert len(ov_m1["projects"]) == 1 and ov_m1["projects"][0]["owner_id"] == "p1"
    assert len(ov_m1["keys"]) == 1 and ov_m1["keys"][0]["prefix"] == "sk-alpha1"

    ov_m2 = await ctx_router.list_context_overrides(session=db_session, user=mgr2)
    assert ov_m2["projects"] == [] and ov_m2["keys"] == []

    # Clearing override removes it from /overrides
    await ctx_router.put_key_context_config(
        "sk-alpha1", ctx_router.ContextOverrideIn(config=None), session=db_session, user=mgr1
    )
    ov_after = await ctx_router.list_context_overrides(session=db_session, user=admin)
    assert ov_after["keys"] == []


@pytest.mark.asyncio
async def test_prepare_context_auto_reads_key_hash_and_prefix(db_session):
    db_session.add(Owner(id="own-r", type=OwnerType.PROJECT, name="RunProj"))
    db_session.add(
        APIKey(
            key_hash="hash-run",
            prefix="sk-run99",
            owner_id="own-r",
            scopes=["chat"],
            context_config={"mode": "observe"},
        )
    )
    await db_session.commit()

    req = MagicMock()
    req.headers = {"x-llm-gateway-session-id": "s-auto-key"}
    req.state.user = SimpleNamespace(key_hash="hash-run", prefix="sk-run99")

    plan = await prepare_context(
        request=req,
        body={"model": "qwen3.8-flash-next", "messages": [{"role": "user", "content": "hi"}]},
        model="qwen3.8-flash-next",
        backend=SimpleNamespace(name="160", backend_type="vllm"),
        headers={"x-llm-gateway-session-id": "s-auto-key"},
        session=db_session,
        owner_id="own-r",
        config_service=_FakeConfigService(),
        max_context_override=128000,
    )
    assert plan.mode == "observe"
    # Verify api_key_prefix persisted on ContextSession
    sessions = await ContextStore().list_sessions(db_session, owner_id="own-r")
    assert sessions and sessions[0]["api_key_prefix"] == "sk-run99"
