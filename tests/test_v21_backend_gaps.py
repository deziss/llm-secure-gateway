"""Tests for Part G backend gaps:
1. Bots webhook_url visibility (admin only, Telegram only).
2. Pricing explicit null clear via PUT /admin/pricing/{id} and upsert_model_pricing.
3. Server/backend type editable via PATCH /admin/backends/{name} + drop_rate_state reset.
4. Owner & API key monthly budgets, clearing nullable owner fields, and PATCH /admin/keys/{prefix}.
"""
from types import SimpleNamespace

import pytest
import respx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.models import APIKey, BackendType, LLMBackend, ModelPricing, Owner, OwnerType
from llm_gateway.observability.collect import servers as servers_mod
from llm_gateway.routers import backends, bots, owners, spend
from llm_gateway.services.auth_service import _key_cache
from llm_gateway.services.config_service import _backends_cache
from llm_gateway.services.spend_service import upsert_model_pricing


@pytest.fixture
async def db_sess():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


def _make_app(session: AsyncSession, *, user_id="u1", role=Role.ADMIN, is_superuser=True):
    app = FastAPI()
    app.include_router(bots.router)
    app.include_router(spend.router)
    app.include_router(backends.router)
    app.include_router(backends.servers_router)
    app.include_router(owners.router)

    user = SimpleNamespace(id=user_id, email=f"{user_id}@test.local", role=role, is_superuser=is_superuser)
    app.dependency_overrides[current_active_user] = lambda: user

    async def _get_sess():
        yield session

    app.dependency_overrides[get_session] = _get_sess
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://gateway.local")


# --------------------------------------------------------------------------- #
# 1. Bots webhook_url
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_bot_webhook_url_admin_vs_manager(db_sess: AsyncSession):
    _backends_cache.clear()
    db_sess.add(LLMBackend(name="b1", base_url="http://localhost:11434", backend_type=BackendType.OLLAMA))
    await db_sess.commit()

    admin_app = _make_app(db_sess, role=Role.ADMIN, is_superuser=True)
    mgr_app = _make_app(db_sess, role=Role.MANAGER, is_superuser=False)

    with respx.mock:
        respx.post("https://api.telegram.org/bottok1/setWebhook").respond(json={"ok": True})
        respx.post("https://api.telegram.org/bottok1/deleteWebhook").respond(json={"ok": True})

        async with _client(admin_app) as ac:
            r_create = await ac.post("/admin/bots", json={
                "name": "tg-bot",
                "platform": "telegram",
                "token": "tok1",
                "backend_name": "b1",
                "enabled": True,
            })
            assert r_create.status_code == 200
            created = r_create.json()
            assert created["webhook_url"] is not None
            assert f"/api/v1/bots/telegram/{created['id']}/webhook/" in created["webhook_url"]

            r_list = await ac.get("/admin/bots")
            assert r_list.status_code == 200
            assert r_list.json()[0]["webhook_url"] == created["webhook_url"]

            r_upd = await ac.patch(f"/admin/bots/{created['id']}", json={"enabled": False})
            assert r_upd.status_code == 200
            assert r_upd.json()["webhook_url"] == created["webhook_url"]

            # Discord bot has webhook_url=None even for admins
            r_disc = await ac.post("/admin/bots", json={
                "name": "dc-bot",
                "platform": "discord",
                "token": "tok2",
                "backend_name": "b1",
                "enabled": True,
            })
            assert r_disc.status_code == 200
            assert r_disc.json()["webhook_url"] is None

    # Non-admin manager must receive webhook_url=None on list/create/update
    with respx.mock:
        respx.post("https://api.telegram.org/bottok3/setWebhook").respond(json={"ok": True})
        async with _client(mgr_app) as mc:
            r_m_list = await mc.get("/admin/bots")
            assert r_m_list.status_code == 200
            assert all(b["webhook_url"] is None for b in r_m_list.json())

            r_m_create = await mc.post("/admin/bots", json={
                "name": "tg-bot-mgr",
                "platform": "telegram",
                "token": "tok3",
                "backend_name": "b1",
                "enabled": True,
            })
            assert r_m_create.status_code == 200
            assert r_m_create.json()["webhook_url"] is None

            r_m_upd = await mc.patch(f"/admin/bots/{r_m_create.json()['id']}", json={"name": "tg-bot-mgr-2"})
            assert r_m_upd.status_code == 200
            assert r_m_upd.json()["webhook_url"] is None


