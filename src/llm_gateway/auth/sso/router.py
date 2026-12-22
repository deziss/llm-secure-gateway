"""SSO HTTP endpoints.

Browser flow (no session required; capability ``sso`` required, else 404):
  GET  /auth/sso/{id}/login      -> 302 to the IdP with state, nonce and PKCE (S256)
  GET  /auth/sso/{id}/callback   -> validates everything, sets the session cookie,
                                    303 to the relative ``next`` (or /login?sso_error=...)
  POST /auth/sso/end-session     -> clears the session; returns the IdP logout URL
  POST /auth/sso/{id}/end-session   when RP-initiated logout is on

Admin API (admin role + capability ``sso``, else 403):
  /admin/sso-providers           CRUD, ``/{id}/test``, ``/settings``, ``/identities``
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import time
from typing import List, Optional
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ... import config
from ...audit import get_audit_logger
from ...database import get_session
from ...licensing.gate import capability, require_gate
from ...services.secret_crypto import is_masked

# Fixed display marker for a stored client secret: reveals nothing about it,
# and echoing it back on update means "unchanged" (is_masked() is True).
SECRET_MASK = "********"
from ..models import Role, SSOProvider, User, UserIdentity, _utcnow
from . import oidc
from .oidc import ASYMMETRIC_ALGS, TENANT_PLACEHOLDER, OIDCError
from .provisioning import (
    BREAK_GLASS_KEY,
    SSO_ONLY_KEY,
    break_glass_candidates,
    break_glass_emails,
    emergency_password_login,
    enabled_providers,
    provision_user,
    sso_only_active,
    _setting,
    _truthy,
)
from .state import STATE_COOKIE, STATE_COOKIE_PATH, STATE_TTL_SECONDS, LoginState, StateError, safe_next, seal, unseal

logger = logging.getLogger(__name__)

SESSION_HINT_COOKIE = "gw_sso"
# Marks a failed SSO attempt for LoginRateLimitMiddleware (which only sees headers).
FAILURE_HEADER = "x-sso-result"

public_router = APIRouter(prefix="/auth/sso", tags=["auth-sso"])


def _audit(event: str, decision: str, request: Optional[Request], resource: str, **meta) -> None:
    ip = request.client.host if request is not None and request.client else None
    get_audit_logger().log(f"auth.sso.{event}", None, resource, decision, metadata=meta, ip_address=ip)


def public_base_url(request: Request) -> str:
    """Origin used for redirect URIs. A configured value beats the Host header."""
    for var in ("SSO_PUBLIC_BASE_URL", "APP_BASE_URL"):
        val = os.getenv(var, "").strip()
        if val:
            return val.rstrip("/")
    return str(request.base_url).rstrip("/")


def redirect_uri_for(request: Request, provider_id: str) -> str:
    return f"{public_base_url(request)}/auth/sso/{provider_id}/callback"


def _login_error(code: str) -> RedirectResponse:
    resp = RedirectResponse(f"/login?{urlencode({'sso_error': code})}", status_code=303)
    resp.headers[FAILURE_HEADER] = "fail"
    resp.delete_cookie(STATE_COOKIE, path=STATE_COOKIE_PATH)
    return resp


def _secure_cookies() -> bool:
    return not config.ALLOW_INSECURE_HTTP


async def _load_enabled(session: AsyncSession, provider_id: str) -> SSOProvider:
    if not capability("sso"):
        raise HTTPException(status_code=404, detail="Not Found")
    provider = await session.get(SSOProvider, provider_id)
    if provider is None or not provider.enabled:
        raise HTTPException(status_code=404, detail="Unknown or disabled SSO provider")
    return provider


@public_router.get("/{provider_id}/login", include_in_schema=True)
async def sso_login(
    provider_id: str,
    request: Request,
    next: Optional[str] = None,
    remember: bool = False,
    session: AsyncSession = Depends(get_session),
):
    provider = await _load_enabled(session, provider_id)
    try:
        md = await oidc.get_metadata(provider)
    except OIDCError as exc:
        _audit("login_start", "error", request, provider.id, reason=exc.code, detail=exc.detail)
        return _login_error("unavailable")
    st = LoginState.new(provider.id, next, remember)
    params = {
        "response_type": "code",
        "client_id": provider.client_id,
        "redirect_uri": redirect_uri_for(request, provider.id),
        "scope": provider.scopes or "openid email profile",
        "state": st.state,
        "nonce": st.nonce,
        "code_challenge": st.code_challenge,
        "code_challenge_method": "S256",
    }
    sep = "&" if urlsplit(md.authorization_endpoint).query else "?"
    resp = RedirectResponse(md.authorization_endpoint + sep + urlencode(params), status_code=302)
    resp.set_cookie(
        STATE_COOKIE,
        seal(st),
        max_age=STATE_TTL_SECONDS,
        path=STATE_COOKIE_PATH,
        httponly=True,
        secure=_secure_cookies(),
        samesite="lax",  # the IdP's redirect back is a cross-site top-level GET
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@public_router.get("/{provider_id}/callback")
async def sso_callback(
    provider_id: str,
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
):
    provider = await _load_enabled(session, provider_id)
    if error:
        # The IdP's error text is attacker-influenced: log only a bounded code.
        _audit("login", "deny", request, provider.id, reason="idp_error", idp_error=str(error)[:64])
        return _login_error("idp_error")
    try:
        st = unseal(request.cookies.get(STATE_COOKIE))
    except StateError:
        _audit("login", "deny", request, provider.id, reason="state")
        return _login_error("state")
    if (
        st.provider_id != provider.id
        or not state
        or not hmac.compare_digest(state.encode(), st.state.encode())
        or not code
    ):
        _audit("login", "deny", request, provider.id, reason="state")
        return _login_error("state")

    try:
        claims = await oidc.complete_login(
            provider,
            code=code,
            redirect_uri=redirect_uri_for(request, provider.id),
            verifier=st.verifier,
            nonce=st.nonce,
        )
        result = await provision_user(session, provider, claims)
    except OIDCError as exc:
        _audit("login", "deny", request, provider.id, reason=exc.code, detail=exc.detail)
        return _login_error(exc.code)

    user = result.user
    from ..manager import UserManager
    from fastapi_users.db import SQLAlchemyUserDatabase
    from ..users import (
        cookie_transport,
        get_sso_jwt_strategy,
        get_sso_remember_jwt_strategy,
        remember_cookie_transport,
    )

    strategy = get_sso_remember_jwt_strategy() if st.remember else get_sso_jwt_strategy()
    transport = remember_cookie_transport if st.remember else cookie_transport
    token = await strategy.write_token(user)
    login_resp = await transport.get_login_response(token)

    resp = RedirectResponse(safe_next(st.next), status_code=303)
    for raw_name, raw_value in login_resp.raw_headers:
        if raw_name.lower() == b"set-cookie":
            resp.raw_headers.append((raw_name, raw_value))
    resp.delete_cookie(STATE_COOKIE, path=STATE_COOKIE_PATH)
    resp.set_cookie(
        SESSION_HINT_COOKIE,
        provider.id,
        max_age=transport.cookie_max_age,
        path="/",
        httponly=True,
        secure=_secure_cookies(),
        samesite="lax",
    )
    resp.headers["Cache-Control"] = "no-store"

    try:
        manager = UserManager(SQLAlchemyUserDatabase(session, User))
        manager.session = session
        await manager.on_after_login(user, request, resp)
    except Exception:  # last_login bookkeeping must not fail a good login
        logger.warning("SSO on_after_login failed", exc_info=True)

    _audit(
        "login",
        "allow",
        request,
        provider.id,
        email=user.email,
        user_id=str(user.id),
        created=result.created,
        linked=result.linked,
        role=(user.role.value if hasattr(user.role, "value") else str(user.role)),
    )
    if result.created:
        _audit("user_provisioned", "allow", request, provider.id, email=user.email, user_id=str(user.id))
    if result.linked:
        _audit("identity_linked", "allow", request, provider.id, email=user.email, user_id=str(user.id))
    if result.role_changed:
        _audit("role_synced", "allow", request, provider.id, email=user.email, user_id=str(user.id))
    if result.demotion_blocked:
        _audit("role_demotion_blocked", "deny", request, provider.id, email=user.email, reason="last_admin")
    return resp


async def _end_session(request: Request, session: AsyncSession, provider_id: Optional[str]) -> Response:
    from ..users import cookie_transport

    hinted = provider_id or request.cookies.get(SESSION_HINT_COOKIE)
    redirect: Optional[str] = None
    if hinted and capability("sso"):
        provider = await session.get(SSOProvider, hinted)
        if provider is not None and provider.enabled and provider.rp_logout:
            try:
                md = await oidc.get_metadata(provider)
                if md.end_session_endpoint:
                    q = {
                        "client_id": provider.client_id,
                        "post_logout_redirect_uri": f"{public_base_url(request)}/login",
                    }
                    sep = "&" if urlsplit(md.end_session_endpoint).query else "?"
                    redirect = md.end_session_endpoint + sep + urlencode(q)
            except OIDCError:
                redirect = None
    resp = JSONResponse({"redirect": redirect})
    logout = await cookie_transport.get_logout_response()
    for raw_name, raw_value in logout.raw_headers:
        if raw_name.lower() == b"set-cookie":
            resp.raw_headers.append((raw_name, raw_value))
    resp.delete_cookie(SESSION_HINT_COOKIE, path="/")
    if hinted:
        _audit("logout", "allow", request, str(hinted)[:64], rp_logout=bool(redirect))
    return resp


@public_router.post("/end-session")
async def sso_end_session(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    return await _end_session(request, session, None)


@public_router.post("/{provider_id}/end-session")
async def sso_end_session_for(
    provider_id: str, request: Request, session: AsyncSession = Depends(get_session)
) -> Response:
    return await _end_session(request, session, provider_id)


# --------------------------------------------------------------------------- #
# Admin API
# --------------------------------------------------------------------------- #
from ...routers.admin import require_admin  # noqa: E402  (admin imports auth.users)

admin_router = APIRouter(
    prefix="/admin/sso-providers",
    tags=["admin-sso"],
    dependencies=[Depends(require_admin), Depends(require_gate("sso"))],
)

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_ROLE_VALUES = {r.value for r in Role}


def _check_url(value: Optional[str], what: str) -> Optional[str]:
    if value is None or value == "":
        return None
    v = value.strip()
    parts = urlsplit(v.replace(TENANT_PLACEHOLDER, "tenant"))
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ValueError(f"{what} must be a full https:// URL")
    if parts.scheme == "http" and not (
        parts.hostname in ("localhost", "127.0.0.1", "::1") or config.ALLOW_INSECURE_HTTP
    ):
        raise ValueError(f"{what} must use https (http is only allowed for localhost or dev mode)")
    return v


class RoleMapping(BaseModel):
    group: str = Field(min_length=1, max_length=256)
    role: str

    @field_validator("role")
    @classmethod
    def _role(cls, v: str) -> str:
        v = v.upper()
        if v not in _ROLE_VALUES:
            raise ValueError(f"role must be one of {sorted(_ROLE_VALUES)}")
        return v


class ProviderIn(BaseModel):
    label: Optional[str] = Field(default=None, max_length=120)
    enabled: Optional[bool] = None
    issuer: Optional[str] = None
    discovery_url: Optional[str] = None
    client_id: Optional[str] = Field(default=None, max_length=512)
    client_secret: Optional[str] = Field(default=None, max_length=4096)
    scopes: Optional[str] = Field(default=None, max_length=512)
    allowed_algs: Optional[List[str]] = None
    email_claim: Optional[str] = Field(default=None, max_length=128)
    groups_claim: Optional[str] = Field(default=None, max_length=256)
    role_mappings: Optional[List[RoleMapping]] = None
    default_role: Optional[str] = None
    require_group_match: Optional[bool] = None
    auto_provision: Optional[bool] = None
    link_existing: Optional[bool] = None
    trust_email: Optional[bool] = None
    allowed_domains: Optional[List[str]] = None
    allowed_tenants: Optional[List[str]] = None
    rp_logout: Optional[bool] = None

    @field_validator("issuer")
    @classmethod
    def _issuer(cls, v):
        return _check_url(v, "issuer") if v is not None else v

    @field_validator("discovery_url")
    @classmethod
    def _discovery(cls, v):
        return _check_url(v, "discovery_url")

    @field_validator("allowed_algs")
    @classmethod
    def _algs(cls, v):
        if v is None:
            return v
        bad = [a for a in v if a not in ASYMMETRIC_ALGS]
        if bad:
            raise ValueError(f"unsupported algs {bad}; allowed: {sorted(ASYMMETRIC_ALGS)}")
        if not v:
            raise ValueError("at least one alg is required")
        return list(dict.fromkeys(v))

    @field_validator("default_role")
    @classmethod
    def _default_role(cls, v):
        if v is None:
            return v
        v = v.upper()
        if v not in _ROLE_VALUES:
            raise ValueError(f"default_role must be one of {sorted(_ROLE_VALUES)}")
        return v

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, v):
        if v is None:
            return v
        parts = v.split()
        if "openid" not in parts:
            raise ValueError("scopes must include openid")
        return " ".join(dict.fromkeys(parts))

    @field_validator("allowed_domains", "allowed_tenants")
    @classmethod
    def _lists(cls, v):
        if v is None:
            return v
        return [s.strip().lower().lstrip("@") for s in v if s and s.strip()]


class ProviderCreate(ProviderIn):
    id: str
    label: str = Field(min_length=1, max_length=120)
    issuer: str
    client_id: str = Field(min_length=1, max_length=512)

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not _SLUG.match(v):
            raise ValueError("id must be lowercase letters, digits and dashes (max 63)")
        return v


def _provider_out(p: SSOProvider, request: Request) -> dict:
    return {
        "id": p.id,
        "label": p.label,
        "enabled": p.enabled,
        "issuer": p.issuer,
        "discovery_url": p.discovery_url,
        "client_id": p.client_id,
        # Never the secret itself: masked, or empty when none is stored.
        "client_secret": SECRET_MASK if p.client_secret else "",
        "has_client_secret": bool(p.client_secret),
        "scopes": p.scopes,
        "allowed_algs": list(p.allowed_algs or []),
        "email_claim": p.email_claim,
        "groups_claim": p.groups_claim,
        "role_mappings": list(p.role_mappings or []),
        "default_role": p.default_role,
        "require_group_match": p.require_group_match,
        "auto_provision": p.auto_provision,
        "link_existing": p.link_existing,
        "trust_email": p.trust_email,
        "allowed_domains": list(p.allowed_domains or []),
        "allowed_tenants": list(p.allowed_tenants or []),
        "rp_logout": p.rp_logout,
        "redirect_uri": redirect_uri_for(request, p.id),
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


def _apply(p: SSOProvider, body: ProviderIn) -> list[str]:
    data = body.model_dump(exclude_unset=True, exclude={"id"})
    changed: list[str] = []
    if "client_secret" in data:
        secret = data.pop("client_secret")
        if secret is None or is_masked(secret):
            pass  # echoed mask or null: keep what is stored
        else:
            p.client_secret = secret.strip() or None
            changed.append("client_secret")
    if "role_mappings" in data and data["role_mappings"] is not None:
        data["role_mappings"] = [dict(m) for m in data["role_mappings"]]
    for key, value in data.items():
        if value is None and key in ("label", "issuer", "client_id", "scopes", "allowed_algs", "email_claim",
                                     "default_role", "enabled", "require_group_match", "auto_provision",
                                     "link_existing", "trust_email", "rp_logout", "role_mappings",
                                     "allowed_domains", "allowed_tenants"):
            continue
        setattr(p, key, value)
        changed.append(key)
    if TENANT_PLACEHOLDER in (p.issuer or "") and not p.allowed_tenants:
        raise HTTPException(status_code=422, detail="An issuer with {tenantid} needs at least one allowed tenant.")
    if p.auto_provision and not p.allowed_domains and not p.allowed_tenants:
        raise HTTPException(
            status_code=422,
            detail=(
                "Auto-provisioning needs at least one allowed email domain or allowed tenant; "
                "otherwise anyone with an account at this identity provider gets a gateway account."
            ),
        )
    return changed


# Changing any of these points the provider at a different identity namespace:
# a subject that meant user X at the old IdP/app may be someone else at the new one.
_IDENTITY_FIELDS = ("issuer", "discovery_url", "client_id")


async def _reset_identities(session: AsyncSession, provider_id: str) -> int:
    rows = (
        await session.execute(select(UserIdentity).where(UserIdentity.provider_id == provider_id))
    ).scalars().all()
    for ident in rows:
        await session.delete(ident)
    return len(rows)


@admin_router.get("")
async def list_providers(request: Request, session: AsyncSession = Depends(get_session)) -> list:
    rows = await session.execute(select(SSOProvider).order_by(SSOProvider.label))
    return [_provider_out(p, request) for p in rows.scalars().all()]


@admin_router.post("", status_code=201)
async def create_provider(
    body: ProviderCreate, request: Request, session: AsyncSession = Depends(get_session)
) -> dict:
    if await session.get(SSOProvider, body.id) is not None:
        raise HTTPException(status_code=409, detail="A provider with this id already exists")
    p = SSOProvider(id=body.id, label=body.label, issuer=body.issuer, client_id=body.client_id)
    changed = _apply(p, body)
    session.add(p)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="A provider with this id already exists")
    await session.refresh(p)
    oidc.clear_cache(p.id)
    _audit("provider_created", "allow", request, p.id, fields=sorted(set(changed)))
    return _provider_out(p, request)


@admin_router.get("/settings")
async def get_sso_settings(session: AsyncSession = Depends(get_session)) -> dict:
    return {
        "sso_only": _truthy(await _setting(session, SSO_ONLY_KEY, "false")),
        "sso_only_active": await sso_only_active(session),
        "break_glass_emails": await break_glass_emails(session),
        "emergency_password_login": emergency_password_login(),
    }


class SSOSettingsIn(BaseModel):
    sso_only: Optional[bool] = None
    break_glass_emails: Optional[List[str]] = None


async def _write_setting(session: AsyncSession, key: str, value: str) -> None:
    from ... import cache_bus
    from ...models import SystemSetting
    from ...services.config_service import _settings_cache

    row = (await session.execute(select(SystemSetting).where(SystemSetting.key == key))).scalar_one_or_none()
    if row is None:
        session.add(SystemSetting(key=key, value=value))
    else:
        row.value = value
        row.updated_at = _utcnow()
        session.add(row)
    await session.commit()
    _settings_cache.invalidate(key)
    cache_bus.publish_invalidation("config.settings", key)


@admin_router.put("/settings")
async def put_sso_settings(
    body: SSOSettingsIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict:
    emails = (
        [e.strip().lower() for e in body.break_glass_emails if e and e.strip()]
        if body.break_glass_emails is not None
        else await break_glass_emails(session)
    )
    for e in emails:
        if "@" not in e or len(e) > 320:
            raise HTTPException(status_code=422, detail=f"Not an email address: {e[:80]}")
    turning_on = body.sso_only is True
    currently_on = _truthy(await _setting(session, SSO_ONLY_KEY, "false"))
    if turning_on or (currently_on and body.break_glass_emails is not None):
        if not await enabled_providers(session):
            raise HTTPException(status_code=422, detail="Enable at least one SSO provider before turning on SSO-only.")
        # Lockout guard: someone must still be able to sign in with a password.
        if await break_glass_candidates(session, emails) == 0:
            raise HTTPException(
                status_code=422,
                detail=(
                    "No active break-glass account would keep password sign-in. Add an existing "
                    "user's email, or leave the list empty to use the superusers."
                ),
            )
    if body.break_glass_emails is not None:
        await _write_setting(session, BREAK_GLASS_KEY, ",".join(emails))
    if body.sso_only is not None:
        from ..users import SSO_ONLY_ACTIVATED_AT_KEY

        await _write_setting(session, SSO_ONLY_KEY, "true" if body.sso_only else "false")
        if body.sso_only and not currently_on:
            await _write_setting(session, SSO_ONLY_ACTIVATED_AT_KEY, str(int(time.time())))
        elif not body.sso_only:
            await _write_setting(session, SSO_ONLY_ACTIVATED_AT_KEY, "0")
    _audit(
        "settings_changed",
        "allow",
        request,
        "sso-settings",
        sso_only=body.sso_only,
        break_glass_count=len(emails) if body.break_glass_emails is not None else None,
    )
    return await get_sso_settings(session)


@admin_router.get("/identities")
async def list_identities(session: AsyncSession = Depends(get_session)) -> dict:
    """user id -> provider ids, for the SSO badge on the users page."""
    rows = await session.execute(select(UserIdentity.user_id, UserIdentity.provider_id))
    out: dict[str, list[str]] = {}
    for user_id, provider_id in rows.all():
        out.setdefault(str(user_id), []).append(provider_id)
    return out


@admin_router.get("/{provider_id}")
async def get_provider(provider_id: str, request: Request, session: AsyncSession = Depends(get_session)) -> dict:
    p = await session.get(SSOProvider, provider_id)
    if p is None:
        raise HTTPException(status_code=404, detail="SSO provider not found")
    return _provider_out(p, request)


@admin_router.put("/{provider_id}")
async def update_provider(
    provider_id: str, body: ProviderIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict:
    p = await session.get(SSOProvider, provider_id)
    if p is None:
        raise HTTPException(status_code=404, detail="SSO provider not found")
    before = {f: (getattr(p, f) or "") for f in _IDENTITY_FIELDS}
    changed = _apply(p, body)
    moved = sorted(f for f in _IDENTITY_FIELDS if (getattr(p, f) or "") != before[f])
    reset = await _reset_identities(session, p.id) if moved else 0
    p.updated_at = _utcnow()
    session.add(p)
    await session.commit()
    await session.refresh(p)
    oidc.clear_cache(p.id)
    _audit("provider_updated", "allow", request, p.id, fields=sorted(set(changed)))
    if moved:
        _audit("identities_reset", "allow", request, p.id, fields=moved, removed=reset)
    return _provider_out(p, request)


@admin_router.delete("/{provider_id}", status_code=204)
async def delete_provider(
    provider_id: str, request: Request, session: AsyncSession = Depends(get_session)
) -> Response:
    p = await session.get(SSOProvider, provider_id)
    if p is None:
        raise HTTPException(status_code=404, detail="SSO provider not found")
    # Identities go with the provider (FK cascade on Postgres; explicit for SQLite).
    for ident in (
        await session.execute(select(UserIdentity).where(UserIdentity.provider_id == provider_id))
    ).scalars():
        await session.delete(ident)
    await session.delete(p)
    await session.commit()
    oidc.clear_cache(provider_id)
    _audit("provider_deleted", "allow", request, provider_id)
    return Response(status_code=204)


@admin_router.post("/{provider_id}/test")
async def test_provider(provider_id: str, request: Request, session: AsyncSession = Depends(get_session)) -> dict:
    p = await session.get(SSOProvider, provider_id)
    if p is None:
        raise HTTPException(status_code=404, detail="SSO provider not found")
    try:
        result = await oidc.probe(p)
    except OIDCError as exc:
        result = {"ok": False, "error": exc.detail, "warnings": []}
    result["redirect_uri"] = redirect_uri_for(request, p.id)
    _audit("provider_tested", "allow" if result.get("ok") else "error", request, p.id)
    return result


async def ui_sso_context(session: AsyncSession, request: Request, user) -> dict:
    """Fields the SPA bootstrap (routers/spa.py UIContext) needs. Never raises."""
    try:
        if not capability("sso"):
            return {"sso_providers": [], "password_login": True, "sso_session": None}
        providers = await enabled_providers(session)
        only = await sso_only_active(session) and not emergency_password_login()
        hint = request.cookies.get(SESSION_HINT_COOKIE) if user is not None else None
        return {
            "sso_providers": [{"id": p.id, "label": p.label} for p in providers],
            "password_login": not only,
            "sso_session": hint if hint and _SLUG.match(hint) else None,
        }
    except Exception:
        logger.warning("SSO UI context unavailable", exc_info=True)
        return {"sso_providers": [], "password_login": True, "sso_session": None}
