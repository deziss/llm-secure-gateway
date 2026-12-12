"""OIDC relying-party primitives: discovery, JWKS, code exchange, ID-token checks.

Everything network-bound goes through httpx (async). JWKS documents are parsed
with ``jwt.PyJWKSet``; ``jwt.PyJWKClient`` is deliberately not used because it
fetches with blocking urllib inside the event loop.

ID-token validation (OIDC Core 3.1.3.7):
  * the signing alg must be asymmetric and in the provider's allowlist: ``none``
    and every HMAC alg are refused outright, so a token can never be "signed"
    with the client secret or not at all;
  * signature against the issuer's JWKS (kid match, one refetch on a kid miss);
  * exact ``iss`` (or the Entra ``{tenantid}`` template filled from ``tid``);
  * ``aud`` contains the client id, and ``azp`` equals it when present or when
    there are several audiences;
  * ``exp``/``iat``/``nbf`` with 60 s leeway;
  * ``nonce`` equals the one sealed in the state cookie (constant-time).
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx
import jwt

from ... import config

logger = logging.getLogger(__name__)

# Only asymmetric algorithms: HS* would let anyone holding the client secret
# mint tokens, and "none" is unsigned.
ASYMMETRIC_ALGS = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)
LEEWAY_SECONDS = 60
HTTP_TIMEOUT = httpx.Timeout(10.0)
METADATA_TTL = 3600.0
JWKS_REFRESH_MIN_INTERVAL = 60.0
TENANT_PLACEHOLDER = "{tenantid}"

# Discovery, JWKS, token and userinfo documents are small; a hostile or broken
# IdP must not make the gateway buffer an unbounded body.
MAX_RESPONSE_BYTES = 1024 * 1024

# Tests swap this for httpx.MockTransport; production leaves it None.
_TRANSPORT: Optional[httpx.AsyncBaseTransport] = None


class OIDCError(Exception):
    """Validation or protocol failure. ``code`` is safe to show (sso_error=...)."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=HTTP_TIMEOUT,
        follow_redirects=False,
        transport=_TRANSPORT,
        headers={"Accept": "application/json", "User-Agent": "llm-gateway-sso"},
    )


def check_endpoint_url(url: Optional[str], what: str) -> str:
    """IdP endpoints must be https; plain http only for loopback or dev mode."""
    if not url or not isinstance(url, str):
        raise OIDCError("unavailable", f"identity provider metadata has no {what}")
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and parts.hostname and (
        parts.hostname in ("localhost", "127.0.0.1", "::1") or config.ALLOW_INSECURE_HTTP
    ):
        return url
    raise OIDCError("unavailable", f"{what} must be an https URL")


@dataclass
class ProviderMetadata:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: Optional[str] = None
    end_session_endpoint: Optional[str] = None
    token_endpoint_auth_methods_supported: list = field(default_factory=list)
    id_token_signing_alg_values_supported: list = field(default_factory=list)


@dataclass
class _Cached:
    metadata: ProviderMetadata
    fetched_at: float
    jwks: Optional[jwt.PyJWKSet] = None
    jwks_fetched_at: float = 0.0


_cache: dict[str, _Cached] = {}


def clear_cache(provider_id: Optional[str] = None) -> None:
    if provider_id is None:
        _cache.clear()
    else:
        _cache.pop(provider_id, None)


def discovery_url_for(provider) -> str:
    if provider.discovery_url:
        return provider.discovery_url
    issuer = provider.issuer.rstrip("/")
    if TENANT_PLACEHOLDER in issuer:
        # Entra multi-tenant: the metadata lives under /organizations (or /common).
        issuer = issuer.replace(TENANT_PLACEHOLDER, "organizations")
    return issuer + "/.well-known/openid-configuration"


class ResponseTooLarge(Exception):
    pass


