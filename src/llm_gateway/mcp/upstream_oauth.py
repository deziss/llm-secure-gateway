"""OAuth toward upstream MCP servers (2.6.0 M4/M5): the gateway as an OAuth *client*.

Modes (``McpServer.auth_mode``):

``client_credentials``
    One token for the whole gateway. The token endpoint comes from
    ``auth_config["token_endpoint"]`` (air-gapped override) or discovery.
    Cached in memory until 60 s before it expires; concurrent callers share one
    fetch (single flight, per server).

``oauth_user``
    Each gateway user connects their own upstream account. Only a signed-in
    user can start it, from the gateway UI, with a CSRF-protected POST
    (``/auth/mcp/upstream/{slug}/connect``): an MCP client can never trigger it
    by redirecting someone, which is the confused-deputy protection. PKCE S256,
    ``state`` bound to (user, server) in a single-use transient, ``resource`` =
    the upstream's canonical URL (RFC 8707), and the callback checks ``iss``
    (RFC 9207). Tokens are stored encrypted in ``mcp_upstream_tokens``.
    Refresh takes ``SELECT ... FOR UPDATE`` on Postgres (an asyncio lock
    elsewhere) so replicas and coroutines refresh once.

``token_exchange`` (RFC 8693)
    The gateway signs a short ES256 assertion about the user with its own MCP
    signing key (published at ``/oauth/jwks.json``) and exchanges it at the
    upstream authorization server for an access token. Cached per user.

Discovery: ``auth_config["authorization_server"]`` (issuer) or the upstream's
protected resource metadata (RFC 9728: the ``resource_metadata`` of its 401,
else the well-known URLs), then the authorization server metadata (RFC 8414 /
OIDC). Every fetch goes through the SSRF guard (vetted, pinned addresses, no
redirects, size and time caps).

The caller's own token is never sent upstream (no token passthrough).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlencode, urlsplit, urlunsplit, quote

import httpx
from sqlmodel import select

from .ssrf import PinnedTransport, SSRFError, effective_allow_private, read_capped, validate_url

logger = logging.getLogger(__name__)

MAX_DOC_BYTES = 256 * 1024
HTTP_TIMEOUT_S = 10.0
EXPIRY_SKEW_S = 60
DISCOVERY_TTL_S = 3600
USER_TOKEN_CACHE_S = 60  # disconnects on another replica take effect within this
STATE_TTL_S = 600
ASSERTION_TTL_S = 120

KIND_UPSTREAM_STATE = "upstream_state"

GRANT_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
TOKEN_TYPE_JWT = "urn:ietf:params:oauth:token-type:jwt"
TOKEN_TYPE_ID_TOKEN = "urn:ietf:params:oauth:token-type:id_token"
TOKEN_TYPE_ACCESS = "urn:ietf:params:oauth:token-type:access_token"
SUBJECT_TOKEN_TYPES = (TOKEN_TYPE_JWT, TOKEN_TYPE_ID_TOKEN)

CLIENT_AUTH_METHODS = ("client_secret_basic", "client_secret_post", "none")
REGISTRATION_MODES = ("auto", "cimd", "preregistered", "dcr")


class UpstreamOAuthError(Exception):
    """Upstream OAuth failed (configuration, discovery, or the token endpoint)."""


class NotConnected(UpstreamOAuthError):
    """The user has no (usable) upstream account for an ``oauth_user`` server."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- #
# HTTP through the SSRF guard
# --------------------------------------------------------------------------- #
# Tests swap this for a factory returning PinnedTransport(inner=MockTransport(...)).
_transport_factory = None


def set_transport_factory(factory) -> None:
    global _transport_factory
    _transport_factory = factory


def _client(allow_private: bool) -> httpx.AsyncClient:
    transport = _transport_factory(allow_private) if _transport_factory else PinnedTransport(allow_private=allow_private)
    return httpx.AsyncClient(transport=transport, follow_redirects=False, timeout=HTTP_TIMEOUT_S, trust_env=False)


def _check(url: str, allow_private: bool) -> None:
    try:
        validate_url(url, allow_private=allow_private)
    except SSRFError as exc:
        raise UpstreamOAuthError(f"URL not allowed: {exc}") from exc


