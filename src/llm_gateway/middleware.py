import os
import secrets
import time
from collections import defaultdict
from http.cookies import SimpleCookie

from fastapi import Request, Response
from starlette.datastructures import MutableHeaders
from .services import get_auth_service
from .database import _async_session
from . import config
import logging

logger = logging.getLogger("uvicorn")

# ALLOW_INSECURE_HTTP (dev mode) overrides FORCE_HTTPS: no HSTS, no Secure cookie.
_IS_HTTPS = (
    os.getenv("FORCE_HTTPS", "false").lower() == "true"
    and not config.ALLOW_INSECURE_HTTP
)


def _set_cookie_header(name: str, value: str, *, secure: bool) -> bytes:
    """Build a raw Set-Cookie header byte-compatible with

    ``Response.set_cookie(name, value, httponly=False, samesite="strict", secure=...)``.

    Starlette formats cookies via ``http.cookies.SimpleCookie``; we mirror that
    exactly (``Path=/; SameSite=strict``, ``; Secure`` only when secure, and no
    HttpOnly attribute since it is False here).
    """
    cookie = SimpleCookie()
    cookie[name] = value
    cookie[name]["path"] = "/"
    cookie[name]["samesite"] = "strict"
    if secure:
        cookie[name]["secure"] = True
    return cookie.output(header="").strip().encode("latin-1")


