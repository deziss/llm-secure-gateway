"""SAML 2.0 Service Provider and SCIM 2.0 FastAPI routers.

Exports 4 routers (mounted in ``main.py``):
  * ``saml_public_router``  prefix ``/auth/sso/saml`` (capability ``sso`` else 404)
  * ``saml_admin_router``   prefix ``/admin/sso-providers/saml`` (admin + ``sso``)
  * ``scim_admin_router``   prefix ``/admin/sso-providers/scim`` (admin + ``sso``)
  * ``scim_router``         prefix ``/scim/v2`` (Bearer SCIM token + ``sso`` else 404)

All configuration is persisted in ``SystemSetting`` (zero Alembic migration):
  * ``SSO_SAML_PROVIDERS_JSON``
  * ``SSO_SCIM_TOKENS_JSON``
  * ``SSO_SCIM_USER_META_JSON``
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid
from types import SimpleNamespace
from typing import Any, List, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ... import cache_bus, config
from ...database import get_session
from ...licensing.gate import capability, require_gate
from ...models import SystemSetting
from ...routers.admin import require_admin
from ...services.config_service import _settings_cache
from ..models import Role, SSOProvider, User, UserIdentity, _utcnow
from . import saml, scim
from .oidc import OIDCError
from .provisioning import provision_user
from .router import (
    SESSION_HINT_COOKIE,
    _audit,
    _login_error,
    _secure_cookies,
    public_base_url,
)
from .state import (
    STATE_COOKIE,
    STATE_COOKIE_PATH,
    STATE_TTL_SECONDS,
    LoginState,
    StateError,
    safe_next,
    seal,
    unseal,
)

logger = logging.getLogger(__name__)

SAML_PROVIDERS_KEY = "SSO_SAML_PROVIDERS_JSON"
SCIM_TOKENS_KEY = "SSO_SCIM_TOKENS_JSON"
SCIM_USER_META_KEY = "SSO_SCIM_USER_META_JSON"

_SAML_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,57}$")
_ROLE_VALUES = {r.value for r in Role}

# --------------------------------------------------------------------------- #
# SAML replay protection (Redis SET NX EX with bounded in-process TTL fallback)
# --------------------------------------------------------------------------- #
_REPLAY_MAX_ENTRIES = 10_000
_replay_cache: dict[str, float] = {}
_replay_redis_client: Any = None
_replay_redis_url: str = ""


def _get_replay_redis() -> Any:
    global _replay_redis_client, _replay_redis_url
    url = os.getenv("REDIS_URL", "").strip()
    if not url:
        return None
    if _replay_redis_client is not None and _replay_redis_url == url:
        return _replay_redis_client
    try:
        import redis.asyncio as aioredis  # type: ignore[import-untyped]
    except ImportError:
        return None
    _replay_redis_url = url
    _replay_redis_client = aioredis.from_url(
        url, decode_responses=True, socket_timeout=1.0, socket_connect_timeout=1.0
    )
    return _replay_redis_client


async def _mark_saml_token_used(key: str, ttl_seconds: int = STATE_TTL_SECONDS) -> bool:
    """Atomically mark a SAML nonce or Assertion ID as consumed.

    Returns ``True`` on first use (allowed) and ``False`` if replayed.
    """
    now = time.monotonic()
    ttl = max(60, int(ttl_seconds))
    namespaced = f"gw:saml:replay:{key}"
    client = _get_replay_redis()
    if client is not None:
        try:
            ok = await asyncio.wait_for(client.set(namespaced, "1", nx=True, ex=ttl), timeout=1.0)
            return bool(ok)
        except Exception:
            logger.debug("SAML replay Redis check failed; falling back to in-process cache", exc_info=True)

    if len(_replay_cache) >= _REPLAY_MAX_ENTRIES:
        expired = [k for k, exp in _replay_cache.items() if exp <= now]
        for k in expired:
            _replay_cache.pop(k, None)
        if len(_replay_cache) >= _REPLAY_MAX_ENTRIES:
            overflow = len(_replay_cache) - _REPLAY_MAX_ENTRIES + 1
            for k, _ in sorted(_replay_cache.items(), key=lambda kv: kv[1])[:overflow]:
                _replay_cache.pop(k, None)

    exp = _replay_cache.get(namespaced)
    if exp is not None and exp > now:
        return False
    _replay_cache[namespaced] = now + ttl
    return True


# --------------------------------------------------------------------------- #
# SystemSetting JSON helpers (with cache + cross-worker invalidation)
# --------------------------------------------------------------------------- #
async def _read_json_setting(session: AsyncSession, key: str, default: Any) -> Any:
    row = (
        await session.execute(select(SystemSetting).where(SystemSetting.key == key))
    ).scalar_one_or_none()
    if row is None or not row.value:
        return default
    try:
        return json.loads(row.value)
    except ValueError:
        logger.warning("Corrupt JSON in SystemSetting %s; using default", key)
        return default


async def _write_json_setting(session: AsyncSession, key: str, value: Any) -> None:
    serialized = json.dumps(value)
    stmt = select(SystemSetting).where(SystemSetting.key == key)
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        session.add(SystemSetting(key=key, value=serialized))
    else:
        row.value = serialized
        row.updated_at = _utcnow()
        session.add(row)
    await session.commit()
    _settings_cache.invalidate(key)
    cache_bus.publish_invalidation("config.settings", key)


async def _load_saml_providers(session: AsyncSession) -> list[dict[str, Any]]:
    data = await _read_json_setting(session, SAML_PROVIDERS_KEY, [])
    return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []


async def _save_saml_providers(session: AsyncSession, providers: list[dict[str, Any]]) -> None:
    await _write_json_setting(session, SAML_PROVIDERS_KEY, providers)


async def _load_scim_tokens(session: AsyncSession) -> list[dict[str, Any]]:
    data = await _read_json_setting(session, SCIM_TOKENS_KEY, [])
    return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else []


async def _save_scim_tokens(session: AsyncSession, tokens: list[dict[str, Any]]) -> None:
    await _write_json_setting(session, SCIM_TOKENS_KEY, tokens)


async def _load_scim_user_meta(session: AsyncSession) -> dict[str, dict[str, Any]]:
    data = await _read_json_setting(session, SCIM_USER_META_KEY, {})
    return data if isinstance(data, dict) else {}


async def _save_scim_user_meta(session: AsyncSession, meta: dict[str, dict[str, Any]]) -> None:
    await _write_json_setting(session, SCIM_USER_META_KEY, meta)


def _find_saml_provider(providers: list[dict[str, Any]], provider_id: str) -> Optional[dict[str, Any]]:
    for p in providers:
        if p.get("provider_id") == provider_id:
            return p
    return None


def _shadow_provider_id(provider_id: str) -> str:
    return f"saml:{provider_id}"


def _saml_urls(request: Request, provider: dict[str, Any]) -> tuple[str, str, str]:
    pid = provider["provider_id"]
    base = public_base_url(request)
    metadata_url = f"{base}/auth/sso/saml/{pid}/metadata"
    acs_url = f"{base}/auth/sso/saml/{pid}/acs"
    entity_id = (provider.get("sp_entity_id") or "").strip() or metadata_url
    return entity_id, acs_url, metadata_url


def _check_https_url(value: Optional[str], what: str, *, required: bool = False) -> Optional[str]:
    if value is None or value == "":
        if required:
            raise ValueError(f"{what} is required")
        return None
    v = value.strip()
    parts = urlsplit(v)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ValueError(f"{what} must be a full https:// URL")
    if parts.scheme == "http" and not (
        parts.hostname in ("localhost", "127.0.0.1", "::1") or config.ALLOW_INSECURE_HTTP
    ):
        raise ValueError(f"{what} must use https (http is only allowed for localhost or dev mode)")
    return v


def _require_sso_or_404() -> None:
    if not capability("sso"):
        raise HTTPException(status_code=404, detail="Not Found")


async def _ensure_shadow_provider(session: AsyncSession, provider: dict[str, Any]) -> str:
    """Keep a disabled shadow ``sso_provider`` row so ``user_identity`` FK passes on Postgres."""
    shadow_id = _shadow_provider_id(provider["provider_id"])
    row = await session.get(SSOProvider, shadow_id)
    if row is None:
        row = SSOProvider(
            id=shadow_id,
            label=f"[SAML] {provider.get('label', provider['provider_id'])}",
            enabled=False,
            issuer=provider["idp_entity_id"],
            client_id="saml-shadow",
            role_mappings=[],
            allowed_domains=[],
            allowed_tenants=[],
        )
        session.add(row)
        await session.flush()
    else:
        changed = False
        if row.enabled:
            row.enabled = False
            changed = True
        if row.issuer != provider["idp_entity_id"]:
            row.issuer = provider["idp_entity_id"]
            changed = True
        if changed:
            row.updated_at = _utcnow()
            session.add(row)
            await session.flush()
    return shadow_id


# --------------------------------------------------------------------------- #
# 1. Public SAML SP router (/auth/sso/saml)
# --------------------------------------------------------------------------- #
saml_public_router = APIRouter(prefix="/auth/sso/saml", tags=["auth-sso-saml"])


async def _load_enabled_saml(session: AsyncSession, provider_id: str) -> dict[str, Any]:
    _require_sso_or_404()
    providers = await _load_saml_providers(session)
    provider = _find_saml_provider(providers, provider_id)
    if provider is None or not provider.get("enabled", True):
        raise HTTPException(status_code=404, detail="Unknown or disabled SAML provider")
    return provider


@saml_public_router.get("/{provider_id}/metadata")
async def saml_metadata(
    provider_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    provider = await _load_enabled_saml(session, provider_id)
    entity_id, acs_url, _ = _saml_urls(request, provider)
    xml = saml.build_sp_metadata(provider, acs_url=acs_url, entity_id=entity_id)
    return Response(content=xml, media_type="application/samlmetadata+xml")


@saml_public_router.get("/{provider_id}/login")
async def saml_login(
    provider_id: str,
    request: Request,
    next: Optional[str] = None,
    remember: bool = False,
    session: AsyncSession = Depends(get_session),
):
    provider = await _load_enabled_saml(session, provider_id)
    entity_id, acs_url, _ = _saml_urls(request, provider)
    st = LoginState.new(provider_id, next, remember)
    request_id = f"_{st.nonce}"
    try:
        redirect_url = saml.build_authn_request_url(
            provider,
            acs_url=acs_url,
            entity_id=entity_id,
            request_id=request_id,
            relay_state=st.state,
        )
    except saml.SamlError as exc:
        _audit("saml.login_start", "error", request, provider_id, reason=exc.code, detail=exc.detail)
        return _login_error("unavailable")

    resp = RedirectResponse(redirect_url, status_code=302)
    resp.set_cookie(
        STATE_COOKIE,
        seal(st),
        max_age=STATE_TTL_SECONDS,
        path=STATE_COOKIE_PATH,
        httponly=True,
        secure=_secure_cookies(),
        # SAML ACS arrives via cross-site POST form; browsers require SameSite=None; Secure.
        samesite="none" if _secure_cookies() else "lax",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@saml_public_router.post("/{provider_id}/acs")
async def saml_acs(
    provider_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    provider = await _load_enabled_saml(session, provider_id)
    form = await request.form()
    saml_response = form.get("SAMLResponse")
    relay_state = form.get("RelayState")

    try:
        st = unseal(request.cookies.get(STATE_COOKIE))
    except StateError:
        _audit("saml.login", "deny", request, provider_id, reason="state")
        return _login_error("state")

    if (
        st.provider_id != provider_id
        or not isinstance(relay_state, str)
        or not hmac.compare_digest(relay_state.encode("utf-8"), st.state.encode("utf-8"))
        or not isinstance(saml_response, str)
        or not saml_response
    ):
        _audit("saml.login", "deny", request, provider_id, reason="state")
        return _login_error("state")

    entity_id, acs_url, _ = _saml_urls(request, provider)
    expected_request_id = f"_{st.nonce}"

    try:
        assertion = saml.verify_and_parse_response(
            saml_response,
            provider,
            acs_url=acs_url,
            expected_entity_id=entity_id,
            expected_request_id=expected_request_id,
        )
    except saml.SamlError as exc:
        _audit("saml.login", "deny", request, provider_id, reason=exc.code, detail=exc.detail)
        return _login_error(exc.code)

    # Server-side replay guard: consume both AuthnRequest nonce and Assertion @ID.
    if not await _mark_saml_token_used(f"nonce:{st.nonce}", STATE_TTL_SECONDS):
        _audit("saml.login", "deny", request, provider_id, reason="replay")
        return _login_error("replay")
    if assertion.assertion_id and not await _mark_saml_token_used(
        f"assertion:{provider_id}:{assertion.assertion_id}", STATE_TTL_SECONDS
    ):
        _audit("saml.login", "deny", request, provider_id, reason="replay")
        return _login_error("replay")

    shadow_id = await _ensure_shadow_provider(session, provider)
    adapter = SimpleNamespace(
        id=shadow_id,
        issuer=provider["idp_entity_id"],
        email_claim="email",
        groups_claim="groups",
        role_mappings=provider.get("role_mappings") or [],
        require_group_match=bool(provider.get("require_group_match", False)),
        default_role=provider.get("default_role") or "VIEWER",
        allowed_tenants=[],
        allowed_domains=provider.get("allowed_domains") or [],
        trust_email=bool(provider.get("trust_email", False)),
        link_existing=bool(provider.get("link_existing", False)),
        auto_provision=bool(provider.get("auto_provision", False)),
    )
    claims = {
        "sub": assertion.subject,
        "iss": assertion.issuer,
        "email": assertion.email,
        "email_verified": bool(assertion.signed),
        "groups": assertion.groups,
    }
    try:
        result = await provision_user(session, adapter, claims)
    except OIDCError as exc:
        _audit("saml.login", "deny", request, provider_id, reason=exc.code, detail=exc.detail)
        return _login_error(exc.code)

    user = result.user
    from fastapi_users.db import SQLAlchemyUserDatabase

    from ..manager import UserManager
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
        shadow_id,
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
    except Exception:
        logger.warning("SAML on_after_login failed", exc_info=True)

    _audit(
        "saml.login",
        "allow",
        request,
        provider_id,
        email=user.email,
        user_id=str(user.id),
        created=result.created,
        linked=result.linked,
        role=(user.role.value if hasattr(user.role, "value") else str(user.role)),
    )
    if result.created:
        _audit("saml.user_provisioned", "allow", request, provider_id, email=user.email, user_id=str(user.id))
    if result.linked:
        _audit("saml.identity_linked", "allow", request, provider_id, email=user.email, user_id=str(user.id))
    if result.role_changed:
        _audit("saml.role_synced", "allow", request, provider_id, email=user.email, user_id=str(user.id))
    if result.demotion_blocked:
        _audit("saml.role_demotion_blocked", "deny", request, provider_id, email=user.email, reason="last_admin")
    return resp


# --------------------------------------------------------------------------- #
# 2. Admin SAML provider API (/admin/sso-providers/saml)
# --------------------------------------------------------------------------- #
saml_admin_router = APIRouter(
    prefix="/admin/sso-providers/saml",
    tags=["admin-sso-saml"],
    dependencies=[Depends(require_admin), Depends(require_gate("sso"))],
)


class SamlRoleMapping(BaseModel):
    group: str = Field(min_length=1, max_length=256)
    role: str

    @field_validator("role")
    @classmethod
    def _role(cls, v: str) -> str:
        v = v.upper()
        if v not in _ROLE_VALUES:
            raise ValueError(f"role must be one of {sorted(_ROLE_VALUES)}")
        return v


class SamlProviderIn(BaseModel):
    label: Optional[str] = Field(default=None, max_length=120)
    enabled: Optional[bool] = None
    idp_entity_id: Optional[str] = Field(default=None, max_length=512)
    idp_sso_url: Optional[str] = Field(default=None, max_length=1024)
    idp_x509_cert: Optional[str] = Field(default=None, max_length=16384)
    sp_entity_id: Optional[str] = Field(default=None, max_length=512)
    email_attr: Optional[str] = Field(default=None, max_length=256)
    groups_attr: Optional[str] = Field(default=None, max_length=256)
    role_mappings: Optional[List[SamlRoleMapping]] = None
    default_role: Optional[str] = None
    require_group_match: Optional[bool] = None
    auto_provision: Optional[bool] = None
    link_existing: Optional[bool] = None
    allowed_domains: Optional[List[str]] = None
    want_assertions_signed: Optional[bool] = None
    clock_skew_s: Optional[int] = Field(default=None, ge=0, le=300)
    allow_sha1: Optional[bool] = None
    trust_email: Optional[bool] = None

    @field_validator("idp_sso_url")
    @classmethod
    def _sso_url(cls, v: Optional[str]) -> Optional[str]:
        return _check_https_url(v, "idp_sso_url") if v is not None else v

    @field_validator("idp_x509_cert")
    @classmethod
    def _cert(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        try:
            cert_pem = saml.normalize_pem_cert(v)
            saml.load_idp_certificate(cert_pem)
        except saml.SamlError as exc:
            raise ValueError(exc.detail) from exc
        return cert_pem

    @field_validator("default_role")
    @classmethod
    def _default_role(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.upper()
        if v not in _ROLE_VALUES:
            raise ValueError(f"default_role must be one of {sorted(_ROLE_VALUES)}")
        return v

    @field_validator("allowed_domains")
    @classmethod
    def _domains(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        if v is None:
            return v
        return [d.strip().lower().lstrip("@") for d in v if d and d.strip()]


class SamlProviderCreate(SamlProviderIn):
    provider_id: str
    label: str = Field(min_length=1, max_length=120)
    idp_entity_id: str = Field(min_length=1, max_length=512)
    idp_sso_url: str = Field(min_length=1, max_length=1024)
    idp_x509_cert: str = Field(min_length=1, max_length=16384)

    @field_validator("provider_id")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not _SAML_SLUG.match(v):
            raise ValueError("provider_id must be lowercase letters, digits and dashes (max 58)")
        return v


def _saml_provider_out(p: dict[str, Any], request: Request) -> dict[str, Any]:
    entity_id, acs_url, metadata_url = _saml_urls(request, p)
    return {
        **p,
        "sp_entity_id_effective": entity_id,
        "acs_url": acs_url,
        "metadata_url": metadata_url,
    }


def _apply_saml_fields(target: dict[str, Any], body: SamlProviderIn) -> list[str]:
    data = body.model_dump(exclude_unset=True, exclude={"provider_id"})
    changed: list[str] = []
    if "role_mappings" in data and data["role_mappings"] is not None:
        data["role_mappings"] = [dict(m) for m in data["role_mappings"]]
    for k, v in data.items():
        if v is None and k not in ("sp_entity_id", "groups_attr"):
            continue
        target[k] = v
        changed.append(k)
    if target.get("auto_provision") and not (target.get("allowed_domains") or []):
        raise HTTPException(
            status_code=422,
            detail="Auto-provisioning needs at least one allowed email domain.",
        )
    return changed


@saml_admin_router.get("")
async def list_saml_providers(request: Request, session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    providers = await _load_saml_providers(session)
    providers.sort(key=lambda p: (p.get("label") or p.get("provider_id") or "").lower())
    return [_saml_provider_out(p, request) for p in providers]


@saml_admin_router.post("", status_code=201)
async def create_saml_provider(
    body: SamlProviderCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    providers = await _load_saml_providers(session)
    if _find_saml_provider(providers, body.provider_id) is not None:
        raise HTTPException(status_code=409, detail="A SAML provider with this id already exists")
    now_iso = _utcnow().isoformat() + "Z"
    record: dict[str, Any] = {
        "provider_id": body.provider_id,
        "label": body.label,
        "enabled": True,
        "idp_entity_id": body.idp_entity_id,
        "idp_sso_url": body.idp_sso_url,
        "idp_x509_cert": body.idp_x509_cert,
        "sp_entity_id": None,
        "email_attr": "email",
        "groups_attr": "groups",
        "role_mappings": [],
        "default_role": "VIEWER",
        "require_group_match": False,
        "auto_provision": False,
        "link_existing": False,
        "allowed_domains": [],
        "want_assertions_signed": True,
        "clock_skew_s": 60,
        "allow_sha1": False,
        "trust_email": False,
        "created_at": now_iso,
        "updated_at": None,
    }
    changed = _apply_saml_fields(record, body)
    providers.append(record)
    await _ensure_shadow_provider(session, record)
    await _save_saml_providers(session, providers)
    _audit("saml.provider_created", "allow", request, body.provider_id, fields=sorted(set(changed)))
    return _saml_provider_out(record, request)


@saml_admin_router.get("/{provider_id}")
async def get_saml_provider(
    provider_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    providers = await _load_saml_providers(session)
    p = _find_saml_provider(providers, provider_id)
    if p is None:
        raise HTTPException(status_code=404, detail="SAML provider not found")
    return _saml_provider_out(p, request)


@saml_admin_router.put("/{provider_id}")
async def update_saml_provider(
    provider_id: str,
    body: SamlProviderIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    providers = await _load_saml_providers(session)
    p = _find_saml_provider(providers, provider_id)
    if p is None:
        raise HTTPException(status_code=404, detail="SAML provider not found")
    old_entity = p.get("idp_entity_id")
    changed = _apply_saml_fields(p, body)
    p["updated_at"] = _utcnow().isoformat() + "Z"
    if p.get("idp_entity_id") != old_entity:
        shadow_id = _shadow_provider_id(provider_id)
        for ident in (
            await session.execute(select(UserIdentity).where(UserIdentity.provider_id == shadow_id))
        ).scalars():
            await session.delete(ident)
        _audit("saml.identities_reset", "allow", request, provider_id, reason="idp_entity_id_changed")
    await _ensure_shadow_provider(session, p)
    await _save_saml_providers(session, providers)
    _audit("saml.provider_updated", "allow", request, provider_id, fields=sorted(set(changed)))
    return _saml_provider_out(p, request)


@saml_admin_router.delete("/{provider_id}", status_code=204)
async def delete_saml_provider(
    provider_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    providers = await _load_saml_providers(session)
    remaining = [p for p in providers if p.get("provider_id") != provider_id]
    if len(remaining) == len(providers):
        raise HTTPException(status_code=404, detail="SAML provider not found")
    shadow_id = _shadow_provider_id(provider_id)
    for ident in (
        await session.execute(select(UserIdentity).where(UserIdentity.provider_id == shadow_id))
    ).scalars():
        await session.delete(ident)
    shadow = await session.get(SSOProvider, shadow_id)
    if shadow is not None and shadow.client_id == "saml-shadow":
        await session.delete(shadow)
    await _save_saml_providers(session, remaining)
    _audit("saml.provider_deleted", "allow", request, provider_id)
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# 3. Admin SCIM token API (/admin/sso-providers/scim)
# --------------------------------------------------------------------------- #
scim_admin_router = APIRouter(
    prefix="/admin/sso-providers/scim",
    tags=["admin-sso-scim"],
    dependencies=[Depends(require_admin), Depends(require_gate("sso"))],
)


class ScimTokenCreate(BaseModel):
    label: str = Field(min_length=1, max_length=120)


def _token_out(entry: dict[str, Any]) -> dict[str, Any]:
    # Never expose raw token or token_hash.
    return {
        "id": entry.get("id"),
        "label": entry.get("label"),
        "created_by": entry.get("created_by"),
        "created_at": entry.get("created_at"),
        "last_used_at": entry.get("last_used_at"),
        "enabled": bool(entry.get("enabled", True)),
    }


@scim_admin_router.get("/tokens")
async def list_scim_tokens(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    tokens = await _load_scim_tokens(session)
    return [_token_out(t) for t in tokens]


@scim_admin_router.post("/tokens", status_code=201)
async def create_scim_token(
    body: ScimTokenCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    tokens = await _load_scim_tokens(session)
    raw_token, token_hash = scim.generate_scim_token()
    entry = {
        "id": str(uuid.uuid4()),
        "label": body.label.strip(),
        "token_hash": token_hash,
        "created_by": getattr(user, "email", str(getattr(user, "id", ""))),
        "created_at": _utcnow().isoformat() + "Z",
        "last_used_at": None,
        "enabled": True,
    }
    tokens.append(entry)
    await _save_scim_tokens(session, tokens)
    _audit("scim.token_created", "allow", request, entry["id"], label=entry["label"])
    # Raw token returned ONCE on creation; never stored or logged.
    return {**_token_out(entry), "token": raw_token}


@scim_admin_router.delete("/tokens/{token_id}", status_code=204)
async def revoke_scim_token(
    token_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    tokens = await _load_scim_tokens(session)
    remaining = [t for t in tokens if t.get("id") != token_id]
    if len(remaining) == len(tokens):
        raise HTTPException(status_code=404, detail="SCIM token not found")
    await _save_scim_tokens(session, remaining)
    _audit("scim.token_revoked", "allow", request, token_id)
    return Response(status_code=204)


# --------------------------------------------------------------------------- #
# 4. SCIM 2.0 Provisioning API (/scim/v2)
# --------------------------------------------------------------------------- #
scim_router = APIRouter(prefix="/scim/v2", tags=["scim"])


def _scim_json(payload: dict[str, Any], status_code: int = 200, headers: Optional[dict[str, str]] = None) -> JSONResponse:
    return JSONResponse(
        content=payload,
        status_code=status_code,
        media_type=scim.SCIM_CONTENT_TYPE,
        headers=headers,
    )


def _scim_err(status: int, detail: str, scim_type: Optional[str] = None) -> JSONResponse:
    return _scim_json(scim.scim_error_body(status, detail, scim_type), status_code=status)


async def _require_scim_auth(request: Request, session: AsyncSession) -> tuple[Optional[dict[str, Any]], Optional[JSONResponse]]:
    if not capability("sso"):
        return None, _scim_err(404, "Not Found")
    auth_header = request.headers.get("authorization", "")
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return None, _scim_err(401, "Missing or invalid Bearer token")
    raw_token = parts[1].strip()
    tokens = await _load_scim_tokens(session)
    entry = scim.verify_scim_token(raw_token, tokens)
    if entry is None:
        _audit("scim.auth", "deny", request, "scim", reason="invalid_token")
        return None, _scim_err(401, "Invalid or revoked SCIM bearer token")

    # Best-effort last_used_at update (at most once per 60s to avoid write churn).
    now_dt = _utcnow()
    prev = entry.get("last_used_at")
    should_update = True
    if isinstance(prev, str) and prev:
        try:
            prev_dt = _parse_naive_iso(prev)
            if (now_dt - prev_dt).total_seconds() < 60:
                should_update = False
        except ValueError:
            should_update = True
    if should_update:
        entry["last_used_at"] = now_dt.isoformat() + "Z"
        await _save_scim_tokens(session, tokens)
    return entry, None


def _parse_naive_iso(val: str):
    from datetime import datetime, timezone

    s = val.rstrip("Z")
    if "+" in s:
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return datetime.fromisoformat(s)


def _extract_scim_email(body: dict[str, Any]) -> Optional[str]:
    username = body.get("userName")
    if isinstance(username, str) and "@" in username:
        return username.strip().lower()
    emails = body.get("emails")
    if isinstance(emails, list):
        primary = [e for e in emails if isinstance(e, dict) and e.get("primary")]
        for e in primary + [e for e in emails if isinstance(e, dict) and not e.get("primary")]:
            v = e.get("value")
            if isinstance(v, str) and "@" in v:
                return v.strip().lower()
    return None


def _extract_scim_meta(body: dict[str, Any]) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if body.get("externalId") is not None:
        meta["externalId"] = str(body["externalId"])
    if body.get("displayName") is not None:
        meta["displayName"] = str(body["displayName"])
    raw_name = body.get("name")
    if isinstance(raw_name, dict):
        cleaned_name = {
            k: str(v)
            for k, v in raw_name.items()
            if k in ("formatted", "familyName", "givenName", "middleName", "honorificPrefix", "honorificSuffix")
            and v is not None
        }
        if cleaned_name:
            meta["name"] = cleaned_name
    return meta


@scim_router.get("/ServiceProviderConfig")
async def scim_service_provider_config(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err
    return _scim_json(
        {
            "schemas": [scim.SCHEMA_SPC],
            "patch": {"supported": True},
            "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
            "filter": {"supported": True, "maxResults": 1000},
            "changePassword": {"supported": False},
            "sort": {"supported": False},
            "etag": {"supported": False},
            "authenticationSchemes": [
                {
                    "type": "oauthbearertoken",
                    "name": "OAuth Bearer Token",
                    "description": "SCIM bearer token created in Gateway SSO Admin settings.",
                }
            ],
        }
    )


@scim_router.get("/Schemas")
async def scim_schemas(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err
    user_schema = {
        "schemas": [scim.SCHEMA_SCHEMA],
        "id": scim.SCHEMA_USER,
        "name": "User",
        "description": "User Account",
        "attributes": [
            {"name": "userName", "type": "string", "multiValued": False, "required": True, "uniqueness": "server"},
            {"name": "active", "type": "boolean", "multiValued": False, "required": False},
            {"name": "displayName", "type": "string", "multiValued": False, "required": False},
            {"name": "externalId", "type": "string", "multiValued": False, "required": False},
            {"name": "name", "type": "complex", "multiValued": False, "required": False},
            {"name": "emails", "type": "complex", "multiValued": True, "required": False},
        ],
    }
    return _scim_json(
        {
            "schemas": [scim.SCHEMA_LIST],
            "totalResults": 1,
            "startIndex": 1,
            "itemsPerPage": 1,
            "Resources": [user_schema],
        }
    )


@scim_router.get("/ResourceTypes")
async def scim_resource_types(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err
    base = public_base_url(request)
    rt = {
        "schemas": [scim.SCHEMA_RESOURCE_TYPE],
        "id": "User",
        "name": "User",
        "endpoint": "/Users",
        "description": "User Account",
        "schema": scim.SCHEMA_USER,
        "meta": {
            "resourceType": "ResourceType",
            "location": f"{base}/scim/v2/ResourceTypes/User",
        },
    }
    return _scim_json(
        {
            "schemas": [scim.SCHEMA_LIST],
            "totalResults": 1,
            "startIndex": 1,
            "itemsPerPage": 1,
            "Resources": [rt],
        }
    )


@scim_router.get("/Users")
async def scim_list_users(
    request: Request,
    startIndex: int = Query(default=1, ge=1),
    count: int = Query(default=100, ge=0, le=1000),
    filter: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err

    try:
        parsed_filter = scim.parse_user_filter(filter)
    except scim.ScimError as exc:
        return _scim_err(exc.status, exc.detail, exc.scim_type)

    meta_map = await _load_scim_user_meta(session)
    base = public_base_url(request)

    if parsed_filter is not None:
        attr, value = parsed_filter
        val_low = value.strip().lower()
        if attr in ("userName", "emails.value"):
            users = list(
                (
                    await session.execute(
                        select(User).where(func.lower(User.email) == val_low).order_by(User.created_at)
                    )
                ).scalars()
            )
        else:  # externalId
            matched_ids: list[uuid.UUID] = []
            for uid_str, m in meta_map.items():
                if isinstance(m, dict) and str(m.get("externalId", "")).lower() == val_low:
                    try:
                        matched_ids.append(uuid.UUID(uid_str))
                    except ValueError:
                        continue
            if matched_ids:
                users = list(
                    (
                        await session.execute(
                            select(User).where(User.id.in_(matched_ids)).order_by(User.created_at)
                        )
                    ).scalars()
                )
            else:
                users = []
    else:
        users = list((await session.execute(select(User).order_by(User.created_at))).scalars())

    total = len(users)
    offset = max(0, startIndex - 1)
    page = users[offset : offset + count] if count > 0 else []
    resources = [scim.user_to_scim(u, base, meta_map.get(str(u.id))) for u in page]
    return _scim_json(
        {
            "schemas": [scim.SCHEMA_LIST],
            "totalResults": total,
            "startIndex": startIndex,
            "itemsPerPage": len(resources),
            "Resources": resources,
        }
    )


@scim_router.post("/Users")
async def scim_create_user(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err

    try:
        body = await request.json()
    except ValueError:
        return _scim_err(400, "Invalid JSON body", "invalidSyntax")
    if not isinstance(body, dict):
        return _scim_err(400, "JSON body must be an object", "invalidSyntax")

    email = _extract_scim_email(body)
    if not email:
        return _scim_err(400, "userName or primary emails.value must be a valid email address", "invalidValue")

    existing = (
        await session.execute(select(User).where(func.lower(User.email) == email).limit(1))
    ).scalar_one_or_none()
    if existing is not None:
        return _scim_err(409, f"User with email '{email}' already exists", "uniqueness")

    from ..passwords import password_helper

    user = User(
        email=email,
        hashed_password=password_helper.hash(secrets.token_urlsafe(48)),
        is_active=bool(body.get("active", True)),
        is_superuser=False,
        is_verified=True,
        role=Role.VIEWER,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)

    meta_extra = _extract_scim_meta(body)
    if meta_extra:
        meta_map = await _load_scim_user_meta(session)
        meta_map[str(user.id)] = meta_extra
        await _save_scim_user_meta(session, meta_map)

    base = public_base_url(request)
    resource = scim.user_to_scim(user, base, meta_extra)
    _audit("scim.user_created", "allow", request, str(user.id), email=user.email)
    return _scim_json(resource, status_code=201, headers={"Location": resource["meta"]["location"]})


async def _get_scim_user_or_err(session: AsyncSession, user_id: str) -> tuple[Optional[User], Optional[JSONResponse]]:
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        return None, _scim_err(404, "User not found")
    user = await session.get(User, uid)
    if user is None:
        return None, _scim_err(404, "User not found")
    return user, None


@scim_router.get("/Users/{user_id}")
async def scim_get_user(
    user_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err
    user, uerr = await _get_scim_user_or_err(session, user_id)
    if uerr is not None or user is None:
        return uerr or _scim_err(404, "User not found")
    meta_map = await _load_scim_user_meta(session)
    return _scim_json(scim.user_to_scim(user, public_base_url(request), meta_map.get(str(user.id))))


@scim_router.put("/Users/{user_id}")
async def scim_replace_user(
    user_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err
    user, uerr = await _get_scim_user_or_err(session, user_id)
    if uerr is not None or user is None:
        return uerr or _scim_err(404, "User not found")

    try:
        body = await request.json()
    except ValueError:
        return _scim_err(400, "Invalid JSON body", "invalidSyntax")
    if not isinstance(body, dict):
        return _scim_err(400, "JSON body must be an object", "invalidSyntax")

    new_email = _extract_scim_email(body)
    if not new_email:
        return _scim_err(400, "userName or primary emails.value must be a valid email address", "invalidValue")

    if user.is_superuser and new_email != user.email.lower():
        return _scim_err(403, "Superuser accounts cannot have their email modified via SCIM")

    if "active" in body:
        if not isinstance(body["active"], bool):
            return _scim_err(400, "active must be a boolean", "invalidValue")
        if user.is_superuser and body["active"] is False:
            return _scim_err(403, "Superuser accounts cannot be deactivated via SCIM")
        user.is_active = body["active"]

    if new_email != user.email.lower():
        conflict = (
            await session.execute(
                select(User).where(func.lower(User.email) == new_email, User.id != user.id).limit(1)
            )
        ).scalar_one_or_none()
        if conflict is not None:
            return _scim_err(409, f"User with email '{new_email}' already exists", "uniqueness")
        user.email = new_email

    user.updated_at = _utcnow()
    session.add(user)
    await session.commit()
    await session.refresh(user)

    meta_extra = _extract_scim_meta(body)
    meta_map = await _load_scim_user_meta(session)
    if meta_extra:
        meta_map[str(user.id)] = meta_extra
    else:
        meta_map.pop(str(user.id), None)
    await _save_scim_user_meta(session, meta_map)

    _audit("scim.user_replaced", "allow", request, str(user.id), email=user.email, active=user.is_active)
    return _scim_json(scim.user_to_scim(user, public_base_url(request), meta_extra))


@scim_router.patch("/Users/{user_id}")
async def scim_patch_user(
    user_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err
    user, uerr = await _get_scim_user_or_err(session, user_id)
    if uerr is not None or user is None:
        return uerr or _scim_err(404, "User not found")

    try:
        body = await request.json()
    except ValueError:
        return _scim_err(400, "Invalid JSON body", "invalidSyntax")
    if not isinstance(body, dict):
        return _scim_err(400, "JSON body must be an object", "invalidSyntax")

    schemas = body.get("schemas")
    if schemas is not None and (not isinstance(schemas, list) or scim.SCHEMA_PATCH not in schemas):
        return _scim_err(400, f"schemas must include {scim.SCHEMA_PATCH}", "invalidSyntax")

    ops = body.get("Operations")
    if ops is None:
        ops = body.get("operations")
    if not isinstance(ops, list):
        return _scim_err(400, "Operations list is required", "invalidSyntax")

    meta_map = await _load_scim_user_meta(session)
    old_email = user.email.lower()
    try:
        new_meta = scim.apply_patch_operations(user, ops, meta_extra=meta_map.get(str(user.id)))
    except scim.ScimError as exc:
        await session.rollback()
        return _scim_err(exc.status, exc.detail, exc.scim_type)

    if user.is_superuser and user.email.lower() != old_email:
        await session.rollback()
        return _scim_err(403, "Superuser accounts cannot have their email modified via SCIM")
    if user.is_superuser and not user.is_active:
        await session.rollback()
        return _scim_err(403, "Superuser accounts cannot be deactivated via SCIM")

    if user.email.lower() != old_email:
        conflict = (
            await session.execute(
                select(User).where(func.lower(User.email) == user.email.lower(), User.id != user.id).limit(1)
            )
        ).scalar_one_or_none()
        if conflict is not None:
            await session.rollback()
            return _scim_err(409, f"User with email '{user.email}' already exists", "uniqueness")

    session.add(user)
    await session.commit()
    await session.refresh(user)

    if new_meta:
        meta_map[str(user.id)] = new_meta
    else:
        meta_map.pop(str(user.id), None)
    await _save_scim_user_meta(session, meta_map)

    _audit("scim.user_patched", "allow", request, str(user.id), email=user.email, active=user.is_active)
    return _scim_json(scim.user_to_scim(user, public_base_url(request), new_meta))


@scim_router.delete("/Users/{user_id}", status_code=204)
async def scim_delete_user(
    user_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> Response:
    _, err = await _require_scim_auth(request, session)
    if err is not None:
        return err
    user, uerr = await _get_scim_user_or_err(session, user_id)
    if uerr is not None or user is None:
        return uerr or _scim_err(404, "User not found")
    if user.is_superuser:
        return _scim_err(403, "Superuser accounts cannot be deactivated via SCIM")

    # Deactivate instead of hard delete to preserve audit history.
    user.is_active = False
    user.updated_at = _utcnow()
    session.add(user)
    await session.commit()
    _audit("scim.user_deactivated", "allow", request, str(user.id), email=user.email)
    return Response(status_code=204)
