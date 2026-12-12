"""MCP OAuth clients: CIMD (preferred), pre-registered, and DCR behind a flag (2.6.0 M3).

**CIMD** (OAuth Client ID Metadata Document): the client_id *is* an https URL
whose JSON document describes the client. The gateway fetches it through the
SSRF guard (``mcp/ssrf``: vetted and pinned addresses, no redirects, size and
time caps), requires the document's ``client_id`` to equal the URL exactly,
and caches it in ``mcp_oauth_clients`` for ``MCP_CIMD_CACHE_SECONDS``
(default 3600). ``MCP_CIMD_ALLOWED_HOSTS`` (comma list, ``*.example.com``
wildcards) restricts which hosts may act as clients. CIMD clients are public
(``token_endpoint_auth_method: none``) and start *untrusted*: the consent page
warns until an admin marks them trusted.

**Pre-registered** clients are created by an admin; the client_id is random and
an optional secret is shown once and stored as SHA-256 (256-bit random, so a
fast hash is fine).

**DCR** (RFC 7591) is off unless ``MCP_OAUTH_DCR_ENABLED=true``, and is rate
limited per IP. Registered clients start untrusted and cannot authorize until a
manager approves (trusts) them, unless ``MCP_OAUTH_DCR_REQUIRE_APPROVAL=false``.
The MCP spec now prefers CIMD.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from .models import McpOAuthClient
from .ssrf import PinnedTransport, SSRFError, read_capped, validate_url
from .tokens import is_loopback_host, sha256_hex

logger = logging.getLogger(__name__)

KIND_CIMD = "cimd"
KIND_PREREGISTERED = "preregistered"
KIND_DCR = "dcr"

AUTH_NONE = "none"
AUTH_BASIC = "client_secret_basic"
AUTH_POST = "client_secret_post"
AUTH_METHODS = (AUTH_NONE, AUTH_BASIC, AUTH_POST)

MAX_DOC_BYTES = 64 * 1024
MAX_REDIRECT_URIS = 20
_FORBIDDEN_SCHEMES = {"javascript", "data", "file", "vbscript", "about", "blob", "ftp", "ws", "wss"}


class ClientError(Exception):
    """The client is unknown, disabled, or its metadata is unacceptable (never redirect on this)."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _env_bool(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in ("1", "true", "yes")


def dcr_enabled() -> bool:
    return _env_bool("MCP_OAUTH_DCR_ENABLED")


def dcr_requires_approval() -> bool:
    """DCR clients wait for a manager's "trusted" mark before they can authorize (default on)."""
    return os.getenv("MCP_OAUTH_DCR_REQUIRE_APPROVAL", "true").strip().lower() not in ("0", "false", "no")


def cimd_cache_seconds() -> int:
    try:
        return max(60, min(86400, int(os.getenv("MCP_CIMD_CACHE_SECONDS", "3600"))))
    except ValueError:
        return 3600


def _allowed_hosts() -> list[str]:
    return [h.strip().lower() for h in os.getenv("MCP_CIMD_ALLOWED_HOSTS", "").split(",") if h.strip()]


def cimd_host_allowed(host: str) -> bool:
    allowed = _allowed_hosts()
    if not allowed:
        return True
    host = host.lower().rstrip(".")
    for pattern in allowed:
        if pattern.startswith("*."):
            if host.endswith(pattern[1:]) and host != pattern[2:]:
                return True
        elif host == pattern:
            return True
    return False


def is_cimd_client_id(client_id: str) -> bool:
    return isinstance(client_id, str) and client_id.startswith("https://")


# --------------------------------------------------------------------------- #
# Redirect URIs
# --------------------------------------------------------------------------- #
def validate_redirect_uri(uri: Any) -> str:
    """Accept https, http on a loopback host, or a private-use scheme (``cursor://...``)."""
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        raise ClientError("redirect_uri is missing or too long")
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in uri):
        raise ClientError("redirect_uri contains whitespace or control characters")
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    if not scheme or parts.fragment:
        raise ClientError("redirect_uri must be absolute and have no fragment")
    if scheme in _FORBIDDEN_SCHEMES:
        raise ClientError(f"redirect_uri scheme {scheme} is not allowed")
    if scheme == "https":
        if not parts.hostname or parts.username or parts.password:
            raise ClientError("redirect_uri must have a host and no credentials")
    elif scheme == "http":
        if not is_loopback_host(parts.hostname or "") or parts.username or parts.password:
            raise ClientError("http redirect URIs are allowed only on a loopback host")
    elif "." not in scheme and scheme not in ("vscode", "cursor", "claude", "windsurf", "zed"):
        # RFC 8252 §7.1 private-use schemes are reverse-DNS names; allow a few known app schemes.
        raise ClientError(f"redirect_uri scheme {scheme} is not a private-use (reverse-DNS) scheme")
    return uri