class SecurityHeadersMiddleware:
    """Inject security headers on every response.

    Pure ASGI: intercepts the ``http.response.start`` message and mutates its
    raw headers in place, so responses (including streamed ones) are forwarded
    unbuffered.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
                headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
                # The admin UI (/app) is a built bundle with no inline script and no CDN
                # dependency, so script-src is 'self' only. Keeping it strict is what
                # stops a CDN or inline script from silently creeping back in: the
                # browser blocks it during development instead of it shipping.
                script_src = "'self'"
                headers["Content-Security-Policy"] = (
                    "default-src 'self'; "
                    f"script-src {script_src}; "
                    "style-src 'self' 'unsafe-inline'; "
                    "font-src 'self' data:; "
                    "img-src 'self' data:; "
                    "connect-src 'self' ws: wss:; "
                    "frame-ancestors 'none'; "
                    "base-uri 'self'; "
                    "form-action 'self'"
                )
                if _IS_HTTPS:
                    headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

                # Authenticated HTML must never be reusable from the browser cache.
                # Without this, the browser re-displays a fully rendered admin page
                # after the session cookie has expired (or after logout); the page
                # then fires XHRs that the server rejects with 401.
                content_type = headers.get("content-type", "")
                if content_type.startswith("text/html"):
                    headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
                    headers["Pragma"] = "no-cache"
                    headers["Expires"] = "0"
            await send(message)

        await self.app(scope, receive, send_wrapper)


class LoginRateLimitMiddleware:
    """Rate-limit login attempts per IP to prevent brute-force attacks.

    After MAX_ATTEMPTS failed logins within WINDOW_SECONDS, block the IP
    for LOCKOUT_SECONDS.  Only applies to the login endpoints (cookie, remember-me
    cookie and JWT).

    Pure ASGI: on the gated paths it only inspects the status code in the
    ``http.response.start`` message - the body is forwarded untouched.
    """

    MAX_ATTEMPTS = 10
    WINDOW_SECONDS = 300   # 5 minutes
    LOCKOUT_SECONDS = 300  # 5 minute lockout

    # SSO browser routes (GET /auth/sso/{id}/login|callback): failed callbacks
    # (marked with ``x-sso-result: fail``) get their own failed-login budget of
    # the same size (a burst of bad SSO callbacks, e.g. a misconfigured IdP,
    # must not lock password sign-in for the whole office NAT, and vice versa),
    # and every hit counts against a per-IP request cap so a client cannot make
    # the gateway hammer an IdP's token endpoint with forged callbacks.
    SSO_MAX_REQUESTS = 60
    SSO_WINDOW_SECONDS = 60

    def __init__(self, app):
        self.app = app
        # IP -> list of failed-attempt timestamps
        self._attempts: dict[str, list[float]] = defaultdict(list)
        # IP -> SSO request timestamps
        self._sso_hits: dict[str, list[float]] = defaultdict(list)
        # IP -> failed SSO callback timestamps (separate from password failures)
        self._sso_failures: dict[str, list[float]] = defaultdict(list)
        # IP -> failed MCP OAuth /oauth/token calls: same budget as logins, own bucket,
        # so a misbehaving MCP client cannot lock password sign-in for its NAT.
        self._oauth_failures: dict[str, list[float]] = defaultdict(list)

    @staticmethod
    def _is_sso_path(method: str, path: str) -> bool:
        if method != "GET" or not path.startswith("/auth/sso/"):
            return False
        return path.endswith("/login") or path.endswith("/callback")

    def _cleanup(self, ip: str, store: "dict | None" = None) -> None:
        store = self._attempts if store is None else store
        cutoff = time.time() - self.WINDOW_SECONDS
        store[ip] = [t for t in store[ip] if t > cutoff]
        if not store[ip]:
            del store[ip]

    async def dispatch(self, scope, receive, send):
        method = scope["method"]
        path = scope["path"]
        is_login = (
            method == "POST"
            # /oauth/token (MCP OAuth): failed code/refresh redemptions count like failed logins.
            and path in ("/auth/cookie/login", "/auth/cookie-remember/login", "/auth/jwt/login", "/oauth/token")
        )
        is_sso = not is_login and self._is_sso_path(method, path)
        if not is_login and not is_sso:
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        ip = client[0] if client else "unknown"
        is_oauth = path == "/oauth/token"
        if len(self._attempts) > 10_000:  # bound memory: drop idle IPs
            cutoff = time.time() - self.WINDOW_SECONDS
            self._attempts = defaultdict(
                list, {k: v for k, v in self._attempts.items() if v and v[-1] > cutoff}
            )
        if is_oauth and len(self._oauth_failures) > 10_000:  # bound memory: drop idle IPs
            cutoff = time.time() - self.WINDOW_SECONDS
            self._oauth_failures = defaultdict(
                list, {k: v for k, v in self._oauth_failures.items() if v and v[-1] > cutoff}
            )
        failures = self._sso_failures if is_sso else (self._oauth_failures if is_oauth else self._attempts)
        self._cleanup(ip, failures)

        if is_sso:
            now = time.time()
            if len(self._sso_hits) > 10_000:  # bound memory: drop idle IPs
                cutoff = now - self.SSO_WINDOW_SECONDS
                self._sso_hits = defaultdict(
                    list, {k: v for k, v in self._sso_hits.items() if v and v[-1] > cutoff}
                )
            hits = [t for t in self._sso_hits.get(ip, []) if t > now - self.SSO_WINDOW_SECONDS]
            if len(hits) >= self.SSO_MAX_REQUESTS:
                self._sso_hits[ip] = hits
                response = Response(
                    content="Too many sign-in requests. Try again later.",
                    status_code=429,
                    headers={"Retry-After": str(self.SSO_WINDOW_SECONDS)},
                )
                await response(scope, receive, send)
                return
            hits.append(now)
            self._sso_hits[ip] = hits

        # Check if locked out
        if len(failures.get(ip, [])) >= self.MAX_ATTEMPTS:
            retry_after = self.LOCKOUT_SECONDS
            response = Response(
                content="Too many failed login attempts. Try again later.",
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
            await response(scope, receive, send)
            return

        status_holder = {}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                for name, value in message.get("headers") or []:
                    if name.lower() == b"x-sso-result" and value == b"fail":
                        status_holder["sso_failed"] = True
            await send(message)

        await self.app(scope, receive, send_wrapper)

        if is_sso:
            if status_holder.get("sso_failed"):
                if len(self._sso_failures) > 10_000:  # bound memory: drop idle IPs
                    cutoff = time.time() - self.WINDOW_SECONDS
                    self._sso_failures = defaultdict(
                        list, {k: v for k, v in self._sso_failures.items() if v and v[-1] > cutoff}
                    )
                self._sso_failures[ip].append(time.time())
            return

        # Record failed attempts (status 400 = bad credentials from FastAPI Users)
        if status_holder.get("status") in (400, 401, 422):
            failures[ip].append(time.time())

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        await self.dispatch(scope, receive, send)


# MCP OAuth (2.6.0 M3) endpoints that authenticate on their own (or are public
# metadata). Exact paths only: anything else under /.well-known or /oauth must
# not slip past AuthMiddleware into the proxy catch-all.
_MCP_OAUTH_PATHS = frozenset((
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/oauth/authorize",
    "/oauth/token",
    "/oauth/revoke",
    "/oauth/jwks.json",
    "/oauth/register",
    "/oauth/client-metadata.json",  # M4: the gateway's own CIMD toward upstream authorization servers
))


def _is_mcp_oauth_path(path: str) -> bool:
    if path in _MCP_OAUTH_PATHS:
        return True
    prefix = "/.well-known/oauth-protected-resource/mcp/"
    return path.startswith(prefix) and "/" not in path[len(prefix):]


def _mcp_cors_path(path: str) -> bool:
    return (
        path == "/mcp" or path.startswith("/mcp/")
        or path.startswith("/.well-known/oauth-")
        or path in ("/oauth/token", "/oauth/revoke", "/oauth/register", "/oauth/jwks.json")
    )


class McpCorsMiddleware:
    """Narrow CORS for browser-based MCP clients (``MCP_CORS_ORIGINS``, empty = off).

    Covers ``/mcp``, the OAuth discovery documents and the token, revocation,
    registration and JWKS endpoints only. Credentials are never allowed (no
    ``Access-Control-Allow-Credentials``), so the login cookie cannot ride
    along; clients authenticate with Bearer tokens. ``WWW-Authenticate`` and
    ``Mcp-Session-Id`` are exposed so a browser client can start the OAuth
    flow and keep a legacy session.
    """

    ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
    _BASE_HEADERS = frozenset((
        "authorization", "content-type", "accept", "x-api-key", "last-event-id",
        "mcp-protocol-version", "mcp-session-id", "mcp-method", "mcp-name",
    ))
    EXPOSE = "WWW-Authenticate, Mcp-Session-Id, Retry-After"

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _origins() -> set[str]:
        return {o.strip().rstrip("/") for o in os.getenv("MCP_CORS_ORIGINS", "").split(",") if o.strip()}

    def _allowed_headers(self, requested: str):
        names = [h.strip().lower() for h in requested.split(",") if h.strip()]
        for name in names:
            if name not in self._BASE_HEADERS and not name.startswith("mcp-param-"):
                return None
        return ", ".join(names) if names else "authorization, content-type"

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _mcp_cors_path(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        origin = headers.get(b"origin", b"").decode("latin-1").rstrip("/")
        if not origin or origin not in self._origins():
            await self.app(scope, receive, send)
            return

        if scope["method"] == "OPTIONS" and b"access-control-request-method" in headers:
            requested = headers.get(b"access-control-request-headers", b"").decode("latin-1")
            allow_headers = self._allowed_headers(requested)
            if allow_headers is None:
                response = Response(status_code=403, content="CORS header not allowed")
            else:
                response = Response(status_code=204, headers={
                    "Access-Control-Allow-Origin": origin,
                    "Access-Control-Allow-Methods": self.ALLOW_METHODS,
                    "Access-Control-Allow-Headers": allow_headers,
                    "Access-Control-Max-Age": "600",
                    "Vary": "Origin",
                })
            await response(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h["Access-Control-Allow-Origin"] = origin
                h["Access-Control-Expose-Headers"] = self.EXPOSE
                h.append("Vary", "Origin")
            await send(message)

        await self.app(scope, receive, send_wrapper)


class AuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # ``Request`` is a thin view over the scope - constructing one does not
        # buffer anything. State assigned below lands in scope["state"], so
        # downstream routers see request.state.user exactly as before.
        request = Request(scope)

        # Skip auth for docs, health, root, admin, and the React UI shell
        # (UI routes serve only static files; every data call goes to
        # /admin or /auth, which enforce the session themselves).
        from .routers.spa import is_spa_path

        path = request.url.path
        if (
            path in ["/", "/health", "/metrics", "/docs", "/openapi.json", "/favicon.ico"]
            or path.startswith(("/admin", "/auth", "/static", "/api/v1/bots", "/api/client-snippets", "/api/v1/agents/ingest"))
            # MCP OAuth: public metadata and the OAuth endpoints, which do their own client auth.
            or _is_mcp_oauth_path(path)
            or (request.method in ("GET", "HEAD") and is_spa_path(path))
        ):
            await self.app(scope, receive, send)
            return

        # MCP gateway: an API key or an MCP OAuth access token only. The
        # login cookie is never accepted here -- CSRF covers /admin and /auth
        # only, so a cookie would let any web page drive an admin's MCP tools.
        from .mcp.auth import authenticate as _mcp_authenticate, is_mcp_path

        if is_mcp_path(path):
            principal, denied = await _mcp_authenticate(request, _async_session)
            if denied is not None:
                await denied(scope, receive, send)
                return
            request.state.user = principal
            request.state.auth_method = getattr(principal, "mcp_auth_method", "api_key")
            await self.app(scope, receive, send)
            return

        auth_header = request.headers.get("Authorization")
        api_key_header = request.headers.get("x-api-key")
        cookie_token = request.cookies.get("fastapiusersauth")

        token = None
        if api_key_header:
            token = api_key_header
        elif auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]

        if token:
            auth_service = get_auth_service()
            async with _async_session() as session:
                api_key = await auth_service.validate_key(session, token)

            if not api_key:
                response = Response(content="Invalid API Key", status_code=401)
                await response(scope, receive, send)
                return

            request.state.user = api_key
            request.state.auth_method = "api_key"
            await self.app(scope, receive, send)
            return

        if cookie_token:
            # UI user authenticated via cookie, defer to router dependencies
            await self.app(scope, receive, send)
            return

        # Method 2: Check for SPIFFE ID (mTLS/Sidecar).
        # A raw X-Spiffe-ID header is spoofable, so it is IGNORED unless
        # SPIFFE_TRUSTED_HEADER is explicitly enabled (service-mesh deployments
        # where a trusted sidecar overwrites the header on every request).
        # Even then, the sidecar must present the shared secret
        # X-Spiffe-Token == SPIFFE_SIDECAR_TOKEN; fail closed if unset.
        spiffe_id = request.headers.get("X-Spiffe-ID")
        if spiffe_id and config.SPIFFE_TRUSTED_HEADER:
            if not config.SPIFFE_SIDECAR_TOKEN:
                logger.error(
                    "SPIFFE_TRUSTED_HEADER is enabled but SPIFFE_SIDECAR_TOKEN is "
                    "unset; refusing SPIFFE authentication (fail closed)."
                )
            elif secrets.compare_digest(
                request.headers.get("X-Spiffe-Token") or "", config.SPIFFE_SIDECAR_TOKEN
            ):
                request.state.user = {"type": "workload", "spiffe_id": spiffe_id}
                request.state.auth_method = "spiffe"
                await self.app(scope, receive, send)
                return

        response = Response(content="Missing or invalid Authorization (Bearer Token or SPIFFE ID)", status_code=401)
        await response(scope, receive, send)


class CSRFMiddleware:
    """Double-submit cookie CSRF protection for cookie-authenticated requests.

    Pure ASGI. For safe methods the response is passed through untouched; when
    the csrf_token cookie is absent we append a raw ``set-cookie`` header to the
    ``http.response.start`` message, formatted exactly like the previous
    ``Response.set_cookie("csrf_token", token, httponly=False,
    samesite="strict", secure=_IS_HTTPS)``.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)

        if request.method in ("GET", "HEAD", "OPTIONS"):
            if "csrf_token" in request.cookies:
                await self.app(scope, receive, send)
                return

            token = secrets.token_urlsafe(32)
            cookie_header = _set_cookie_header("csrf_token", token, secure=_IS_HTTPS)

            async def send_wrapper(message):
                if message["type"] == "http.response.start":
                    message = dict(message)
                    message["headers"] = list(message.get("headers") or [])
                    message["headers"].append((b"set-cookie", cookie_header))
                await send(message)

            await self.app(scope, receive, send_wrapper)
            return

        # Skip CSRF for API key auth (non-cookie auth)
        if request.headers.get("x-api-key") or (
            request.headers.get("authorization", "").startswith("Bearer ")
        ):
            await self.app(scope, receive, send)
            return

        # Skip CSRF for non-browser paths (proxy endpoints)
        if not request.url.path.startswith(("/admin", "/auth")):
            await self.app(scope, receive, send)
            return

        cookie_token = request.cookies.get("csrf_token")
        header_token = request.headers.get("x-csrf-token")

        if not cookie_token or not header_token or not secrets.compare_digest(cookie_token, header_token):
            response = Response(content="CSRF token missing or invalid", status_code=403)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class PolicyMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)

        from .routers.spa import is_spa_path

        # Skip for health/admin/docs/auth/static/SPA routes
        path = request.url.path
        if (
            path in ["/health", "/metrics", "/docs", "/openapi.json", "/favicon.ico"]
            or path.startswith(("/admin", "/auth", "/static", "/api/v1/bots", "/api/v1/agents/ingest"))
            or _is_mcp_oauth_path(path)
            or (request.method in ("GET", "HEAD") and is_spa_path(path))
        ):
            await self.app(scope, receive, send)
            return

        from .policy import get_policy_engine, PolicyRequest

        policy_engine = get_policy_engine()

        # Build Policy Request
        policy_req = PolicyRequest(
            user=getattr(request.state, "user", {}),
            action="call_llm",
            resource=request.url.path,
            context={
                "method": request.method,
                "remote": request.client.host if request.client else "unknown"
            }
        )

        # Pass a DB session so the engine can load configurable SCOPE_RULES.
        # If the session fails, the engine falls back to built-in defaults.
        session = None
        try:
            async with _async_session() as session:
                allowed = await policy_engine.evaluate(policy_req, session=session)
        except Exception:
            allowed = await policy_engine.evaluate(policy_req, session=None)

        from .audit import get_audit_logger
        audit = get_audit_logger()
        audit.log(
            event_type="policy_eval",
            user=policy_req.user,
            resource=policy_req.resource,
            decision="allow" if allowed else "deny",
            metadata=policy_req.context,
            ip_address=request.client.host if request.client else None,
        )

        if not allowed:
            response = Response(content="Forbidden by Policy", status_code=403)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class SpendBasisMiddleware:
    """Echo the spend-authority decision on every proxied response.

    A client told "you're under budget" by a 200 has no idea how close the ceiling was
    or whether other requests were being held against it. When authorize_request() ran,
    its decision lives in state; this stamps it on the response — including streamed
    ones, because the header rides the http.response.start message before any body
    chunk exists.

    Pure ASGI for the same reason SecurityHeadersMiddleware is: no response buffering.
    The handler writes request.state.spend_basis; Starlette's State is a facade over the
    shared scope["state"] dict, so the write lands here (FastAPI falls back to the raw
    dict for unknown attributes, so reading scope["state"] is reliable both ways).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        scope.setdefault("state", {})

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                basis = scope.get("state", {}).get("spend_basis")
                if isinstance(basis, dict):
                    headers = MutableHeaders(scope=message)
                    est = basis.get("estimated_usd")
                    buckets = basis.get("buckets") or {}
                    headroom = None
                    for b in buckets.values():
                        left = b.get("ceiling", 0) - b.get("committed", 0)
                        headroom = left if headroom is None else min(headroom, left)
                    parts = [f"estimated_usd={est:.6f}" if isinstance(est, (int, float)) else "estimated_usd=unknown"]
                    if isinstance(headroom, (int, float)):
                        parts.append(f"headroom_usd={max(0.0, headroom):.6f}")
                    parts.append("basis=estimate+inflight" if buckets else "basis=none")
                    headers["X-Gateway-Spend-Basis"] = "; ".join(parts)
                opt_hdr = scope.get("state", {}).get("optimizer_header")
                if isinstance(opt_hdr, str) and opt_hdr:
                    headers = MutableHeaders(scope=message)
                    headers["X-Gateway-Optimizer"] = opt_hdr
            await send(message)

        await self.app(scope, receive, send_wrapper)


class BackpressureMiddleware:
    """Adaptive in-flight inference limiter shedding excess concurrency with HTTP 529.

    Note: in pure ASGI the guard slot is held until the inner app call fully
    completes (including streamed body transmission), whereas the previous
    BaseHTTPMiddleware released it when the response object was returned. This
    slightly tightens in-flight accounting for streamed inference responses,
    which is the stricter (safer) direction for overload shedding.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from .services.backpressure_service import is_inference_path, backpressure_guard
        from fastapi import HTTPException
        from fastapi.responses import JSONResponse

        path = scope.get("path", "")
        if is_inference_path(path):
            try:
                async with backpressure_guard():
                    await self.app(scope, receive, send)
            except HTTPException as exc:
                response = JSONResponse(
                    status_code=exc.status_code,
                    content={"error": exc.detail},
                    headers=dict(exc.headers or {}),
                )
                await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class RequestBodyLimitMiddleware:
    """Reject oversized request bodies with a JSON error agents can read.

    Why this is not just an nginx directive: nginx answers 413 with an HTML page
    (``<center>413 Request Entity Too Large</center>``), which an LLM client
    surfaces as "Failed to get response from the AI model: 502 ... 413 <html>";
    the agent retries five times and gives up. Only the gateway knows the limit,
    whether context recovery is armed, and what the client should change, so the
    gateway must be the component that answers.

    Memory behaviour matters more here than anywhere else in the stack: an
    8 MB-per-request guard that buffers would turn 50 concurrent agent calls into
    400 MB of Python bytes. So:

    * Content-Length present (every OpenAI/Anthropic-compatible SDK, curl, httpx):
      decide from the header, read nothing, buffer nothing. This is the common case.
    * Chunked transfer without Content-Length: the size is unknowable up front, so
      the body is buffered only up to the ceiling, and an aggregate counter caps
      total in-flight buffering across requests. Past that counter a request is
      rejected instead of allowed to grow the heap.
    * A client that understates Content-Length is cut off with ``http.disconnect``
      rather than trusted.

    Above ``MAX_REQUEST_BYTES`` a body is refused unless context recovery is
    enabled, in which case up to ``MAX_REQUEST_HARD_BYTES`` may reach the router
    so it can compress the context instead of failing (services/context_recovery).
    """

    _METHODS = ("POST", "PUT", "PATCH")
    # Aggregate cap on chunked-body buffering across all in-flight requests.
    _PENDING_CAP = 128 * 1024 * 1024

    def __init__(self, app):
        self.app = app
        self._buffered = 0

    async def _reject(self, scope, receive, send, limit: int, actual: int):
        from fastapi.responses import JSONResponse
        from .services.context_recovery import build_messages_too_large_error, recovery_view_from_env

        recovery = recovery_view_from_env()
        reason = ("body is over the absolute ceiling, so it was not compressed"
                  if recovery.enabled and actual > config.MAX_REQUEST_BYTES else "")
        response = JSONResponse(
            status_code=413,
            content=build_messages_too_large_error(limit, actual, recovery, reason=reason),
            headers={"X-Gateway-Request-Limit-Bytes": str(limit)},
        )
        # This middleware sits outside SecurityHeadersMiddleware, so the guard
        # has to set those headers itself or error responses ship bare.
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        await response(scope, receive, send)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in self._METHODS:
            await self.app(scope, receive, send)
            return

        from .services.backpressure_service import is_inference_path

        # Inference endpoints only: knowledge/file uploads legitimately carry
        # large bodies and must keep their own (multipart) limits untouched.
        if not is_inference_path(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        limit = config.MAX_REQUEST_BYTES
        hard = max(limit, config.MAX_REQUEST_HARD_BYTES)
        ceiling = hard if config.CONTEXT_RECOVERY_ENABLED else limit

        raw_cl = dict(scope.get("headers") or []).get(b"content-length")
        declared = None
        if raw_cl is not None:
            try:
                declared = int(raw_cl)
            except ValueError:
                declared = None

        if declared is not None:
            if declared > ceiling:
                await self._reject(scope, receive, send,
                                   ceiling if ceiling == limit else hard, declared)
                return
            sent = [0]

            async def guarded_receive():
                message = await receive()
                if message["type"] == "http.request":
                    sent[0] += len(message.get("body") or b"")
                    # A client that understates Content-Length must not be able to
                    # stream an unbounded body behind a small header.
                    if sent[0] > ceiling:
                        return {"type": "http.disconnect"}
                return message

            await self.app(scope, guarded_receive, send)
            return

        # Unknown length: buffer just enough to decide, with a global cap.
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break  # client aborted; the disconnect is replayed below
            chunk = message.get("body") or b""
            chunks.append(chunk)
            total += len(chunk)
            if total > ceiling or self._buffered + total > self._PENDING_CAP:
                await self._reject(scope, receive, send, ceiling, total)
                return
            if not message.get("more_body", False):
                break

        queue = list(chunks)
        self._buffered += total

        async def replay_receive():
            if queue:
                return {"type": "http.request", "body": queue.pop(0), "more_body": bool(queue)}
            return await receive()

        try:
            await self.app(scope, replay_receive, send)
        finally:
            self._buffered -= total