async def _request(method: str, url: str, *, allow_private: bool, **kwargs) -> tuple[int, httpx.Headers, bytes]:
    _check(url, allow_private)
    try:
        async with _client(allow_private) as client:
            async with client.stream(method, url, **kwargs) as resp:
                body = await read_capped(resp, MAX_DOC_BYTES)
                return resp.status_code, resp.headers, body
    except SSRFError as exc:
        raise UpstreamOAuthError(f"URL not allowed: {exc}") from exc
    except (httpx.HTTPError, OSError) as exc:
        raise UpstreamOAuthError(f"request to {urlsplit(url).hostname} failed: {type(exc).__name__}") from exc


async def fetch_json(url: str, *, allow_private: bool) -> Optional[dict]:
    """GET a JSON object; None on any non-200 or non-object answer."""
    status, _h, body = await _request("GET", url, allow_private=allow_private, headers={"Accept": "application/json"})
    if status != 200:
        return None
    try:
        doc = json.loads(body)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


async def post_form(url: str, data: dict, *, allow_private: bool,
                    headers: Optional[dict] = None) -> tuple[int, dict]:
    h = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}
    h.update(headers or {})
    status, _h, body = await _request("POST", url, allow_private=allow_private, headers=h,
                                      content=urlencode({k: v for k, v in data.items() if v is not None}).encode())
    try:
        doc = json.loads(body) if body else {}
    except ValueError:
        doc = {}
    return status, doc if isinstance(doc, dict) else {}