def redirect_uri_matches(registered: list[str], requested: str) -> bool:
    """Exact string match, except loopback http URIs, which match on any port (RFC 8252 §7.3)."""
    if not isinstance(requested, str) or not requested:
        return False
    for reg in registered or []:
        if hmac.compare_digest(reg.encode(), requested.encode()):
            return True
    req = urlsplit(requested)
    if req.scheme != "http" or not is_loopback_host(req.hostname or ""):
        return False
    for reg in registered or []:
        r = urlsplit(reg)
        if (r.scheme == "http" and is_loopback_host(r.hostname or "")
                and (r.hostname or "").lower() == (req.hostname or "").lower()
                and (r.path or "/") == (req.path or "/") and r.query == req.query
                and not req.username and not req.password and not req.fragment):
            return True
    return False


# --------------------------------------------------------------------------- #
# Metadata validation (CIMD and DCR share it)
# --------------------------------------------------------------------------- #
def _clean_text(v: Any, limit: int) -> Optional[str]:
    if not isinstance(v, str):
        return None
    v = "".join(c for c in v if c.isprintable()).strip()
    return v[:limit] or None


def _clean_url(v: Any) -> Optional[str]:
    if not isinstance(v, str) or len(v) > 2048 or not v.startswith("https://"):
        return None
    return v


def validate_metadata(doc: Any, *, require_none_auth: bool = True) -> dict:
    if not isinstance(doc, dict):
        raise ClientError("client metadata must be a JSON object")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECT_URIS:
        raise ClientError("client metadata needs 1-20 redirect_uris")
    redirect_uris = [validate_redirect_uri(u) for u in uris]
    method = doc.get("token_endpoint_auth_method", AUTH_NONE)
    if require_none_auth and method != AUTH_NONE:
        raise ClientError("only public clients (token_endpoint_auth_method: none) are supported here")
    if doc.get("client_secret") is not None:
        raise ClientError("client metadata must not contain a client_secret")
    grant_types = doc.get("grant_types") or ["authorization_code"]
    if not isinstance(grant_types, list) or "authorization_code" not in grant_types:
        raise ClientError("grant_types must include authorization_code")
    grant_types = [g for g in grant_types if g in ("authorization_code", "refresh_token")]
    response_types = doc.get("response_types") or ["code"]
    if not isinstance(response_types, list) or response_types != ["code"]:
        raise ClientError("response_types must be [\"code\"]")
    extra = {k: _clean_url(doc.get(k)) for k in ("client_uri", "logo_uri", "policy_uri", "tos_uri")}
    extra = {k: v for k, v in extra.items() if v}
    for k in ("software_id", "software_version"):
        val = _clean_text(doc.get(k), 128)
        if val:
            extra[k] = val
    return {
        "client_name": _clean_text(doc.get("client_name"), 256),
        "redirect_uris": redirect_uris,
        "grant_types": grant_types,
        "token_endpoint_auth_method": method,
        "client_metadata": extra,
    }


# --------------------------------------------------------------------------- #
# CIMD fetch
# --------------------------------------------------------------------------- #
# Tests swap this for an httpx.MockTransport behind PinnedTransport.
_transport_factory = None


def set_transport_factory(factory) -> None:
    global _transport_factory
    _transport_factory = factory


async def fetch_cimd(url: str) -> dict:
    """Fetch and validate a client metadata document. Raises ClientError."""
    try:
        scheme, host, _port = validate_url(url, allow_private=False)
    except SSRFError as exc:
        raise ClientError(f"client_id URL is not allowed: {exc}") from exc
    parts = urlsplit(url)
    if scheme != "https" or parts.path in ("", "/") or parts.query:
        raise ClientError("a CIMD client_id must be an https URL with a path and no query")
    if not cimd_host_allowed(host):
        raise ClientError("this client's host is not in MCP_CIMD_ALLOWED_HOSTS")
    transport = _transport_factory() if _transport_factory else PinnedTransport(allow_private=False)
    try:
        async with httpx.AsyncClient(transport=transport, follow_redirects=False, timeout=5.0) as client:
            async with client.stream("GET", url, headers={"Accept": "application/json"}) as resp:
                if resp.status_code != 200:
                    raise ClientError(f"client metadata fetch returned HTTP {resp.status_code}")
                body = await read_capped(resp, MAX_DOC_BYTES)
    except ClientError:
        raise
    except SSRFError as exc:
        raise ClientError(f"client metadata URL is not allowed: {exc}") from exc
    except (httpx.HTTPError, OSError) as exc:
        raise ClientError("client metadata could not be fetched") from exc
    try:
        doc = json.loads(body)
    except ValueError as exc:
        raise ClientError("client metadata is not JSON") from exc
    if not isinstance(doc, dict) or doc.get("client_id") != url:
        raise ClientError("client metadata client_id does not match its URL")
    return validate_metadata(doc)


