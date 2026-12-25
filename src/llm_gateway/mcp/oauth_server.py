"""The gateway as OAuth 2.1 authorization server + resource server for MCP clients (2.6.0 M3).

Endpoints (all 404 unless ``MCP_PUBLIC_URL`` is a valid https URL, or http on
loopback for local development):

=====================================================  =========================================
``GET /.well-known/oauth-protected-resource[/mcp[/s]]`` RFC 9728 protected resource metadata
``GET /.well-known/oauth-authorization-server``         RFC 8414 authorization server metadata
``GET /oauth/authorize``                                authorization request -> consent page
``GET/POST /auth/mcp/consent``                          consent API (login cookie + CSRF)
``POST /oauth/token``                                   authorization_code (PKCE S256) / refresh_token /
                                                        jwt-bearer ID-JAG (M5, with MCP_TRUSTED_ISSUERS)
``POST /oauth/revoke``                                  RFC 7009
``GET /oauth/jwks.json``                                signing keys
``POST /oauth/register``                                RFC 7591, only with MCP_OAUTH_DCR_ENABLED
``GET /oauth/client-metadata.json``                     M4: the gateway's own CIMD, as a client of
                                                        upstream authorization servers (oauth_user)
=====================================================  =========================================

Security decisions (MCP authorization spec, OAuth 2.1, RFC 9700):

* An unknown client, a disabled client or a redirect_uri that is not
  registered gets an error *page*, never a redirect (no open redirector).
  redirect_uri matching is exact, except http loopback URIs match on any port.
* PKCE S256 is mandatory; ``plain`` and a missing challenge are rejected.
* ``resource`` (RFC 8707) must name one of this gateway's MCP endpoints;
  tokens are audience-bound to exactly that endpoint.
* The authorization request is parked in Postgres for 10 minutes under a
  random ``rid``; the consent page needs the normal login session (password or
  SSO), the CSRF double-submit token, and a ``__Host-mcp_consent`` cookie that
  is an HMAC of (rid, client_id, user) set when that user viewed the request.
* ``state`` goes back to the client only after the user decided, together with
  ``iss`` (RFC 9207). Errors before consent redirect without ``state``.
* Codes live 60 s and are consumed atomically; redeeming one twice revokes the
  grant that the first redemption created.
* Clients registered through DCR cannot start an authorization until a manager
  marks them trusted (``MCP_OAUTH_DCR_REQUIRE_APPROVAL``, default on): an
  anonymous registration must not be able to put a phishing redirect URI in
  front of users.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import logging
import re
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.users import current_active_user
from ..database import get_session
from . import clients as cl
from . import ema
from . import tokens as tk
from .auth import OAuthPrincipal, register_token_validator
from .models import McpOAuthClient, McpOAuthConsent, McpOAuthGrant, McpOAuthRefreshToken

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp-oauth"])
consent_router = APIRouter(prefix="/auth/mcp", tags=["mcp-oauth"])

AUTHZ_REQUEST_TTL = 600
AUTH_CODE_TTL = 60
_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_AUTHZ_PARAMS = ("response_type", "client_id", "redirect_uri", "scope", "state", "code_challenge",
                 "code_challenge_method", "resource")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _require_enabled() -> str:
    base = tk.public_url()
    if base is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return base


def _audit(event: str, user: Any, resource: str, decision: str, request: Optional[Request] = None, **meta: Any):
    try:
        from ..audit import get_audit_logger

        get_audit_logger().log(
            event_type=event, user=None, resource=resource, decision=decision, metadata={"actor": user, **meta},
            ip_address=request.client.host if request is not None and request.client else None,
        )
    except Exception:  # pragma: no cover - audit must never break the flow
        logger.debug("mcp oauth audit failed", exc_info=True)


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
def _prm(path: str) -> JSONResponse:
    base = _require_enabled()
    return JSONResponse(
        {
            "resource": base + path,
            "authorization_servers": [base],
            "scopes_supported": list(tk.SUPPORTED_SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": "LLM Secure Gateway MCP" + ("" if path == "/mcp" else f" ({path[5:]})"),
        },
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource_metadata() -> JSONResponse:
    return _prm("/mcp")


@router.get("/.well-known/oauth-protected-resource/mcp/{slug}")
async def protected_resource_metadata_server(slug: str) -> JSONResponse:
    path = tk.mcp_path_for(f"/mcp/{slug}")
    if path is None:
        _require_enabled()
        raise HTTPException(status_code=404, detail="Not Found")
    return _prm(path)


@router.get("/.well-known/oauth-authorization-server")
async def authorization_server_metadata() -> JSONResponse:
    base = _require_enabled()
    auth_methods = [cl.AUTH_NONE, cl.AUTH_BASIC, cl.AUTH_POST]
    doc: dict[str, Any] = {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "jwks_uri": f"{base}/oauth/jwks.json",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"]
        + ([ema.GRANT_JWT_BEARER] if ema.enabled() else []),
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": auth_methods,
        "revocation_endpoint_auth_methods_supported": auth_methods,
        "scopes_supported": list(tk.SUPPORTED_SCOPES),
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }
    if cl.dcr_enabled():
        doc["registration_endpoint"] = f"{base}/oauth/register"
    return JSONResponse(doc, headers={"Cache-Control": "public, max-age=300"})


@router.get("/oauth/client-metadata.json")
async def gateway_client_metadata() -> JSONResponse:
    """The gateway's Client ID Metadata Document toward upstream authorization servers (oauth_user)."""
    _require_enabled()
    from .upstream_oauth import client_metadata_document

    return JSONResponse(client_metadata_document(), headers={"Cache-Control": "public, max-age=3600"})


