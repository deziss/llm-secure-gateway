"""Admin API for 2.9.0's rate limits: project limits, key inherit-and-clear, guard-rails.

Covers the surfaces a UI or an operator touches: POST/PATCH /admin/projects(=/owners),
PATCH /admin/keys/{prefix}, and the settings that hold the gateway defaults.
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.models import APIKey, Owner, OwnerType, SystemSetting
from llm_gateway.routers import owners, settings as settings_router
from llm_gateway.services.limits_service import _owner_cache


def _app(session: AsyncSession, *, user_id="u1", role=Role.ADMIN, is_superuser=True) -> FastAPI:
    app = FastAPI()
    app.include_router(owners.router)
    app.include_router(settings_router.router)
    user = SimpleNamespace(id=user_id, email=f"{user_id}@t.local", role=role, is_superuser=is_superuser)
    app.dependency_overrides[current_active_user] = lambda: user

    async def _get_sess():
        yield session

    app.dependency_overrides[get_session] = _get_sess
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://g.local")


@pytest.fixture
async def db_sess():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


@pytest.fixture(autouse=True)
def _clear_owner_cache():
    _owner_cache.clear()
    yield
    _owner_cache.clear()


@pytest.fixture
async def project(db_sess):
    db_sess.add(Owner(id="p1", name="P1", type=OwnerType.PROJECT, user_id="u-owner"))
    await db_sess.commit()
    return "p1"


class TestProjectLimitsApi:
    @pytest.mark.asyncio
    async def test_admin_sets_and_clears_project_limits(self, db_sess, project):
        app = _app(db_sess)
        async with _client(app) as ac:
            r = await ac.patch("/admin/projects/p1", json={
                "rate_limit_rpm": 1200, "rate_limit_tpm": 2_000_000, "max_concurrency": 10,
            })
            assert r.status_code == 200
            assert r.json()["rate_limit_rpm"] == 1200
            assert r.json()["max_concurrency"] == 10

            row = await db_sess.get(Owner, "p1")
            assert (row.rate_limit_rpm, row.rate_limit_tpm, row.max_concurrency) == (1200, 2_000_000, 10)

            # Blank (null) hands the project back to the gateway default, and 0 is unlimited.
            r2 = await ac.patch("/admin/projects/p1", json={"rate_limit_rpm": None, "rate_limit_tpm": 0})
            assert r2.status_code == 200
            await db_sess.refresh(row)
            assert row.rate_limit_rpm is None
            assert row.rate_limit_tpm == 0

    @pytest.mark.asyncio
    async def test_project_owner_cannot_lift_its_own_limits(self, db_sess, project):
        admin_app = _app(db_sess, role=Role.ADMIN)
        async with _client(admin_app) as ac:
            await ac.patch("/admin/projects/p1", json={"rate_limit_rpm": 100})

        owner_app = _app(db_sess, user_id="u-owner", role=Role.DEVELOPER, is_superuser=False)
        async with _client(owner_app) as oc:
            r = await oc.patch("/admin/projects/p1", json={"rate_limit_rpm": 999_999})
            assert r.status_code == 403
            assert "rate_limit_rpm" in r.json()["detail"]
            # Resending the unchanged value is allowed (the edit form resends all fields).
            ok = await oc.patch("/admin/projects/p1", json={"rate_limit_rpm": 100, "name": "Renamed"})
            assert ok.status_code == 200

    @pytest.mark.asyncio
    async def test_negative_limit_rejected(self, db_sess, project):
        app = _app(db_sess)
        async with _client(app) as ac:
            r = await ac.patch("/admin/projects/p1", json={"rate_limit_rpm": -1})
            assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_limits_edit_busts_the_owner_limiter_cache(self, db_sess, project, monkeypatch):
        from llm_gateway.services import limits_service

        _owner_cache.set("p1", (1, 2, 3))
        app = _app(db_sess)
        async with _client(app) as ac:
            await ac.patch("/admin/projects/p1", json={"rate_limit_rpm": 7})
        assert _owner_cache.get("p1")[0] is False

    @pytest.mark.asyncio
    async def test_non_limit_edit_does_not_need_the_cache_bust(self, db_sess, project):
        _owner_cache.set("p1", (1, 2, 3))
        app = _app(db_sess)
        async with _client(app) as ac:
            await ac.patch("/admin/projects/p1", json={"description": "just text"})
        # Unchanged limits stay cached; the proxy path keeps its fast read.
        assert _owner_cache.get("p1")[0] is True


class TestKeyLimitsApi:
    @pytest.mark.asyncio
    async def test_key_created_without_limits_inherits(self, db_sess, project):
        app = _app(db_sess)
        async with _client(app) as ac:
            r = await ac.post("/admin/keys", json={"owner": "p1", "scopes": ["llm:chat"]})
            assert r.status_code == 200
        prefix = r.json()["prefix"]
        row = (await db_sess.execute(select(APIKey).where(APIKey.prefix == prefix))).scalars().first()
        assert row.rate_limit_rpm is None
        assert row.rate_limit_tpm is None
        assert row.max_concurrency is None

    @pytest.mark.asyncio
    async def test_key_limits_can_be_cleared_back_to_inherit(self, db_sess, project, monkeypatch):
        app = _app(db_sess)
        async with _client(app) as ac:
            r = await ac.post("/admin/keys", json={
                "owner": "p1", "scopes": ["llm:chat"],
                "rate_limit_rpm": 50, "rate_limit_tpm": 9000, "max_concurrency": 3,
            })
            prefix = r.json()["prefix"]
            r2 = await ac.patch(f"/admin/keys/{prefix}", json={"rate_limit_rpm": None, "max_concurrency": 0})
            assert r2.status_code == 200
            assert r2.json()["rate_limit_rpm"] is None
            assert r2.json()["max_concurrency"] == 0


class TestGlobalDefaultsSettings:
    @pytest.mark.asyncio
    async def test_defaults_are_advertised_and_editable(self, db_sess):
        app = _app(db_sess)
        async with _client(app) as ac:
            listed = await ac.get("/admin/settings")
            got = {s["key"]: s["value"] for s in listed.json()}
            assert got["DEFAULT_RATE_LIMIT_RPM"] == "60"
            assert got["DEFAULT_RATE_LIMIT_TPM"] == "0"
            assert got["DEFAULT_MAX_CONCURRENCY"] == "0"

            ok = await ac.patch("/admin/settings/DEFAULT_RATE_LIMIT_RPM", json={"value": "300"})
            assert ok.status_code == 200
            assert ok.json()["value"] == "300"
            assert (await db_sess.get(SystemSetting, "DEFAULT_RATE_LIMIT_RPM")).value == "300"

    @pytest.mark.asyncio
    async def test_bad_default_values_rejected(self, db_sess):
        app = _app(db_sess)
        async with _client(app) as ac:
            for bad in ("abc", "-5", "1.5"):
                r = await ac.patch("/admin/settings/DEFAULT_RATE_LIMIT_RPM", json={"value": bad})
                assert r.status_code == 422, bad
            # 0 (unlimited) is a valid value.
            assert (await ac.patch("/admin/settings/DEFAULT_MAX_CONCURRENCY", json={"value": "0"})).status_code == 200
