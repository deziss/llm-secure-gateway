"""Turn validated OIDC claims into a gateway user, and the SSO-only policy.

Linking rules:
  1. An existing (provider, subject) identity always wins.
  2. Otherwise an existing user with the same email is linked only when the
     provider allows linking, the email is verified (``email_verified`` true,
     or the admin marked the provider ``trust_email``) and the user is not a
     superuser, ADMIN or MANAGER. Privileged accounts are never auto-linked: an
     IdP account must not be able to take one over by asserting its email.
  3. Otherwise a user is provisioned when ``auto_provision`` is on (verified
     email required, so a stranger cannot squat on an address).

Roles: the highest role any mapped group grants wins, else ``default_role``.
When the provider has role mappings, roles are re-synced on every login, except
that the last active admin is never demoted (and superusers keep their role).
Without mappings the default role applies only to new accounts.
"""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Role, SSOProvider, User, UserIdentity, _utcnow
from .oidc import TENANT_PLACEHOLDER, OIDCError, claim_list, claim_path

logger = logging.getLogger(__name__)

ROLE_RANK = {Role.VIEWER: 0, Role.DEVELOPER: 1, Role.MANAGER: 2, Role.ADMIN: 3}

SSO_ONLY_KEY = "SSO_ONLY"
BREAK_GLASS_KEY = "SSO_BREAK_GLASS_EMAILS"
EMERGENCY_ENV = "SSO_EMERGENCY_PASSWORD_LOGIN"


@dataclass
class ProvisionResult:
    user: User
    created: bool = False
    linked: bool = False
    role_changed: bool = False
    demotion_blocked: bool = False


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes")


def _role(value) -> Role:
    if isinstance(value, Role):
        return value
    try:
        return Role(str(value).upper())
    except ValueError:
        return Role.VIEWER


def mapped_role(provider: SSOProvider, claims: dict) -> Optional[Role]:
    """Highest role granted by the user's groups, or the default (None = denied)."""
    groups = set(claim_list(claims, provider.groups_claim))
    granted = [
        _role(m.get("role"))
        for m in (provider.role_mappings or [])
        if isinstance(m, dict) and m.get("group") in groups
    ]
    if granted:
        return max(granted, key=lambda r: ROLE_RANK[r])
    if provider.require_group_match:
        return None
    return _role(provider.default_role or "VIEWER")


def check_access(provider: SSOProvider, claims: dict) -> Optional[str]:
    """Domain and tenant policy. Returns the user's normalised email (may be None)."""
    raw_email = claim_path(claims, provider.email_claim or "email")
    email = raw_email.strip().lower() if isinstance(raw_email, str) and "@" in raw_email else None

    tenants = [t.strip().lower() for t in (provider.allowed_tenants or []) if t and t.strip()]
    if tenants or TENANT_PLACEHOLDER in provider.issuer:
        tid = claims.get("tid")
        if not isinstance(tid, str) or tid.lower() not in tenants:
            raise OIDCError("tenant_denied", "tenant is not allowed")

    domains = [d.strip().lower().lstrip("@") for d in (provider.allowed_domains or []) if d and d.strip()]
    if domains:
        if not email:
            raise OIDCError("domain_denied", "no email claim to check the domain against")
        if email.rsplit("@", 1)[1] not in domains:
            raise OIDCError("domain_denied", "email domain is not allowed")
    return email


def email_is_verified(provider: SSOProvider, claims: dict) -> bool:
    if provider.trust_email:
        return True
    return _truthy(claims.get("email_verified", False))


async def _active_admin_count(session: AsyncSession, exclude_id=None) -> int:
    stmt = select(func.count()).select_from(User).where(
        User.is_active == True,  # noqa: E712
        (User.role == Role.ADMIN) | (User.is_superuser == True),  # noqa: E712
    )
    if exclude_id is not None:
        stmt = stmt.where(User.id != exclude_id)
    return int((await session.execute(stmt)).scalar() or 0)


async def _sync_role(
    session: AsyncSession, user: User, role: Role, result: ProvisionResult, provider: SSOProvider
) -> None:
    if user.is_superuser:
        return  # superusers are managed by hand, never by the IdP
    if not provider.role_mappings:
        return  # no mappings: the IdP is not the source of roles; keep manual changes
    current = _role(user.role)
    if current == role:
        return
    if current == Role.ADMIN and role != Role.ADMIN:
        if await _active_admin_count(session, exclude_id=user.id) == 0:
            result.demotion_blocked = True
            return
    user.role = role
    user.updated_at = _utcnow()
    session.add(user)
    result.role_changed = True


async def provision_user(session: AsyncSession, provider: SSOProvider, claims: dict) -> ProvisionResult:
    try:
        return await _provision(session, provider, claims)
    except IntegrityError:
        # Two concurrent first logins: the loser re-reads the winner's rows.
        await session.rollback()
        return await _provision(session, provider, claims)


