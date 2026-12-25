"""Regression tests for POST /admin/projects/{owner_id}/permissions upsert behavior.

Previously, re-granting access to a (owner_id, backend_name) pair that already
existed hit UniqueConstraint('owner_id', 'backend_name', name='uq_owner_backend_perm')
and returned an unhandled 500 Internal Server Error.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.models import LLMBackend, Owner, OwnerPermission, OwnerType
from llm_gateway.routers import owners


def _app(session: AsyncSession) -> FastAPI:
    app = FastAPI()
    app.include_router(owners.router)
    user = SimpleNamespace(
        id="admin-1", email="admin@t.local", role=Role.ADMIN, is_superuser=True
    )
    app.dependency_overrides[current_active_user] = lambda: user

    async def _get_sess():
        yield session

    app.dependency_overrides[get_session] = _get_sess
    return app


@pytest.fixture
async def db_sess():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        s.add(Owner(id="My Testing", name="My Testing", type=OwnerType.PROJECT, user_id="admin-1"))
        s.add(LLMBackend(name="159", backend_type="vllm", base_url="http://10.0.0.1:8000"))
        await s.commit()
        yield s
    await engine.dispose()


async def test_grant_permission_upserts_existing_row(db_sess: AsyncSession):
    app = _app(db_sess)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://g.local") as client:
        with patch("llm_gateway.proxy_helpers.invalidate_owner_permissions") as inv:
            r1 = await client.post(
                "/admin/projects/My%20Testing/permissions",
                json={"backend_name": "159", "allowed_models": ["*"]},
            )
            assert r1.status_code == 200, r1.text
            assert r1.json()["allowed_models"] == ["*"]
            perm_id = r1.json()["id"]

            r2 = await client.post(
                "/admin/projects/My%20Testing/permissions",
                json={"backend_name": "159", "allowed_models": ["llama-3.3-70b", "qwen-2.5-14b"]},
            )
            assert r2.status_code == 200, r2.text
            assert r2.json()["id"] == perm_id
            assert r2.json()["allowed_models"] == ["llama-3.3-70b", "qwen-2.5-14b"]
            assert inv.call_count == 2
            inv.assert_called_with("My Testing")

    rows = (
        await db_sess.execute(
            select(OwnerPermission).where(
                OwnerPermission.owner_id == "My Testing",
                OwnerPermission.backend_name == "159",
            )
        )
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].allowed_models == ["llama-3.3-70b", "qwen-2.5-14b"]


async def test_grant_permission_returns_404_for_missing_backend_or_owner(db_sess: AsyncSession):
    app = _app(db_sess)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://g.local") as client:
        r_backend = await client.post(
            "/admin/projects/My%20Testing/permissions",
            json={"backend_name": "missing", "allowed_models": ["*"]},
        )
        assert r_backend.status_code == 404

        r_owner = await client.post(
            "/admin/projects/does-not-exist/permissions",
            json={"backend_name": "159", "allowed_models": ["*"]},
        )
        assert r_owner.status_code == 404