# --------------------------------------------------------------------------- #
# Resources and discovery
# --------------------------------------------------------------------------- #
def canonical_resource(url: str) -> str:
    """RFC 8707 / MCP canonical URI: lowercase scheme and host, no fragment, no trailing slash."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    netloc = f"[{host}]" if ":" in host else host
    if parts.port and not ((parts.scheme == "https" and parts.port == 443) or (parts.scheme == "http" and parts.port == 80)):
        netloc += f":{parts.port}"
    path = parts.path.rstrip("/") if parts.path not in ("", "/") else ""
    return urlunsplit((parts.scheme.lower(), netloc, path, parts.query, ""))


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


@dataclass
class AsMetadata:
    issuer: Optional[str]
    token_endpoint: str
    authorization_endpoint: Optional[str] = None
    registration_endpoint: Optional[str] = None
    code_challenge_methods: list = field(default_factory=list)
    iss_param_supported: bool = False
    cimd_supported: bool = False
    discovered: bool = False
    resource: Optional[str] = None


_discovery_cache: dict[tuple, tuple[float, AsMetadata]] = {}


def forget_server(server_id: int) -> None:
    """Drop cached discovery and tokens of a server (edited or deleted)."""
    for k in [k for k in _discovery_cache if k[0] == server_id]:
        _discovery_cache.pop(k, None)
    for k in [k for k in _cc_cache if k[0] == server_id]:
        _cc_cache.pop(k, None)
    for k in [k for k in _xchg_cache if k[0] == server_id]:
        _xchg_cache.pop(k, None)
    for k in [k for k in _user_cache if k[0] == server_id]:
        _user_cache.pop(k, None)


_RM_RE = re.compile(r'resource_metadata\s*=\s*"([^"]+)"')


async def _probe_prm_url(server, allow_private: bool) -> Optional[str]:
    """Send an unauthenticated request; a compliant server answers 401 naming its PRM."""
    try:
        status, headers, _b = await _request(
            "POST", server.url, allow_private=allow_private,
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            content=json.dumps({"jsonrpc": "2.0", "id": 0, "method": "ping"}).encode(),
        )
    except UpstreamOAuthError:
        return None
    if status != 401:
        return None
    m = _RM_RE.search(headers.get("www-authenticate", ""))
    return m.group(1) if m else None


async def _protected_resource_metadata(server, allow_private: bool) -> Optional[dict]:
    candidates: list[str] = []
    probed = await _probe_prm_url(server, allow_private)
    if probed:
        candidates.append(probed)
    origin, path = _origin(server.url), urlsplit(server.url).path.rstrip("/")
    if path:
        candidates.append(f"{origin}/.well-known/oauth-protected-resource{path}")
    candidates.append(f"{origin}/.well-known/oauth-protected-resource")
    for url in dict.fromkeys(candidates):
        try:
            doc = await fetch_json(url, allow_private=allow_private)
        except UpstreamOAuthError:
            continue
        if doc and isinstance(doc.get("authorization_servers"), list) and doc["authorization_servers"]:
            return doc
    return None


async def _as_metadata(issuer: str, allow_private: bool) -> dict:
    parts = urlsplit(issuer)
    origin, path = _origin(issuer), parts.path.rstrip("/")
    urls = [f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}"]
    if path:
        urls.append(f"{issuer.rstrip('/')}/.well-known/openid-configuration")
    for url in urls:
        try:
            doc = await fetch_json(url, allow_private=allow_private)
        except UpstreamOAuthError:
            continue
        if doc is None:
            continue
        # RFC 8414 §3.3: the issuer in the document must be the one we asked for.
        if doc.get("issuer") != issuer:
            raise UpstreamOAuthError("authorization server metadata names a different issuer")
        return doc
    raise UpstreamOAuthError(f"no authorization server metadata found for {issuer}")


async def discover(server, *, need_authorize: bool = False) -> AsMetadata:
    """Token (and authorization) endpoint for ``server``; config overrides win (air-gapped)."""
    cfg = server.auth_config or {}
    allow_private = effective_allow_private(server.allow_private)
    key = (server.id, str(server.updated_at), need_authorize)
    hit = _discovery_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]

    token_ep = cfg.get("token_endpoint")
    authz_ep = cfg.get("authorization_endpoint")
    if token_ep and (authz_ep or not need_authorize):
        md = AsMetadata(issuer=cfg.get("issuer") or cfg.get("authorization_server"), token_endpoint=token_ep,
                        authorization_endpoint=authz_ep, registration_endpoint=cfg.get("registration_endpoint"),
                        code_challenge_methods=["S256"], iss_param_supported=bool(cfg.get("iss_param_supported")),
                        cimd_supported=True, discovered=False)
    else:
        resource = None
        issuer = cfg.get("authorization_server")
        if not issuer:
            prm = await _protected_resource_metadata(server, allow_private)
            if prm is None:
                raise UpstreamOAuthError(
                    "could not discover the upstream's authorization server; set it (or the token endpoint) "
                    "on the server")
            prm_resource = prm.get("resource")
            if isinstance(prm_resource, str) and prm_resource:
                # RFC 9728 §3.3: the metadata must be about the resource we called.
                if canonical_resource(prm_resource) != canonical_resource(server.url):
                    raise UpstreamOAuthError("protected resource metadata names a different resource")
                resource = prm_resource
            issuer = str(prm["authorization_servers"][0])
        doc = await _as_metadata(issuer, allow_private)
        md = AsMetadata(
            issuer=issuer,
            token_endpoint=token_ep or doc.get("token_endpoint") or "",
            authorization_endpoint=authz_ep or doc.get("authorization_endpoint"),
            registration_endpoint=doc.get("registration_endpoint"),
            code_challenge_methods=list(doc.get("code_challenge_methods_supported") or []),
            iss_param_supported=bool(doc.get("authorization_response_iss_parameter_supported")),
            cimd_supported=bool(doc.get("client_id_metadata_document_supported")),
            discovered=True,
            resource=resource,
        )
    if not md.token_endpoint:
        raise UpstreamOAuthError("the upstream authorization server has no token endpoint")
    _check(md.token_endpoint, allow_private)
    if need_authorize:
        if not md.authorization_endpoint:
            raise UpstreamOAuthError("the upstream authorization server has no authorization endpoint")
        _check(md.authorization_endpoint, allow_private)
        # MCP authorization: PKCE is mandatory; refuse an AS that does not say it supports S256.
        if md.discovered and "S256" not in md.code_challenge_methods:
            raise UpstreamOAuthError("the upstream authorization server does not advertise PKCE S256")
    _discovery_cache[key] = (time.monotonic() + DISCOVERY_TTL_S, md)
    return md


def resource_for(server, md: Optional[AsMetadata] = None) -> str:
    cfg = server.auth_config or {}
    return cfg.get("resource") or (md.resource if md and md.resource else None) or canonical_resource(server.url)


# --------------------------------------------------------------------------- #
# Token responses and client authentication
# --------------------------------------------------------------------------- #
@dataclass
class TokenSet:
    access_token: str
    expires_in: Optional[int]
    refresh_token: Optional[str] = None
    scope: Optional[str] = None
    token_type: str = "Bearer"

    def expires_at(self) -> Optional[datetime]:
        return _utcnow() + timedelta(seconds=self.expires_in) if self.expires_in else None


def parse_token_response(status: int, body: dict, what: str) -> TokenSet:
    if status != 200:
        err = body.get("error") if isinstance(body.get("error"), str) else f"HTTP {status}"
        exc = UpstreamOAuthError(f"{what} failed: {err[:64]}")
        exc.oauth_error = err  # type: ignore[attr-defined]
        raise exc
    token = body.get("access_token")
    if not isinstance(token, str) or not token or len(token) > 16384 or any(c in token for c in "\r\n\x00"):
        raise UpstreamOAuthError(f"{what}: the response has no usable access_token")
    token_type = body.get("token_type") or "Bearer"
    if not isinstance(token_type, str) or token_type.lower() not in ("bearer", "n_a"):
        # DPoP or other proof-of-possession tokens cannot be presented as a bearer.
        raise UpstreamOAuthError(f"{what}: unsupported token_type {str(token_type)[:32]}")
    expires_in = body.get("expires_in")
    try:
        expires_in = int(expires_in) if expires_in is not None else None
    except (TypeError, ValueError):
        expires_in = None
    if expires_in is not None and expires_in <= 0:
        expires_in = None
    refresh = body.get("refresh_token")
    scope = body.get("scope")
    return TokenSet(access_token=token, expires_in=expires_in,
                    refresh_token=refresh if isinstance(refresh, str) and refresh else None,
                    scope=scope if isinstance(scope, str) else None)


def apply_client_auth(data: dict, headers: dict, client_id: Optional[str], secret: Optional[str],
                      method: Optional[str]) -> None:
    if not client_id:
        return
    method = method or ("client_secret_basic" if secret else "none")
    if secret and method == "client_secret_basic":
        raw = f"{quote(client_id, safe='')}:{quote(secret, safe='')}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
    elif secret and method == "client_secret_post":
        data["client_id"] = client_id
        data["client_secret"] = secret
    else:
        data["client_id"] = client_id


def _secrets(server) -> dict:
    from .upstream_auth import decrypt_secrets

    return decrypt_secrets(server.secrets_enc)


# --------------------------------------------------------------------------- #
# client_credentials
# --------------------------------------------------------------------------- #
_cc_cache: dict[tuple, tuple[float, str]] = {}
_locks: dict[tuple, asyncio.Lock] = {}


def _lock(key: tuple) -> asyncio.Lock:
    lock = _locks.get(key)
    if lock is None:
        if len(_locks) > 50_000:
            _locks.clear()
        lock = _locks[key] = asyncio.Lock()
    return lock


def _cache_until(expires_in: Optional[int], default: int = 300) -> float:
    ttl = expires_in if expires_in else default
    return time.monotonic() + max(1, ttl - EXPIRY_SKEW_S) if ttl > EXPIRY_SKEW_S else time.monotonic() + ttl / 2


async def client_credentials_token(server, *, force: bool = False, stale: Optional[str] = None) -> str:
    key = (server.id, str(server.updated_at))
    hit = _cc_cache.get(key)
    if not force and hit and hit[0] > time.monotonic():
        return hit[1]
    async with _lock(("cc",) + key):
        hit = _cc_cache.get(key)
        # Another coroutine fetched while we waited (or, on force, replaced the token that failed).
        if hit and hit[0] > time.monotonic() and (not force or hit[1] != stale):
            return hit[1]
        cfg = server.auth_config or {}
        md = await discover(server)
        data: dict[str, Any] = {"grant_type": "client_credentials", "scope": cfg.get("scope") or None,
                                "resource": resource_for(server, md), "audience": cfg.get("audience") or None}
        headers: dict[str, str] = {}
        apply_client_auth(data, headers, cfg.get("client_id"), _secrets(server).get("client_secret"),
                          cfg.get("token_auth_method"))
        if "client_id" not in data and "Authorization" not in headers:
            raise UpstreamOAuthError("client_credentials needs a client_id")
        status, body = await post_form(md.token_endpoint, data, headers=headers,
                                       allow_private=effective_allow_private(server.allow_private))
        ts = parse_token_response(status, body, "client_credentials token request")
        _cc_cache[key] = (_cache_until(ts.expires_in), ts.access_token)
        return ts.access_token


# --------------------------------------------------------------------------- #
# Sessions (tests point this at their database)
# --------------------------------------------------------------------------- #
_session_factory = None


def set_session_factory(factory) -> None:
    global _session_factory
    _session_factory = factory


def session_factory():
    if _session_factory is not None:
        return _session_factory
    from ..database import _async_session

    return _async_session


def _is_postgres(session) -> bool:
    try:
        bind = session.bind if session.bind is not None else session.get_bind()
        return bind.dialect.name == "postgresql"
    except Exception:  # pragma: no cover
        return False


# --------------------------------------------------------------------------- #
# Who is the user behind a principal
# --------------------------------------------------------------------------- #
_owner_user_cache: dict[str, tuple[float, Optional[str]]] = {}


async def principal_user_id(principal: Any) -> Optional[str]:
    """Gateway user id for an MCP caller: OAuth token subject, or the user a key's project belongs to."""
    if principal is None:
        return None
    uid = getattr(principal, "user_id", None)
    if isinstance(uid, str) and uid and getattr(principal, "key_hash", None) is None:
        return uid
    owner_id = getattr(principal, "owner_id", None)
    if not isinstance(owner_id, str) or not owner_id:
        return None
    hit = _owner_user_cache.get(owner_id)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    from ..models import Owner

    async with session_factory()() as session:
        owner = await session.get(Owner, owner_id)
    user_id = owner.user_id if owner is not None and owner.is_active and owner.user_id else None
    if len(_owner_user_cache) > 10_000:
        _owner_user_cache.clear()
    _owner_user_cache[owner_id] = (time.monotonic() + 60, user_id)
    return user_id