# --------------------------------------------------------------------------- #
# Resolution
# --------------------------------------------------------------------------- #
@dataclass
class ResolvedClient:
    row: McpOAuthClient

    @property
    def client_id(self) -> str:
        return self.row.client_id

    @property
    def display_name(self) -> str:
        return self.row.client_name or self.domain or self.row.client_id

    @property
    def domain(self) -> str:
        url = self.row.metadata_url or (self.row.client_metadata or {}).get("client_uri") or ""
        return (urlsplit(url).hostname or "") if url else ""

    @property
    def public(self) -> bool:
        return self.row.token_endpoint_auth_method == AUTH_NONE


async def resolve_client(session: AsyncSession, client_id: Any, *, refresh: bool = False) -> ResolvedClient:
    if not isinstance(client_id, str) or not client_id or len(client_id) > 2048:
        raise ClientError("client_id is missing or invalid")
    row = await session.get(McpOAuthClient, client_id)
    if row is not None and row.disabled:
        raise ClientError("this client is disabled")
    if not is_cimd_client_id(client_id):
        if row is None:
            raise ClientError("unknown client_id")
        return ResolvedClient(row)

    fresh = (
        row is not None and row.metadata_fetched_at is not None
        and row.metadata_fetched_at > _utcnow() - timedelta(seconds=cimd_cache_seconds())
    )
    if fresh and not refresh:
        return ResolvedClient(row)
    if not cimd_host_allowed(urlsplit(client_id).hostname or ""):
        raise ClientError("this client's host is not in MCP_CIMD_ALLOWED_HOSTS")
    try:
        meta = await fetch_cimd(client_id)
    except ClientError:
        if row is not None and row.metadata_fetched_at is not None and \
                row.metadata_fetched_at > _utcnow() - timedelta(days=1):
            logger.warning("mcp oauth: CIMD refresh failed for %s; using the cached copy", client_id)
            return ResolvedClient(row)
        raise
    now = _utcnow()
    if row is None:
        row = McpOAuthClient(client_id=client_id, kind=KIND_CIMD, metadata_url=client_id, created_at=now)
    row.client_name = meta["client_name"]
    row.redirect_uris = meta["redirect_uris"]
    row.grant_types = meta["grant_types"]
    row.token_endpoint_auth_method = AUTH_NONE
    row.client_metadata = meta["client_metadata"]
    row.metadata_fetched_at = now
    row.updated_at = now
    session.add(row)
    await session.commit()
    return ResolvedClient(row)


# --------------------------------------------------------------------------- #
# Client authentication at the token / revocation endpoints
# --------------------------------------------------------------------------- #
def hash_secret(secret: str) -> str:
    return sha256_hex(secret)


def check_client_secret(row: McpOAuthClient, presented: Optional[str]) -> bool:
    if row.token_endpoint_auth_method == AUTH_NONE:
        return True
    if not presented or not row.client_secret_hash:
        return False
    return hmac.compare_digest(hash_secret(presented), row.client_secret_hash)


def new_preregistered(name: str, redirect_uris: list[str], *, confidential: bool,
                      created_by: Optional[str]) -> tuple[McpOAuthClient, Optional[str]]:
    uris = [validate_redirect_uri(u) for u in redirect_uris]
    if not uris or len(uris) > MAX_REDIRECT_URIS:
        raise ClientError("1-20 redirect URIs are required")
    secret = ("mcps_" + secrets.token_urlsafe(32)) if confidential else None
    now = _utcnow()
    row = McpOAuthClient(
        client_id="mcpc_" + secrets.token_urlsafe(16),
        kind=KIND_PREREGISTERED,
        client_name=_clean_text(name, 256) or "MCP client",
        redirect_uris=uris,
        grant_types=["authorization_code", "refresh_token"],
        token_endpoint_auth_method=AUTH_BASIC if confidential else AUTH_NONE,
        client_secret_hash=hash_secret(secret) if secret else None,
        client_metadata={},
        trusted=True,
        created_by=created_by,
        created_at=now,
    )
    return row, secret


# --------------------------------------------------------------------------- #
# DCR rate limit (per IP, in-process; DCR is off by default)
# --------------------------------------------------------------------------- #
DCR_MAX_PER_HOUR = 10
_dcr_hits: dict[str, list[float]] = defaultdict(list)


def dcr_rate_ok(ip: str) -> bool:
    now = time.time()
    if len(_dcr_hits) > 10_000:
        _dcr_hits.clear()
    hits = [t for t in _dcr_hits[ip] if t > now - 3600]
    if len(hits) >= DCR_MAX_PER_HOUR:
        _dcr_hits[ip] = hits
        return False
    hits.append(now)
    _dcr_hits[ip] = hits
    return True


def new_dcr_client(meta: dict) -> McpOAuthClient:
    now = _utcnow()
    return McpOAuthClient(
        client_id="mcpd_" + secrets.token_urlsafe(16),
        kind=KIND_DCR,
        client_name=meta["client_name"],
        redirect_uris=meta["redirect_uris"],
        grant_types=meta["grant_types"],
        token_endpoint_auth_method=AUTH_NONE,
        client_metadata=meta["client_metadata"],
        trusted=False,
        created_at=now,
    )
