"""Admin API for the MCP gateway: servers, their tools, and tool permissions.

``/admin/mcp-servers``      CRUD (manager+), ``/test``, ``/refresh-tools``,
                            ``/tools`` list and ``PATCH /tools/{name}``
                            (enable/disable, approve a changed definition)
``/admin/mcp-servers/quota``  license quota and usage for the UI banner
``/admin/mcp-permissions``  per-key / per-project tool allow/deny rules

Secrets are write-only: responses carry ``has_secret`` and a masked value,
and a masked value echoed back on update means "unchanged" (same contract as
``routers/backends.py``).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..database import get_session
from ..mcp import registry
from ..mcp.client import UpstreamError, get_upstream_client
from ..mcp.governance import EFFECTS, SUBJECT_KEY, SUBJECT_OWNER, invalidate_rules_cache
from ..mcp.models import McpServer, McpTool, McpToolPermission
from ..mcp.quota import check_mcp_server_quota, mcp_server_limit
from ..mcp.ssrf import SSRFError, effective_allow_private, private_upstreams_enabled, validate_url
from ..mcp.upstream_auth import (
    AUTH_MODES_LATER,
    AUTH_MODES_M1,
    UpstreamAuthError,
    decrypt_secrets,
    encrypt_secrets,
    validate_header_name,
    validate_header_value,
)
from ..models import APIKey, Owner
from ..services.secret_crypto import is_masked, mask_secret
from .admin import require_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/mcp-servers", tags=["admin-mcp"])
permissions_router = APIRouter(prefix="/admin/mcp-permissions", tags=["admin-mcp"])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _who(user) -> str:
    return getattr(user, "email", None) or str(getattr(user, "id", "admin"))


def _audit(user, event: str, resource: str, **meta: Any) -> None:
    try:
        from ..audit import get_audit_logger

        get_audit_logger().log(event, user, resource, "allow", metadata={"by": _who(user), **meta})
    except Exception:  # pragma: no cover
        logger.debug("mcp admin audit failed", exc_info=True)


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #
class ServerIn(BaseModel):
    slug: str = Field(min_length=1, max_length=32)
    name: Optional[str] = Field(default=None, max_length=128)
    description: Optional[str] = Field(default=None, max_length=1024)
    url: str = Field(min_length=1, max_length=2048)
    enabled: bool = True
    auth_mode: str = "none"
    header_name: Optional[str] = None
    secret: Optional[str] = None
    allow_private: bool = False
    default_effect: Literal["allow", "deny"] = "deny"
    timeout_s: float = Field(default=30.0, ge=1, le=300)
    max_response_bytes: int = Field(default=4 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    refresh: bool = True


class ServerPatch(BaseModel):
    name: Optional[str] = Field(default=None, max_length=128)
    description: Optional[str] = Field(default=None, max_length=1024)
    url: Optional[str] = Field(default=None, max_length=2048)
    enabled: Optional[bool] = None
    auth_mode: Optional[str] = None
    header_name: Optional[str] = None
    secret: Optional[str] = None
    allow_private: Optional[bool] = None
    default_effect: Optional[Literal["allow", "deny"]] = None
    timeout_s: Optional[float] = Field(default=None, ge=1, le=300)
    max_response_bytes: Optional[int] = Field(default=None, ge=1024, le=64 * 1024 * 1024)


class ToolPatch(BaseModel):
    enabled: Optional[bool] = None
    approve: Optional[bool] = None


class PermissionIn(BaseModel):
    subject_type: Literal["key", "owner"]
    # owner: the owner/project id. key: the key's display prefix (sk-gateway-xxxx...).
    subject: str = Field(min_length=1, max_length=128)
    server: Optional[str] = Field(default=None, description="Server slug; omit for every server")
    tool: str = Field(default="*", min_length=1, max_length=128)
    effect: Literal["allow", "deny"] = "allow"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _server_out(s: McpServer, *, active: Optional[bool] = None, tool_counts: Optional[dict] = None) -> dict:
    secret = decrypt_secrets(s.secrets_enc).get("value") if s.secrets_enc else None
    return {
        "id": s.id,
        "slug": s.slug,
        "name": s.name,
        "description": s.description,
        "url": s.url,
        "enabled": s.enabled,
        "active": active,
        "transport": s.transport,
        "auth_mode": s.auth_mode,
        "header_name": (s.auth_config or {}).get("header_name"),
        "has_secret": bool(secret),
        "secret": mask_secret(secret) if secret else None,
        "allow_private": s.allow_private,
        "private_upstreams_enabled": private_upstreams_enabled(),
        "default_effect": s.default_effect,
        "timeout_s": s.timeout_s,
        "max_response_bytes": s.max_response_bytes,
        "protocol_era": s.protocol_era,
        "protocol_version": s.protocol_version,
        "server_info": s.server_info or {},
        "status": s.status,
        "last_error": s.last_error,
        "last_checked_at": s.last_checked_at.isoformat() if s.last_checked_at else None,
        "tools_refreshed_at": s.tools_refreshed_at.isoformat() if s.tools_refreshed_at else None,
        "tool_counts": tool_counts or {},
        "endpoint": f"/mcp/{s.slug}",
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


def _tool_out(t: McpTool) -> dict:
    return {
        "name": t.name,
        "title": t.title,
        "description": t.description,
        "state": registry.tool_state(t),
        "enabled": t.enabled,
        "definition": t.definition,
        "approved_definition": t.approved_definition,
        "def_hash": t.def_hash,
        "approved_hash": t.approved_hash,
        "approved_by": t.approved_by,
        "approved_at": t.approved_at.isoformat() if t.approved_at else None,
        "first_seen": t.first_seen.isoformat() if t.first_seen else None,
        "last_seen": t.last_seen.isoformat() if t.last_seen else None,
        "removed_at": t.removed_at.isoformat() if t.removed_at else None,
    }


def _check_url(url: str, allow_private_flag: bool) -> str:
    url = url.strip()
    try:
        validate_url(url, allow_private=effective_allow_private(allow_private_flag))
    except SSRFError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return url


def _apply_auth(server: McpServer, mode: Optional[str], header_name: Optional[str], secret: Optional[str]) -> None:
    if mode is not None:
        mode = mode.strip().lower()
        if mode in AUTH_MODES_LATER:
            raise HTTPException(status_code=422, detail=f"Auth mode '{mode}' arrives in a later MCP gateway beta")
        if mode not in AUTH_MODES_M1:
            raise HTTPException(status_code=422, detail=f"Unknown auth mode '{mode}'")
        server.auth_mode = mode
    if server.auth_mode == "none":
        server.auth_config = {}
        server.secrets_enc = None
        return
    try:
        if header_name is not None or not (server.auth_config or {}).get("header_name"):
            server.auth_config = {"header_name": validate_header_name(header_name or "Authorization")}
        if secret is not None and str(secret).strip() and not is_masked(str(secret)):
            server.secrets_enc = encrypt_secrets({"value": validate_header_value(str(secret).strip())})
    except UpstreamAuthError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not server.secrets_enc:
        raise HTTPException(status_code=422, detail="Static auth needs a header value (the credential)")


async def _get_or_404(session: AsyncSession, slug: str) -> McpServer:
    server = await registry.get_server(session, slug)
    if server is None:
        raise HTTPException(status_code=404, detail=f"MCP server '{slug}' not found")
    return server


async def _tool_counts(session: AsyncSession, server_id: int) -> dict:
    counts: dict[str, int] = {}
    for t in await registry.list_tools(session, server_id):
        st = registry.tool_state(t)
        counts[st] = counts.get(st, 0) + 1
    return counts


# --------------------------------------------------------------------------- #
# Servers
# --------------------------------------------------------------------------- #
@router.get("/quota")
async def mcp_quota(session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> dict:
    from ..licensing.client import get_licencia_client

    servers = await registry.list_servers(session)
    active = await registry.active_server_ids(session, servers)
    return {
        "limit": mcp_server_limit(),
        "count": len(servers),
        "active": len(active),
        "tier": get_licencia_client().state.tier.value,
    }


@router.get("")
async def list_mcp_servers(session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> list[dict]:
    servers = await registry.list_servers(session)
    active = await registry.active_server_ids(session, servers)
    return [_server_out(s, active=s.id in active, tool_counts=await _tool_counts(session, s.id)) for s in servers]


@router.post("", status_code=201)
async def create_mcp_server(body: ServerIn, session: AsyncSession = Depends(get_session),
                            user=Depends(require_manager)) -> dict:
    slug = body.slug.strip().lower()
    if not registry.valid_slug(slug):
        raise HTTPException(
            status_code=422,
            detail="Slug: 1-32 lowercase letters, digits and single hyphens, starting and ending with a letter or digit",
        )
    check_mcp_server_quota(await registry.count_servers(session))
    if await registry.get_server(session, slug) is not None:
        raise HTTPException(status_code=409, detail=f"MCP server '{slug}' already exists")
    server = McpServer(
        slug=slug,
        name=(body.name or slug).strip() or slug,
        description=body.description,
        url=_check_url(body.url, body.allow_private),
        enabled=body.enabled,
        allow_private=body.allow_private,
        default_effect=body.default_effect,
        timeout_s=body.timeout_s,
        max_response_bytes=body.max_response_bytes,
        auth_mode="none",
        auth_config={},
        server_info={},
        capabilities={},
        created_by=_who(user),
    )
    _apply_auth(server, body.auth_mode, body.header_name, body.secret)
    session.add(server)
    await session.commit()
    await session.refresh(server)
    _audit(user, "mcp.server.created", f"mcp:{slug}", url=server.url, auth_mode=server.auth_mode)
    refresh_error = None
    if body.refresh and server.enabled:
        try:
            await registry.refresh_server(session, server)
        except UpstreamError as exc:
            refresh_error = str(exc)
        await session.refresh(server)
    out = _server_out(server, active=await registry.is_active(session, server),
                      tool_counts=await _tool_counts(session, server.id))
    out["refresh_error"] = refresh_error
    return out


@router.get("/{slug}")
async def get_mcp_server(slug: str, session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> dict:
    server = await _get_or_404(session, slug)
    return _server_out(server, active=await registry.is_active(session, server),
                       tool_counts=await _tool_counts(session, server.id))


@router.patch("/{slug}")
async def update_mcp_server(slug: str, body: ServerPatch, session: AsyncSession = Depends(get_session),
                            user=Depends(require_manager)) -> dict:
    server = await _get_or_404(session, slug)
    data = body.model_dump(exclude_unset=True)
    for field in ("name", "description", "enabled", "default_effect", "timeout_s", "max_response_bytes", "allow_private"):
        if field in data and data[field] is not None:
            setattr(server, field, data[field])
    if "url" in data and data["url"]:
        server.url = data["url"]
    # Re-vet the URL whenever it or the private flag changed.
    server.url = _check_url(server.url, server.allow_private)
    if any(k in data for k in ("auth_mode", "header_name", "secret")):
        _apply_auth(server, data.get("auth_mode"), data.get("header_name"), data.get("secret"))
    server.updated_at = _utcnow()
    session.add(server)
    await session.commit()
    await session.refresh(server)
    get_upstream_client().forget(server.id)
    registry.invalidate_tools_cache()
    _audit(user, "mcp.server.updated", f"mcp:{slug}", fields=sorted(data))
    return _server_out(server, active=await registry.is_active(session, server),
                       tool_counts=await _tool_counts(session, server.id))


@router.delete("/{slug}", status_code=204)
async def delete_mcp_server(slug: str, session: AsyncSession = Depends(get_session), user=Depends(require_manager)):
    server = await _get_or_404(session, slug)
    server_id = server.id
    # Explicit child deletes: SQLite test databases do not enforce ON DELETE CASCADE.
    for model in (McpTool, McpToolPermission):
        rows = (await session.execute(select(model).where(model.server_id == server_id))).scalars().all()
        for r in rows:
            await session.delete(r)
    await session.delete(server)
    await session.commit()
    get_upstream_client().forget(server_id)
    registry.invalidate_tools_cache()
    invalidate_rules_cache()
    _audit(user, "mcp.server.deleted", f"mcp:{slug}")
    return None


@router.post("/{slug}/test")
async def test_mcp_server(slug: str, session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> dict:
    server = await _get_or_404(session, slug)
    client = get_upstream_client()
    client.forget(server.id)
    started = time.perf_counter()
    try:
        info = await client.discover(server)
    except UpstreamError as exc:
        server.status, server.last_error, server.last_checked_at = "error", str(exc)[:512], _utcnow()
        session.add(server)
        await session.commit()
        return {"ok": False, "error": str(exc), "latency_ms": round((time.perf_counter() - started) * 1000, 1)}
    server.status, server.last_error, server.last_checked_at = "ok", None, _utcnow()
    server.protocol_era, server.protocol_version = info.get("era"), info.get("version")
    server.server_info = info.get("server_info") or {}
    server.capabilities = info.get("capabilities") or {}
    session.add(server)
    await session.commit()
    return {
        "ok": True,
        "era": info.get("era"),
        "version": info.get("version"),
        "server_info": info.get("server_info") or {},
        "capabilities": info.get("capabilities") or {},
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
    }


@router.post("/{slug}/refresh-tools")
async def refresh_mcp_tools(slug: str, session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> dict:
    server = await _get_or_404(session, slug)
    try:
        res = await registry.refresh_server(session, server)
    except UpstreamError as exc:
        raise HTTPException(status_code=502, detail=f"Could not refresh tools: {exc}") from exc
    _audit(user, "mcp.tools.refreshed", f"mcp:{slug}", **res["tools"])
    return {"tools": res["tools"], "era": res["discover"].get("era"), "version": res["discover"].get("version")}


@router.get("/{slug}/tools")
async def list_mcp_tools(slug: str, session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> list[dict]:
    server = await _get_or_404(session, slug)
    return [_tool_out(t) for t in await registry.list_tools(session, server.id)]


@router.patch("/{slug}/tools/{name}")
async def update_mcp_tool(slug: str, name: str, body: ToolPatch, session: AsyncSession = Depends(get_session),
                          user=Depends(require_manager)) -> dict:
    server = await _get_or_404(session, slug)
    tool = (
        await session.execute(select(McpTool).where(McpTool.server_id == server.id, McpTool.name == name))
    ).scalars().first()
    if tool is None:
        raise HTTPException(status_code=404, detail=f"Tool '{name}' not found on '{slug}'")
    if body.enabled is not None:
        tool.enabled = body.enabled
        session.add(tool)
        await session.commit()
        registry.invalidate_tools_cache()
        _audit(user, "mcp.tool.enabled" if body.enabled else "mcp.tool.disabled", f"mcp:{slug}/{name}")
    if body.approve:
        prev = tool.approved_hash
        await registry.approve_tool(session, tool, _who(user))
        _audit(user, "mcp.tool.approved", f"mcp:{slug}/{name}", previous_hash=prev, approved_hash=tool.def_hash)
    await session.refresh(tool)
    return _tool_out(tool)


# --------------------------------------------------------------------------- #
# Permissions
# --------------------------------------------------------------------------- #
async def _perm_out(session: AsyncSession, rows: list[McpToolPermission]) -> list[dict]:
    servers = {s.id: s.slug for s in await registry.list_servers(session)}
    key_hashes = [r.subject_id for r in rows if r.subject_type == SUBJECT_KEY]
    prefixes: dict[str, tuple[str, str]] = {}
    if key_hashes:
        for k in (await session.execute(select(APIKey).where(APIKey.key_hash.in_(key_hashes)))).scalars().all():
            prefixes[k.key_hash] = (k.prefix, k.owner_id)
    out = []
    for r in rows:
        key_info = prefixes.get(r.subject_id) if r.subject_type == SUBJECT_KEY else None
        out.append({
            "id": r.id,
            "subject_type": r.subject_type,
            "subject": key_info[0] if key_info else (r.subject_id if r.subject_type == SUBJECT_OWNER else "(deleted key)"),
            "owner_id": key_info[1] if key_info else (r.subject_id if r.subject_type == SUBJECT_OWNER else None),
            "server": servers.get(r.server_id) if r.server_id is not None else None,
            "tool": r.tool,
            "effect": r.effect,
            "created_by": r.created_by,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return out


@permissions_router.get("")
async def list_mcp_permissions(owner_id: Optional[str] = None, server: Optional[str] = None,
                               session: AsyncSession = Depends(get_session), user=Depends(require_manager)) -> list[dict]:
    rows = list((await session.execute(select(McpToolPermission).order_by(McpToolPermission.id))).scalars().all())
    out = await _perm_out(session, rows)
    if owner_id:
        out = [r for r in out if r["owner_id"] == owner_id]
    if server:
        out = [r for r in out if r["server"] == server or r["server"] is None]
    return out


@permissions_router.post("", status_code=201)
async def create_mcp_permission(body: PermissionIn, session: AsyncSession = Depends(get_session),
                                user=Depends(require_manager)) -> dict:
    if body.effect not in EFFECTS:  # pragma: no cover - Literal already checks
        raise HTTPException(status_code=422, detail="effect must be allow or deny")
    tool = body.tool.strip()
    if tool != "*" and not registry.TOOL_NAME_RE.match(tool.rstrip("*")):
        raise HTTPException(status_code=422, detail="Tool must be '*', a tool name, or a prefix ending in '*'")
    server_id = None
    if body.server:
        server_id = (await _get_or_404(session, body.server)).id
    subject = body.subject.strip()
    if body.subject_type == SUBJECT_OWNER:
        if await session.get(Owner, subject) is None:
            raise HTTPException(status_code=404, detail=f"Project '{subject}' not found")
        subject_id = subject
    else:
        keys = (await session.execute(select(APIKey).where(APIKey.prefix == subject))).scalars().all()
        keys = [k for k in keys if k.is_active]
        if not keys:
            raise HTTPException(status_code=404, detail=f"No active API key with prefix '{subject}'")
        if len(keys) > 1:
            raise HTTPException(status_code=409, detail="Several keys share that prefix; set the rule on the project instead")
        subject_id = keys[0].key_hash
    row = McpToolPermission(subject_type=body.subject_type, subject_id=subject_id, server_id=server_id,
                            tool=tool, effect=body.effect, created_by=_who(user))
    session.add(row)
    await session.commit()
    await session.refresh(row)
    invalidate_rules_cache()
    _audit(user, "mcp.permission.created", f"mcp-permission:{row.id}", subject_type=body.subject_type,
           server=body.server, tool=tool, effect=body.effect)
    return (await _perm_out(session, [row]))[0]


@permissions_router.delete("/{perm_id}", status_code=204)
async def delete_mcp_permission(perm_id: int, session: AsyncSession = Depends(get_session), user=Depends(require_manager)):
    row = await session.get(McpToolPermission, perm_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Permission not found")
    await session.delete(row)
    await session.commit()
    invalidate_rules_cache()
    _audit(user, "mcp.permission.deleted", f"mcp-permission:{perm_id}")
    return None