async def capped_request(client: httpx.AsyncClient, method: str, url: str, **kwargs) -> tuple[int, str, bytes]:
    """(status, content-type, body) read in a stream, at most MAX_RESPONSE_BYTES.

    Raises httpx.HTTPError on transport failures, ResponseTooLarge past the cap.
    """
    async with client.stream(method, url, **kwargs) as resp:
        declared = resp.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
            raise ResponseTooLarge()
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf += chunk
            if len(buf) > MAX_RESPONSE_BYTES:
                raise ResponseTooLarge()
        return resp.status_code, resp.headers.get("content-type", ""), bytes(buf)


def _issuer_matches(configured: str, actual: str) -> bool:
    # Exact match only. Entra's /organizations metadata advertises the
    # "{tenantid}" template itself, so a templated issuer also compares equal.
    return configured == actual


async def fetch_json(client: httpx.AsyncClient, url: str) -> dict:
    try:
        status, _ctype, raw = await capped_request(client, "GET", url)
    except httpx.HTTPError as exc:
        raise OIDCError("unavailable", f"cannot reach {urlsplit(url).netloc}: {type(exc).__name__}") from exc
    except ResponseTooLarge as exc:
        raise OIDCError("unavailable", f"{urlsplit(url).netloc} sent a response over 1 MiB") from exc
    if status != 200:
        raise OIDCError("unavailable", f"{urlsplit(url).netloc} answered HTTP {status}")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise OIDCError("unavailable", "identity provider returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise OIDCError("unavailable", "identity provider returned unexpected JSON")
    return data


async def get_metadata(provider, *, force: bool = False) -> ProviderMetadata:
    cached = _cache.get(provider.id)
    now = time.monotonic()
    if cached and not force and now - cached.fetched_at < METADATA_TTL:
        return cached.metadata
    url = check_endpoint_url(discovery_url_for(provider), "discovery URL")
    async with http_client() as client:
        raw = await fetch_json(client, url)
    issuer = raw.get("issuer")
    if not isinstance(issuer, str) or not _issuer_matches(provider.issuer, issuer):
        # OIDC Discovery 4.3: the advertised issuer must equal the one we expect.
        raise OIDCError("unavailable", "discovery issuer does not match the configured issuer")
    md = ProviderMetadata(
        issuer=issuer,
        authorization_endpoint=check_endpoint_url(raw.get("authorization_endpoint"), "authorization_endpoint"),
        token_endpoint=check_endpoint_url(raw.get("token_endpoint"), "token_endpoint"),
        jwks_uri=check_endpoint_url(raw.get("jwks_uri"), "jwks_uri"),
        userinfo_endpoint=(
            check_endpoint_url(raw["userinfo_endpoint"], "userinfo_endpoint") if raw.get("userinfo_endpoint") else None
        ),
        end_session_endpoint=(
            check_endpoint_url(raw["end_session_endpoint"], "end_session_endpoint")
            if raw.get("end_session_endpoint")
            else None
        ),
        token_endpoint_auth_methods_supported=list(raw.get("token_endpoint_auth_methods_supported") or []),
        id_token_signing_alg_values_supported=list(raw.get("id_token_signing_alg_values_supported") or []),
    )
    _cache[provider.id] = _Cached(metadata=md, fetched_at=now)
    return md


async def get_jwks(provider, md: ProviderMetadata, *, force: bool = False) -> jwt.PyJWKSet:
    cached = _cache.get(provider.id)
    now = time.monotonic()
    if cached and cached.jwks is not None:
        fresh = now - cached.jwks_fetched_at < METADATA_TTL
        throttled = now - cached.jwks_fetched_at < JWKS_REFRESH_MIN_INTERVAL
        if (fresh and not force) or throttled:
            return cached.jwks
    async with http_client() as client:
        raw = await fetch_json(client, md.jwks_uri)
    try:
        jwks = jwt.PyJWKSet.from_dict(raw)
    except jwt.PyJWTError as exc:
        raise OIDCError("unavailable", "identity provider JWKS has no usable keys") from exc
    if cached is None:
        cached = _Cached(metadata=md, fetched_at=now)
        _cache[provider.id] = cached
    cached.jwks = jwks
    cached.jwks_fetched_at = now
    return jwks


def _pick_key(jwks: jwt.PyJWKSet, kid: Optional[str], alg: str) -> Optional[jwt.PyJWK]:
    candidates = [k for k in jwks.keys if getattr(k, "public_key_use", None) in (None, "sig")]
    if kid is not None:
        return next((k for k in candidates if k.key_id == kid), None)
    # No kid: only acceptable when exactly one signing key could match.
    matching = [k for k in candidates if getattr(k, "algorithm_name", alg) in (alg, None)]
    return matching[0] if len(matching) == 1 else None


def effective_algs(provider) -> set[str]:
    algs = {a for a in (provider.allowed_algs or ["RS256"]) if a in ASYMMETRIC_ALGS}
    return algs


async def validate_id_token(provider, md: ProviderMetadata, raw_token: str, expected_nonce: str) -> dict:
    if not raw_token or not isinstance(raw_token, str):
        raise OIDCError("token", "token response has no id_token")
    try:
        header = jwt.get_unverified_header(raw_token)
    except jwt.PyJWTError as exc:
        raise OIDCError("token", "id_token is not a JWS") from exc
    alg = header.get("alg")
    allowed = effective_algs(provider)
    if not isinstance(alg, str) or alg not in allowed:
        raise OIDCError("token", f"id_token alg {alg!r} is not allowed")

    kid = header.get("kid")
    jwks = await get_jwks(provider, md)
    key = _pick_key(jwks, kid, alg)
    if key is None:
        # Key rotation: refetch once (throttled) before giving up.
        jwks = await get_jwks(provider, md, force=True)
        key = _pick_key(jwks, kid, alg)
    if key is None:
        raise OIDCError("token", "no JWKS key matches the id_token")

    try:
        claims = jwt.decode(
            raw_token,
            key=key.key,
            algorithms=[alg],
            audience=provider.client_id,
            leeway=LEEWAY_SECONDS,
            options={
                "require": ["exp", "iat", "iss", "aud", "sub"],
                # Checked below so the Entra tenant template can be honoured.
                "verify_iss": False,
            },
        )
    except jwt.ExpiredSignatureError as exc:
        raise OIDCError("token", "id_token expired") from exc
    except jwt.InvalidAudienceError as exc:
        raise OIDCError("token", "id_token audience mismatch") from exc
    except jwt.PyJWTError as exc:
        raise OIDCError("token", f"id_token rejected: {type(exc).__name__}") from exc

    _check_issuer(provider, claims)

    aud = claims.get("aud")
    azp = claims.get("azp")
    if isinstance(aud, list) and len(aud) > 1 and azp is None:
        raise OIDCError("token", "id_token has several audiences but no azp")
    if azp is not None and azp != provider.client_id:
        raise OIDCError("token", "id_token azp mismatch")

    nonce = claims.get("nonce")
    if not isinstance(nonce, str) or not hmac.compare_digest(nonce.encode(), expected_nonce.encode()):
        raise OIDCError("token", "id_token nonce mismatch")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise OIDCError("token", "id_token has no subject")
    return claims


def _check_issuer(provider, claims: dict) -> None:
    iss = claims.get("iss")
    configured = provider.issuer
    if TENANT_PLACEHOLDER in configured:
        tid = claims.get("tid")
        if not isinstance(tid, str) or not tid:
            raise OIDCError("token", "id_token has no tid for a tenant-templated issuer")
        expected = configured.replace(TENANT_PLACEHOLDER, tid)
    else:
        expected = configured
    if not isinstance(iss, str) or iss != expected:
        raise OIDCError("token", "id_token issuer mismatch")


async def exchange_code(provider, md: ProviderMetadata, *, code: str, redirect_uri: str, verifier: str) -> dict:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    auth = None
    methods = md.token_endpoint_auth_methods_supported or ["client_secret_basic"]
    if provider.client_secret:
        if "client_secret_basic" in methods:
            auth = httpx.BasicAuth(provider.client_id, provider.client_secret)
        else:
            data["client_id"] = provider.client_id
            data["client_secret"] = provider.client_secret
    else:
        data["client_id"] = provider.client_id  # public client + PKCE
    async with http_client() as client:
        try:
            status, _ctype, raw = await capped_request(client, "POST", md.token_endpoint, data=data, auth=auth)
        except httpx.HTTPError as exc:
            raise OIDCError("unavailable", f"token endpoint unreachable: {type(exc).__name__}") from exc
        except ResponseTooLarge as exc:
            raise OIDCError("token", "token endpoint sent a response over 1 MiB") from exc
    if status != 200:
        # Never echo the IdP body: it may contain the code or secrets in odd IdPs.
        raise OIDCError("token", f"token endpoint answered HTTP {status}")
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise OIDCError("token", "token endpoint returned invalid JSON") from exc
    if not isinstance(body, dict) or not body.get("id_token"):
        raise OIDCError("token", "token response has no id_token")
    return body


async def fetch_userinfo(md: ProviderMetadata, access_token: Optional[str], subject: str) -> dict:
    if not md.userinfo_endpoint or not access_token:
        return {}
    async with http_client() as client:
        try:
            status, ctype, raw = await capped_request(
                client, "GET", md.userinfo_endpoint, headers={"Authorization": f"Bearer {access_token}"}
            )
        except (httpx.HTTPError, ResponseTooLarge):
            return {}
    if status != 200 or "json" not in ctype:
        return {}
    try:
        info = json.loads(raw)
    except ValueError:
        return {}
    # OIDC Core 5.3.2: userinfo sub must equal the ID token sub, else discard it.
    if not isinstance(info, dict) or info.get("sub") != subject:
        return {}
    return info


def claim_path(claims: dict, path: Optional[str]) -> Any:
    """Resolve a dotted claim path such as ``realm_access.roles``."""
    if not path:
        return None
    if path in claims:  # URL-style claim names contain dots (Okta/Auth0 namespaces)
        return claims[path]
    cur: Any = claims
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def claim_list(claims: dict, path: Optional[str]) -> list[str]:
    value = claim_path(claims, path)
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if isinstance(v, (str, int))]
    return []


