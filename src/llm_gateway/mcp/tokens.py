"""Tokens the gateway issues to MCP clients (2.6.0 M3).

* **Access tokens** are ES256 JWTs (RFC 9068 ``typ: at+jwt``), 600 s, with
  ``aud`` set to exactly one canonical MCP resource (``<MCP_PUBLIC_URL>/mcp``
  or ``<MCP_PUBLIC_URL>/mcp/<slug>``, RFC 8707). Verification accepts ES256
  only, so an HS256 token signed with a guessed secret or an ``alg: none``
  token never validates.
* **Signing keys** live in ``mcp_signing_keys`` with the private PEM encrypted
  (``EncryptedString``). The active key rotates every
  ``MCP_OAUTH_KEY_ROTATION_DAYS`` (default 90). Automatic keys use a
  deterministic kid per rotation slot, so replicas racing to create one insert
  the same primary key: one wins, the others re-read it.
* **Refresh tokens** are opaque 256-bit values stored as SHA-256 only. Every
  use rotates them; presenting a rotated token again revokes the whole grant
  (OAuth 2.1 refresh token reuse detection).
* **Transients** (authorization requests, codes) are single-use rows consumed
  with ``UPDATE ... WHERE consumed_at IS NULL`` and a rowcount check, because
  Redis is optional and two replicas must never both redeem one code.

Revocation is checked on every request through a 30 s cache of the grant's
state (revoked, user deactivated, client disabled); revoking through the
gateway clears the entry locally and over the cache bus.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import os
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import cache_bus
from ..cache import TTLCache
from .models import McpOAuthClient, McpOAuthGrant, McpOAuthRefreshToken, McpOAuthTransient, McpSigningKey

logger = logging.getLogger(__name__)

ALG = "ES256"
TOKEN_TYPE = "at+jwt"
SCOPE_TOOLS = "mcp:tools"
SUPPORTED_SCOPES: tuple[str, ...] = (SCOPE_TOOLS,)
ACCESS_TOKEN_TTL = 600


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def refresh_ttl() -> timedelta:
    return timedelta(days=_int_env("MCP_OAUTH_REFRESH_TTL_DAYS", 30, 1, 365))


def rotation_period() -> timedelta:
    return timedelta(days=_int_env("MCP_OAUTH_KEY_ROTATION_DAYS", 90, 1, 3650))


# --------------------------------------------------------------------------- #
# Public URL, issuer and resources
# --------------------------------------------------------------------------- #
def is_loopback_host(host: str) -> bool:
    host = (host or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def public_url() -> Optional[str]:
    """Normalised ``MCP_PUBLIC_URL`` (``scheme://host[:port]``), or None when OAuth must stay off.

    https is required; plain http only for a loopback host (local development).
    A path, query, fragment or credentials disable OAuth: the gateway serves
    ``/mcp`` and the well-known documents at the root of its origin.
    """
    raw = (os.getenv("MCP_PUBLIC_URL") or "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if not host or parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.path not in ("", "/"):
        return None
    if scheme != "https" and not (scheme == "http" and is_loopback_host(host)):
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc += f":{port}"
    return f"{scheme}://{netloc}"


def oauth_enabled() -> bool:
    return public_url() is not None


def issuer() -> Optional[str]:
    return public_url()


def mcp_path_for(path: str) -> Optional[str]:
    """``/mcp`` or ``/mcp/<slug>`` for a request path (trailing slash ignored)."""
    from .registry import valid_slug

    path = path.rstrip("/") or "/"
    if path == "/mcp":
        return path
    if path.startswith("/mcp/"):
        slug = path[len("/mcp/"):]
        if "/" not in slug and valid_slug(slug):
            return path
    return None


def resource_for_path(path: str) -> Optional[str]:
    base = public_url()
    mp = mcp_path_for(path)
    if base is None or mp is None:
        return None
    return base + mp


def path_for_resource(resource: str) -> Optional[str]:
    """Inverse of :func:`resource_for_path` (exact match against our origin)."""
    base = public_url()
    if base is None or not isinstance(resource, str) or not resource.startswith(base + "/"):
        return None
    return mcp_path_for(resource[len(base):]) if resource == resource.rstrip("/") else None


def resource_metadata_url(path: str) -> Optional[str]:
    base = public_url()
    mp = mcp_path_for(path) or "/mcp"
    return None if base is None else f"{base}/.well-known/oauth-protected-resource{mp}"


# --------------------------------------------------------------------------- #
# Signing keys
# --------------------------------------------------------------------------- #
_active_cache = TTLCache(ttl_seconds=300.0, max_size=1)
_public_cache = TTLCache(ttl_seconds=300.0, max_size=256)


def reset_key_caches() -> None:
    _active_cache.clear()
    _public_cache.clear()


def _b64url_uint(n: int, length: int = 32) -> str:
    return base64.urlsafe_b64encode(n.to_bytes(length, "big")).rstrip(b"=").decode("ascii")


def public_jwk(public_key: ec.EllipticCurvePublicKey, kid: str) -> dict:
    nums = public_key.public_numbers()
    return {"kty": "EC", "crv": "P-256", "x": _b64url_uint(nums.x), "y": _b64url_uint(nums.y),
            "kid": kid, "use": "sig", "alg": ALG}


def _load_private(pem: str) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("MCP signing key is not P-256")
    return key


async def _create_key(session: AsyncSession, kid: str) -> Optional[McpSigningKey]:
    """Insert a fresh key under ``kid``; None when another replica inserted it first."""
    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode("ascii")
    now = _utcnow()
    row = McpSigningKey(kid=kid, alg=ALG, private_key_enc=pem, public_jwk=public_jwk(private.public_key(), kid),
                        created_at=now, activated_at=now)
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return None
    return row


async def _newest_active(session: AsyncSession) -> Optional[McpSigningKey]:
    rows = (await session.execute(
        select(McpSigningKey).where(McpSigningKey.retired_at.is_(None)).order_by(McpSigningKey.created_at.desc())
        .execution_options(populate_existing=True)
    )).scalars().all()
    return rows[0] if rows else None


async def _retire_others(session: AsyncSession, keep_kid: str) -> None:
    now = _utcnow()
    # Retired keys stay in the JWKS a day: far longer than any token they signed.
    await session.execute(
        update(McpSigningKey)
        .where(McpSigningKey.kid != keep_kid, McpSigningKey.retired_at.is_(None))
        .values(retired_at=now, expires_at=now + timedelta(days=1))
    )
    await session.commit()


async def get_active_key(session: AsyncSession) -> tuple[str, ec.EllipticCurvePrivateKey]:
    hit, cached = _active_cache.get("active")
    if hit:
        return cached
    period = rotation_period()
    row = await _newest_active(session)
    if row is None or row.created_at < _utcnow() - period:
        slot = int(time.time() // period.total_seconds())
        created = await _create_key(session, f"es256-{slot}")
        if created is None:  # another replica won the slot, or it was force-rotated away
            row = await _newest_active(session)
            if row is None or row.created_at < _utcnow() - period:
                created = await _create_key(session, f"es256-{slot}-{secrets.token_hex(4)}")
        if created is not None:
            row = created
        await _retire_others(session, row.kid)
    value = (row.kid, _load_private(row.private_key_enc))
    _active_cache.set("active", value)
    return value


async def rotate_signing_key(session: AsyncSession) -> str:
    """Force a new active key now (e.g. after a suspected key leak)."""
    slot = int(time.time() // rotation_period().total_seconds())
    row = await _create_key(session, f"es256-{slot}-{secrets.token_hex(4)}")
    if row is None:  # pragma: no cover - random kid collision
        raise RuntimeError("could not create a signing key")
    await _retire_others(session, row.kid)
    reset_key_caches()
    cache_bus.publish_invalidation("mcp.signing_keys")
    return row.kid


async def jwks(session: AsyncSession) -> dict:
    await get_active_key(session)  # make sure one exists
    now = _utcnow()
    rows = (await session.execute(select(McpSigningKey))).scalars().all()
    keys = [dict(r.public_jwk) for r in rows if r.expires_at is None or r.expires_at > now]
    return {"keys": keys}


async def _public_key(session: AsyncSession, kid: str) -> Optional[ec.EllipticCurvePublicKey]:
    hit, cached = _public_cache.get(kid)
    if hit:
        return cached
    row = await session.get(McpSigningKey, kid)
    key = None
    if row is not None and (row.expires_at is None or row.expires_at > _utcnow()):
        jwk = row.public_jwk or {}
        try:
            key = jwt.algorithms.ECAlgorithm.from_jwk(jwk)
        except Exception:  # pragma: no cover - corrupt row
            logger.warning("mcp oauth: unusable public key for kid %s", kid)
            key = None
        if key is not None and not isinstance(key, ec.EllipticCurvePublicKey):
            key = None
    # Unknown kids are cached too (shorter), so random kids cannot hammer the DB.
    _public_cache.set(kid, key, ttl=300.0 if key is not None else 30.0)
    return key


cache_bus.register("mcp.signing_keys", _public_cache)


# --------------------------------------------------------------------------- #
# Access tokens
# --------------------------------------------------------------------------- #
async def mint_access_token(session: AsyncSession, *, resource: str, user_id: Any, client_id: str,
                            scopes: list[str], owner_id: Optional[str], gid: str) -> tuple[str, int]:
    kid, private = await get_active_key(session)
    now = int(time.time())
    claims = {
        "iss": issuer(),
        "aud": resource,
        "sub": str(user_id),
        "client_id": client_id,
        "scope": " ".join(scopes),
        "owner_id": owner_id,
        "gid": gid,
        "jti": secrets.token_urlsafe(16),
        "iat": now,
        "exp": now + ACCESS_TOKEN_TTL,
    }
    token = jwt.encode(claims, private, algorithm=ALG, headers={"kid": kid, "typ": TOKEN_TYPE})
    return token, ACCESS_TOKEN_TTL


async def decode_access_token(session: AsyncSession, token: str, *, audience: Optional[str]) -> Optional[dict]:
    """Signature, header and claim checks only (no revocation). ``audience=None`` skips aud (revoke endpoint)."""
    iss = issuer()
    if iss is None or not isinstance(token, str) or len(token) > 8192:
        return None
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        return None
    if header.get("alg") != ALG or str(header.get("typ", "")).lower() not in (TOKEN_TYPE, "application/at+jwt"):
        return None
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid or len(kid) > 64:
        return None
    key = await _public_key(session, kid)
    if key is None:
        return None
    options: dict[str, Any] = {"require": ["exp", "iat", "iss", "aud", "sub", "jti"]}
    if audience is None:
        options["verify_aud"] = False
    try:
        claims = jwt.decode(token, key, algorithms=[ALG], audience=audience, issuer=iss, options=options, leeway=30)
    except jwt.PyJWTError:
        return None
    if not isinstance(claims.get("aud"), str) or not isinstance(claims.get("gid"), str):
        return None
    if audience is not None and claims["aud"] != audience:
        return None
    if not isinstance(claims.get("client_id"), str):
        return None
    return claims


# --------------------------------------------------------------------------- #
# Grants: revocation state (cached ~30 s)
# --------------------------------------------------------------------------- #
_grant_cache = TTLCache(ttl_seconds=30.0, max_size=10_000)
cache_bus.register("mcp.grants", _grant_cache)


def invalidate_grant(gid: Optional[str] = None) -> None:
    if gid:
        _grant_cache.invalidate(gid)
    else:
        _grant_cache.clear()
    cache_bus.publish_invalidation("mcp.grants", gid)


async def grant_is_active(session: AsyncSession, gid: str) -> bool:
    hit, cached = _grant_cache.get(gid)
    if hit:
        return bool(cached)
    from ..auth.models import User

    row = (await session.execute(
        select(McpOAuthGrant.revoked_at, User.is_active, McpOAuthClient.disabled)
        .join(User, User.id == McpOAuthGrant.user_id)
        .join(McpOAuthClient, McpOAuthClient.client_id == McpOAuthGrant.client_id)
        .where(McpOAuthGrant.id == gid)
    )).first()
    active = bool(row is not None and row[0] is None and row[1] and not row[2])
    _grant_cache.set(gid, active)
    return active


async def revoke_grant(session: AsyncSession, gid: str, reason: str) -> bool:
    """Revoke a grant and every refresh token under it. The caller commits."""
    now = _utcnow()
    res = await session.execute(
        update(McpOAuthGrant).where(McpOAuthGrant.id == gid, McpOAuthGrant.revoked_at.is_(None))
        .values(revoked_at=now, revoked_reason=reason[:64])
    )
    await session.execute(
        update(McpOAuthRefreshToken)
        .where(McpOAuthRefreshToken.grant_id == gid, McpOAuthRefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    invalidate_grant(gid)
    if res.rowcount:
        logger.warning("mcp oauth: grant %s revoked (%s)", gid, reason)
    return bool(res.rowcount)


def new_grant_id() -> str:
    return "g_" + uuid.uuid4().hex


# --------------------------------------------------------------------------- #
# Refresh tokens
# --------------------------------------------------------------------------- #
class RefreshError(Exception):
    """invalid_grant for the token endpoint (never says why, to the client)."""


def issue_refresh_token(session: AsyncSession, gid: str, parent_hash: Optional[str] = None) -> str:
    raw = "mcprt_" + secrets.token_urlsafe(32)  # 256 bits
    now = _utcnow()
    session.add(McpOAuthRefreshToken(token_hash=sha256_hex(raw), grant_id=gid, parent_hash=parent_hash,
                                     issued_at=now, expires_at=now + refresh_ttl()))
    return raw


async def rotate_refresh_token(session: AsyncSession, raw: str, client_id: str) -> tuple[McpOAuthGrant, str]:
    """Spend ``raw`` and return (grant, new refresh token). Reuse revokes the grant. Commits."""
    if not isinstance(raw, str) or not raw or len(raw) > 256:
        raise RefreshError("invalid refresh token")
    h = sha256_hex(raw)
    now = _utcnow()
    res = await session.execute(
        update(McpOAuthRefreshToken)
        .where(McpOAuthRefreshToken.token_hash == h, McpOAuthRefreshToken.used_at.is_(None),
               McpOAuthRefreshToken.revoked_at.is_(None), McpOAuthRefreshToken.expires_at > now)
        .values(used_at=now)
    )
    row = (await session.execute(
        select(McpOAuthRefreshToken).where(McpOAuthRefreshToken.token_hash == h)
        .execution_options(populate_existing=True)
    )).scalars().first()
    if res.rowcount != 1:
        if row is not None and row.used_at is not None:
            # A rotated token came back: someone holds a copy. Kill the whole grant.
            await revoke_grant(session, row.grant_id, "refresh_token_reuse")
            await session.commit()
        raise RefreshError("invalid refresh token")
    grant = (await session.execute(
        select(McpOAuthGrant).where(McpOAuthGrant.id == row.grant_id).execution_options(populate_existing=True)
    )).scalars().first()
    if grant is None or grant.client_id != client_id:
        if grant is not None:
            await revoke_grant(session, grant.id, "refresh_token_wrong_client")
        await session.commit()
        raise RefreshError("invalid refresh token")
    if grant.revoked_at is not None or not await grant_is_active(session, grant.id):
        await session.commit()
        raise RefreshError("invalid refresh token")
    new_raw = issue_refresh_token(session, grant.id, parent_hash=h)
    grant.last_used_at = now
    session.add(grant)
    await session.commit()
    return grant, new_raw


# --------------------------------------------------------------------------- #
# Single-use transients
# --------------------------------------------------------------------------- #
KIND_AUTHZ_REQUEST = "authz_request"
KIND_AUTH_CODE = "auth_code"


async def put_transient(session: AsyncSession, kind: str, raw_key: str, payload: dict, ttl_s: int) -> None:
    now = _utcnow()
    session.add(McpOAuthTransient(key_hash=sha256_hex(raw_key), kind=kind, payload=payload,
                                  created_at=now, expires_at=now + timedelta(seconds=ttl_s)))
    await session.commit()


async def peek_transient(session: AsyncSession, kind: str, raw_key: str) -> Optional[dict]:
    if not isinstance(raw_key, str) or not raw_key or len(raw_key) > 256:
        return None
    row = (await session.execute(
        select(McpOAuthTransient).where(McpOAuthTransient.key_hash == sha256_hex(raw_key))
        .execution_options(populate_existing=True)
    )).scalars().first()
    if row is None or row.kind != kind or row.consumed_at is not None or row.expires_at <= _utcnow():
        return None
    return dict(row.payload or {})


async def consume_transient(session: AsyncSession, kind: str, raw_key: str) -> tuple[str, Optional[dict]]:
    """Atomically spend a one-time value: ("ok", payload) | ("replayed", payload) | ("missing", None)."""
    if not isinstance(raw_key, str) or not raw_key or len(raw_key) > 256:
        return "missing", None
    h = sha256_hex(raw_key)
    now = _utcnow()
    res = await session.execute(
        update(McpOAuthTransient)
        .where(McpOAuthTransient.key_hash == h, McpOAuthTransient.kind == kind,
               McpOAuthTransient.consumed_at.is_(None), McpOAuthTransient.expires_at > now)
        .values(consumed_at=now)
    )
    await session.commit()
    row = (await session.execute(
        select(McpOAuthTransient).where(McpOAuthTransient.key_hash == h).execution_options(populate_existing=True)
    )).scalars().first()
    if res.rowcount == 1 and row is not None:
        return "ok", dict(row.payload or {})
    if row is not None and row.kind == kind and row.consumed_at is not None:
        return "replayed", dict(row.payload or {})
    return "missing", None