async def _provision(session: AsyncSession, provider: SSOProvider, claims: dict) -> ProvisionResult:
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise OIDCError("token", "no subject")
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or not issuer:
        raise OIDCError("token", "no issuer")
    email = check_access(provider, claims)
    role = mapped_role(provider, claims)
    if role is None:
        raise OIDCError("group_required", "no mapped group")

    ident = (
        await session.execute(
            select(UserIdentity).where(
                UserIdentity.provider_id == provider.id,
                UserIdentity.issuer == issuer,
                UserIdentity.subject == subject,
            )
        )
    ).scalar_one_or_none()

    if ident is not None:
        user = await session.get(User, ident.user_id)
        if user is None:
            raise OIDCError("no_account", "linked user no longer exists")
        if not user.is_active:
            raise OIDCError("inactive", "account is disabled")
        result = ProvisionResult(user=user)
        await _sync_role(session, user, role, result, provider)
        ident.last_login = _utcnow()
        if email:
            ident.email = email
        session.add(ident)
        await session.commit()
        return result

    if not email:
        raise OIDCError("email_missing", "identity provider sent no email")
    verified = email_is_verified(provider, claims)

    matches = list(
        (await session.execute(select(User).where(func.lower(User.email) == email).limit(2))).scalars()
    )
    if len(matches) > 1:
        # Two accounts differ only in email case: ambiguous, never guess which to link.
        raise OIDCError("not_linked", "several accounts share this email")
    existing = matches[0] if matches else None

    if existing is not None:
        if not provider.link_existing:
            raise OIDCError("not_linked", "an account with this email exists and linking is off")
        if not verified:
            raise OIDCError("email_unverified", "email is not verified")
        if existing.is_superuser or _role(existing.role) in (Role.ADMIN, Role.MANAGER):
            raise OIDCError("superuser_link_blocked", "privileged accounts are never linked automatically")
        if not existing.is_active:
            raise OIDCError("inactive", "account is disabled")
        result = ProvisionResult(user=existing, linked=True)
        await _sync_role(session, existing, role, result, provider)
        session.add(
            UserIdentity(
                user_id=existing.id,
                provider_id=provider.id,
                issuer=issuer,
                subject=subject,
                email=email,
                last_login=_utcnow(),
            )
        )
        await session.commit()
        return result

    if not provider.auto_provision:
        raise OIDCError("no_account", "no account and auto-provisioning is off")
    if not verified:
        raise OIDCError("email_unverified", "email is not verified")

    from ..passwords import password_helper

    user = User(
        email=email,
        # NOT NULL column: hash of a random secret nobody ever sees.
        hashed_password=password_helper.hash(secrets.token_urlsafe(48)),
        is_active=True,
        is_superuser=False,
        is_verified=True,
        role=role,
    )
    session.add(user)
    await session.flush()
    session.add(
        UserIdentity(
            user_id=user.id, provider_id=provider.id, issuer=issuer, subject=subject, email=email,
            last_login=_utcnow(),
        )
    )
    await session.commit()
    return ProvisionResult(user=user, created=True)


# --------------------------------------------------------------------------- #
# SSO-only mode
# --------------------------------------------------------------------------- #
def emergency_password_login() -> bool:
    return _truthy(os.getenv(EMERGENCY_ENV, "false"))


async def _setting(session: AsyncSession, key: str, default: str = "") -> str:
    from ...services import get_config_service

    return await get_config_service().get_setting(session, key, os.getenv(key, default))


async def enabled_providers(session: AsyncSession) -> list[SSOProvider]:
    rows = await session.execute(
        select(SSOProvider).where(SSOProvider.enabled == True).order_by(SSOProvider.label)  # noqa: E712
    )
    return list(rows.scalars().all())


async def sso_only_active(session: AsyncSession) -> bool:
    """SSO-only needs the capability, the setting and at least one enabled provider."""
    from ...licensing.gate import capability

    if not capability("sso"):
        return False
    if not _truthy(await _setting(session, SSO_ONLY_KEY, "false")):
        return False
    return bool(await enabled_providers(session))


async def break_glass_emails(session: AsyncSession) -> list[str]:
    raw = await _setting(session, BREAK_GLASS_KEY, "")
    return [e.strip().lower() for e in raw.replace(";", ",").split(",") if e.strip()]


async def is_break_glass(session: AsyncSession, user: User) -> bool:
    emails = await break_glass_emails(session)
    if emails:
        return (user.email or "").lower() in emails
    return bool(user.is_superuser)  # default: every superuser


async def password_login_allowed(session: AsyncSession, user: User) -> bool:
    if emergency_password_login():
        return True
    if not await sso_only_active(session):
        return True
    return await is_break_glass(session, user)


async def break_glass_candidates(session: AsyncSession, emails: list[str]) -> int:
    """How many active users could still sign in with a password under SSO-only."""
    stmt = select(func.count()).select_from(User).where(User.is_active == True)  # noqa: E712
    if emails:
        stmt = stmt.where(func.lower(User.email).in_([e.lower() for e in emails]))
    else:
        stmt = stmt.where(User.is_superuser == True)  # noqa: E712
    return int((await session.execute(stmt)).scalar() or 0)
