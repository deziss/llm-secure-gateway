"""Admin API for the MCP OAuth server (2.6.0 M3).

``/admin/mcp-clients``          manager+: list CIMD / pre-registered / DCR clients,
                                trust or disable them, create pre-registered ones
                                (the secret is shown once), rotate the signing key (admin)
``/admin/mcp-grants``           manager+: every user's connected apps; revoke
``/admin/mcp/me/connections``   any signed-in user: own connected apps; revoke
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.models import User
from ..auth.users import current_active_user
from ..database import get_session
from ..mcp import clients as cl
from ..mcp import tokens as tk
from ..mcp.models import McpOAuthClient, McpOAuthGrant
from .admin import require_admin, require_manager

logger = logging.getLogger(__name__)

clients_router = APIRouter(prefix="/admin/mcp-clients", tags=["admin-mcp-oauth"])
grants_router = APIRouter(prefix="/admin/mcp-grants", tags=["admin-mcp-oauth"])
me_router = APIRouter(prefix="/admin/mcp/me", tags=["admin-mcp-oauth"])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.replace(tzinfo=timezone.utc).isoformat() if dt else None


def _audit(user, event: str, resource: str, **meta: Any) -> None:
    try:
        from ..audit import get_audit_logger

        get_audit_logger().log(event, None, resource, "allow",
                               metadata={"by": getattr(user, "email", None), **meta})
    except Exception:  # pragma: no cover
        logger.debug("mcp oauth admin audit failed", exc_info=True)


def _client_out(row: McpOAuthClient, *, grants: int = 0) -> dict:
    rc = cl.ResolvedClient(row)
    return {
        "client_id": row.client_id,
        "kind": row.kind,
        "name": rc.display_name,
        "domain": rc.domain,
        "redirect_uris": list(row.redirect_uris or []),
        "grant_types": list(row.grant_types or []),
        "token_endpoint_auth_method": row.token_endpoint_auth_method,
        "confidential": row.token_endpoint_auth_method != cl.AUTH_NONE,
        "trusted": bool(row.trusted),
        "disabled": bool(row.disabled),
        "metadata_fetched_at": _iso(row.metadata_fetched_at),
        "created_by": row.created_by,
        "created_at": _iso(row.created_at),
        "active_grants": grants,
    }


async def _grant_counts(session: AsyncSession) -> dict[str, int]:
    rows = (await session.execute(
        select(McpOAuthGrant.client_id).where(McpOAuthGrant.revoked_at.is_(None))
    )).all()
    counts: dict[str, int] = {}
    for (cid,) in rows:
        counts[cid] = counts.get(cid, 0) + 1
    return counts


@clients_router.get("")
async def list_clients(session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> dict:
    rows = (await session.execute(select(McpOAuthClient).order_by(McpOAuthClient.created_at.desc()))).scalars().all()
    counts = await _grant_counts(session)
    return {
        "oauth_enabled": tk.oauth_enabled(),
        "issuer": tk.issuer(),
        "dcr_enabled": cl.dcr_enabled(),
        "clients": [_client_out(r, grants=counts.get(r.client_id, 0)) for r in rows],
    }


class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=256)
    redirect_uris: list[str] = Field(min_length=1, max_length=20)
    confidential: bool = False


@clients_router.post("", status_code=201)
async def create_client(body: ClientIn, session: AsyncSession = Depends(get_session),
                        user=Depends(require_manager)) -> dict:
    try:
        row, secret = cl.new_preregistered(body.name, body.redirect_uris, confidential=body.confidential,
                                           created_by=getattr(user, "email", None))
    except cl.ClientError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    session.add(row)
    await session.commit()
    _audit(user, "mcp.oauth.client.create", f"mcp-client:{row.client_id}", confidential=body.confidential)
    out = _client_out(row)
    out["client_secret"] = secret  # shown once; only its hash is stored
    return out


class ClientPatch(BaseModel):
    trusted: Optional[bool] = None
    disabled: Optional[bool] = None
    name: Optional[str] = Field(default=None, max_length=256)
    redirect_uris: Optional[list[str]] = Field(default=None, min_length=1, max_length=20)


@clients_router.post("/signing-keys/rotate")
async def rotate_key(session: AsyncSession = Depends(get_session), user=Depends(require_admin)) -> dict:
    kid = await tk.rotate_signing_key(session)
    _audit(user, "mcp.oauth.signing_key.rotate", f"mcp-signing-key:{kid}")
    return {"kid": kid}


@clients_router.patch("/{client_id:path}")
async def update_client(client_id: str, body: ClientPatch, session: AsyncSession = Depends(get_session),
                        user=Depends(require_manager)) -> dict:
    row = await session.get(McpOAuthClient, client_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Client not found")
    if body.trusted is not None:
        row.trusted = body.trusted
    if body.disabled is not None:
        row.disabled = body.disabled
    if row.kind == cl.KIND_PREREGISTERED:
        if body.name is not None:
            row.client_name = body.name.strip() or row.client_name
        if body.redirect_uris is not None:
            try:
                row.redirect_uris = [cl.validate_redirect_uri(u) for u in body.redirect_uris]
            except cl.ClientError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
    elif body.name is not None or body.redirect_uris is not None:
        raise HTTPException(status_code=422, detail="Only pre-registered clients can be edited; CIMD/DCR metadata "
                                                    "comes from the client.")
    row.updated_at = _utcnow()
    session.add(row)
    await session.commit()
    tk.invalidate_grant()  # disabling a client must cut its live tokens within the cache window
    _audit(user, "mcp.oauth.client.update", f"mcp-client:{client_id}",
           **{k: v for k, v in body.model_dump(exclude_none=True).items() if k in ("trusted", "disabled")})
    return _client_out(row, grants=(await _grant_counts(session)).get(client_id, 0))


@clients_router.delete("/{client_id:path}", status_code=204)
async def delete_client(client_id: str, session: AsyncSession = Depends(get_session), user=Depends(require_manager)):
    row = await session.get(McpOAuthClient, client_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Client not found")
    grants = (await session.execute(select(McpOAuthGrant.id).where(McpOAuthGrant.client_id == client_id))).all()
    for (gid,) in grants:
        await tk.revoke_grant(session, gid, "client_deleted")
    await session.delete(row)
    await session.commit()
    tk.invalidate_grant()
    _audit(user, "mcp.oauth.client.delete", f"mcp-client:{client_id}")


# --------------------------------------------------------------------------- grants
async def _grants(session: AsyncSession, *, user_id=None, include_revoked: bool = False) -> list[dict]:
    from ..models import Owner

    stmt = (
        select(McpOAuthGrant, User.email, McpOAuthClient, Owner.name)
        .join(User, User.id == McpOAuthGrant.user_id)
        .join(McpOAuthClient, McpOAuthClient.client_id == McpOAuthGrant.client_id)
        .outerjoin(Owner, Owner.id == McpOAuthGrant.owner_id)
        .order_by(McpOAuthGrant.created_at.desc())
        .limit(1000)
    )
    if user_id is not None:
        stmt = stmt.where(McpOAuthGrant.user_id == user_id)
    if not include_revoked:
        stmt = stmt.where(McpOAuthGrant.revoked_at.is_(None))
    out = []
    for grant, email, client, owner_name in (await session.execute(stmt)).all():
        rc = cl.ResolvedClient(client)
        out.append({
            "id": grant.id,
            "user_id": str(grant.user_id),
            "user_email": email,
            "client_id": client.client_id,
            "client_name": rc.display_name,
            "client_domain": rc.domain,
            "client_trusted": bool(client.trusted),
            "owner_id": grant.owner_id,
            "owner_name": owner_name,
            "resource": grant.resource,
            "resource_path": tk.path_for_resource(grant.resource) or grant.resource,
            "scopes": list(grant.scopes or []),
            "created_at": _iso(grant.created_at),
            "last_used_at": _iso(grant.last_used_at),
            "revoked_at": _iso(grant.revoked_at),
            "revoked_reason": grant.revoked_reason,
        })
    return out


@grants_router.get("")
async def list_grants(include_revoked: bool = False, session: AsyncSession = Depends(get_session),
                      user=Depends(require_manager)) -> list[dict]:
    return await _grants(session, include_revoked=include_revoked)


@grants_router.delete("/{gid}", status_code=204)
async def revoke_grant(gid: str, session: AsyncSession = Depends(get_session), user=Depends(require_manager)):
    if await session.get(McpOAuthGrant, gid) is None:
        raise HTTPException(status_code=404, detail="Grant not found")
    await tk.revoke_grant(session, gid, "admin_revoked")
    await session.commit()
    _audit(user, "mcp.oauth.grant.revoke", f"mcp-grant:{gid}")


@me_router.get("/connections")
async def my_connections(session: AsyncSession = Depends(get_session), user=Depends(current_active_user)) -> list[dict]:
    return await _grants(session, user_id=user.id)


@me_router.delete("/connections/{gid}", status_code=204)
async def revoke_my_connection(gid: str, session: AsyncSession = Depends(get_session),
                               user=Depends(current_active_user)):
    grant = await session.get(McpOAuthGrant, gid)
    if grant is None or grant.user_id != user.id:  # someone else's grant looks absent
        raise HTTPException(status_code=404, detail="Connection not found")
    await tk.revoke_grant(session, gid, "user_revoked")
    await session.commit()
    _audit(user, "mcp.oauth.grant.revoke", f"mcp-grant:{gid}", self_service=True)