# --------------------------------------------------------------------------- #
# token_exchange (RFC 8693)
# --------------------------------------------------------------------------- #
_xchg_cache: dict[tuple, tuple[float, str]] = {}


async def signed_user_assertion(session, user_id: str, audience: str) -> str:
    """ES256 JWT about ``user_id``, signed with the gateway's MCP signing key."""
    import jwt

    from . import tokens as tk

    iss = tk.issuer()
    if iss is None:
        raise UpstreamOAuthError("token exchange needs MCP_PUBLIC_URL (the assertion issuer)")
    kid, private = await tk.get_active_key(session)
    claims: dict[str, Any] = {"iss": iss, "sub": str(user_id), "aud": audience, "iat": int(time.time()),
                              "exp": int(time.time()) + ASSERTION_TTL_S, "jti": secrets.token_urlsafe(16)}
    try:
        import uuid as _uuid

        from ..auth.models import User

        user = await session.get(User, _uuid.UUID(str(user_id)))
        if user is not None and user.email:
            claims["email"] = user.email
    except (ValueError, TypeError):
        pass
    # typ "JWT" (not at+jwt): this assertion never validates as a gateway access token.
    return jwt.encode(claims, private, algorithm=tk.ALG, headers={"kid": kid, "typ": "JWT"})


