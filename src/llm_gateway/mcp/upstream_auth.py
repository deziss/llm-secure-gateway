"""Credentials the gateway presents to an upstream MCP server.

The caller's own token is never forwarded (no token passthrough): the
upstream sees only what is configured here.

M1 modes:
    none    no credential
    static  one header, e.g. ``Authorization: Bearer <token>``; the value is
            stored encrypted in ``McpServer.secrets_enc`` ({"value": ...}),
            the header name in ``auth_config["header_name"]``.

``client_credentials`` and ``oauth_user`` (M4) and ``token_exchange`` (M5)
are accepted names but refused until those milestones land.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

AUTH_MODES_M1 = ("none", "static")
AUTH_MODES_LATER = ("client_credentials", "oauth_user", "token_exchange")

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


async def upstream_auth_headers(server, *, principal: Any = None) -> dict[str, str]:
    """Headers carrying the gateway's credential for ``server``.

    ``principal`` (the authenticated caller) is unused by none/static; the
    per-user modes of M4/M5 key their token cache on it.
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
    if mode in AUTH_MODES_LATER:
        raise UpstreamAuthError(f"Upstream auth mode {mode!r} is not available yet (MCP gateway M4/M5)")
    raise UpstreamAuthError(f"Unknown upstream auth mode {mode!r}")
