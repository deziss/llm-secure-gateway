"""Deleting a backend must remove its dependent rows, not 500 on FKs.

Regression: DELETE /admin/backends/{name} raised ForeignKeyViolation when the
server had ownerpermission (or modelalias) rows, surfacing in the UI as
"Failed to delete backend".
"""
import pytest
from sqlmodel import select

from llm_gateway.models import LLMBackend, OwnerPermission, ModelAlias, Owner, OwnerType

pytestmark = pytest.mark.asyncio

CSRF = {"x-csrf-token": "test-csrf-token"}


async def _make_backend_with_dependents(db_session, name="orphan-backend"):
    db_session.add(Owner(id=f"user:{name}", type=OwnerType.USER, name="Test owner"))
    db_session.add(
        LLMBackend(
            name=name,
            base_url="http://example.invalid:1234/v1",
            backend_type="vllm",
            models=["tiny"],
        )
    )
    await db_session.flush()
    db_session.add(
        OwnerPermission(owner_id=f"user:{name}", backend_name=name, allowed_models=["*"])
    )
    db_session.add(
        ModelAlias(alias=f"{name}-alias", backend_name=name, model_name="tiny")
    )
    await db_session.commit()


async def test_delete_backend_removes_permissions_and_aliases(client, db_session):
    await _make_backend_with_dependents(db_session)

    res = await client.delete("/admin/backends/orphan-backend", headers=CSRF)
    assert res.status_code == 200, res.text

    remaining_perms = (
        await db_session.execute(
            select(OwnerPermission).where(OwnerPermission.backend_name == "orphan-backend")
        )
    ).scalars().all()
    remaining_aliases = (
        await db_session.execute(
            select(ModelAlias).where(ModelAlias.backend_name == "orphan-backend")
        )
    ).scalars().all()
    assert remaining_perms == []
    assert remaining_aliases == []


async def test_delete_unknown_backend_is_404(client):
    res = await client.delete("/admin/backends/no-such-backend", headers=CSRF)
    assert res.status_code == 404
