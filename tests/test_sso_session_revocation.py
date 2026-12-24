"""P1A selective password-session revocation on SSO-only + per-user revoke-sessions."""

from __future__ import annotations

import json
import time
import uuid
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from fastapi_users.db import SQLAlchemyUserDatabase
from fastapi_users.jwt import generate_jwt
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from llm_gateway.auth.manager import SECRET, UserManager
from llm_gateway.auth.models import Role, SSOProvider, User
from llm_gateway.auth.sso import router as sso_router
from llm_gateway.auth.sso.provisioning import BREAK_GLASS_KEY, SSO_ONLY_KEY
from llm_gateway.auth.users import (
    SSO_ONLY_ACTIVATED_AT_KEY,
    USER_SESSION_REVOKED_AT_KEY,
    get_jwt_strategy,
    get_sso_jwt_strategy,
    get_sso_remember_jwt_strategy,
)
from llm_gateway.database import get_session
from llm_gateway.models import SystemSetting
from llm_gateway.routers.admin import require_admin
from llm_gateway.routers.users import router as users_router
from llm_gateway.services.config_service import _settings_cache
from sqlmodel import SQLModel


@pytest.fixture(autouse=True)
def _fresh_settings_cache():
    _settings_cache.clear()
    yield
    _settings_cache.clear()


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        yield session
    await engine.dispose()


async def _make_user(session: AsyncSession, email: str, role: Role = Role.DEVELOPER, superuser: bool = False) -> User:
    u = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password="hashed-password-placeholder",
        is_active=True,
        is_superuser=superuser,
        is_verified=True,
        role=role,
    )
    session.add(u)
    await session.commit()
    await session.refresh(u)
    return u


async def _set_setting(session: AsyncSession, key: str, value: str) -> None:
    row = (await session.execute(select(SystemSetting).where(SystemSetting.key == key))).scalar_one_or_none()
    if row is None:
        session.add(SystemSetting(key=key, value=value))
    else:
        row.value = value
        session.add(row)
    await session.commit()
    _settings_cache.invalidate(key)


def _manager(session: AsyncSession) -> UserManager:
    return UserManager(SQLAlchemyUserDatabase(session, User))


def _forge_token(user_id: uuid.UUID, **extra) -> str:
    data = {"sub": str(user_id), "aud": ["fastapi-users:auth"]}
    data.update(extra)
    return generate_jwt(data, SECRET, 3600, algorithm="HS256")


@pytest.mark.asyncio
async def test_write_token_embeds_iat_and_auth_method(db: AsyncSession):
    user = await _make_user(db, "alice@acme.test")
    pw_tok = await get_jwt_strategy().write_token(user)
    sso_tok = await get_sso_jwt_strategy().write_token(user)
    sso_rem_tok = await get_sso_remember_jwt_strategy().write_token(user)

    pw_claims = jwt.decode(pw_tok, SECRET, algorithms=["HS256"], audience="fastapi-users:auth")
    sso_claims = jwt.decode(sso_tok, SECRET, algorithms=["HS256"], audience="fastapi-users:auth")
    sso_rem_claims = jwt.decode(sso_rem_tok, SECRET, algorithms=["HS256"], audience="fastapi-users:auth")

    assert isinstance(pw_claims["iat"], int)
    assert pw_claims["auth_method"] == "password"
    assert isinstance(sso_claims["iat"], int)
    assert sso_claims["auth_method"] == "sso"
    assert isinstance(sso_rem_claims["iat"], int)
    assert sso_rem_claims["auth_method"] == "sso"


@pytest.mark.asyncio
async def test_sso_only_activation_revokes_password_and_legacy_but_keeps_sso_and_break_glass(db: AsyncSession):
    regular = await _make_user(db, "alice@acme.test", role=Role.DEVELOPER, superuser=False)
    break_glass = await _make_user(db, "bg@acme.test", role=Role.ADMIN, superuser=False)
    superuser = await _make_user(db, "root@acme.test", role=Role.ADMIN, superuser=True)

    now = int(time.time())
    old_pw = _forge_token(regular.id, iat=now - 60, auth_method="password")
    old_sso = _forge_token(regular.id, iat=now - 60, auth_method="sso")
    legacy_no_method = _forge_token(regular.id, iat=now - 60)
    legacy_no_iat = _forge_token(regular.id)
    old_bg_pw = _forge_token(break_glass.id, iat=now - 60, auth_method="password")
    old_super_pw = _forge_token(superuser.id, iat=now - 60, auth_method="password")

    strategy = get_jwt_strategy()
    mgr = _manager(db)

    # Before SSO-only activation, all tokens work.
    assert await strategy.read_token(old_pw, mgr) is not None
    assert await strategy.read_token(legacy_no_method, mgr) is not None

    # Activate SSO-only with explicit break-glass email.
    await _set_setting(db, BREAK_GLASS_KEY, "bg@acme.test")
    await _set_setting(db, SSO_ONLY_ACTIVATED_AT_KEY, str(now))

    # Regular password & legacy cookies are rejected.
    assert await strategy.read_token(old_pw, mgr) is None
    assert await strategy.read_token(legacy_no_method, mgr) is None
    assert await strategy.read_token(legacy_no_iat, mgr) is None

    # SSO cookie stays valid.
    assert (await strategy.read_token(old_sso, mgr)).id == regular.id

    # Explicit break-glass password cookie stays valid; non-listed superuser rejected.
    assert (await strategy.read_token(old_bg_pw, mgr)).id == break_glass.id
    assert await strategy.read_token(old_super_pw, mgr) is None

    # Fresh password cookie for break-glass is accepted.
    new_bg_pw = await get_jwt_strategy().write_token(break_glass)
    assert (await strategy.read_token(new_bg_pw, mgr)).id == break_glass.id

    # When break_glass_emails is empty, superuser defaults to break-glass.
    await _set_setting(db, BREAK_GLASS_KEY, "")
    assert (await strategy.read_token(old_super_pw, mgr)).id == superuser.id
    assert await strategy.read_token(old_bg_pw, mgr) is None

    # Clearing SSO-only resets SSO_ONLY_ACTIVATED_AT to 0 -> old password tokens work again.
    await _set_setting(db, SSO_ONLY_ACTIVATED_AT_KEY, "0")
    assert (await strategy.read_token(old_pw, mgr)).id == regular.id


