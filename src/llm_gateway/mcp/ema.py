"""Enterprise-Managed Authorization: the ``jwt-bearer`` grant with an ID-JAG (2.6.0 M5).

An enterprise IdP the operator trusts issues an *Identity Assertion JWT
Authorization Grant* (ID-JAG, ``typ: oauth-id-jag+jwt``) for a user and an MCP
client. The client presents it at ``POST /oauth/token`` with
``grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer`` and gets a gateway
access token without a consent screen: the IdP's policy is the consent.

Checks, all required:

* the issuer is listed in ``MCP_TRUSTED_ISSUERS`` (JSON list of
  ``{"issuer": ..., "jwks_uri": ..., "trust_email": false, "allow_private": false}``;
  without ``jwks_uri`` it is discovered from the issuer's metadata);
* the signature verifies against that issuer's JWKS (asymmetric algorithms
  only, fetched through the SSRF guard and cached; an unknown ``kid`` refetches
  at most once a minute);
* ``typ`` is ``oauth-id-jag+jwt``; ``aud`` is this gateway's issuer;
  ``client_id`` equals the authenticated client; ``exp``/``iat`` are current and
  the assertion lives at most an hour; ``jti`` is new (replays are refused,
  tracked in the single-use transients table);
* ``resource`` (claim or form) names one of this gateway's MCP endpoints.

The user is the gateway user linked to (issuer, sub) through SSO
(``user_identity``), else the active user whose email matches a verified
``email`` claim (``email_verified: true``, or ``trust_email`` on the issuer).
Nobody is provisioned here.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Optional

import jwt
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from . import tokens as tk
from .ssrf import private_upstreams_enabled

logger = logging.getLogger(__name__)

GRANT_JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
ID_JAG_TYP = "oauth-id-jag+jwt"
KIND_JAG_JTI = "id_jag_jti"
ALLOWED_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA")
MAX_LIFETIME_S = 3600
MAX_ASSERTION_BYTES = 16 * 1024
JWKS_TTL_S = 600
JWKS_REFETCH_MIN_S = 60


class EmaError(Exception):
    def __init__(self, error: str, description: str):
        super().__init__(description)
        self.error = error
        self.description = description


def trusted_issuers() -> dict[str, dict]:
    raw = (os.getenv("MCP_TRUSTED_ISSUERS") or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        logger.error("MCP_TRUSTED_ISSUERS is not valid JSON; the jwt-bearer grant stays off")
        return {}
    out: dict[str, dict] = {}
    for entry in data if isinstance(data, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("issuer"), str) and entry["issuer"].startswith(
                ("https://", "http://")):
            out[entry["issuer"]] = entry
    return out


def enabled() -> bool:
    return tk.oauth_enabled() and bool(trusted_issuers())


# --------------------------------------------------------------------------- #
# JWKS
# --------------------------------------------------------------------------- #
_jwks_cache: dict[str, tuple[float, float, jwt.PyJWKSet]] = {}  # issuer -> (expires, fetched, set)


def reset_cache() -> None:
    _jwks_cache.clear()


def _allow_private(entry: dict) -> bool:
    return bool(entry.get("allow_private")) and private_upstreams_enabled()


async def _jwks_uri(entry: dict) -> str:
    from .upstream_oauth import UpstreamOAuthError, fetch_json

    if isinstance(entry.get("jwks_uri"), str) and entry["jwks_uri"]:
        return entry["jwks_uri"]
    issuer = entry["issuer"].rstrip("/")
    for url in (f"{issuer}/.well-known/openid-configuration", f"{issuer}/.well-known/oauth-authorization-server"):
        try:
            doc = await fetch_json(url, allow_private=_allow_private(entry))
        except UpstreamOAuthError:
            continue
        if doc and doc.get("issuer") == entry["issuer"] and isinstance(doc.get("jwks_uri"), str):
            return doc["jwks_uri"]
    raise EmaError("invalid_grant", "the issuer's signing keys could not be found")


async def _jwks(entry: dict, *, force: bool = False) -> jwt.PyJWKSet:
    from .upstream_oauth import UpstreamOAuthError, fetch_json

    iss = entry["issuer"]
    hit = _jwks_cache.get(iss)
    now = time.monotonic()
    if hit and hit[0] > now and not (force and now - hit[1] >= JWKS_REFETCH_MIN_S):
        return hit[2]
    try:
        doc = await fetch_json(await _jwks_uri(entry), allow_private=_allow_private(entry))
    except UpstreamOAuthError as exc:
        if hit:
            return hit[2]
        raise EmaError("invalid_grant", "the issuer's signing keys could not be fetched") from exc
    try:
        keys = jwt.PyJWKSet.from_dict(doc or {})
    except jwt.PyJWTError as exc:
        if hit:
            return hit[2]
        raise EmaError("invalid_grant", "the issuer's signing keys are unusable") from exc
    _jwks_cache[iss] = (now + JWKS_TTL_S, now, keys)
    return keys


def _find_key(keys: jwt.PyJWKSet, kid: str) -> Optional[jwt.PyJWK]:
    for k in keys.keys:
        if k.key_id == kid:
            return k
    return None


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
async def validate_id_jag(session, assertion: str, *, client_id: str) -> dict:
    """Verified claims of an ID-JAG, or EmaError(invalid_grant). Records the jti (single use)."""
    our_issuer = tk.issuer()
    if our_issuer is None:
        raise EmaError("invalid_grant", "OAuth is not enabled")
    if not isinstance(assertion, str) or not assertion or len(assertion) > MAX_ASSERTION_BYTES:
        raise EmaError("invalid_request", "assertion is missing or too large")
    try:
        header = jwt.get_unverified_header(assertion)
        unverified = jwt.decode(assertion, options={"verify_signature": False})
    except jwt.PyJWTError as exc:
        raise EmaError("invalid_grant", "assertion is not a JWT") from exc
    if str(header.get("typ", "")).lower() != ID_JAG_TYP:
        raise EmaError("invalid_grant", f"assertion typ must be {ID_JAG_TYP}")
    alg = header.get("alg")
    if alg not in ALLOWED_ALGS:
        raise EmaError("invalid_grant", "assertion algorithm is not allowed")
    iss = unverified.get("iss")
    entry = trusted_issuers().get(iss) if isinstance(iss, str) else None
    if entry is None:
        raise EmaError("invalid_grant", "assertion issuer is not trusted")
    kid = header.get("kid")
    keys = await _jwks(entry)
    key = _find_key(keys, kid) if isinstance(kid, str) else (keys.keys[0] if len(keys.keys) == 1 else None)
    if key is None and isinstance(kid, str):
        key = _find_key(await _jwks(entry, force=True), kid)
    if key is None:
        raise EmaError("invalid_grant", "assertion signing key is unknown")
    try:
        claims = jwt.decode(
            assertion, key.key, algorithms=[alg], audience=our_issuer, issuer=iss, leeway=30,
            options={"require": ["iss", "sub", "aud", "exp", "iat", "jti"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise EmaError("invalid_grant", "assertion expired") from exc
    except jwt.InvalidAudienceError as exc:
        raise EmaError("invalid_grant", "assertion audience is not this gateway") from exc
    except jwt.PyJWTError as exc:
        raise EmaError("invalid_grant", "assertion is invalid") from exc
    now = int(time.time())
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, int) or not isinstance(iat, int) or iat > now + 60 or exp - iat > MAX_LIFETIME_S:
        raise EmaError("invalid_grant", "assertion lifetime is invalid")
    if claims.get("client_id") != client_id:
        raise EmaError("invalid_grant", "assertion was issued for another client")
    sub, jti = claims.get("sub"), claims.get("jti")
    if not isinstance(sub, str) or not sub or not isinstance(jti, str) or not jti or len(jti) > 256:
        raise EmaError("invalid_grant", "assertion sub or jti is invalid")
    jti_key = f"{iss}\x1f{jti}"
    from .models import McpOAuthTransient

    if await session.get(McpOAuthTransient, tk.sha256_hex(jti_key)) is not None:
        raise EmaError("invalid_grant", "assertion was already used")
    try:  # the insert is the atomic check: two replicas racing on one jti, one wins
        await tk.put_transient(session, KIND_JAG_JTI, jti_key, {"iss": iss, "sub": sub},
                               max(60, exp - now + 60))
    except IntegrityError as exc:
        await session.rollback()
        raise EmaError("invalid_grant", "assertion was already used") from exc
    claims["_trusted_entry"] = entry
    return claims


async def map_user(session, claims: dict):
    """The active gateway user for (iss, sub) via SSO identities, else by a verified email."""
    from ..auth.models import User, UserIdentity

    iss, sub = claims["iss"], claims["sub"]
    ident = (await session.execute(
        select(UserIdentity).where(UserIdentity.issuer == iss, UserIdentity.subject == sub)
    )).scalars().first()
    user = None
    if ident is not None:
        user = await session.get(User, ident.user_id)
    else:
        entry = claims.get("_trusted_entry") or {}
        email = claims.get("email")
        verified = claims.get("email_verified") in (True, "true") or bool(entry.get("trust_email"))
        if isinstance(email, str) and "@" in email and verified:
            user = (await session.execute(
                select(User).where(func.lower(User.email) == email.strip().lower())
            )).scalars().first()
    if user is None or not user.is_active:
        return None
    return user


async def default_owner(session, user) -> Optional[str]:
    """The project a jwt-bearer grant acts for: the user's own active project (personal one first)."""
    from ..models import Owner, OwnerType

    rows = (await session.execute(
        select(Owner).where(Owner.user_id == str(user.id), Owner.is_active == True)  # noqa: E712
        .order_by(Owner.name)
    )).scalars().all()
    if not rows:
        return None
    personal = [o for o in rows if o.type == OwnerType.USER]
    return (personal or rows)[0].id


def resource_claim(claims: dict) -> Optional[str]:
    res = claims.get("resource")
    if isinstance(res, list) and len(res) == 1:
        res = res[0]
    return res if isinstance(res, str) and res else None


def scope_claim(claims: dict) -> Optional[str]:
    sc = claims.get("scope")
    return sc if isinstance(sc, str) else None
