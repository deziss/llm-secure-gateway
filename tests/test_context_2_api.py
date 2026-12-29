"""Tests for Context 2.0 Admin API: effective 5-tier resolution, user overrides, agent profiles, and RBAC."""
from __future__ import annotations

import hashlib
import importlib
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

from llm_gateway.auth.models import Role, User
from llm_gateway.auth.users import current_active_user
from llm_gateway.context.settings import (
    _agent_override_cache,
    _key_override_cache,
    _project_override_cache,
    _user_override_cache,
)
from llm_gateway.database import get_session
from llm_gateway.models import APIKey, AgentContextProfile, Owner, OwnerType, SystemSetting
from llm_gateway.routers import context as ctx_router


class _FakeConfigService:
    async def get_setting(self, session: AsyncSession, key: str, default=None):
        row = await session.get(SystemSetting, key)
        return row.value if row is not None else default


@pytest.fixture
async def ctx_env(monkeypatch):
    _project_override_cache.clear()
    _key_override_cache.clear()
    _user_override_cache.clear()
    _agent_override_cache.clear()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    cfg_mod = importlib.import_module("llm_gateway.services.config_service")
    monkeypatch.setattr(cfg_mod, "get_config_service", lambda: _FakeConfigService())

    app = FastAPI()
    app.include_router(ctx_router.router)

    async with AsyncSession(engine, expire_on_commit=False) as db_session:
        state = {"user": None}

        async def _override_session():
            yield db_session

        async def _override_user():
            return state["user"]

        app.dependency_overrides[get_session] = _override_session
        app.dependency_overrides[current_active_user] = _override_user

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield SimpleNamespace(client=client, session=db_session, set_user=lambda u: state.__setitem__("user", u))

    await engine.dispose()


def _make_users():
    return SimpleNamespace(
        admin=User(id=uuid.uuid4(), email="admin@t.local", hashed_password="x", role=Role.ADMIN, is_superuser=True),
        mgr1=User(id=uuid.uuid4(), email="mgr1@t.local", hashed_password="x", role=Role.MANAGER, is_superuser=False),
        mgr2=User(id=uuid.uuid4(), email="mgr2@t.local", hashed_password="x", role=Role.MANAGER, is_superuser=False),
        dev1=User(id=uuid.uuid4(), email="dev1@t.local", hashed_password="x", role=Role.DEVELOPER, is_superuser=False),
        dev2=User(id=uuid.uuid4(), email="dev2@t.local", hashed_password="x", role=Role.DEVELOPER, is_superuser=False),
    )


