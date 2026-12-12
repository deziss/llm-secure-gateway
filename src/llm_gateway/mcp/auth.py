"""Who may call ``/mcp``: an API key, or an MCP OAuth access token (M3).

Called by ``AuthMiddleware`` for every ``/mcp`` and ``/mcp/...`` request. The
login cookie (``fastapiusersauth``) is deliberately ignored here: CSRF
protection only covers ``/admin`` and ``/auth``, so accepting the cookie would
let any web page drive a signed-in admin's MCP tools.

``register_token_validator`` installs the OAuth access-token check
(``mcp/oauth_server.validate_mcp_token``). It is tried first for Bearer tokens
that look like JWTs; API keys (``sk-gateway-...``) never look like JWTs, so the
two cannot be confused. Gateway-minted MCP JWTs are accepted on these paths
only: everywhere else the gateway treats a Bearer value as an API key.

Unauthenticated answers follow the MCP authorization spec (RFC 9728 / 6750):
``401`` with ``WWW-Authenticate: Bearer resource_metadata="<PRM URL>",
scope="mcp:tools"`` (plus ``error="invalid_token"`` when a token was
presented), and ``403`` with ``error="insufficient_scope"``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse

# async (session, token, request) -> principal | None.
TokenValidator = Callable[[Any, str, Request], Awaitable[Optional[Any]]]
_oauth_validator: Optional[TokenValidator] = None

REQUIRED_SCOPE = "mcp:tools"


def register_token_validator(fn: Optional[TokenValidator]) -> None:
    global _oauth_validator
    _oauth_validator = fn


def is_mcp_path(path: str) -> bool:
    return path == "/mcp" or path.startswith("/mcp/")


@dataclass
class OAuthPrincipal:
    """``request.state.user`` for a request carrying a gateway-minted MCP access token.

    ``key_hash`` is None on purpose: governance then applies the project
    (owner) rules only, never per-key rules.
    """

    user_id: str
    client_id: str
    grant_id: str
    owner_id: Optional[str]
    scopes: list[str] = field(default_factory=list)
    resource: str = ""
    key_hash: Optional[str] = None
    mcp_auth_method: str = "oauth"
    rate_limit_rpm: Optional[int] = None

    @property
    def mcp_principal(self) -> str:
        return f"oauth:{self.grant_id}"

    @property
    def rate_limit_key(self) -> str:
        return f"mcp-grant:{self.grant_id}"


def www_authenticate(error: Optional[str] = None, path: str = "/mcp", scope: str = REQUIRED_SCOPE) -> str:
    from .tokens import resource_metadata_url

    prm = resource_metadata_url(path)
    if prm is None:  # OAuth disabled: API keys only
        value = 'Bearer realm="mcp"'
    else:
        value = f'Bearer resource_metadata="{prm}", scope="{scope}"'
    if error:
        value += f', error="{error}"'
    return value


def _unauthorized(message: str, path: str = "/mcp", error: Optional[str] = None) -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={"jsonrpc": "2.0", "error": {"code": -32001, "message": message}},
        headers={"WWW-Authenticate": www_authenticate(error, path)},
    )


def _forbidden_scope(path: str) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"jsonrpc": "2.0", "error": {"code": -32001, "message": f"Token lacks the {REQUIRED_SCOPE} scope"}},
        headers={"WWW-Authenticate": www_authenticate("insufficient_scope", path)},
    )


def _looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2 and not token.startswith("sk-")


def bearer_or_key(request: Request) -> Optional[str]:
    key = request.headers.get("x-api-key")
    if key:
        return key.strip()
    auth = request.headers.get("authorization") or ""
    if auth[:7].lower() == "bearer " and auth[7:].strip():
        return auth[7:].strip()
    return None


async def authenticate(request: Request, session_factory) -> tuple[Optional[Any], Optional[JSONResponse]]:
    """Return (principal, None) or (None, 401/403 response)."""
    path = request.url.path
    token = bearer_or_key(request)
    if not token:
        return None, _unauthorized(
            "Authentication required: send an API key (x-api-key or Authorization: Bearer) or an OAuth access token",
            path,
        )
    async with session_factory() as session:
        if _looks_like_jwt(token):
            principal = await _oauth_validator(session, token, request) if _oauth_validator else None
            if principal is None:
                return None, _unauthorized("Invalid or expired access token", path, "invalid_token")
            if REQUIRED_SCOPE not in (getattr(principal, "scopes", None) or []):
                return None, _forbidden_scope(path)
            return principal, None
        from ..services import get_auth_service

        api_key = await get_auth_service().validate_key(session, token)
    if not api_key:
        return None, _unauthorized("Invalid API key", path, "invalid_token")
    return api_key, None