# --------------------------------------------------------------------------- #
# 2. Pricing explicit null clear
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_pricing_put_clears_explicit_nulls(db_sess: AsyncSession):
    rule = await upsert_model_pricing(
        db_sess,
        model="gpt-4o",
        provider="openai",
        input_cost_per_1m=2.5,
        output_cost_per_1m=10.0,
        cached_input_cost_per_1m=1.25,
        description="Initial note",
    )
    rule_id = rule.id
    app = _make_app(db_sess, role=Role.ADMIN, is_superuser=True)
    async with _client(app) as ac:
        # Omitting optional fields preserves them
        r1 = await ac.put(f"/admin/pricing/{rule_id}", json={"input_cost_per_1m": 3.0})
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["input_cost_per_1m"] == 3.0
        assert d1["cached_input_cost_per_1m"] == 1.25
        assert d1["description"] == "Initial note"

        # Passing explicit null clears them to None
        r2 = await ac.put(
            f"/admin/pricing/{rule_id}",
            json={"cached_input_cost_per_1m": None, "description": None},
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["cached_input_cost_per_1m"] is None
        assert d2["description"] is None

    db_sess.expire_all()
    row = (await db_sess.execute(select(ModelPricing).where(ModelPricing.id == rule_id))).scalars().first()
    assert row is not None
    assert row.cached_input_cost_per_1m is None
    assert row.description is None


# --------------------------------------------------------------------------- #
# 3. Server/backend type editable + scraper rate state reset
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_backend_type_editable_and_drops_rate_state(db_sess: AsyncSession):
    _backends_cache.clear()
    db_sess.add(LLMBackend(name="srv-edit", base_url="http://localhost:8000", backend_type=BackendType.OLLAMA))
    db_sess.add(LLMBackend(name="srv-edit-2", base_url="http://localhost:8001", backend_type=BackendType.VLLM))
    await db_sess.commit()

    # Seed scraper state for srv-edit and srv-edit-2
    servers_mod._prev_counters["srv-edit"] = (100.0, 50.0, 20.0)
    servers_mod._prev_counters["srv-edit-2"] = (100.0, 10.0, 5.0)
    servers_mod._prev_series[("srv-edit", "m", "lbl")] = (100.0, 42.0)
    servers_mod._eff_prev["srv-edit:m"] = {"pcq": 10.0}
    servers_mod._eff_prev["srv-edit-2:m"] = {"pcq": 99.0}

    app = _make_app(db_sess, role=Role.ADMIN, is_superuser=True)
    async with _client(app) as ac:
        # Invalid enum -> 422
        bad = await ac.patch("/admin/backends/srv-edit", json={"backend_type": "not-an-engine"})
        assert bad.status_code == 422

        # Change backend_type -> drops rate state for srv-edit only
        ok = await ac.patch("/admin/backends/srv-edit", json={"backend_type": "vllm"})
        assert ok.status_code == 200
        assert ok.json()["backend_type"] == "vllm"
        assert ok.json()["server_type"] == "vllm"
        assert "srv-edit" not in servers_mod._prev_counters
        assert ("srv-edit", "m", "lbl") not in servers_mod._prev_series
        assert "srv-edit:m" not in servers_mod._eff_prev
        assert "srv-edit-2" in servers_mod._prev_counters
        assert "srv-edit-2:m" in servers_mod._eff_prev

        # Also works via server_type alias
        ok2 = await ac.patch("/admin/servers/srv-edit", json={"server_type": "sglang"})
        assert ok2.status_code == 200
        assert ok2.json()["backend_type"] == "sglang"


# --------------------------------------------------------------------------- #
# 4. Owner & API key budgets + clearing nullable fields + PATCH /admin/keys
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_owner_and_apikey_budgets_and_patch(db_sess: AsyncSession):
    _key_cache.clear()
    admin_app = _make_app(db_sess, user_id="admin-1", role=Role.ADMIN, is_superuser=True)
    user1_app = _make_app(db_sess, user_id="u-1", role=Role.DEVELOPER, is_superuser=False)
    user2_app = _make_app(db_sess, user_id="u-2", role=Role.DEVELOPER, is_superuser=False)

    async with _client(admin_app) as ac:
        # Create owner with monthly_budget_usd
        r_own = await ac.post("/admin/owners", json={
            "id": "proj-1",
            "type": "project",
            "name": "Proj One",
            "email": "p1@test.local",
            "description": "Budgeted project",
            "user_id": "u-1",
            "monthly_budget_usd": 120.5,
        })
        assert r_own.status_code == 200
        assert r_own.json()["monthly_budget_usd"] == 120.5

        # An unknown type is refused: stored, it would break every read of the list
        r_bad = await ac.post("/admin/owners", json={"id": "bad", "type": "team", "name": "Bad"})
        assert r_bad.status_code == 422

        # OwnerResponse in list includes monthly_budget_usd
        r_list = await ac.get("/admin/owners")
        assert r_list.status_code == 200
        assert r_list.json()[0]["monthly_budget_usd"] == 120.5

        # Clear nullable fields via explicit null while keeping non-null fields if passed null
        r_clr = await ac.patch("/admin/owners/proj-1", json={
            "monthly_budget_usd": None,
            "description": None,
            "email": None,
            "is_active": None,
        })
        assert r_clr.status_code == 200
        body = r_clr.json()
        assert body["monthly_budget_usd"] is None
        assert body["description"] is None
        assert body["email"] is None
        assert body["is_active"] is True

        # Create API key with monthly_budget_usd
        r_key = await ac.post("/admin/keys", json={
            "owner": "proj-1",
            "scopes": ["llm:chat"],
            "rate_limit_rpm": 100,
            "monthly_budget_usd": 45.0,
        })
        assert r_key.status_code == 200
        prefix = r_key.json()["prefix"]

    key_row = (await db_sess.execute(select(APIKey).where(APIKey.prefix == prefix))).scalars().first()
    assert key_row is not None
    assert key_row.monthly_budget_usd == 45.0

    # Prime key cache to verify PATCH invalidates it
    _key_cache.set(key_row.key_hash, key_row)

    # Another user cannot PATCH proj-1's key
    async with _client(user2_app) as u2c:
        r_forbid = await u2c.patch(f"/admin/keys/{prefix}", json={"monthly_budget_usd": 10.0})
        assert r_forbid.status_code == 403

    # The key's owner (u-1) may not change budgets / rate limits on their own key
    # (guard-rails are admin/manager-only) but may resend the unchanged values.
    async with _client(user1_app) as u1c:
        r_own_change = await u1c.patch(f"/admin/keys/{prefix}", json={"monthly_budget_usd": 99.0})
        assert r_own_change.status_code == 403
        r_own_same = await u1c.patch(f"/admin/keys/{prefix}", json={"monthly_budget_usd": 45.0, "rate_limit_rpm": 100})
        assert r_own_same.status_code == 200

    # An admin can PATCH the key and clear monthly_budget_usd
    _key_cache.set(key_row.key_hash, key_row)
    async with _client(admin_app) as ac:
        r_upd = await ac.patch(f"/admin/keys/{prefix}", json={
            "monthly_budget_usd": 99.0,
            "rate_limit_rpm": 250,
            "rate_limit_tpm": 50000,
            "max_concurrency": 8,
        })
        assert r_upd.status_code == 200
        d = r_upd.json()
        assert d["monthly_budget_usd"] == 99.0
        assert d["rate_limit_rpm"] == 250
        assert d["rate_limit_tpm"] == 50000
        assert d["max_concurrency"] == 8

        # Cache invalidated
        hit, _ = _key_cache.get(key_row.key_hash)
        assert hit is False

        r_clr_key = await ac.patch(f"/admin/keys/{prefix}", json={"monthly_budget_usd": None})
        assert r_clr_key.status_code == 200
        assert r_clr_key.json()["monthly_budget_usd"] is None