async def token_exchange_token(server, user_id: str, *, force: bool = False, stale: Optional[str] = None) -> str:
    key = (server.id, str(server.updated_at), user_id)
    hit = _xchg_cache.get(key)
    if not force and hit and hit[0] > time.monotonic():
        return hit[1]
    async with _lock(("tx",) + key):
        hit = _xchg_cache.get(key)
        if hit and hit[0] > time.monotonic() and (not force or hit[1] != stale):
            return hit[1]
        cfg = server.auth_config or {}
        md = await discover(server)
        async with session_factory()() as session:
            assertion = await signed_user_assertion(session, user_id, cfg.get("assertion_audience") or md.issuer
                                                    or md.token_endpoint)
        data: dict[str, Any] = {
            "grant_type": GRANT_TOKEN_EXCHANGE,
            "subject_token": assertion,
            "subject_token_type": cfg.get("subject_token_type") or TOKEN_TYPE_JWT,
            "requested_token_type": TOKEN_TYPE_ACCESS,
            "resource": resource_for(server, md),
            "audience": cfg.get("audience") or None,
            "scope": cfg.get("scope") or None,
        }
        headers: dict[str, str] = {}
        apply_client_auth(data, headers, cfg.get("client_id"), _secrets(server).get("client_secret"),
                          cfg.get("token_auth_method"))
        status, body = await post_form(md.token_endpoint, data, headers=headers,
                                       allow_private=effective_allow_private(server.allow_private))
        ts = parse_token_response(status, body, "token exchange")
        if len(_xchg_cache) > 10_000:
            _xchg_cache.clear()
        _xchg_cache[key] = (_cache_until(ts.expires_in), ts.access_token)
        return ts.access_token