@router.get("/oauth/jwks.json")
async def jwks_endpoint(session: AsyncSession = Depends(get_session)) -> JSONResponse:
    _require_enabled()
    return JSONResponse(await tk.jwks(session), headers={"Cache-Control": "public, max-age=300"})


# --------------------------------------------------------------------------- #
# Authorization endpoint
# --------------------------------------------------------------------------- #
def _error_page(title: str, message: str, status: int = 400) -> HTMLResponse:
    body = (
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Authorization error</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:36rem;margin:4rem auto;padding:0 1rem;color:#222}"
        "h1{font-size:1.25rem}p{color:#555}</style></head><body>"
        f"<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>"
        "<p>Return to the application and try connecting again. If this keeps happening, ask your "
        "gateway administrator.</p></body></html>"
    )
    return HTMLResponse(body, status_code=status, headers=_NO_STORE)


def _with_params(uri: str, params: dict[str, Optional[str]]) -> str:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _redirect_error(redirect_uri: str, error: str, description: str, state: Optional[str] = None) -> Response:
    return RedirectResponse(
        _with_params(redirect_uri, {"error": error, "error_description": description, "state": state,
                                    "iss": tk.issuer()}),
        status_code=302,
        headers=_NO_STORE,
    )


async def _resource_ok(session: AsyncSession, resource: str) -> bool:
    path = tk.path_for_resource(resource)
    if path is None:
        return False
    if path == "/mcp":
        return True
    from . import registry

    server = await registry.get_server(session, path[len("/mcp/"):])
    return server is not None and bool(server.enabled)


def _parse_scopes(raw: Optional[str]) -> Optional[list[str]]:
    if raw is None or not raw.strip():
        return [tk.SCOPE_TOOLS]
    scopes = list(dict.fromkeys(raw.split()))
    if any(s not in tk.SUPPORTED_SCOPES for s in scopes):
        return None
    return scopes


