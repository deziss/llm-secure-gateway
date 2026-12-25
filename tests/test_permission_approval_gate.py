"""Tests for the model permission approval gate (request → approve/reject → revoke)."""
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


def _app(session: AsyncSession, *, user_id: str, email: str, role: Role, is_superuser: bool = False) -> FastAPI:
    app = FastAPI()
    app.include_router(owners.router)
    user = SimpleNamespace(id=user_id, email=email, role=role, is_superuser=is_superuser)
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
        s.add(Owner(id="proj-a", name="Project A", type=OwnerType.PROJECT, user_id="user-1"))
        s.add(Owner(id="proj-b", name="Project B", type=OwnerType.PROJECT, user_id="user-2"))
        s.add(LLMBackend(name="159", backend_type="vllm", base_url="http://10.0.0.1:8000"))
        await s.commit()
        yield s
    await engine.dispose()


async def test_request_approve_and_revoke_lifecycle(db_sess: AsyncSession):
    user_app = _app(db_sess, user_id="user-1", email="dev@t.local", role=Role.DEVELOPER)
    admin_app = _app(db_sess, user_id="admin-1", email="admin@t.local", role=Role.ADMIN, is_superuser=True)

    # 1. User requests access with models + comment
    async with AsyncClient(transport=ASGITransport(app=user_app), base_url="http://g.local") as u_client:
        r = await u_client.post(
            "/admin/projects/proj-a/permission-requests",
            json={
                "backend_name": "159",
                "requested_models": ["qwen3-coder-next", "llama-3.3-70b"],
                "comment": "Need coder model for PR review bot",
            },
        )
        assert r.status_code == 200, r.text
        req_data = r.json()
        req_id = req_data["id"]
        assert req_data["status"] == "pending"
        assert req_data["requested_models"] == ["qwen3-coder-next", "llama-3.3-70b"]
        assert req_data["comment"] == "Need coder model for PR review bot"
        assert req_data["requested_by_email"] == "dev@t.local"

        # User cannot list global admin queue or approve their own request
        assert (await u_client.get("/admin/permission-requests")).status_code == 403
        assert (await u_client.post(f"/admin/permission-requests/{req_id}/approve")).status_code == 403
        # User cannot request for another user's project
        r_other = await u_client.post(
            "/admin/projects/proj-b/permission-requests",
            json={"backend_name": "159", "requested_models": ["*"]},
        )
        assert r_other.status_code == 403

    # Permission must NOT exist yet while pending
    perms = (await db_sess.execute(select(OwnerPermission))).scalars().all()
    assert perms == []

    # 2. Admin sees pending request and approves (narrowing models + adding note)
    with patch("llm_gateway.proxy_helpers.invalidate_owner_permissions") as inv:
        async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://g.local") as a_client:
            pending = await a_client.get("/admin/permission-requests?status=pending")
            assert pending.status_code == 200
            assert len(pending.json()) == 1

            r_app = await a_client.post(
                f"/admin/permission-requests/{req_id}/approve",
                json={
                    "allowed_models": ["qwen3-coder-next"],
                    "review_comment": "Approved coder model only",
                },
            )
            assert r_app.status_code == 200, r_app.text
            approved = r_app.json()
            assert approved["status"] == "approved"
            assert approved["requested_models"] == ["qwen3-coder-next"]
            assert approved["review_comment"] == "Approved coder model only"
            assert approved["reviewed_by_email"] == "admin@t.local"
            inv.assert_called_with("proj-a")

            # Cannot re-approve or reject an approved request
            assert (await a_client.post(f"/admin/permission-requests/{req_id}/approve")).status_code == 409
            assert (await a_client.post(f"/admin/permission-requests/{req_id}/reject")).status_code == 409

    perms = (await db_sess.execute(select(OwnerPermission))).scalars().all()
    assert len(perms) == 1
    assert perms[0].owner_id == "proj-a"
    assert perms[0].allowed_models == ["qwen3-coder-next"]

    # 3. Admin revokes the approved request → removes OwnerPermission
    with patch("llm_gateway.proxy_helpers.invalidate_owner_permissions") as inv:
        async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://g.local") as a_client:
            r_rev = await a_client.post(
                f"/admin/permission-requests/{req_id}/revoke",
                json={"review_comment": "Project completed"},
            )
            assert r_rev.status_code == 200, r_rev.text
            revoked = r_rev.json()
            assert revoked["status"] == "revoked"
            assert revoked["review_comment"] == "Project completed"
            inv.assert_called_with("proj-a")

    perms = (await db_sess.execute(select(OwnerPermission))).scalars().all()
    assert perms == []


async def test_reject_pending_request_leaves_no_permission(db_sess: AsyncSession):
    user_app = _app(db_sess, user_id="user-1", email="dev@t.local", role=Role.DEVELOPER)
    admin_app = _app(db_sess, user_id="admin-1", email="admin@t.local", role=Role.ADMIN, is_superuser=True)

    async with AsyncClient(transport=ASGITransport(app=user_app), base_url="http://g.local") as u_client:
        r = await u_client.post(
            "/admin/projects/proj-a/permission-requests",
            json={"backend_name": "159", "requested_models": ["*"], "comment": "Need all"},
        )
        assert r.status_code == 200
        req_id = r.json()["id"]

    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://g.local") as a_client:
        r_rej = await a_client.post(
            f"/admin/permission-requests/{req_id}/reject",
            json={"review_comment": "Please request specific models"},
        )
        assert r_rej.status_code == 200
        assert r_rej.json()["status"] == "rejected"
        # Cannot revoke a rejected request
        assert (await a_client.post(f"/admin/permission-requests/{req_id}/revoke")).status_code == 409

    perms = (await db_sess.execute(select(OwnerPermission))).scalars().all()
    assert perms == []