# --------------------------------------------------------------------------- #
# oauth_user: connect (gateway UI only), callback, tokens, refresh
# --------------------------------------------------------------------------- #
def callback_url() -> Optional[str]:
    from . import tokens as tk

    base = tk.public_url()
    return f"{base}/auth/mcp/upstream/callback" if base else None


def client_metadata_url() -> Optional[str]:
    from . import tokens as tk

    base = tk.public_url()
    return f"{base}/oauth/client-metadata.json" if base else None


def client_metadata_document() -> Optional[dict]:
    """CIMD describing the gateway as an OAuth client of upstream authorization servers."""
    from . import tokens as tk

    base, url, cb = tk.public_url(), client_metadata_url(), callback_url()
    if base is None or url is None or cb is None:
        return None
    return {
        "client_id": url,
        "client_name": "LLM Secure Gateway",
        "client_uri": base,
        "redirect_uris": [cb],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


def connect_url(slug: str) -> str:
    from . import tokens as tk

    return f"{tk.public_url() or ''}/connected-apps?connect={quote(slug, safe='')}"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


async def _client_identity(session, server, md: AsMetadata) -> tuple[str, Optional[str], Optional[str], str]:
    """(client_id, client_secret, auth_method, kind) the gateway uses at this upstream AS."""
    cfg = dict(server.auth_config or {})
    sec = _secrets(server)
    mode = cfg.get("client_registration") or "auto"
    if mode in ("preregistered", "auto") and cfg.get("client_id"):
        return cfg["client_id"], sec.get("client_secret"), cfg.get("token_auth_method"), "preregistered"
    if mode == "preregistered":
        raise UpstreamOAuthError("set the client ID the upstream registered for the gateway")
    if mode == "dcr":
        if cfg.get("dcr_client_id") and cfg.get("dcr_issuer") == md.issuer:
            return cfg["dcr_client_id"], sec.get("dcr_client_secret"), cfg.get("dcr_auth_method"), "dcr"
        if not md.registration_endpoint:
            raise UpstreamOAuthError("the upstream authorization server offers no dynamic client registration")
        doc = client_metadata_document() or {}
        doc = {k: v for k, v in doc.items() if k != "client_id"}
        status, _h, body = await _request(
            "POST", md.registration_endpoint, allow_private=effective_allow_private(server.allow_private),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            content=json.dumps(doc).encode(),
        )
        try:
            reg = json.loads(body)
        except ValueError:
            reg = {}
        if status not in (200, 201) or not isinstance(reg, dict) or not isinstance(reg.get("client_id"), str):
            raise UpstreamOAuthError(f"dynamic client registration at the upstream failed (HTTP {status})")
        from .upstream_auth import encrypt_secrets

        cfg.update({"dcr_client_id": reg["client_id"], "dcr_issuer": md.issuer,
                    "dcr_auth_method": reg.get("token_endpoint_auth_method") or "none"})
        if isinstance(reg.get("client_secret"), str):
            sec["dcr_client_secret"] = reg["client_secret"]
            server.secrets_enc = encrypt_secrets(sec)
        server.auth_config = cfg
        session.add(server)
        await session.commit()
        return reg["client_id"], sec.get("dcr_client_secret"), cfg["dcr_auth_method"], "dcr"
    # cimd, or auto without a pre-registered client
    url = client_metadata_url()
    if url is None:
        raise UpstreamOAuthError("MCP_PUBLIC_URL must be set: it hosts the gateway's client metadata document")
    if mode == "auto" and md.discovered and not md.cimd_supported:
        raise UpstreamOAuthError(
            "the upstream authorization server does not accept client metadata documents; pre-register the "
            "gateway there and set its client ID, or enable dynamic registration for this server")
    return url, None, "none", "cimd"


async def start_connect(session, server, user) -> str:
    """Begin the upstream authorization for ``user``; returns the URL to send the browser to."""
    redirect_uri = callback_url()
    if redirect_uri is None:
        raise UpstreamOAuthError("MCP_PUBLIC_URL must be set to connect upstream accounts")
    md = await discover(server, need_authorize=True)
    client_id, _secret, auth_method, kind = await _client_identity(session, server, md)
    verifier = _b64(secrets.token_bytes(48))
    challenge = _b64(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_urlsafe(32)
    resource = resource_for(server, md)
    scope = (server.auth_config or {}).get("scope") or None
    from . import tokens as tk

    await tk.put_transient(session, KIND_UPSTREAM_STATE, state, {
        "user_id": str(user.id), "server_id": server.id, "slug": server.slug, "verifier": verifier,
        "issuer": md.issuer, "iss_required": md.iss_param_supported, "token_endpoint": md.token_endpoint,
        "client_id": client_id, "client_kind": kind, "auth_method": auth_method, "redirect_uri": redirect_uri,
        "resource": resource, "scope": scope,
    }, STATE_TTL_S)
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "state": state,
              "code_challenge": challenge, "code_challenge_method": "S256", "resource": resource}
    if scope:
        params["scope"] = scope
    ep = md.authorization_endpoint or ""
    sep = "&" if urlsplit(ep).query else "?"
    return ep + sep + urlencode(params)


def _client_secret_for(server, payload: dict) -> Optional[str]:
    cfg, sec = server.auth_config or {}, _secrets(server)
    if payload.get("client_kind") == "preregistered" and payload.get("client_id") == cfg.get("client_id"):
        return sec.get("client_secret")
    if payload.get("client_kind") == "dcr" and payload.get("client_id") == cfg.get("dcr_client_id"):
        return sec.get("dcr_client_secret")
    return None


async def finish_connect(session, server, payload: dict, *, code: str, iss: Optional[str]) -> None:
    """Callback half: check iss, redeem the code, store the tokens encrypted."""
    expected_iss = payload.get("issuer")
    # RFC 9207: a mismatching iss means the response came from another AS (mix-up attack).
    if iss is not None and (expected_iss is None or iss != expected_iss):
        raise UpstreamOAuthError("the authorization response came from an unexpected issuer")
    if iss is None and payload.get("iss_required"):
        raise UpstreamOAuthError("the authorization response is missing the iss parameter")
    data: dict[str, Any] = {"grant_type": "authorization_code", "code": code,
                            "redirect_uri": payload["redirect_uri"], "code_verifier": payload["verifier"],
                            "resource": payload["resource"]}
    headers: dict[str, str] = {}
    apply_client_auth(data, headers, payload["client_id"], _client_secret_for(server, payload),
                      payload.get("auth_method"))
    status, body = await post_form(payload["token_endpoint"], data, headers=headers,
                                   allow_private=effective_allow_private(server.allow_private))
    ts = parse_token_response(status, body, "authorization code exchange")
    await _store(session, server.id, payload["user_id"], ts, {
        k: payload.get(k) for k in ("issuer", "token_endpoint", "client_id", "client_kind", "auth_method",
                                    "resource", "scope")
    })


async def _store(session, server_id: int, user_id: str, ts: TokenSet, meta: dict) -> None:
    from .models import McpUpstreamToken

    row = (await session.execute(
        select(McpUpstreamToken).where(McpUpstreamToken.server_id == server_id,
                                       McpUpstreamToken.subject == user_id)
    )).scalars().first()
    now = _utcnow()
    if row is None:
        row = McpUpstreamToken(server_id=server_id, subject=user_id, user_id=uuid.UUID(user_id), created_at=now)
    row.access_token_enc = ts.access_token
    row.refresh_token_enc = ts.refresh_token
    row.token_type = "Bearer"
    row.scopes = ts.scope.split() if ts.scope else ([meta["scope"]] if meta.get("scope") else None)
    row.expires_at = ts.expires_at()
    row.token_meta = {**meta, "connected_at": now.isoformat()}
    row.updated_at = now
    session.add(row)
    await session.commit()
    _user_cache.pop((server_id, user_id), None)


_user_cache: dict[tuple, tuple[float, str]] = {}


def _expiring(expires_at: Optional[datetime]) -> bool:
    return expires_at is not None and expires_at <= _utcnow() + timedelta(seconds=EXPIRY_SKEW_S)


async def user_token(server, user_id: str) -> str:
    """The user's upstream access token, refreshed first when it is about to expire."""
    key = (server.id, user_id)
    hit = _user_cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    from .models import McpUpstreamToken

    async with session_factory()() as session:
        row = (await session.execute(
            select(McpUpstreamToken).where(McpUpstreamToken.server_id == server.id,
                                           McpUpstreamToken.subject == user_id)
            .execution_options(populate_existing=True)
        )).scalars().first()
        if row is None or not row.access_token_enc:
            raise NotConnected(f"connect your account for MCP server {server.slug}")
        token, expires_at = row.access_token_enc, row.expires_at
    if _expiring(expires_at):
        return await refresh_user_token(server, user_id, stale=token)
    _remember(key, token, expires_at)
    return token


def _remember(key: tuple, token: str, expires_at: Optional[datetime]) -> None:
    ttl = float(USER_TOKEN_CACHE_S)
    if expires_at is not None:
        ttl = min(ttl, (expires_at - _utcnow()).total_seconds() - EXPIRY_SKEW_S)
    if ttl > 0:
        if len(_user_cache) > 10_000:
            _user_cache.clear()
        _user_cache[key] = (time.monotonic() + ttl, token)


async def refresh_user_token(server, user_id: str, *, stale: Optional[str]) -> str:
    """Single-flight refresh: asyncio lock per (server, user) plus a row lock on Postgres.

    If another replica or coroutine already replaced ``stale`` with a fresh
    token, that token is returned without calling the upstream. A refused
    refresh (``invalid_grant``) deletes the stored account: the user reconnects.
    """
    key = (server.id, user_id)
    _user_cache.pop(key, None)
    from .models import McpUpstreamToken

    async with _lock(("user",) + key):
        async with session_factory()() as session:
            stmt = select(McpUpstreamToken).where(McpUpstreamToken.server_id == server.id,
                                                  McpUpstreamToken.subject == user_id)
            if _is_postgres(session):
                stmt = stmt.with_for_update()
            row = (await session.execute(stmt.execution_options(populate_existing=True))).scalars().first()
            if row is None:
                raise NotConnected(f"connect your account for MCP server {server.slug}")
            if row.access_token_enc and row.access_token_enc != stale and not _expiring(row.expires_at):
                token, expires_at = row.access_token_enc, row.expires_at
                await session.commit()
                _remember(key, token, expires_at)
                return token
            meta = dict(row.token_meta or {})
            if not row.refresh_token_enc or not meta.get("token_endpoint"):
                await session.delete(row)
                await session.commit()
                raise NotConnected(f"your account for MCP server {server.slug} expired; connect it again")
            data: dict[str, Any] = {"grant_type": "refresh_token", "refresh_token": row.refresh_token_enc,
                                    "resource": meta.get("resource")}
            headers: dict[str, str] = {}
            apply_client_auth(data, headers, meta.get("client_id"), _client_secret_for(server, meta),
                              meta.get("auth_method"))
            try:
                status, body = await post_form(meta["token_endpoint"], data, headers=headers,
                                               allow_private=effective_allow_private(server.allow_private))
                ts = parse_token_response(status, body, "token refresh")
            except UpstreamOAuthError as exc:
                if getattr(exc, "oauth_error", None) in ("invalid_grant", "invalid_client", "unauthorized_client"):
                    await session.delete(row)
                    await session.commit()
                    raise NotConnected(
                        f"your account for MCP server {server.slug} was revoked or expired; connect it again"
                    ) from exc
                await session.rollback()
                raise
            now = _utcnow()
            row.access_token_enc = ts.access_token
            if ts.refresh_token:  # rotated
                row.refresh_token_enc = ts.refresh_token
            row.expires_at = ts.expires_at()
            if ts.scope:
                row.scopes = ts.scope.split()
            row.updated_at = now
            session.add(row)
            await session.commit()
            _remember(key, ts.access_token, row.expires_at)
            return ts.access_token


async def connected_server_ids(session, user_id: Optional[str]) -> set[int]:
    if not user_id:
        return set()
    from .models import McpUpstreamToken

    rows = (await session.execute(
        select(McpUpstreamToken.server_id).where(McpUpstreamToken.subject == user_id)
    )).all()
    return {r[0] for r in rows}


async def disconnect(session, server_id: int, user_id: str) -> bool:
    from .models import McpUpstreamToken

    row = (await session.execute(
        select(McpUpstreamToken).where(McpUpstreamToken.server_id == server_id, McpUpstreamToken.subject == user_id)
    )).scalars().first()
    _user_cache.pop((server_id, user_id), None)
    if row is None:
        return False
    await session.delete(row)
    await session.commit()
    return True


def invalidate_user(server_id: int, user_id: str) -> None:
    _user_cache.pop((server_id, user_id), None)