async def complete_login(provider, *, code: str, redirect_uri: str, verifier: str, nonce: str) -> dict:
    """Code -> tokens -> validated claims (userinfo-merged). Returns claims."""
    md = await get_metadata(provider)
    tokens = await exchange_code(provider, md, code=code, redirect_uri=redirect_uri, verifier=verifier)
    claims = await validate_id_token(provider, md, tokens["id_token"], nonce)
    email_claim = provider.email_claim or "email"
    needs_userinfo = claim_path(claims, email_claim) is None or (
        provider.groups_claim and claim_path(claims, provider.groups_claim) is None
    )
    if needs_userinfo:
        info = await fetch_userinfo(md, tokens.get("access_token"), claims["sub"])
        # ID-token claims win; userinfo only fills gaps (never iss/aud/sub/nonce).
        for k, v in info.items():
            if k not in claims and k not in ("iss", "aud", "sub", "nonce", "azp", "exp", "iat"):
                claims[k] = v
    return claims


async def probe(provider) -> dict:
    """Admin "Test" button: discovery + JWKS, never a login."""
    clear_cache(provider.id)
    md = await get_metadata(provider, force=True)
    jwks = await get_jwks(provider, md, force=True)
    warnings: list[str] = []
    advertised = set(md.id_token_signing_alg_values_supported or [])
    allowed = effective_algs(provider)
    if advertised and not (advertised & allowed):
        warnings.append(
            f"The provider signs ID tokens with {sorted(advertised)}, none of which is allowed here."
        )
    if provider.rp_logout and not md.end_session_endpoint:
        warnings.append("RP-initiated logout is on but the provider has no end_session_endpoint.")
    if TENANT_PLACEHOLDER in provider.issuer and not provider.allowed_tenants:
        warnings.append("A {tenantid} issuer needs at least one allowed tenant.")
    return {
        "ok": True,
        "issuer": md.issuer,
        "authorization_endpoint": md.authorization_endpoint,
        "token_endpoint": md.token_endpoint,
        "userinfo_endpoint": md.userinfo_endpoint,
        "end_session_endpoint": md.end_session_endpoint,
        "signing_keys": len(jwks.keys),
        "signing_algs": sorted(advertised),
        "warnings": warnings,
    }