async def test_user_context_config_get_put_and_rbac(ctx_env):
    users = _make_users()
    s: AsyncSession = ctx_env.session
    c: AsyncClient = ctx_env.client

    s.add_all([users.admin, users.mgr1, users.dev1, users.dev2])
    s.add(SystemSetting(key="CONTEXT_MEMORY_MODE", value="compact"))
    s.add(SystemSetting(key="CONTEXT_COMPACT_TRIGGER_PCT", value="60"))
    await s.commit()

    # Non-admins cannot PUT user overrides
    for actor in (users.mgr1, users.dev1):
        ctx_env.set_user(actor)
        resp = await c.put(
            f"/admin/context/users/{users.dev1.id}",
            json={"config": {"compact_trigger_pct": 75}},
        )
        assert resp.status_code == 403

    # Admin PUT validates payload
    ctx_env.set_user(users.admin)
    bad = await c.put(
        f"/admin/context/users/{users.dev1.id}",
        json={"config": {"mode": "invalid"}},
    )
    assert bad.status_code == 422

    bad_uuid = await c.put("/admin/context/users/not-a-uuid", json={"config": {"mode": "compact"}})
    assert bad_uuid.status_code == 400

    missing = await c.put(f"/admin/context/users/{uuid.uuid4()}", json={"config": {"mode": "compact"}})
    assert missing.status_code == 404

    # Seed user cache so we verify PUT invalidates it
    _user_override_cache.set(str(users.dev1.id), {"compact_trigger_pct": 40})

    updated = await c.put(
        f"/admin/context/users/{users.dev1.id}",
        json={"config": {"compact_trigger_pct": 78, "mode": "off"}},
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["user_id"] == str(users.dev1.id)
    assert body["context_config"] == {"compact_trigger_pct": 78, "mode": "off"}
    assert body["effective"]["compact_trigger_pct"] == 78
    assert body["sources"]["compact_trigger_pct"] == "user"
    # Non-global mode="off" falls through to global="compact"
    assert body["effective"]["mode"] == "compact"
    assert body["sources"]["mode"] == "global"

    # Self can GET; other developer cannot; manager and admin can
    ctx_env.set_user(users.dev1)
    assert (await c.get(f"/admin/context/users/{users.dev1.id}")).status_code == 200
    assert (await c.get(f"/admin/context/users/{users.dev2.id}")).status_code == 403

    ctx_env.set_user(users.mgr1)
    mgr_get = await c.get(f"/admin/context/users/{users.dev1.id}")
    assert mgr_get.status_code == 200
    assert mgr_get.json()["effective"]["compact_trigger_pct"] == 78

    # Clearing override reverts back to global
    ctx_env.set_user(users.admin)
    cleared = await c.put(f"/admin/context/users/{users.dev1.id}", json={"config": None})
    assert cleared.status_code == 200
    assert cleared.json()["context_config"] is None
    assert cleared.json()["effective"]["compact_trigger_pct"] == 60
    assert cleared.json()["sources"]["compact_trigger_pct"] == "global"


async def test_agent_profile_crud_upsert_and_tenant_rbac(ctx_env):
    users = _make_users()
    s: AsyncSession = ctx_env.session
    c: AsyncClient = ctx_env.client

    s.add_all([users.admin, users.mgr1, users.mgr2, users.dev1])
    s.add(Owner(id="p1", name="Project One", type=OwnerType.PROJECT, user_id=str(users.mgr1.id)))
    s.add(Owner(id="p2", name="Project Two", type=OwnerType.PROJECT, user_id=str(users.mgr2.id)))
    await s.commit()

    # Developer blocked from agent profile endpoints
    ctx_env.set_user(users.dev1)
    assert (await c.get("/admin/context/agents")).status_code == 403
    assert (
        await c.post(
            "/admin/context/agents",
            json={"owner_id": "p1", "agent_name": "coder", "context_config": {"keep_recent_turns": 10}},
        )
    ).status_code == 403

    # Manager 1 creates user-scoped profile
    ctx_env.set_user(users.mgr1)
    create_resp = await c.post(
        "/admin/context/agents",
        json={
            "owner_id": "p1",
            "user_id": str(users.dev1.id),
            "agent_name": "coding-agent",
            "context_config": {"keep_recent_tool_pairs": 12, "mode": "off"},
        },
    )
    assert create_resp.status_code == 200
    created = create_resp.json()
    assert created["created"] is True
    assert created["project_name"] == "Project One"
    assert created["context_config"] == {"keep_recent_tool_pairs": 12, "mode": "off"}
    pid = created["id"]

    # Second POST with same (owner_id, user_id, agent_name) upserts in place
    _agent_override_cache.set(f"p1:{users.dev1.id}:coding-agent", {"keep_recent_tool_pairs": 12})
    upsert_resp = await c.post(
        "/admin/context/agents",
        json={
            "owner_id": "p1",
            "user_id": str(users.dev1.id),
            "agent_name": "coding-agent",
            "context_config": {"keep_recent_tool_pairs": 20},
        },
    )
    assert upsert_resp.status_code == 200
    upserted = upsert_resp.json()
    assert upserted["created"] is False
    assert upserted["id"] == pid
    assert upserted["context_config"] == {"keep_recent_tool_pairs": 20}
    hit, _ = _agent_override_cache.get(f"p1:{users.dev1.id}:coding-agent")
    assert hit is False

    # Project-scoped profile (user_id=None) also upserts cleanly without duplicating
    proj_create = await c.post(
        "/admin/context/agents",
        json={
            "owner_id": "p1",
            "user_id": None,
            "agent_name": "shared-agent",
            "context_config": {"keep_recent_turns": 14},
        },
    )
    assert proj_create.status_code == 200 and proj_create.json()["created"] is True
    proj_upsert = await c.post(
        "/admin/context/agents",
        json={
            "owner_id": "p1",
            "user_id": None,
            "agent_name": "shared-agent",
            "context_config": {"keep_recent_turns": 18},
        },
    )
    assert proj_upsert.status_code == 200
    assert proj_upsert.json()["created"] is False
    assert proj_upsert.json()["id"] == proj_create.json()["id"]

    # Invalid override rejected with 422
    bad_cfg = await c.post(
        "/admin/context/agents",
        json={"owner_id": "p1", "agent_name": "bad", "context_config": {"nope": 1}},
    )
    assert bad_cfg.status_code == 422

    # Manager 2 cannot create, list, patch, or delete Manager 1's profiles
    ctx_env.set_user(users.mgr2)
    assert (
        await c.post(
            "/admin/context/agents",
            json={"owner_id": "p1", "agent_name": "hack", "context_config": {"keep_recent_turns": 6}},
        )
    ).status_code == 403
    assert (await c.get("/admin/context/agents", params={"owner_id": "p1"})).status_code == 403
    assert (await c.get("/admin/context/agents")).json()["profiles"] == []
    assert (await c.patch(f"/admin/context/agents/{pid}", json={"is_active": False})).status_code == 403
    assert (await c.delete(f"/admin/context/agents/{pid}")).status_code == 403

    # Manager 1 lists with user_id filter
    ctx_env.set_user(users.mgr1)
    listed = await c.get("/admin/context/agents", params={"owner_id": "p1", "user_id": str(users.dev1.id)})
    assert listed.status_code == 200
    assert listed.json()["count"] == 1
    assert listed.json()["profiles"][0]["agent_name"] == "coding-agent"

    # PATCH is_active preserves context_config
    _agent_override_cache.set(f"p1:{users.dev1.id}:coding-agent", {"keep_recent_tool_pairs": 20})
    patched = await c.patch(f"/admin/context/agents/{pid}", json={"is_active": False})
    assert patched.status_code == 200
    assert patched.json()["is_active"] is False
    assert patched.json()["context_config"] == {"keep_recent_tool_pairs": 20}
    hit, _ = _agent_override_cache.get(f"p1:{users.dev1.id}:coding-agent")
    assert hit is False

    # PATCH explicit null clears context_config
    cleared = await c.patch(f"/admin/context/agents/{pid}", json={"context_config": None})
    assert cleared.status_code == 200
    assert cleared.json()["context_config"] is None

    # DELETE removes profile and invalidates project-scoped fallback cache
    _agent_override_cache.set("p1:someone:shared-agent", {"keep_recent_turns": 18})
    del_resp = await c.delete(f"/admin/context/agents/{proj_create.json()['id']}")
    assert del_resp.status_code == 200
    assert del_resp.json()["deleted"] is True
    hit, _ = _agent_override_cache.get("p1:someone:shared-agent")
    assert hit is False

    assert (await c.delete(f"/admin/context/agents/{pid}")).status_code == 200
    assert (await c.delete(f"/admin/context/agents/{pid}")).status_code == 404

    rows = (await s.execute(select(AgentContextProfile))).scalars().all()
    assert rows == []


async def test_agent_upsert_integrity_error_retry(ctx_env, monkeypatch):
    users = _make_users()
    s: AsyncSession = ctx_env.session
    c: AsyncClient = ctx_env.client

    s.add_all([users.mgr1])
    s.add(Owner(id="p-race", name="Race", type=OwnerType.PROJECT, user_id=str(users.mgr1.id)))
    existing = AgentContextProfile(
        owner_id="p-race",
        user_id=str(users.mgr1.id),
        agent_name="race-agent",
        context_config={"keep_recent_turns": 6},
    )
    s.add(existing)
    await s.commit()

    # Simulate a concurrent insert winning the race between initial SELECT and INSERT.
    orig_find = ctx_router._find_agent_profile
    calls = {"n": 0}

    async def _racing_find(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return await orig_find(*args, **kwargs)

    monkeypatch.setattr(ctx_router, "_find_agent_profile", _racing_find)

    ctx_env.set_user(users.mgr1)
    resp = await c.post(
        "/admin/context/agents",
        json={
            "owner_id": "p-race",
            "user_id": str(users.mgr1.id),
            "agent_name": "race-agent",
            "context_config": {"keep_recent_turns": 15},
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["created"] is False
    assert data["id"] == existing.id
    assert data["context_config"] == {"keep_recent_turns": 15}


async def test_effective_endpoint_five_tier_and_rbac(ctx_env):
    users = _make_users()
    s: AsyncSession = ctx_env.session
    c: AsyncClient = ctx_env.client

    key_hash_1 = hashlib.sha256(b"sk-p1-secret").hexdigest()
    key_hash_2 = hashlib.sha256(b"sk-p2-secret").hexdigest()

    users.dev1.context_config = {"compact_trigger_pct": 75, "mode": "off"}
    s.add_all([users.admin, users.mgr1, users.mgr2, users.dev1])
    s.add(SystemSetting(key="CONTEXT_MEMORY_MODE", value="compact"))
    s.add(SystemSetting(key="CONTEXT_COMPACT_TRIGGER_PCT", value="60"))
    s.add(SystemSetting(key="CONTEXT_TARGET_PCT", value="50"))
    s.add(SystemSetting(key="CONTEXT_KEEP_RECENT_TURNS", value="8"))
    s.add(SystemSetting(key="CONTEXT_SUMMARY_MODEL", value="global-model"))
    s.add(SystemSetting(key="CONTEXT_ISOLATE_AGENTS", value="true"))
    s.add(
        Owner(
            id="p1",
            name="P1",
            type=OwnerType.PROJECT,
            user_id=str(users.mgr1.id),
            context_config={"keep_recent_turns": 12, "summary_model": "proj-model", "mode": "off"},
        )
    )
    s.add(Owner(id="p2", name="P2", type=OwnerType.PROJECT, user_id=str(users.mgr2.id)))
    s.add(
        APIKey(
            key_hash=key_hash_1,
            prefix="sk-p1",
            owner_id="p1",
            scopes=["*"],
            context_config={"target_pct": 40, "summary_model": "key-model", "mode": "off", "isolate_agents": False},
        )
    )
    s.add(APIKey(key_hash=key_hash_2, prefix="sk-p2", owner_id="p2", scopes=["*"]))
    s.add(
        AgentContextProfile(
            owner_id="p1",
            user_id=str(users.dev1.id),
            agent_name="coding-agent",
            context_config={"mode": "off", "keep_recent_tool_pairs": 16},
        )
    )
    await s.commit()

    # Admin resolves all 5 tiers
    ctx_env.set_user(users.admin)
    resp = await c.get(
        "/admin/context/effective",
        params={
            "owner_id": "p1",
            "key_hash": key_hash_1,
            "user_id": str(users.dev1.id),
            "agent_id": "coding-agent",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    for field in ("global", "project", "api_key", "key", "user", "agent", "effective", "sources", "inheritance"):
        assert field in data

    assert data["effective"]["mode"] == "compact"
    assert data["sources"]["mode"] == "global"
    assert data["effective"]["keep_recent_tool_pairs"] == 16 and data["sources"]["keep_recent_tool_pairs"] == "agent"
    assert data["effective"]["compact_trigger_pct"] == 75 and data["sources"]["compact_trigger_pct"] == "user"
    assert data["effective"]["target_pct"] == 40 and data["sources"]["target_pct"] == "api_key"
    assert data["effective"]["summary_model"] == "key-model" and data["sources"]["summary_model"] == "api_key"
    assert data["effective"]["keep_recent_turns"] == 12 and data["sources"]["keep_recent_turns"] == "project"
    assert data["effective"]["isolate_agents"] is False and data["sources"]["isolate_agents"] == "api_key"
    assert data["inheritance"] == {
        "agent": "partial",
        "user": "partial",
        "api_key": "partial",
        "project": "partial",
        "global": "active",
    }

    # key_prefix lookup also works
    pref_resp = await c.get(
        "/admin/context/effective",
        params={"owner_id": "p1", "key_prefix": "sk-p1"},
    )
    assert pref_resp.status_code == 200
    assert pref_resp.json()["effective"]["target_pct"] == 40

    # RBAC checks
    ctx_env.set_user(users.dev1)
    assert (await c.get("/admin/context/effective")).status_code == 403

    ctx_env.set_user(users.mgr1)
    assert (await c.get("/admin/context/effective", params={"owner_id": "p1"})).status_code == 200
    assert (await c.get("/admin/context/effective", params={"owner_id": "p2"})).status_code == 403
    assert (await c.get("/admin/context/effective", params={"key_hash": key_hash_2})).status_code == 403
    assert (await c.get("/admin/context/effective", params={"key_prefix": "sk-p2"})).status_code == 403
    assert (await c.get("/admin/context/effective", params={"user_id": str(users.dev2.id)})).status_code == 403
