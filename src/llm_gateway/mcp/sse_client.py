"""Legacy MCP HTTP+SSE (2024-11-05) upstream bridge.

Speaks the original two-channel MCP transport:
1. Open a streaming ``GET`` request to ``server.url`` expecting ``text/event-stream``.
2. Wait for the server's ``event: endpoint`` message with the message POST URL.
3. Verify the endpoint URL is **same-origin** with ``server.url`` and passes
   :func:`ssrf.validate_url` (no SSRF pivot to another host/port/scheme).
4. ``POST`` JSON-RPC messages to that endpoint URL and correlate responses
   received on the SSE stream by ``id``.

Every outbound request goes through :class:`ssrf.PinnedTransport` (or the
injected ``transport_factory`` in tests), with ``follow_redirects=False``,
``trust_env=False``, and only gateway-built auth headers (never caller token
passthrough).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urljoin, urlsplit

import httpx

from . import protocol as p
from .ssrf import PinnedTransport, SSRFError, effective_allow_private, read_capped, validate_url
from .upstream_auth import AUTH_MODES_OAUTH

logger = logging.getLogger(__name__)

# Legacy HTTP+SSE protocol revision.
SSE_PROTOCOL_VERSION = "2024-11-05"

AuthCallback = Callable[..., Awaitable[dict[str, str]]]


class SseUpstreamError(Exception):
    """Error raised when a legacy HTTP+SSE MCP upstream fails."""

    def __init__(self, message: str, *, status: Optional[int] = None, rpc_error: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.rpc_error = rpc_error


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def same_origin(base_url: str, target_url: str) -> bool:
    """Return True only when ``target_url`` has the exact same (scheme, host, port)."""
    return _origin(base_url) == _origin(target_url)


class _SseSession:
    """One active HTTP+SSE upstream connection (GET event stream + POST endpoint)."""

    def __init__(
        self,
        *,
        session_key: tuple[int, str],
        server_id: int,
        slug: str,
        url: str,
        config_key: tuple,
        client: httpx.AsyncClient,
        allow_private: bool,
        max_response_bytes: int,
        auth_headers: dict[str, str],
    ):
        self.session_key = session_key
        self.server_id = server_id
        self.slug = slug
        self.url = url
        self.config_key = config_key
        self.client = client
        self.allow_private = allow_private
        self.max_response_bytes = max_response_bytes
        self.auth_headers = dict(auth_headers)

        self.endpoint_url: Optional[str] = None
        self.ready = asyncio.Event()
        self.startup_error: Optional[SseUpstreamError] = None
        self.closed = False
        self._pending: dict[Any, asyncio.Future[dict]] = {}
        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._init_result: dict = {}
        self._protocol_version: str = SSE_PROTOCOL_VERSION
        self._task: Optional[asyncio.Task] = None

    @property
    def alive(self) -> bool:
        return not self.closed and self.startup_error is None

    def _fail_all(self, exc: SseUpstreamError) -> None:
        if not self.ready.is_set():
            if self.startup_error is None:
                self.startup_error = exc
            self.ready.set()
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    def _handle_event(self, event_type: str, data: str) -> None:
        ev = (event_type or "message").strip().lower()
        if ev == "endpoint":
            raw = data.strip()
            if not raw:
                self._fail_all(SseUpstreamError("SSE upstream returned an empty endpoint event"))
                return
            resolved = urljoin(self.url, raw)
            if not same_origin(self.url, resolved):
                self._fail_all(
                    SseUpstreamError(
                        "SSE upstream returned a cross-origin endpoint URL; refusing SSRF pivot",
                        status=502,
                    )
                )
                return
            try:
                validate_url(resolved, allow_private=self.allow_private)
            except SSRFError as exc:
                self._fail_all(SseUpstreamError(str(exc), status=502))
                return
            self.endpoint_url = resolved
            self.ready.set()
            return

        if ev == "message":
            if not data:
                return
            try:
                msg = json.loads(data)
            except ValueError:
                logger.debug("mcp sse (%s): ignoring non-JSON message event", self.slug)
                return
            if not isinstance(msg, dict):
                return
            mid = msg.get("id")
            if mid is not None and ("result" in msg or "error" in msg):
                fut = self._pending.pop(mid, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)

    async def _run_stream(self) -> None:
        headers = {
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            **self.auth_headers,
        }
        error: Optional[SseUpstreamError] = None
        try:
            async with self.client.stream("GET", self.url, headers=headers) as resp:
                if 300 <= resp.status_code < 400:
                    error = SseUpstreamError(
                        f"Upstream answered a redirect ({resp.status_code}); redirects are not followed",
                        status=resp.status_code,
                    )
                    return
                if resp.status_code >= 400:
                    body = await read_capped(resp, min(self.max_response_bytes, 4096))
                    detail = " ".join(body.decode("utf-8", "replace").split())[:300]
                    msg = f"SSE upstream rejected connection (HTTP {resp.status_code})"
                    if detail:
                        msg += f": {detail}"
                    error = SseUpstreamError(msg, status=resp.status_code)
                    return
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" not in ctype:
                    error = SseUpstreamError(
                        f"SSE upstream did not return text/event-stream (got {ctype or 'unknown'})",
                        status=resp.status_code,
                    )
                    return

                event_type = "message"
                data_lines: list[str] = []
                event_bytes = 0
                line_buf = bytearray()

                async for chunk in resp.aiter_bytes():
                    if self.closed:
                        break
                    line_buf.extend(chunk)
                    while True:
                        nl = line_buf.find(b"\n")
                        if nl < 0:
                            if len(line_buf) > self.max_response_bytes:
                                error = SseUpstreamError(
                                    f"SSE event exceeded {self.max_response_bytes} bytes"
                                )
                                return
                            break
                        raw_line = bytes(line_buf[:nl]).rstrip(b"\r")
                        del line_buf[: nl + 1]
                        line = raw_line.decode("utf-8", "replace")
                        if line == "":
                            if data_lines:
                                self._handle_event(event_type, "\n".join(data_lines))
                                if self.startup_error is not None:
                                    error = self.startup_error
                                    return
                            event_type = "message"
                            data_lines = []
                            event_bytes = 0
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("event:"):
                            event_type = line[6:].lstrip(" ")
                        elif line.startswith("data:"):
                            val = line[5:].lstrip(" ")
                            event_bytes += len(val.encode("utf-8")) + 1
                            if event_bytes > self.max_response_bytes:
                                error = SseUpstreamError(
                                    f"SSE event exceeded {self.max_response_bytes} bytes"
                                )
                                return
                            data_lines.append(val)
                # Flush trailing event if stream ended cleanly without blank line.
                if data_lines and self.startup_error is None:
                    self._handle_event(event_type, "\n".join(data_lines))
                if error is None and self.startup_error is None:
                    error = SseUpstreamError("SSE upstream stream closed")
        except asyncio.CancelledError:
            error = SseUpstreamError("SSE upstream connection closed")
            raise
        except SSRFError as exc:
            error = SseUpstreamError(str(exc), status=502)
        except httpx.HTTPError as exc:
            error = SseUpstreamError(f"SSE upstream request failed: {type(exc).__name__}")
        finally:
            self.closed = True
            self._fail_all(error or SseUpstreamError("SSE upstream stream closed"))

    def start(self) -> None:
        self._task = asyncio.create_task(self._run_stream())

    async def wait_ready(self, timeout_s: float) -> str:
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            raise SseUpstreamError("Timed out waiting for SSE endpoint event") from exc
        if self.startup_error is not None:
            raise self.startup_error
        if not self.endpoint_url:
            raise SseUpstreamError("SSE upstream did not provide an endpoint URL")
        return self.endpoint_url

    async def post_message(
        self,
        msg: dict,
        headers: dict[str, str],
        timeout_s: float,
    ) -> Optional[dict]:
        assert self.endpoint_url is not None
        if not same_origin(self.url, self.endpoint_url):
            raise SseUpstreamError("SSE endpoint URL is not same-origin with server URL")
        try:
            validate_url(self.endpoint_url, allow_private=self.allow_private)
        except SSRFError as exc:
            raise SseUpstreamError(str(exc)) from exc

        req_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        }
        try:
            async with self.client.stream(
                "POST",
                self.endpoint_url,
                content=json.dumps(msg).encode("utf-8"),
                headers=req_headers,
            ) as resp:
                if 300 <= resp.status_code < 400:
                    raise SseUpstreamError(
                        f"Upstream answered a redirect ({resp.status_code}); redirects are not followed",
                        status=resp.status_code,
                    )
                if resp.status_code >= 400:
                    body = await read_capped(resp, min(self.max_response_bytes, 4096))
                    detail = " ".join(body.decode("utf-8", "replace").split())[:300]
                    err = f"SSE upstream POST failed (HTTP {resp.status_code})"
                    if detail:
                        err += f": {detail}"
                    raise SseUpstreamError(err, status=resp.status_code)
                body = await read_capped(resp, self.max_response_bytes)
                if body:
                    try:
                        parsed = json.loads(body)
                        if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                            return parsed
                    except ValueError:
                        pass
                return None
        except SseUpstreamError:
            raise
        except SSRFError as exc:
            raise SseUpstreamError(str(exc)) from exc
        except asyncio.TimeoutError as exc:
            raise SseUpstreamError("Upstream timed out") from exc
        except httpx.HTTPError as exc:
            raise SseUpstreamError(f"Upstream request failed: {type(exc).__name__}") from exc

    async def send_request(
        self,
        msg: dict,
        headers: dict[str, str],
        timeout_s: float,
    ) -> dict:
        mid = msg["id"]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        self._pending[mid] = fut
        try:
            direct = await asyncio.wait_for(self.post_message(msg, headers, timeout_s), timeout=timeout_s)
            if direct is not None and direct.get("id") == mid:
                self._pending.pop(mid, None)
                if not fut.done():
                    fut.set_result(direct)
                return direct
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            self._pending.pop(mid, None)
            raise SseUpstreamError("SSE upstream timed out") from exc
        except BaseException:
            self._pending.pop(mid, None)
            raise

    async def close(self) -> None:
        self.closed = True
        self._fail_all(SseUpstreamError("SSE upstream connection closed"))
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.client.aclose()
        except Exception:  # pragma: no cover
            pass


class McpSseTransport:
    """Pool of legacy HTTP+SSE MCP upstream sessions keyed by ``(server_id, user_id)``."""

    def __init__(self, transport_factory: Optional[Callable[[Any], httpx.AsyncBaseTransport]] = None) -> None:
        self.transport_factory = transport_factory
        self._sessions: dict[tuple[int, str], _SseSession] = {}
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._ids = itertools.count(1)

    def _lock(self, key: tuple[int, str]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    def _make_client(self, server, allow_private: bool) -> httpx.AsyncClient:
        transport = (
            self.transport_factory(server)
            if self.transport_factory
            else PinnedTransport(allow_private=allow_private)
        )
        timeout = float(getattr(server, "timeout_s", None) or 30.0)
        return httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout), read=None),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=4),
            trust_env=False,
        )

    def _config_key(self, server) -> tuple:
        return (
            server.id,
            server.url,
            bool(getattr(server, "allow_private", False)),
            str(getattr(server, "updated_at", "")),
            float(getattr(server, "timeout_s", 30.0)),
        )

    async def _open_session(
        self,
        server,
        session_key: tuple[int, str],
        auth_cb: AuthCallback,
        *,
        force_auth_refresh: bool = False,
        stale_token: Optional[str] = None,
    ) -> _SseSession:
        allow_private = effective_allow_private(server.allow_private)
        try:
            validate_url(server.url, allow_private=allow_private)
        except SSRFError as exc:
            raise SseUpstreamError(str(exc), status=502) from exc

        auth_mode = (getattr(server, "auth_mode", None) or "none").lower()
        timeout_s = float(getattr(server, "timeout_s", None) or 30.0)
        limit = int(getattr(server, "max_response_bytes", None) or 4 * 1024 * 1024)
        cfg_key = self._config_key(server)
        auth_headers: dict[str, str] = {}

        for attempt in (0, 1):
            if attempt == 0:
                auth_headers = await auth_cb(force_refresh=force_auth_refresh, stale=stale_token)
            else:
                stale = (auth_headers.get("Authorization") or "")[7:] or None
                auth_headers = await auth_cb(force_refresh=True, stale=stale)

            client = self._make_client(server, allow_private)
            session = _SseSession(
                session_key=session_key,
                server_id=server.id,
                slug=server.slug,
                url=server.url,
                config_key=cfg_key,
                client=client,
                allow_private=allow_private,
                max_response_bytes=limit,
                auth_headers=auth_headers,
            )
            session.start()
            try:
                await session.wait_ready(timeout_s)
                return session
            except SseUpstreamError as exc:
                await session.close()
                if exc.status == 401 and attempt == 0 and not force_auth_refresh and auth_mode in AUTH_MODES_OAUTH:
                    continue
                raise
        raise SseUpstreamError("SSE upstream failed to establish session")  # pragma: no cover

    async def _get_session(
        self,
        server,
        session_key: tuple[int, str],
        auth_cb: AuthCallback,
        *,
        force: bool = False,
        force_auth_refresh: bool = False,
        stale_token: Optional[str] = None,
    ) -> _SseSession:
        cfg_key = self._config_key(server)
        if not force:
            existing = self._sessions.get(session_key)
            if existing is not None and existing.config_key == cfg_key and existing.alive:
                return existing

        async with self._lock(session_key):
            if not force:
                existing = self._sessions.get(session_key)
                if existing is not None and existing.config_key == cfg_key and existing.alive:
                    return existing
            old = self._sessions.pop(session_key, None)
            if old is not None:
                await old.close()
            session = await self._open_session(
                server,
                session_key,
                auth_cb,
                force_auth_refresh=force_auth_refresh,
                stale_token=stale_token,
            )
            self._sessions[session_key] = session
            return session

    async def _ensure_initialized(
        self,
        server,
        session: _SseSession,
        auth_cb: AuthCallback,
    ) -> None:
        if session._initialized:
            return
        async with session._init_lock:
            if session._initialized:
                return
            timeout_s = float(getattr(server, "timeout_s", None) or 30.0)
            init_msg = {
                "jsonrpc": "2.0",
                "id": next(self._ids),
                "method": "initialize",
                "params": {
                    "protocolVersion": SSE_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "llm-secure-gateway", "version": "0"},
                },
            }
            resp = await session.send_request(init_msg, session.auth_headers, timeout_s)
            if "error" in resp or "result" not in resp:
                err = resp.get("error") or {}
                raise SseUpstreamError(
                    f"SSE upstream initialize failed: {err.get('message', 'error')}",
                    rpc_error=err,
                )
            res = resp.get("result") or {}
            version = res.get("protocolVersion") or SSE_PROTOCOL_VERSION
            session._protocol_version = version
            session._init_result = res
            try:
                await session.post_message(
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    session.auth_headers,
                    timeout_s,
                )
            except SseUpstreamError:
                logger.debug("mcp sse: notifications/initialized to %s failed", server.slug)
            session._initialized = True

    def _build_message(self, method: str, params: Optional[dict], extra_meta: Optional[dict]) -> dict:
        params = dict(params or {})
        meta = {
            k: v
            for k, v in (params.get("_meta") or {}).items()
            if not k.startswith("io.modelcontextprotocol/")
        }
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

    async def discover(
        self,
        server,
        session_key: tuple[int, str],
        auth_cb: AuthCallback,
    ) -> dict:
        session = await self._get_session(server, session_key, auth_cb)
        try:
            await self._ensure_initialized(server, session, auth_cb)
        except SseUpstreamError:
            self._sessions.pop(session_key, None)
            await session.close()
            raise
        init = session._init_result or {}
        return {
            "era": p.ERA_LEGACY,
            "version": session._protocol_version or init.get("protocolVersion") or SSE_PROTOCOL_VERSION,
            "server_info": init.get("serverInfo") or {},
            "capabilities": init.get("capabilities") or {},
            "instructions": init.get("instructions"),
        }

    async def request(
        self,
        server,
        method: str,
        params: Optional[dict],
        *,
        session_key: tuple[int, str],
        auth_cb: AuthCallback,
        extra_meta: Optional[dict] = None,
    ) -> dict:
        timeout_s = float(getattr(server, "timeout_s", None) or 30.0)
        force_auth = False
        stale_token: Optional[str] = None
        for attempt in (0, 1):
            session = await self._get_session(
                server,
                session_key,
                auth_cb,
                force=attempt == 1,
                force_auth_refresh=force_auth,
                stale_token=stale_token,
            )
            try:
                await self._ensure_initialized(server, session, auth_cb)
                msg = self._build_message(method, params, extra_meta)
                return await session.send_request(msg, session.auth_headers, timeout_s)
            except SseUpstreamError as exc:
                stale_token = (session.auth_headers.get("Authorization") or "")[7:] or None
                self._sessions.pop(session_key, None)
                await session.close()
                if attempt == 0 and exc.status == 401 and (getattr(server, "auth_mode", None) or "none").lower() in AUTH_MODES_OAUTH:
                    force_auth = True
                    continue
                raise
        raise SseUpstreamError("SSE upstream request failed")  # pragma: no cover

    def forget(self, server_id: int) -> None:
        """Close and drop all SSE sessions for ``server_id``."""
        for key in [k for k in self._sessions if k[0] == server_id]:
            session = self._sessions.pop(key)
            try:
                asyncio.get_running_loop().create_task(session.close())
            except RuntimeError:
                pass

    async def aclose(self) -> None:
        """Close all active SSE sessions."""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            try:
                await session.close()
            except Exception:  # pragma: no cover
                pass
