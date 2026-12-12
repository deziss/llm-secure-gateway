"""Credentials the gateway presents to an upstream MCP server.

The caller's own token is never forwarded (no token passthrough): the
upstream sees only what is configured here.

Modes:
    none                no credential
    static              one header, e.g. ``Authorization: Bearer <token>``; the value is
                        stored encrypted in ``McpServer.secrets_enc`` ({"value": ...}),
                        the header name in ``auth_config["header_name"]``.
    client_credentials  (M4) one gateway-wide OAuth token, see ``upstream_oauth``
    oauth_user          (M4) each user's own upstream account, see ``upstream_oauth``
    token_exchange      (M5) RFC 8693 exchange of a gateway-signed user assertion

Non-secret OAuth settings live in ``auth_config`` (``OAUTH_CONFIG_KEYS``);
client secrets in ``secrets_enc`` ({"client_secret": ...}).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

AUTH_MODES_M1 = ("none", "static")
AUTH_MODES_OAUTH = ("client_credentials", "oauth_user", "token_exchange")
AUTH_MODES = AUTH_MODES_M1 + AUTH_MODES_OAUTH
# Modes whose upstream credential belongs to one gateway user.
PER_USER_MODES = ("oauth_user", "token_exchange")

OAUTH_CONFIG_KEYS = (
    "authorization_server", "token_endpoint", "authorization_endpoint", "issuer", "scope", "audience",
    "resource", "client_id", "token_auth_method", "client_registration", "subject_token_type",
    "assertion_audience",
)

_HEADER_TOKEN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,64}$")
# Headers the gateway owns on upstream requests; a static credential may not override them.
_RESERVED_HEADERS = frozenset(
    {
        "host", "content-length", "content-type", "accept", "connection", "transfer-encoding",
        "te", "upgrade", "keep-alive", "proxy-authorization", "proxy-connection", "cookie",
        "mcp-protocol-version", "mcp-method", "mcp-name", "mcp-session-id", "traceparent", "tracestate",
    }
)


class UpstreamAuthError(Exception):
    pass


class UpstreamNotConnected(UpstreamAuthError):
    """``oauth_user``: the caller has no usable upstream account; they must connect it in the gateway UI."""

    def __init__(self, message: str, *, slug: str, connect_url: str):
        super().__init__(message)
        self.slug = slug
        self.connect_url = connect_url


@dataclass
class UserRef:
    """A gateway user acting directly (e.g. an admin refreshing an oauth_user server's tools)."""

    user_id: str
    key_hash: Optional[str] = None


def validate_header_name(name: str) -> str:
    name = (name or "").strip()
    if not _HEADER_TOKEN.match(name):
        raise UpstreamAuthError("Header name must be an HTTP token such as Authorization or X-Api-Key")
    lname = name.lower()
    if lname in _RESERVED_HEADERS or lname.startswith("mcp-param-"):
        raise UpstreamAuthError(f"Header {name} is set by the gateway and cannot carry a credential")
    return name


def validate_header_value(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 8192:
        raise UpstreamAuthError("Header value is empty or too long")
    if any(c in value for c in "\r\n\x00"):
        raise UpstreamAuthError("Header value contains control characters")
    return value


def encrypt_secrets(secrets: dict[str, Any]) -> Optional[str]:
    if not secrets:
        return None
    from ..services.owner_service import owner_service

    return owner_service.encrypt(json.dumps(secrets, sort_keys=True))


def decrypt_secrets(token: Optional[str]) -> dict[str, Any]:
    if not token:
        return {}
    from ..services.owner_service import owner_service

    try:
        data = json.loads(owner_service.decrypt(token))
        return data if isinstance(data, dict) else {}
    except Exception:
        logger.warning("could not decrypt MCP upstream secrets (ENCRYPTION_KEY changed?)")
        return {}


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {validate_header_value(token)}"}


def subject_key(server, user_id: Optional[str]) -> str:
    """Key for per-principal upstream state (legacy sessions): the user for per-user modes."""
    return (user_id or "") if (server.auth_mode or "none").lower() in PER_USER_MODES else ""


async def _user_or_not_connected(server, principal) -> str:
    from . import upstream_oauth as uo

    user_id = await uo.principal_user_id(principal)
    if not user_id:
        raise UpstreamNotConnected(
            f"MCP server {server.slug} acts as each user; this caller is not linked to a gateway user",
            slug=server.slug, connect_url=uo.connect_url(server.slug))
    return user_id


async def upstream_auth_headers(server, *, principal: Any = None, force_refresh: bool = False,
                                stale: Optional[str] = None) -> dict[str, str]:
    """Headers carrying the gateway's credential for ``server``.

    ``principal`` (the authenticated caller) selects the user for the per-user
    modes. ``force_refresh`` (after an upstream 401) replaces the token
    ``stale`` once: refresh for oauth_user, a new token otherwise.
    """
    mode = (server.auth_mode or "none").lower()
    if mode == "none":
        return {}
    if mode == "static":
        header = (server.auth_config or {}).get("header_name") or "Authorization"
        value = decrypt_secrets(server.secrets_enc).get("value")
        if not value:
            raise UpstreamAuthError(f"MCP server {server.slug} has static auth but no stored credential")
        return {validate_header_name(header): validate_header_value(str(value))}
    from . import upstream_oauth as uo

    try:
        if mode == "client_credentials":
            return _bearer(await uo.client_credentials_token(server, force=force_refresh, stale=stale))
        if mode == "token_exchange":
            user_id = await _user_or_not_connected(server, principal)
            return _bearer(await uo.token_exchange_token(server, user_id, force=force_refresh, stale=stale))
        if mode == "oauth_user":
            user_id = await _user_or_not_connected(server, principal)
            if force_refresh:
                return _bearer(await uo.refresh_user_token(server, user_id, stale=stale))
            return _bearer(await uo.user_token(server, user_id))
    except uo.NotConnected as exc:
        raise UpstreamNotConnected(str(exc), slug=server.slug, connect_url=uo.connect_url(server.slug)) from exc
    except uo.UpstreamOAuthError as exc:
        raise UpstreamAuthError(f"MCP server {server.slug}: {exc}") from exc
    raise UpstreamAuthError(f"Unknown upstream auth mode {mode!r}")
