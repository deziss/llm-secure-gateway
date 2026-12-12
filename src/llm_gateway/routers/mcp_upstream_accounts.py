"""Per-user upstream accounts for ``oauth_user`` MCP servers (2.6.0 M4).

``POST /auth/mcp/upstream/{slug}/connect``   signed-in user + CSRF: start the upstream
                                             authorization; returns ``authorize_url``
``GET  /auth/mcp/upstream/callback``         the upstream AS redirects back here
``GET  /admin/mcp/me/upstream-accounts``     any signed-in user: oauth_user servers and
                                             whether they are connected
``DELETE /admin/mcp/me/upstream-accounts/{slug}``  disconnect (delete the stored tokens)

Confused-deputy protection: the flow starts only from the gateway's own UI
with the login session and a CSRF token. An MCP client (or any web page) can
link the user to the Connected apps page, never start an authorization on the
user's behalf. The ``state`` is single use and bound to the user and server
that started it, so a callback URL from someone else's flow is refused.
"""

from __future__ import annotations

import hmac
import logging
from typing import Any, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.users import current_active_user
from ..database import get_session
from ..mcp import registry
from ..mcp import tokens as tk
from ..mcp import upstream_oauth as uo
from ..mcp.models import McpServer, McpUpstreamToken

logger = logging.getLogger(__name__)

auth_router = APIRouter(prefix="/auth/mcp/upstream", tags=["mcp-upstream"])
me_router = APIRouter(prefix="/admin/mcp/me", tags=["mcp-upstream"])

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _audit(user: Any, event: str, resource: str, decision: str, request: Optional[Request] = None, **meta: Any):
    try:
        from ..audit import get_audit_logger

        get_audit_logger().log(
            event_type=event, user=None, resource=resource, decision=decision,
            metadata={"actor": f"user:{getattr(user, 'id', user)}", **meta},
            ip_address=request.client.host if request is not None and request.client else None,
        )
    except Exception:  # pragma: no cover
        logger.debug("mcp upstream audit failed", exc_info=True)


def _back(slug: Optional[str], status: str, reason: Optional[str] = None) -> RedirectResponse:
    params = {"upstream": slug or "", "status": status}
    if reason:
        params["reason"] = reason
    return RedirectResponse("/connected-apps?" + urlencode(params), status_code=303, headers=_NO_STORE)


async def _oauth_user_server(session: AsyncSession, slug: str) -> McpServer:
    server = await registry.get_server(session, slug) if registry.valid_slug(slug) else None
    if server is None or (server.auth_mode or "") != "oauth_user":
        raise HTTPException(status_code=404, detail="No MCP server with per-user accounts by that name")
    if not server.enabled or not await registry.is_active(session, server):
        raise HTTPException(status_code=409, detail=f"MCP server '{slug}' is disabled")
    return server


@auth_router.post("/{slug}/connect")
async def connect_upstream(slug: str, request: Request, session: AsyncSession = Depends(get_session),
                           user=Depends(current_active_user)) -> JSONResponse:
    if tk.public_url() is None:
        raise HTTPException(status_code=409, detail="Set MCP_PUBLIC_URL to connect upstream accounts")
    # CSRFMiddleware enforces this for cookie sessions; checked again so a Bearer
    # header (which makes the middleware skip) cannot start a flow for someone.
    csrf_cookie = request.cookies.get("csrf_token") or ""
    csrf_header = request.headers.get("x-csrf-token") or ""
    if not csrf_cookie or not hmac.compare_digest(csrf_cookie.encode(), csrf_header.encode()):
        raise HTTPException(status_code=403, detail="CSRF token missing or invalid")
    server = await _oauth_user_server(session, slug)
    try:
        url = await uo.start_connect(session, server, user)
    except uo.UpstreamOAuthError as exc:
        _audit(user, "mcp.upstream.connect", f"mcp:{slug}", "error", request, error=str(exc)[:200])
        raise HTTPException(status_code=502, detail=f"Could not start the connection: {exc}") from exc
    _audit(user, "mcp.upstream.connect", f"mcp:{slug}", "allow", request)
    return JSONResponse({"authorize_url": url}, headers=_NO_STORE)


@auth_router.get("/callback")
async def upstream_callback(request: Request, session: AsyncSession = Depends(get_session),
                            user=Depends(current_active_user)):
    q = request.query_params
    for name in ("state", "code", "iss", "error"):
        if len(q.getlist(name)) > 1:
            return _back(None, "error", "invalid")
    state = q.get("state") or ""
    status, payload = await tk.consume_transient(session, uo.KIND_UPSTREAM_STATE, state)
    if status != "ok" or payload is None:
        return _back(None, "error", "expired")
    slug = payload.get("slug")
    # The state belongs to whoever started the flow: a link from another user's flow is refused.
    if payload.get("user_id") != str(user.id):
        _audit(user, "mcp.upstream.callback", f"mcp:{slug}", "deny", request, reason="state bound to another user")
        return _back(slug, "error", "mismatch")
    if q.get("error"):
        return _back(slug, "error", "denied" if q.get("error") == "access_denied" else "failed")
    code = q.get("code")
    if not code or len(code) > 4096:
        return _back(slug, "error", "failed")
    server = await session.get(McpServer, payload.get("server_id"))
    if server is None or server.auth_mode != "oauth_user" or server.slug != slug:
        return _back(slug, "error", "failed")
    try:
        await uo.finish_connect(session, server, payload, code=code, iss=q.get("iss"))
    except uo.UpstreamOAuthError as exc:
        _audit(user, "mcp.upstream.callback", f"mcp:{slug}", "error", request, error=str(exc)[:200])
        reason = "issuer" if "issuer" in str(exc) or "iss " in str(exc) else "failed"
        return _back(slug, "error", reason)
    _audit(user, "mcp.upstream.connected", f"mcp:{slug}", "allow", request)
    return _back(slug, "connected")


@me_router.get("/upstream-accounts")
async def my_upstream_accounts(session: AsyncSession = Depends(get_session),
                               user=Depends(current_active_user)) -> list[dict]:
    servers = [s for s in await registry.list_servers(session) if s.auth_mode == "oauth_user"]
    active = await registry.active_server_ids(session, servers)
    rows = {r.server_id: r for r in (await session.execute(
        select(McpUpstreamToken).where(McpUpstreamToken.subject == str(user.id))
    )).scalars().all()}
    out = []
    for s in servers:
        row = rows.get(s.id)
        meta = (row.token_meta or {}) if row is not None else {}
        out.append({
            "slug": s.slug,
            "name": s.name,
            "description": s.description,
            "available": bool(s.enabled and s.id in active),
            "connected": row is not None,
            "connected_at": meta.get("connected_at"),
            "issuer": meta.get("issuer"),
            "scopes": list(row.scopes or []) if row is not None else [],
            "expires_at": row.expires_at.isoformat() if row is not None and row.expires_at else None,
            "refreshable": bool(row is not None and row.refresh_token_enc),
        })
    return out


@me_router.delete("/upstream-accounts/{slug}", status_code=204)
async def disconnect_upstream_account(slug: str, request: Request, session: AsyncSession = Depends(get_session),
                                      user=Depends(current_active_user)):
    server = await registry.get_server(session, slug) if registry.valid_slug(slug) else None
    if server is None or not await uo.disconnect(session, server.id, str(user.id)):
        raise HTTPException(status_code=404, detail="Not connected")
    _audit(user, "mcp.upstream.disconnected", f"mcp:{slug}", "allow", request)
    return None
