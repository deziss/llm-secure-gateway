"""Pooled client for upstream MCP servers, speaking both protocol eras.

The gateway is itself a dual-era MCP *client* toward upstreams: it tries a
modern (2026-07-28, stateless) request first and falls back to the legacy
``initialize`` + ``Mcp-Session-Id`` handshake when the upstream answers with
a 4xx that is not a recognized modern JSON-RPC error. The era found is cached
per server (and persisted by the registry).

Every outbound request goes through :class:`ssrf.PinnedTransport`, carries
only gateway-built headers (never the caller's ``Authorization``,
``x-api-key`` or cookies) and is bounded by the server's timeout and
response-size cap. Redirects are not followed.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from . import protocol as p
from .sse_client import McpSseTransport, SseUpstreamError
from .ssrf import PinnedTransport, SSRFError, effective_allow_private, read_capped, validate_url
from .stdio import McpStdioTransport, StdioUpstreamError
from .upstream_auth import (
    AUTH_MODES_OAUTH,
    PER_USER_MODES,
    UpstreamAuthError,
    UpstreamNotConnected,
    upstream_auth_headers,
)

logger = logging.getLogger(__name__)

LIST_TOOLS_MAX_PAGES = 20


class UpstreamError(Exception):
    """The upstream could not be reached or answered something unusable."""

    def __init__(self, message: str, *, status: Optional[int] = None, rpc_error: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.rpc_error = rpc_error


class UpstreamAuthRequired(UpstreamError):
    """``oauth_user``: the caller must connect their upstream account (``connect_url``) first."""

    def __init__(self, message: str, *, slug: str, connect_url: str):
        super().__init__(message, status=401)
        self.slug = slug
        self.connect_url = connect_url


@dataclass
class _Reply:
    status: int
    headers: httpx.Headers
    messages: list[dict]
    text: str = ""  # start of a non-JSON-RPC body (error pages), for error messages

    def response_for(self, msg_id: Any) -> Optional[dict]:
        for m in self.messages:
            if m.get("id") == msg_id and ("result" in m or "error" in m):
                return m
        return None

    def modern_error_code(self) -> Optional[int]:
        for m in self.messages:
            err = m.get("error")
            if isinstance(err, dict) and err.get("code") in p.RECOGNIZED_MODERN_ERRORS:
                return err["code"]
        return None


def _parse_sse(body: bytes) -> list[dict]:
    out: list[dict] = []
    data_lines: list[str] = []
    for raw in body.decode("utf-8", "replace").splitlines() + [""]:
        if raw == "":
            if data_lines:
                try:
                    obj = json.loads("\n".join(data_lines))
                    if isinstance(obj, dict):
                        out.append(obj)
                except ValueError:
                    pass
                data_lines = []
            continue
        if raw.startswith(":"):
            continue
        if raw.startswith("data:"):
            data_lines.append(raw[5:].lstrip(" "))
    return out


def _no_rpc_error(reply: "_Reply", server) -> "UpstreamError":
    """An actionable error for a reply that carried no JSON-RPC message."""
    detail = reply.text or (reply.headers.get("www-authenticate") or "")
    if reply.status in (401, 403):
        mode = (getattr(server, "auth_mode", None) or "none").lower()
        hint = ("Set Upstream auth on this server: a static header such as "
                "'Authorization: Bearer <token>', client credentials, or OAuth."
                if mode == "none" else
                f"The configured upstream auth ({mode}) was rejected; check its token or credentials.")
        msg = f"Upstream requires authentication (HTTP {reply.status})"
        if detail:
            msg += f": {detail}"
        return UpstreamError(f"{msg}. {hint}", status=reply.status)
    msg = f"Upstream returned no JSON-RPC response (HTTP {reply.status})"
    if detail:
        msg += f": {detail}"
    return UpstreamError(msg, status=reply.status)


def _parse_body(content_type: str, body: bytes) -> list[dict]:
    if not body:
        return []
    if "text/event-stream" in content_type:
        return _parse_sse(body)
    try:
        obj = json.loads(body)
    except ValueError:
        return []
    if isinstance(obj, dict):
        return [obj]
    if isinstance(obj, list):
        return [o for o in obj if isinstance(o, dict)]
    return []


class McpUpstreamClient:
    """One pooled httpx client per server; era and legacy session cached per server."""

    def __init__(self, transport_factory: Optional[Callable[[Any], httpx.AsyncBaseTransport]] = None):
        # Tests inject a factory returning e.g. PinnedTransport(inner=MockTransport(...)).
        self.transport_factory = transport_factory
        self._clients: dict[tuple, httpx.AsyncClient] = {}
        self._eras: dict[int, str] = {}
        # Legacy sessions per (server, user): a per-user upstream (oauth_user,
        # token_exchange) must never see one user's session id with another's token.
        self._sessions: dict[tuple[int, str], tuple[Optional[str], str]] = {}
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._init_results: dict[int, dict] = {}
        self._ids = itertools.count(1)
        self._stdio = McpStdioTransport()
        self._sse = McpSseTransport(transport_factory=transport_factory)

    @staticmethod
    def _transport_of(server) -> str:
        return (getattr(server, "transport", None) or "streamable-http").strip().lower()

    # ------------------------------------------------------------------ pool
    def _key(self, server) -> tuple:
        return (server.id, server.url, bool(server.allow_private), str(server.updated_at), float(server.timeout_s))

    def _client(self, server) -> httpx.AsyncClient:
        key = self._key(server)
        client = self._clients.get(key)
        if client is not None:
            return client
        for old in [k for k in self._clients if k[0] == server.id]:
            stale = self._clients.pop(old)
            try:
                asyncio.get_running_loop().create_task(stale.aclose())
            except RuntimeError:
                pass
        allow_private = effective_allow_private(server.allow_private)
        transport = (
            self.transport_factory(server)
            if self.transport_factory
            else PinnedTransport(allow_private=allow_private)
        )
        timeout = float(server.timeout_s or 30.0)
        client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
            trust_env=False,
        )
        self._clients[key] = client
        return client

    def forget(self, server_id: int) -> None:
        """Drop cached era/session (server edited or deleted)."""
        self._eras.pop(server_id, None)
        for k in [k for k in self._sessions if k[0] == server_id]:
            self._sessions.pop(k, None)
        self._init_results.pop(server_id, None)
        self._stdio.forget(server_id)
        self._sse.forget(server_id)
        try:
            from .upstream_oauth import forget_server

            forget_server(server_id)
        except Exception:  # pragma: no cover
            pass
        for old in [k for k in self._clients if k[0] == server_id]:
            stale = self._clients.pop(old)
            try:
                asyncio.get_running_loop().create_task(stale.aclose())
            except RuntimeError:
                pass

    async def aclose(self) -> None:
        await self._stdio.aclose()
        await self._sse.aclose()
        clients = list(self._clients.values())
        self._clients.clear()
        for c in clients:
            try:
                await c.aclose()
            except Exception:  # pragma: no cover
                pass

    def _lock(self, key: tuple[int, str]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def _session_key(self, server, principal) -> tuple[int, str]:
        if (server.auth_mode or "none").lower() not in PER_USER_MODES:
            return (server.id, "")
        from .upstream_oauth import principal_user_id

        return (server.id, await principal_user_id(principal) or "")

    # ------------------------------------------------------------------ wire
    async def _post(self, server, message: dict, headers: dict[str, str]) -> _Reply:
        allow_private = effective_allow_private(server.allow_private)
        try:
            validate_url(server.url, allow_private=allow_private)
        except SSRFError as exc:
            raise UpstreamError(str(exc)) from exc
        base = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        base.update(headers)
        limit = int(server.max_response_bytes or 4 * 1024 * 1024)
        client = self._client(server)

        async def _go() -> _Reply:
            async with client.stream("POST", server.url, content=json.dumps(message).encode(), headers=base) as resp:
                if 300 <= resp.status_code < 400:
                    raise UpstreamError(f"Upstream answered a redirect ({resp.status_code}); redirects are not followed",
                                        status=resp.status_code)
                body = await read_capped(resp, limit)
                msgs = _parse_body(resp.headers.get("content-type", ""), body)
                text = "" if msgs else " ".join(body[:600].decode("utf-8", "replace").split())[:300]
                return _Reply(resp.status_code, resp.headers, msgs, text)

        try:
            return await asyncio.wait_for(_go(), timeout=float(server.timeout_s or 30.0) + 1.0)
        except UpstreamError:
            raise
        except SSRFError as exc:
            raise UpstreamError(str(exc)) from exc
        except asyncio.TimeoutError as exc:
            raise UpstreamError("Upstream timed out") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Upstream request failed: {type(exc).__name__}") from exc

    async def _auth(self, server, principal, *, force_refresh: bool = False,
                    stale: Optional[str] = None) -> dict[str, str]:
        try:
            return await upstream_auth_headers(server, principal=principal, force_refresh=force_refresh,
                                               stale=stale)
        except UpstreamNotConnected as exc:
            raise UpstreamAuthRequired(str(exc), slug=exc.slug, connect_url=exc.connect_url) from exc
        except UpstreamAuthError as exc:
            raise UpstreamError(str(exc)) from exc

    async def _post_authed(self, server, principal, message: dict, headers: dict[str, str]) -> _Reply:
        """POST with the upstream credential; on a 401 refresh it once and retry (OAuth modes)."""
        auth = await self._auth(server, principal)
        reply = await self._post(server, message, {**auth, **headers})
        if reply.status != 401 or (server.auth_mode or "none").lower() not in AUTH_MODES_OAUTH:
            return reply
        stale = (auth.get("Authorization") or "")[7:] or None
        auth = await self._auth(server, principal, force_refresh=True, stale=stale)
        reply = await self._post(server, message, {**auth, **headers})
        if reply.status == 401:
            if (server.auth_mode or "").lower() == "oauth_user":
                from .upstream_oauth import connect_url, invalidate_user, principal_user_id

                user_id = await principal_user_id(principal)
                if user_id:
                    invalidate_user(server.id, user_id)
                raise UpstreamAuthRequired(
                    f"MCP server {server.slug} rejected your account; connect it again",
                    slug=server.slug, connect_url=connect_url(server.slug))
            raise UpstreamError("Upstream rejected the gateway's credential (HTTP 401)", status=401)
        return reply

    # ------------------------------------------------------------------ eras
    def _modern_message(self, method: str, params: Optional[dict], extra_meta: Optional[dict]) -> dict:
        params = dict(params or {})
        meta = dict(params.get("_meta") or {})
        meta.update(p.modern_meta())
        if extra_meta:
            meta.update(extra_meta)
        params["_meta"] = meta
        return {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}

    def _legacy_message(self, method: str, params: Optional[dict], extra_meta: Optional[dict]) -> dict:
        params = dict(params or {})
        meta = {k: v for k, v in (params.get("_meta") or {}).items() if not k.startswith("io.modelcontextprotocol/")}
        if extra_meta:
            meta.update(extra_meta)
        if meta:
            params["_meta"] = meta
        else:
            params.pop("_meta", None)
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": next(self._ids), "method": method}
        if params:
            msg["params"] = params
        return msg

    def _modern_headers(self, method: str, params: Optional[dict], input_schema: Any = None) -> dict[str, str]:
        h = {p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN, p.HDR_METHOD: method}
        field = p.NAME_METHODS.get(method)
        if field and params and params.get(field) is not None:
            h[p.HDR_NAME] = p.encode_header_value(params[field])
        if method == "tools/call" and input_schema is not None and params:
            h.update(p.param_headers_for(input_schema, params.get("arguments") or {}))
        return h

    async def _legacy_session(self, server, principal, *, force: bool = False) -> tuple[Optional[str], str]:
        skey = await self._session_key(server, principal)
        if not force and skey in self._sessions:
            return self._sessions[skey]
        async with self._lock(skey):
            if not force and skey in self._sessions:
                return self._sessions[skey]
            init = {
                "jsonrpc": "2.0",
                "id": next(self._ids),
                "method": "initialize",
                "params": {
                    "protocolVersion": p.LATEST_LEGACY,
                    "capabilities": {},
                    "clientInfo": {"name": "llm-secure-gateway", "version": "0"},
                },
            }
            reply = await self._post_authed(server, principal, init, {p.HDR_PROTOCOL_VERSION: p.LATEST_LEGACY})
            resp = reply.response_for(init["id"])
            if not resp and reply.status in (401, 403):
                raise _no_rpc_error(reply, server)
            if reply.status >= 400 or not resp or "result" not in resp:
                raise UpstreamError(f"Upstream initialize failed (HTTP {reply.status})", status=reply.status,
                                    rpc_error=(resp or {}).get("error"))
            version = resp["result"].get("protocolVersion") or p.LATEST_LEGACY
            if version not in p.LEGACY_VERSIONS:
                version = p.LATEST_LEGACY
            session_id = reply.headers.get(p.HDR_SESSION_ID)
            notif_headers = {p.HDR_PROTOCOL_VERSION: version}
            if session_id:
                notif_headers[p.HDR_SESSION_ID] = session_id
            try:
                await self._post_authed(server, principal, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                                        notif_headers)
            except UpstreamError:
                logger.debug("mcp: notifications/initialized to %s failed", server.slug)
            self._sessions[skey] = (session_id, version)
            self._init_results[server.id] = resp["result"]
            return session_id, version

    async def _request_legacy(self, server, method, params, *, principal, extra_meta) -> dict:
        for attempt in (0, 1):
            session_id, version = await self._legacy_session(server, principal, force=attempt == 1)
            msg = self._legacy_message(method, params, extra_meta)
            headers = {p.HDR_PROTOCOL_VERSION: version}
            if session_id:
                headers[p.HDR_SESSION_ID] = session_id
            reply = await self._post_authed(server, principal, msg, headers)
            if reply.status == 404 and session_id and attempt == 0:
                continue  # session expired upstream: initialize again once
            resp = reply.response_for(msg["id"])
            if resp is None:
                raise _no_rpc_error(reply, server)
            return resp
        raise UpstreamError("Upstream session could not be re-established")  # pragma: no cover

    async def _sse_auth_cb(self, server, principal):
        async def _cb(*, force_refresh: bool = False, stale: Optional[str] = None) -> dict[str, str]:
            return await self._auth(server, principal, force_refresh=force_refresh, stale=stale)

        return _cb

    async def request(self, server, method: str, params: Optional[dict] = None, *, principal: Any = None,
                      extra_meta: Optional[dict] = None, input_schema: Any = None) -> dict:
        """Send one request; return the upstream JSON-RPC response object (result or error)."""
        transport = self._transport_of(server)
        if transport == "stdio":
            try:
                resp = await self._stdio.request(server, method, params, extra_meta=extra_meta)
                self._eras[server.id] = p.ERA_LEGACY
                return resp
            except StdioUpstreamError as exc:
                raise UpstreamError(str(exc), status=exc.status, rpc_error=exc.rpc_error) from exc
        if transport == "sse":
            skey = await self._session_key(server, principal)
            auth_cb = await self._sse_auth_cb(server, principal)
            try:
                resp = await self._sse.request(
                    server, method, params, session_key=skey, auth_cb=auth_cb, extra_meta=extra_meta
                )
                self._eras[server.id] = p.ERA_LEGACY
                return resp
            except SseUpstreamError as exc:
                raise UpstreamError(str(exc), status=exc.status, rpc_error=exc.rpc_error) from exc

        era = self._eras.get(server.id) or server.protocol_era
        if era != p.ERA_LEGACY:
            msg = self._modern_message(method, params, extra_meta)
            headers = self._modern_headers(method, msg["params"], input_schema)
            reply = await self._post_authed(server, principal, msg, headers)
            resp = reply.response_for(msg["id"])
            modern_code = reply.modern_error_code()
            falls_back = (
                reply.status in (400, 404, 405) and modern_code is None
            ) or (
                # A legacy server without sessions may answer server/discover with "method not found".
                method == "server/discover" and resp is not None
                and (resp.get("error") or {}).get("code") == p.METHOD_NOT_FOUND
            ) or (
                modern_code == p.UNSUPPORTED_PROTOCOL_VERSION
                and not set((((resp or {}).get("error") or {}).get("data") or {}).get("supported") or [])
                & set(p.MODERN_VERSIONS)
            )
            if not falls_back:
                if resp is None:
                    raise _no_rpc_error(reply, server)
                self._eras[server.id] = p.ERA_MODERN
                return resp
            self._eras[server.id] = p.ERA_LEGACY
        return await self._request_legacy(server, method, params, principal=principal, extra_meta=extra_meta)

    def era_of(self, server) -> Optional[str]:
        if self._transport_of(server) in ("stdio", "sse"):
            return p.ERA_LEGACY
        return self._eras.get(server.id) or server.protocol_era

    # ------------------------------------------------------------------ API
    async def discover(self, server, *, principal: Any = None) -> dict:
        """Identity, era, version and capabilities of the upstream."""
        transport = self._transport_of(server)
        if transport == "stdio":
            try:
                info = await self._stdio.discover(server)
                self._eras[server.id] = p.ERA_LEGACY
                return info
            except StdioUpstreamError as exc:
                raise UpstreamError(str(exc), status=exc.status, rpc_error=exc.rpc_error) from exc
        if transport == "sse":
            skey = await self._session_key(server, principal)
            auth_cb = await self._sse_auth_cb(server, principal)
            try:
                info = await self._sse.discover(server, session_key=skey, auth_cb=auth_cb)
                self._eras[server.id] = p.ERA_LEGACY
                return info
            except SseUpstreamError as exc:
                raise UpstreamError(str(exc), status=exc.status, rpc_error=exc.rpc_error) from exc

        resp = await self.request(server, "server/discover", {}, principal=principal)
        era = self.era_of(server)
        if era == p.ERA_LEGACY:
            init = self._init_results.get(server.id) or {}
            session = self._sessions.get(await self._session_key(server, principal))
            return {
                "era": p.ERA_LEGACY,
                "version": (session[1] if session else init.get("protocolVersion")) or p.LATEST_LEGACY,
                "server_info": init.get("serverInfo") or {},
                "capabilities": init.get("capabilities") or {},
                "instructions": init.get("instructions"),
            }
        if "error" in resp:
            err = resp["error"] or {}
            raise UpstreamError(f"server/discover failed: {err.get('message', 'error')}", rpc_error=err)
        res = resp.get("result") or {}
        meta = res.get("_meta") or {}
        versions = res.get("supportedVersions") or []
        version = next((v for v in p.MODERN_VERSIONS if v in versions), p.LATEST_MODERN)
        return {
            "era": p.ERA_MODERN,
            "version": version,
            "server_info": meta.get(p.META_SERVER_INFO) or res.get("serverInfo") or {},
            "capabilities": res.get("capabilities") or {},
            "instructions": res.get("instructions"),
        }

    async def list_tools(self, server, *, principal: Any = None) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        for _ in range(LIST_TOOLS_MAX_PAGES):
            params = {"cursor": cursor} if cursor else {}
            resp = await self.request(server, "tools/list", params, principal=principal)
            if "error" in resp:
                err = resp["error"] or {}
                raise UpstreamError(f"tools/list failed: {err.get('message', 'error')}", rpc_error=err)
            res = resp.get("result") or {}
            for t in res.get("tools") or []:
                if isinstance(t, dict) and isinstance(t.get("name"), str):
                    tools.append(t)
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    async def call_tool(self, server, name: str, arguments: Any, *, principal: Any = None,
                        extra_meta: Optional[dict] = None, input_schema: Any = None) -> dict:
        params: dict[str, Any] = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return await self.request(server, "tools/call", params, principal=principal,
                                  extra_meta=extra_meta, input_schema=input_schema)


_client: Optional[McpUpstreamClient] = None


def get_upstream_client() -> McpUpstreamClient:
    global _client
    if _client is None:
        _client = McpUpstreamClient()
    return _client


def set_upstream_client(client: Optional[McpUpstreamClient]) -> None:
    """Swap the process-wide client (tests)."""
    global _client
    _client = client


async def close_upstream_client() -> None:
    if _client is not None:
        await _client.aclose()