@router.get("/oauth/authorize")
async def authorize(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    base = _require_enabled()
    q = request.query_params
    for name in _AUTHZ_PARAMS:
        if len(q.getlist(name)) > 1:
            return _error_page("Invalid request", f"The parameter {name} was sent more than once.")

    # 1. Client and redirect_uri: failures here are shown, never redirected.
    try:
        client = await cl.resolve_client(session, q.get("client_id"))
    except cl.ClientError as exc:
        return _error_page("Unknown or invalid client", str(exc))
    if client.row.kind == cl.KIND_DCR and not client.row.trusted and cl.dcr_requires_approval():
        return _error_page("Client not approved yet",
                           "This app registered itself and is waiting for a gateway administrator to approve it.",
                           status=403)
    registered = list(client.row.redirect_uris or [])
    redirect_uri = q.get("redirect_uri")
    if not redirect_uri and len(registered) == 1:
        redirect_uri = registered[0]
    if not redirect_uri or not cl.redirect_uri_matches(registered, redirect_uri):
        return _error_page("Invalid redirect URI", "The redirect_uri is not registered for this client.")

    # 2. Everything else is reported to the client (without state: it is echoed only after consent).
    if "authorization_code" not in (client.row.grant_types or []):
        return _redirect_error(redirect_uri, "unauthorized_client", "client may not use the authorization code grant")
    if q.get("response_type") != "code":
        return _redirect_error(redirect_uri, "unsupported_response_type", "response_type must be code")
    challenge = q.get("code_challenge") or ""
    if q.get("code_challenge_method") != "S256":
        return _redirect_error(redirect_uri, "invalid_request", "PKCE with code_challenge_method=S256 is required")
    if not _CHALLENGE_RE.match(challenge):
        return _redirect_error(redirect_uri, "invalid_request", "code_challenge must be a base64url S256 digest")
    resource = q.get("resource") or f"{base}/mcp"
    if not await _resource_ok(session, resource):
        return _redirect_error(redirect_uri, "invalid_target", "resource is not an MCP endpoint of this gateway")
    scopes = _parse_scopes(q.get("scope"))
    if scopes is None:
        return _redirect_error(redirect_uri, "invalid_scope", "supported scope: " + " ".join(tk.SUPPORTED_SCOPES))
    state = q.get("state")
    if state is not None and len(state) > 1024:
        return _redirect_error(redirect_uri, "invalid_request", "state is too long")

    rid = secrets.token_urlsafe(32)
    await tk.put_transient(session, tk.KIND_AUTHZ_REQUEST, rid, {
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "resource": resource,
        "scopes": scopes,
        "state": state,
    }, AUTHZ_REQUEST_TTL)
    return RedirectResponse(f"/oauth/consent?rid={rid}", status_code=303, headers=_NO_STORE)


# --------------------------------------------------------------------------- #
# Consent API (signed-in user)
# --------------------------------------------------------------------------- #
def consent_cookie_name() -> str:
    base = tk.public_url() or ""
    return "__Host-mcp_consent" if base.startswith("https://") else "mcp_consent"


def _consent_mac(rid: str, client_id: str, user_id: Any) -> str:
    from ..auth.manager import SECRET

    key = hmac.new((SECRET or "").encode(), b"mcp-consent-v1", hashlib.sha256).digest()
    msg = f"{rid}\x1f{client_id}\x1f{user_id}".encode()
    return base64.urlsafe_b64encode(hmac.new(key, msg, hashlib.sha256).digest()).rstrip(b"=").decode()


def _role(user) -> str:
    role = getattr(user, "role", "")
    return str(role.value if hasattr(role, "value") else role).upper()


async def _pickable_projects(session: AsyncSession, user) -> list[dict]:
    from ..models import Owner

    stmt = select(Owner).where(Owner.is_active == True)  # noqa: E712
    if not (getattr(user, "is_superuser", False) or _role(user) in ("ADMIN", "MANAGER")):
        stmt = stmt.where(Owner.user_id == str(user.id))
    rows = (await session.execute(stmt.order_by(Owner.name).limit(500))).scalars().all()
    return [{"id": o.id, "name": o.name} for o in rows]


def _client_view(row: McpOAuthClient, redirect_uri: str) -> dict:
    rc = cl.ResolvedClient(row)
    return {
        "client_id": row.client_id,
        "name": rc.display_name,
        "domain": rc.domain,
        "kind": row.kind,
        "trusted": bool(row.trusted),
        "client_uri": (row.client_metadata or {}).get("client_uri"),
        "redirect_uri": redirect_uri,
        "redirect_host": urlsplit(redirect_uri).hostname or urlsplit(redirect_uri).scheme,
    }


@consent_router.get("/consent")
async def consent_details(rid: str, request: Request, session: AsyncSession = Depends(get_session),
                          user=Depends(current_active_user)) -> JSONResponse:
    _require_enabled()
    payload = await tk.peek_transient(session, tk.KIND_AUTHZ_REQUEST, rid)
    if payload is None:
        raise HTTPException(status_code=404, detail="This authorization request expired or was already used.")
    row = await session.get(McpOAuthClient, payload["client_id"])
    if row is None or row.disabled:
        raise HTTPException(status_code=400, detail="This client is disabled.")
    prior = (await session.execute(
        select(McpOAuthConsent).where(McpOAuthConsent.user_id == user.id,
                                      McpOAuthConsent.client_id == row.client_id,
                                      McpOAuthConsent.resource == payload["resource"],
                                      McpOAuthConsent.revoked_at.is_(None))
    )).scalars().first()
    resource = payload["resource"]
    body = {
        "client": _client_view(row, payload["redirect_uri"]),
        "scopes": payload["scopes"],
        "resource": resource,
        "resource_path": tk.path_for_resource(resource),
        "projects": await _pickable_projects(session, user),
        "previously_approved": prior is not None,
        "user": {"email": user.email},
    }
    resp = JSONResponse(body, headers=_NO_STORE)
    secure = consent_cookie_name().startswith("__Host-")
    resp.set_cookie(consent_cookie_name(), _consent_mac(rid, row.client_id, user.id), max_age=AUTHZ_REQUEST_TTL,
                     path="/", httponly=True, samesite="strict", secure=secure)
    return resp


class ConsentDecision(BaseModel):
    rid: str = Field(max_length=256)
    decision: str = Field(pattern="^(approve|deny)$")
    owner_id: Optional[str] = Field(default=None, max_length=128)


@consent_router.post("/consent")
async def consent_decide(body: ConsentDecision, request: Request, session: AsyncSession = Depends(get_session),
                         user=Depends(current_active_user)) -> JSONResponse:
    _require_enabled()
    # CSRFMiddleware already enforces this for cookie sessions; checked again so a
    # stray Bearer header (which makes the middleware skip) cannot bypass it here.
    csrf_cookie = request.cookies.get("csrf_token") or ""
    csrf_header = request.headers.get("x-csrf-token") or ""
    if not csrf_cookie or not hmac.compare_digest(csrf_cookie.encode(), csrf_header.encode()):
        raise HTTPException(status_code=403, detail="CSRF token missing or invalid")

    payload = await tk.peek_transient(session, tk.KIND_AUTHZ_REQUEST, body.rid)
    if payload is None:
        raise HTTPException(status_code=404, detail="This authorization request expired or was already used.")
    presented = request.cookies.get(consent_cookie_name()) or ""
    expected = _consent_mac(body.rid, payload["client_id"], user.id)
    if not hmac.compare_digest(presented.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Open the consent page again: this approval is not bound to it.")

    owner_id = None
    if body.decision == "approve":
        allowed = {p["id"] for p in await _pickable_projects(session, user)}
        if not body.owner_id or body.owner_id not in allowed:
            raise HTTPException(status_code=400, detail="Pick a project you belong to.")
        owner_id = body.owner_id

    status, payload = await tk.consume_transient(session, tk.KIND_AUTHZ_REQUEST, body.rid)
    if status != "ok" or payload is None:
        raise HTTPException(status_code=404, detail="This authorization request expired or was already used.")
    row = await session.get(McpOAuthClient, payload["client_id"])
    if row is None or row.disabled:
        raise HTTPException(status_code=400, detail="This client is disabled.")

    redirect_uri = payload["redirect_uri"]
    if body.decision == "deny":
        target = _with_params(redirect_uri, {"error": "access_denied", "error_description": "The user denied access",
                                             "state": payload.get("state"), "iss": tk.issuer()})
        _audit("mcp.oauth.consent", f"user:{user.id}", f"mcp-client:{row.client_id}", "deny", request)
    else:
        gid = tk.new_grant_id()
        code = secrets.token_urlsafe(32)
        await tk.put_transient(session, tk.KIND_AUTH_CODE, code, {
            "client_id": row.client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": payload["code_challenge"],
            "resource": payload["resource"],
            "scopes": payload["scopes"],
            "user_id": str(user.id),
            "owner_id": owner_id,
            "gid": gid,
        }, AUTH_CODE_TTL)
        consent = (await session.execute(
            select(McpOAuthConsent).where(McpOAuthConsent.user_id == user.id,
                                          McpOAuthConsent.client_id == row.client_id,
                                          McpOAuthConsent.resource == payload["resource"])
        )).scalars().first()
        now = _utcnow()
        if consent is None:
            consent = McpOAuthConsent(user_id=user.id, client_id=row.client_id, resource=payload["resource"],
                                      scopes=payload["scopes"], created_at=now)
        consent.scopes = payload["scopes"]
        consent.updated_at = now
        consent.revoked_at = None
        from sqlalchemy.exc import IntegrityError

        session.add(consent)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            consent = (await session.execute(
                select(McpOAuthConsent).where(McpOAuthConsent.user_id == user.id,
                                              McpOAuthConsent.client_id == row.client_id,
                                              McpOAuthConsent.resource == payload["resource"])
            )).scalars().first()
            if consent is None:
                raise
            consent.scopes = payload["scopes"]
            consent.updated_at = now
            consent.revoked_at = None
            session.add(consent)
            await session.commit()
        target = _with_params(redirect_uri, {"code": code, "state": payload.get("state"), "iss": tk.issuer()})
        _audit("mcp.oauth.consent", f"user:{user.id}", f"mcp-client:{row.client_id}", "allow", request,
               owner_id=owner_id, mcp_resource=payload["resource"])
    resp = JSONResponse({"redirect_to": target}, headers=_NO_STORE)
    resp.delete_cookie(consent_cookie_name(), path="/", secure=consent_cookie_name().startswith("__Host-"),
                       httponly=True, samesite="strict")
    return resp


# --------------------------------------------------------------------------- #
# Token endpoint
# --------------------------------------------------------------------------- #
def _token_error(error: str, description: str, status: int = 400, basic: bool = False) -> JSONResponse:
    headers = dict(_NO_STORE)
    if status == 401 and basic:
        headers["WWW-Authenticate"] = 'Basic realm="mcp-oauth"'
    return JSONResponse({"error": error, "error_description": description}, status_code=status, headers=headers)


class _ClientAuthError(Exception):
    def __init__(self, basic: bool):
        self.basic = basic


async def _form(request: Request) -> Optional[dict[str, str]]:
    ctype = request.headers.get("content-type", "")
    if not ctype.startswith("application/x-www-form-urlencoded"):
        return None
    form = await request.form()
    out: dict[str, str] = {}
    for key in set(form.keys()):
        values = form.getlist(key)
        if len(values) != 1 or not isinstance(values[0], str):
            return None
        out[key] = values[0]
    return out


async def _authenticate_client(session: AsyncSession, request: Request, form: dict) -> McpOAuthClient:
    basic = False
    client_id = form.get("client_id")
    secret = form.get("client_secret")
    auth = request.headers.get("authorization") or ""
    if auth[:6].lower() == "basic ":
        basic = True
        try:
            decoded = base64.b64decode(auth[6:].strip(), validate=True).decode("utf-8")
            b_id, b_secret = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            raise _ClientAuthError(basic)
        b_id, b_secret = unquote(b_id), unquote(b_secret)
        if (client_id and client_id != b_id) or secret:
            raise _ClientAuthError(basic)
        client_id, secret = b_id, b_secret
    if not client_id or len(client_id) > 2048:
        raise _ClientAuthError(basic)
    row = await session.get(McpOAuthClient, client_id)
    if row is None or row.disabled:
        raise _ClientAuthError(basic)
    if row.token_endpoint_auth_method != cl.AUTH_NONE:
        if not cl.check_client_secret(row, secret):
            raise _ClientAuthError(basic)
    return row


def _pkce_ok(verifier: Optional[str], challenge: str) -> bool:
    if not verifier or not _VERIFIER_RE.match(verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge or "")


async def _token_response(session: AsyncSession, grant: McpOAuthGrant, refresh: Optional[str]) -> JSONResponse:
    access, ttl = await tk.mint_access_token(
        session, resource=grant.resource, user_id=grant.user_id, client_id=grant.client_id,
        scopes=list(grant.scopes or []), owner_id=grant.owner_id, gid=grant.id,
    )
    body: dict[str, Any] = {"access_token": access, "token_type": "Bearer", "expires_in": ttl,
                            "scope": " ".join(grant.scopes or [])}
    if refresh:
        body["refresh_token"] = refresh
    return JSONResponse(body, headers=_NO_STORE)


@router.post("/oauth/token")
async def token_endpoint(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    _require_enabled()
    form = await _form(request)
    if form is None:
        return _token_error("invalid_request", "send one of each parameter, form-encoded")
    try:
        client = await _authenticate_client(session, request, form)
    except _ClientAuthError as exc:
        return _token_error("invalid_client", "client authentication failed", 401, exc.basic)
    grant_type = form.get("grant_type")

    if grant_type == "authorization_code":
        status, data = await tk.consume_transient(session, tk.KIND_AUTH_CODE, form.get("code") or "")
        if status == "replayed" and data:
            await tk.revoke_grant(session, data.get("gid", ""), "authorization_code_replay")
            await session.commit()
            _audit("mcp.oauth.code_replay", f"mcp-client:{client.client_id}", f"mcp-grant:{data.get('gid')}",
                   "deny", request)
            return _token_error("invalid_grant", "authorization code is invalid or was already used")
        if status != "ok" or data is None:
            return _token_error("invalid_grant", "authorization code is invalid or expired")
        if data.get("client_id") != client.client_id or data.get("redirect_uri") != form.get("redirect_uri"):
            return _token_error("invalid_grant", "client_id or redirect_uri does not match the authorization")
        if not _pkce_ok(form.get("code_verifier"), data.get("code_challenge", "")):
            return _token_error("invalid_grant", "PKCE verification failed")
        if form.get("resource") and form["resource"] != data.get("resource"):
            return _token_error("invalid_target", "resource does not match the authorization")
        grant = McpOAuthGrant(
            id=data["gid"], user_id=uuid.UUID(data["user_id"]), client_id=client.client_id,
            owner_id=data.get("owner_id"), resource=data["resource"], scopes=list(data.get("scopes") or []),
            grant_type="authorization_code", created_at=_utcnow(), last_used_at=_utcnow(),
        )
        session.add(grant)
        refresh = None
        if "refresh_token" in (client.grant_types or []):
            refresh = tk.issue_refresh_token(session, grant.id)
        await session.commit()
        tk.invalidate_grant(grant.id)
        if not await tk.grant_is_active(session, grant.id):  # user deactivated / client disabled meanwhile
            await tk.revoke_grant(session, grant.id, "inactive")
            await session.commit()
            return _token_error("invalid_grant", "authorization is no longer valid")
        _audit("mcp.oauth.token", f"user:{grant.user_id}", f"mcp-grant:{grant.id}", "allow", request,
               client_id=client.client_id, mcp_resource=grant.resource, owner_id=grant.owner_id)
        return await _token_response(session, grant, refresh)

    if grant_type == "refresh_token":
        if "refresh_token" not in (client.grant_types or []):
            return _token_error("unauthorized_client", "client may not use refresh tokens")
        raw = form.get("refresh_token") or ""
        # Check resource/scope before spending the token, so a bad request does not burn it.
        row = await session.get(McpOAuthRefreshToken, tk.sha256_hex(raw)) if raw and len(raw) <= 256 else None
        prior = await session.get(McpOAuthGrant, row.grant_id) if row is not None else None
        if prior is not None and form.get("resource") and form["resource"] != prior.resource:
            return _token_error("invalid_target", "resource does not match the grant")
        if prior is not None and form.get("scope"):
            wanted = _parse_scopes(form["scope"])
            if wanted is None or not set(wanted) <= set(prior.scopes or []):
                return _token_error("invalid_scope", "scope exceeds the grant")
        try:
            grant, new_refresh = await tk.rotate_refresh_token(session, raw, client.client_id)
        except tk.RefreshError:
            return _token_error("invalid_grant", "refresh token is invalid, expired or revoked")
        return await _token_response(session, grant, new_refresh)

    if grant_type == ema.GRANT_JWT_BEARER and ema.enabled():
        return await _jwt_bearer(session, request, client, form)

    return _token_error("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")


async def _jwt_bearer(session: AsyncSession, request: Request, client: McpOAuthClient, form: dict) -> JSONResponse:
    """Enterprise-Managed Authorization: an ID-JAG from a trusted IdP for this client (no consent screen)."""
    client_id = client.client_id  # read before validation, which may roll the session back
    try:
        claims = await ema.validate_id_jag(session, form.get("assertion") or "", client_id=client_id)
    except ema.EmaError as exc:
        _audit("mcp.oauth.id_jag", f"mcp-client:{client_id}", "mcp-oauth:token", "deny", request,
               reason=exc.description)
        return _token_error(exc.error, exc.description)
    claimed = ema.resource_claim(claims)
    if claimed and form.get("resource") and form["resource"] != claimed:
        return _token_error("invalid_target", "resource does not match the assertion")
    resource = claimed or form.get("resource") or f"{tk.issuer()}/mcp"
    if not await _resource_ok(session, resource):
        return _token_error("invalid_target", "resource is not an MCP endpoint of this gateway")
    scopes = _parse_scopes(form.get("scope") or ema.scope_claim(claims))
    if scopes is None:
        return _token_error("invalid_scope", "supported scope: " + " ".join(tk.SUPPORTED_SCOPES))
    user = await ema.map_user(session, claims)
    if user is None:
        _audit("mcp.oauth.id_jag", f"idp:{claims['iss']}", "mcp-oauth:token", "deny", request,
               reason="no gateway user for this identity")
        return _token_error("invalid_grant", "no active gateway user matches this identity")
    grant = McpOAuthGrant(
        id=tk.new_grant_id(), user_id=user.id, client_id=client_id,
        owner_id=await ema.default_owner(session, user), resource=resource, scopes=scopes,
        grant_type="jwt-bearer", created_at=_utcnow(), last_used_at=_utcnow(),
    )
    session.add(grant)
    await session.commit()
    tk.invalidate_grant(grant.id)
    if not await tk.grant_is_active(session, grant.id):
        await tk.revoke_grant(session, grant.id, "inactive")
        await session.commit()
        return _token_error("invalid_grant", "authorization is no longer valid")
    _audit("mcp.oauth.token", f"user:{user.id}", f"mcp-grant:{grant.id}", "allow", request,
           client_id=client_id, mcp_resource=resource, grant_type="jwt-bearer", idp=claims["iss"])
    # No refresh token: the client asks its IdP for a new ID-JAG instead.
    return await _token_response(session, grant, None)


@router.post("/oauth/revoke")
async def revoke_endpoint(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    _require_enabled()
    form = await _form(request)
    if form is None:
        return _token_error("invalid_request", "send one of each parameter, form-encoded")
    try:
        client = await _authenticate_client(session, request, form)
    except _ClientAuthError as exc:
        return _token_error("invalid_client", "client authentication failed", 401, exc.basic)
    token = form.get("token") or ""
    gid: Optional[str] = None
    if token and len(token) <= 256:
        row = await session.get(McpOAuthRefreshToken, tk.sha256_hex(token))
        if row is not None:
            gid = row.grant_id
    if gid is None and token.count(".") == 2:
        claims = await tk.decode_access_token(session, token, audience=None)
        if claims is not None:
            gid = claims.get("gid")
    if gid:
        grant = await session.get(McpOAuthGrant, gid)
        if grant is not None and grant.client_id == client.client_id:
            await tk.revoke_grant(session, gid, "client_revoked")
            await session.commit()
    # RFC 7009: 200 whether or not the token was valid.
    return Response(status_code=200, headers=_NO_STORE)


# --------------------------------------------------------------------------- #
# Dynamic client registration (off by default)
# --------------------------------------------------------------------------- #
@router.post("/oauth/register", status_code=201)
async def register_client(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    _require_enabled()
    if not cl.dcr_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    ip = request.client.host if request.client else "unknown"
    if not cl.dcr_rate_ok(ip):
        return JSONResponse({"error": "slow_down", "error_description": "too many registrations"}, status_code=429,
                            headers={"Retry-After": "3600"})
    raw = await request.body()
    if len(raw) > 16 * 1024:
        return JSONResponse({"error": "invalid_client_metadata", "error_description": "metadata too large"},
                            status_code=400)
    try:
        import json

        meta = cl.validate_metadata(json.loads(raw or b"{}"))
    except (ValueError, cl.ClientError) as exc:
        return JSONResponse({"error": "invalid_client_metadata", "error_description": str(exc)[:200]},
                            status_code=400)
    row = cl.new_dcr_client(meta)
    session.add(row)
    await session.commit()
    _audit("mcp.oauth.register", f"ip:{ip}", f"mcp-client:{row.client_id}", "allow", request)
    return JSONResponse(
        {"client_id": row.client_id, "client_id_issued_at": int(row.created_at.replace(tzinfo=timezone.utc)
                                                                 .timestamp()),
         "client_name": row.client_name, "redirect_uris": row.redirect_uris, "grant_types": row.grant_types,
         "response_types": ["code"], "token_endpoint_auth_method": cl.AUTH_NONE},
        status_code=201, headers=_NO_STORE,
    )


# --------------------------------------------------------------------------- #
# Resource server: the /mcp token check (installed into mcp/auth.py)
# --------------------------------------------------------------------------- #
async def validate_mcp_token(session: AsyncSession, token: str, request: Request) -> Optional[OAuthPrincipal]:
    resource = tk.resource_for_path(request.url.path)
    if resource is None:
        return None
    claims = await tk.decode_access_token(session, token, audience=resource)
    if claims is None or not await tk.grant_is_active(session, claims["gid"]):
        return None
    scope = claims.get("scope")
    return OAuthPrincipal(
        user_id=str(claims["sub"]),
        client_id=claims["client_id"],
        grant_id=claims["gid"],
        owner_id=claims.get("owner_id") if isinstance(claims.get("owner_id"), str) else None,
        scopes=scope.split() if isinstance(scope, str) else [],
        resource=resource,
    )


register_token_validator(validate_mcp_token)