@pytest.mark.asyncio
async def test_put_sso_settings_persists_and_resets_activated_at(db: AsyncSession, monkeypatch):
    admin = await _make_user(db, "admin@acme.test", role=Role.ADMIN, superuser=True)
    provider = SSOProvider(
        id="keycloak",
        label="Keycloak",
        enabled=True,
        issuer="https://idp.example.test/realms/acme",
        client_id="gateway",
        role_mappings=[],
        allowed_domains=["acme.test"],
        allowed_tenants=[],
    )
    db.add(provider)
    await db.commit()

    app = FastAPI()
    app.include_router(sso_router.admin_router)
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[require_admin] = lambda: admin

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Turning sso_only False -> True sets SSO_ONLY_ACTIVATED_AT > 0
        resp = await client.put(
            "/admin/sso-providers/settings",
            json={"sso_only": True, "break_glass_emails": ["admin@acme.test"]},
        )
        assert resp.status_code == 200
        assert resp.json()["sso_only"] is True
        row = (
            await db.execute(select(SystemSetting).where(SystemSetting.key == SSO_ONLY_ACTIVATED_AT_KEY))
        ).scalar_one()
        assert int(row.value) > 0

        # Clearing sso_only resets SSO_ONLY_ACTIVATED_AT to "0"
        resp2 = await client.put("/admin/sso-providers/settings", json={"sso_only": False})
        assert resp2.status_code == 200
        await db.refresh(row)
        assert row.value == "0"


@pytest.mark.asyncio
async def test_admin_revoke_sessions_endpoint(db: AsyncSession):
    admin = await _make_user(db, "admin@acme.test", role=Role.ADMIN, superuser=True)
    target = await _make_user(db, "bob@acme.test", role=Role.DEVELOPER)

    app = FastAPI()
    app.include_router(users_router)
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[require_admin] = lambda: admin

    now = int(time.time())
    old_pw = _forge_token(target.id, iat=now - 30, auth_method="password")
    old_sso = _forge_token(target.id, iat=now - 30, auth_method="sso")
    admin_tok = _forge_token(admin.id, iat=now - 30, auth_method="password")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        bad = await client.post("/admin/users/not-a-uuid/revoke-sessions")
        assert bad.status_code == 400

        missing = await client.post(f"/admin/users/{uuid.uuid4()}/revoke-sessions")
        assert missing.status_code == 404

        resp = await client.post(f"/admin/users/{target.id}/revoke-sessions")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "sessions_revoked"
        assert body["user_id"] == str(target.id)
        assert body["revoked_at"] >= now

    fresh_pw = await get_jwt_strategy().write_token(target)
    fresh_sso = await get_sso_jwt_strategy().write_token(target)

    row = (
        await db.execute(select(SystemSetting).where(SystemSetting.key == USER_SESSION_REVOKED_AT_KEY))
    ).scalar_one()
    stored = json.loads(row.value)
    assert stored[str(target.id)] == body["revoked_at"]

    strategy = get_jwt_strategy()
    mgr = _manager(db)
    # Target's old password & SSO tokens are rejected; fresh tokens are accepted.
    assert await strategy.read_token(old_pw, mgr) is None
    assert await strategy.read_token(old_sso, mgr) is None
    assert (await strategy.read_token(fresh_pw, mgr)).id == target.id
    assert (await strategy.read_token(fresh_sso, mgr)).id == target.id
    # Other users are unaffected.
    assert (await strategy.read_token(admin_tok, mgr)).id == admin.id


@pytest.mark.asyncio
async def test_revoke_all_sessions_globally(db: AsyncSession):
    from llm_gateway.auth.users import GLOBAL_SESSION_REVOKED_AT_KEY

    admin = await _make_user(db, "gadmin@acme.test", role=Role.ADMIN, superuser=True)
    member = await _make_user(db, "gmember@acme.test", role=Role.VIEWER)

    app = FastAPI()
    app.include_router(users_router)
    app.dependency_overrides[get_session] = lambda: db
    app.dependency_overrides[require_admin] = lambda: admin

    now = int(time.time())
    old_admin = _forge_token(admin.id, iat=now - 30, auth_method="password")
    old_member_sso = _forge_token(member.id, iat=now - 30, auth_method="sso")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/admin/users/revoke-all-sessions")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "all_sessions_revoked"
        assert body["revoked_at"] >= now

    row = (
        await db.execute(select(SystemSetting).where(SystemSetting.key == GLOBAL_SESSION_REVOKED_AT_KEY))
    ).scalar_one()
    assert row.value == str(body["revoked_at"])

    strategy = get_jwt_strategy()
    mgr = _manager(db)
    assert await strategy.read_token(old_admin, mgr) is None
    assert await strategy.read_token(old_member_sso, mgr) is None

    fresh = await get_jwt_strategy().write_token(admin)
    assert (await strategy.read_token(fresh, mgr)).id == admin.id
