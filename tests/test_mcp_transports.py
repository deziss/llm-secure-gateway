"""Tests for MCP transport parity: stdio, legacy HTTP+SSE, OAuth header injection, and admin API validation."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

import llm_gateway.mcp.models  # noqa: F401
from llm_gateway.auth.models import Role, User
from llm_gateway.mcp import protocol as p
from llm_gateway.mcp import registry
from llm_gateway.mcp import tokens as tk
from llm_gateway.mcp import upstream_oauth as uo
from llm_gateway.mcp.client import McpUpstreamClient, UpstreamError, set_upstream_client
from llm_gateway.mcp.governance import invalidate_rules_cache
from llm_gateway.mcp.models import McpServer
from llm_gateway.mcp.ssrf import PinnedTransport
from llm_gateway.mcp.stdio import (
    StdioUpstreamError,
    build_sanitized_env,
    stdio_enabled,
    validate_stdio_command,
)
from llm_gateway.mcp.upstream_auth import UserRef, decrypt_secrets, encrypt_secrets
from mcp_fakes import fake_resolver

CSRF = {"x-csrf-token": "test-csrf-token"}
AS = "https://as.example.com"
SSE_URL = "https://sse.example.com/sse"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Inline stdio MCP server script used for live subprocess tests
# ---------------------------------------------------------------------------
STDIO_SERVER_SCRIPT = textwrap.dedent(
    """
    import json, os, sys

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            out = {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "tiny-stdio", "version": "1.0"},
                },
            }
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            out = {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "tools": [
                        {"name": "echo", "description": "echoes args", "inputSchema": {"type": "object"}},
                        {"name": "env_dump", "description": "dumps env keys", "inputSchema": {"type": "object"}},
                        {"name": "slow", "description": "sleeps", "inputSchema": {"type": "object"}},
                        {"name": "crash", "description": "exits", "inputSchema": {"type": "object"}},
                        {"name": "big", "description": "big response", "inputSchema": {"type": "object"}},
                    ]
                },
            }
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "echo":
                out = {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {"content": [{"type": "text", "text": json.dumps(args)}], "isError": False},
                }
            elif name == "env_dump":
                out = {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {"content": [{"type": "text", "text": json.dumps(dict(os.environ))}], "isError": False},
                }
            elif name == "slow":
                import time
                time.sleep(args.get("seconds", 2.0))
                out = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "done"}]}}
            elif name == "crash":
                sys.stderr.write("fatal boom\\n")
                sys.stderr.flush()
                os._exit(2)
            elif name == "big":
                out = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "x" * 2048}]}}
            else:
                out = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
        else:
            out = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
        sys.stdout.write(json.dumps(out) + "\\n")
        sys.stdout.flush()
    """
)


def _stdio_server(
    *,
    server_id: int = 1,
    slug: str = "local",
    command: str = sys.executable,
    args: list[str] | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 5.0,
    max_response_bytes: int = 1024 * 1024,
) -> SimpleNamespace:
    cfg: dict = {"stdio_command": command, "stdio_args": args if args is not None else ["-u", "-c", STDIO_SERVER_SCRIPT]}
    if cwd is not None:
        cfg["stdio_cwd"] = cwd
    secrets_enc = encrypt_secrets({"stdio_env": env}) if env else None
    return SimpleNamespace(
        id=server_id,
        slug=slug,
        url=f"stdio://{slug}",
        transport="stdio",
        auth_mode="none",
        auth_config=cfg,
        secrets_enc=secrets_enc,
        allow_private=False,
        timeout_s=timeout_s,
        max_response_bytes=max_response_bytes,
        protocol_era=None,
        updated_at=None,
    )


@pytest.fixture(autouse=True)
def _cleanup_caches():
    registry.invalidate_tools_cache()
    invalidate_rules_cache()
    tk.reset_key_caches()
    for cache in (uo._discovery_cache, uo._cc_cache, uo._xchg_cache, uo._user_cache, uo._owner_user_cache):
        cache.clear()
    yield
    uo.set_transport_factory(None)
    uo.set_session_factory(None)
    set_upstream_client(None)
    registry.invalidate_tools_cache()
    invalidate_rules_cache()
    tk.reset_key_caches()


# ---------------------------------------------------------------------------
# Stdio gating, allowlist & env sanitization
# ---------------------------------------------------------------------------
def test_stdio_disabled_by_default(monkeypatch):
    monkeypatch.delenv("MCP_ALLOW_STDIO_UPSTREAMS", raising=False)
    monkeypatch.setenv("MCP_STDIO_ALLOWED_COMMANDS", sys.executable)
    assert stdio_enabled() is False
    with pytest.raises(StdioUpstreamError) as exc_info:
        validate_stdio_command(sys.executable, [])
    assert exc_info.value.disabled is True
    assert exc_info.value.status == 403


def test_stdio_allowlist_enforcement(monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_STDIO_UPSTREAMS", "true")
    monkeypatch.delenv("MCP_STDIO_ALLOWED_COMMANDS", raising=False)
    with pytest.raises(StdioUpstreamError, match="MCP_STDIO_ALLOWED_COMMANDS"):
        validate_stdio_command(sys.executable, [])

    monkeypatch.setenv("MCP_STDIO_ALLOWED_COMMANDS", f"npx,{sys.executable}")
    # Allowed exact path
    assert validate_stdio_command(sys.executable, ["-V"])[0] == sys.executable
    # Allowed bare command name
    assert validate_stdio_command("/usr/local/bin/npx", ["-y", "server"])[0] == "/usr/local/bin/npx"
    # Disallowed executable
    with pytest.raises(StdioUpstreamError, match="not in MCP_STDIO_ALLOWED_COMMANDS"):
        validate_stdio_command("/bin/sh", ["-c", "id"])
    # Empty command
    with pytest.raises(StdioUpstreamError, match="stdio_command is required"):
        validate_stdio_command("   ", [])
    # Shell metacharacter command not matching allowlist
    with pytest.raises(StdioUpstreamError):
        validate_stdio_command(f"{sys.executable}; echo pwned", [])


def test_stdio_env_sanitization_drops_gateway_secrets(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret")
    monkeypatch.setenv("AUTH_SECRET", "super-auth-secret")
    monkeypatch.setenv("ENCRYPTION_KEY", "super-enc-key")
    monkeypatch.setenv("REDIS_URL", "redis://secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("LANG", "C.UTF-8")

    env = build_sanitized_env({"MY_TOOL_TOKEN": "tok-123"})
    assert env["MY_TOOL_TOKEN"] == "tok-123"
    assert env.get("LANG") == "C.UTF-8"
    for forbidden in ("DATABASE_URL", "AUTH_SECRET", "ENCRYPTION_KEY", "REDIS_URL", "AWS_SECRET_ACCESS_KEY"):
        assert forbidden not in env


# ---------------------------------------------------------------------------
# Stdio live subprocess round-trip, timeout, crash, oversize, cleanup
# ---------------------------------------------------------------------------
async def test_stdio_live_roundtrip_and_env_isolation(monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_STDIO_UPSTREAMS", "true")
    monkeypatch.setenv("MCP_STDIO_ALLOWED_COMMANDS", sys.executable)
    monkeypatch.setenv("DATABASE_URL", "postgresql://must-not-leak")
    monkeypatch.setenv("AUTH_SECRET", "must-not-leak")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-leak")

    server = _stdio_server(env={"CUSTOM_API_KEY": "explicit-val"})
    client = McpUpstreamClient()
    try:
        info = await client.discover(server)
        assert info["era"] == p.ERA_LEGACY
        assert info["version"] == "2025-11-25"
        assert info["server_info"]["name"] == "tiny-stdio"
        assert client.era_of(server) == p.ERA_LEGACY

        tools = await client.list_tools(server)
        assert [t["name"] for t in tools] == ["echo", "env_dump", "slow", "crash", "big"]

        res = await client.call_tool(server, "echo", {"hello": "world"})
        assert json.loads(res["result"]["content"][0]["text"]) == {"hello": "world"}

        env_res = await client.call_tool(server, "env_dump", {})
        child_env = json.loads(env_res["result"]["content"][0]["text"])
        assert child_env["CUSTOM_API_KEY"] == "explicit-val"
        assert "DATABASE_URL" not in child_env
        assert "AUTH_SECRET" not in child_env
        assert "AWS_SECRET_ACCESS_KEY" not in child_env
    finally:
        await client.aclose()


async def test_stdio_timeout_crash_oversize_and_cleanup(monkeypatch):
    monkeypatch.setenv("MCP_ALLOW_STDIO_UPSTREAMS", "true")
    monkeypatch.setenv("MCP_STDIO_ALLOWED_COMMANDS", sys.executable)

    # Timeout
    srv_timeout = _stdio_server(server_id=10, slug="slow-srv", timeout_s=0.25)
    client = McpUpstreamClient()
    try:
        with pytest.raises(UpstreamError, match="timed out"):
            await client.call_tool(srv_timeout, "slow", {"seconds": 3.0})

        # Crash surfaces cleanly with stderr hint and removes dead proc
        srv_crash = _stdio_server(server_id=11, slug="crash-srv", timeout_s=2.0)
        await client.discover(srv_crash)
        with pytest.raises(UpstreamError, match="unexpectedly|not running|boom"):
            await client.call_tool(srv_crash, "crash", {})
        assert 11 not in client._stdio._procs

        # Oversize response line cap
        srv_big = _stdio_server(server_id=12, slug="big-srv", timeout_s=2.0, max_response_bytes=256)
        await client.discover(srv_big)
        with pytest.raises(UpstreamError, match="exceeded 256 bytes"):
            await client.call_tool(srv_big, "big", {})

        # forget() terminates subprocess
        srv_forget = _stdio_server(server_id=13, slug="forget-srv", timeout_s=2.0)
        await client.discover(srv_forget)
        proc = client._stdio._procs[13].proc
        assert proc.returncode is None
        client.forget(13)
        await asyncio.wait_for(proc.wait(), timeout=3.0)
        assert proc.returncode is not None
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Legacy HTTP+SSE (2024-11-05) transport
# ---------------------------------------------------------------------------
class _QueueByteStream(httpx.AsyncByteStream):
    def __init__(self, queue: asyncio.Queue[bytes | None]):
        self._queue = queue

    async def __aiter__(self):
        while True:
            item = await self._queue.get()
            if item is None:
                break
            yield item

    async def aclose(self) -> None:
        return None


class _FakeSseWorld:
    """Fake legacy HTTP+SSE server (2024-11-05) behind PinnedTransport."""

    def __init__(self, *, endpoint_value: str = "/messages?sessionId=s1", auth_token: str | None = None):
        self.endpoint_value = endpoint_value
        self.auth_token = auth_token
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.requests: list[httpx.Request] = []
        self.post_bodies: list[dict] = []
        self.token_requests: list[dict] = []

    def _emit(self, event: str, data: str) -> None:
        self.queue.put_nowait(f"event: {event}\ndata: {data}\n\n".encode("utf-8"))

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.headers.get("host", "")
        if host == "as.example.com" and request.url.path == "/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            return httpx.Response(
                200,
                json={"access_token": self.auth_token or "oauth-tok-1", "token_type": "Bearer", "expires_in": 3600},
            )
        if host == "sse.example.com":
            if request.method == "GET" and request.url.path == "/sse":
                if self.auth_token and request.headers.get("authorization") != f"Bearer {self.auth_token}":
                    return httpx.Response(401, text="unauthorized")
                self._emit("endpoint", self.endpoint_value)
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    stream=_QueueByteStream(self.queue),
                )
            if request.method == "POST" and request.url.path == "/messages":
                if self.auth_token and request.headers.get("authorization") != f"Bearer {self.auth_token}":
                    return httpx.Response(401, text="unauthorized")
                body = json.loads(request.content)
                self.post_bodies.append(body)
                mid = body.get("id")
                method = body.get("method")
                if method == "initialize":
                    self._emit(
                        "message",
                        json.dumps(
                            p.result(
                                mid,
                                {
                                    "protocolVersion": "2024-11-05",
                                    "capabilities": {"tools": {}},
                                    "serverInfo": {"name": "legacy-sse", "version": "0.1"},
                                },
                            )
                        ),
                    )
                elif method == "tools/list":
                    self._emit(
                        "message",
                        json.dumps(
                            p.result(
                                mid,
                                {
                                    "tools": [
                                        {"name": "ping", "description": "pong", "inputSchema": {"type": "object"}}
                                    ]
                                },
                            )
                        ),
                    )
                elif method == "tools/call":
                    args = (body.get("params") or {}).get("arguments") or {}
                    self._emit(
                        "message",
                        json.dumps(
                            p.result(
                                mid,
                                {"content": [{"type": "text", "text": f"pong:{args.get('v')}"}], "isError": False},
                            )
                        ),
                    )
                return httpx.Response(202, text="")
        return httpx.Response(404, text="not found")


def _sse_server(**overrides) -> SimpleNamespace:
    defaults = dict(
        id=20,
        slug="legacy-sse",
        url=SSE_URL,
        transport="sse",
        auth_mode="none",
        auth_config={},
        secrets_enc=None,
        allow_private=False,
        timeout_s=5.0,
        max_response_bytes=1024 * 1024,
        protocol_era=None,
        updated_at=None,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _client_for_handler(handler) -> McpUpstreamClient:
    return McpUpstreamClient(
        transport_factory=lambda server: PinnedTransport(
            allow_private=False,
            inner=httpx.MockTransport(handler),
            resolver=fake_resolver(),
        )
    )


async def test_sse_handshake_and_tool_roundtrip():
    world = _FakeSseWorld(endpoint_value="/messages?sessionId=s1")
    client = _client_for_handler(world.handler)
    server = _sse_server()
    try:
        info = await client.discover(server)
        assert info["era"] == p.ERA_LEGACY
        assert info["version"] == "2024-11-05"
        assert info["server_info"]["name"] == "legacy-sse"

        tools = await client.list_tools(server)
        assert [t["name"] for t in tools] == ["ping"]

        res = await client.call_tool(server, "ping", {"v": 42})
        assert res["result"]["content"][0]["text"] == "pong:42"
        assert any(r.method == "POST" and r.url.path == "/messages" for r in world.requests)
    finally:
        world.queue.put_nowait(None)
        await client.aclose()


@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "https://evil.example.com/messages",
        "https://sse.example.com:8443/messages",
        "http://sse.example.com/messages",
        "//evil.example.com/messages",
    ],
)
async def test_sse_cross_origin_endpoint_rejected(bad_endpoint: str):
    world = _FakeSseWorld(endpoint_value=bad_endpoint)
    client = _client_for_handler(world.handler)
    server = _sse_server(id=21)
    try:
        with pytest.raises(UpstreamError, match="cross-origin|SSRF"):
            await client.discover(server)
        assert not any(r.method == "POST" for r in world.requests)
    finally:
        world.queue.put_nowait(None)
        await client.aclose()


# ---------------------------------------------------------------------------
# Upstream OAuth (client_credentials + token_exchange) header injection
# ---------------------------------------------------------------------------
async def test_upstream_oauth_client_credentials_and_token_exchange_headers(monkeypatch, db_session):
    from contextlib import asynccontextmanager

    monkeypatch.setenv("MCP_PUBLIC_URL", "https://gw.example.com")

    # Wire upstream_oauth HTTP calls through our FakeSseWorld behind PinnedTransport.
    world = _FakeSseWorld(endpoint_value="/messages?sessionId=oauth1", auth_token="cc-tok-xyz")
    uo.set_transport_factory(
        lambda allow_private=False: PinnedTransport(
            allow_private=allow_private, inner=httpx.MockTransport(world.handler), resolver=fake_resolver()
        )
    )

    # 1) client_credentials through McpUpstreamClient on legacy SSE transport
    cc_server = _sse_server(
        id=30,
        slug="sse-cc",
        auth_mode="client_credentials",
        auth_config={
            "token_endpoint": f"{AS}/token",
            "client_id": "gw-client",
            "token_auth_method": "client_secret_post",
            "scope": "tools.read",
        },
        secrets_enc=encrypt_secrets({"client_secret": "s3cr3t"}),
    )
    client = _client_for_handler(world.handler)
    try:
        info = await client.discover(cc_server)
        assert info["server_info"]["name"] == "legacy-sse"
        assert world.token_requests[-1]["grant_type"] == "client_credentials"
        sse_reqs = [r for r in world.requests if r.headers.get("host") == "sse.example.com"]
        assert sse_reqs
        assert all(r.headers.get("authorization") == "Bearer cc-tok-xyz" for r in sse_reqs)
    finally:
        world.queue.put_nowait(None)
        await client.aclose()

    # 2) token_exchange (RFC 8693) through McpUpstreamClient (modern streamable-http)
    uid = uuid.uuid4()
    db_session.add(
        User(
            id=uid,
            email="alice@example.com",
            hashed_password="x",
            is_active=True,
            is_superuser=False,
            is_verified=True,
            role=Role.ADMIN,
        )
    )
    await db_session.commit()

    tx_requests: list[httpx.Request] = []

    async def _tx_handler(request: httpx.Request) -> httpx.Response:
        tx_requests.append(request)
        host = request.headers.get("host", "")
        if host == "as.example.com" and request.url.path == "/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            assert form["grant_type"] == uo.GRANT_TOKEN_EXCHANGE
            assert "subject_token" in form
            return httpx.Response(
                200,
                json={
                    "access_token": "tx-tok-999",
                    "token_type": "Bearer",
                    "issued_token_type": uo.TOKEN_TYPE_ACCESS,
                    "expires_in": 300,
                },
            )
        if host == "tx.example.com":
            assert request.headers.get("authorization") == "Bearer tx-tok-999"
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json=p.result(
                    body["id"],
                    {
                        "resultType": "complete",
                        "supportedVersions": [p.LATEST_MODERN],
                        "capabilities": {"tools": {}},
                        "_meta": {p.META_SERVER_INFO: {"name": "tx-up", "version": "1"}},
                    },
                ),
            )
        return httpx.Response(404)

    uo.set_transport_factory(
        lambda allow_private=False: PinnedTransport(
            allow_private=allow_private, inner=httpx.MockTransport(_tx_handler), resolver=fake_resolver()
        )
    )

    @asynccontextmanager
    async def _session_ctx():
        yield db_session

    uo.set_session_factory(_session_ctx)

    tx_server = SimpleNamespace(
        id=31,
        slug="tx-srv",
        url="https://tx.example.com/mcp",
        transport="streamable-http",
        auth_mode="token_exchange",
        auth_config={
            "token_endpoint": f"{AS}/token",
            "client_id": "gw-tx",
            "token_auth_method": "client_secret_post",
            "audience": "https://tx.example.com/mcp",
        },
        secrets_enc=encrypt_secrets({"client_secret": "tx-secret"}),
        allow_private=False,
        timeout_s=5.0,
        max_response_bytes=1024 * 1024,
        protocol_era=None,
        updated_at=None,
    )
    tx_client = _client_for_handler(_tx_handler)
    try:
        info = await tx_client.discover(tx_server, principal=UserRef(user_id=str(uid)))
        assert info["era"] == p.ERA_MODERN
        assert info["server_info"]["name"] == "tx-up"
    finally:
        await tx_client.aclose()


# ---------------------------------------------------------------------------
# Admin API validation (/admin/mcp-servers)
# ---------------------------------------------------------------------------
async def test_admin_api_transport_validation(client, db_session, monkeypatch):
    # Invalid transport rejected with 422
    r = await client.post(
        "/admin/mcp-servers",
        json={"slug": "bad", "url": "https://example.com/mcp", "transport": "carrier-pigeon", "refresh": False},
        headers=CSRF,
    )
    assert r.status_code == 422

    # Missing URL for streamable-http / sse rejected with 422
    r = await client.post(
        "/admin/mcp-servers",
        json={"slug": "no-url", "transport": "sse", "refresh": False},
        headers=CSRF,
    )
    assert r.status_code == 422

    # Legacy SSE accepted
    r = await client.post(
        "/admin/mcp-servers",
        json={"slug": "sse-ok", "url": "https://sse.example.com/sse", "transport": "sse", "refresh": False},
        headers=CSRF,
    )
    assert r.status_code == 201, r.text
    assert r.json()["transport"] == "sse"

    # Stdio rejected with 403 when disabled
    monkeypatch.delenv("MCP_ALLOW_STDIO_UPSTREAMS", raising=False)
    r = await client.post(
        "/admin/mcp-servers",
        json={"slug": "stdio-off", "transport": "stdio", "stdio_command": sys.executable, "refresh": False},
        headers=CSRF,
    )
    assert r.status_code == 403

    # Stdio rejected with 403 when command not in allowlist
    monkeypatch.setenv("MCP_ALLOW_STDIO_UPSTREAMS", "true")
    monkeypatch.setenv("MCP_STDIO_ALLOWED_COMMANDS", sys.executable)
    r = await client.post(
        "/admin/mcp-servers",
        json={"slug": "stdio-bad", "transport": "stdio", "stdio_command": "/bin/sh", "refresh": False},
        headers=CSRF,
    )
    assert r.status_code == 403

    # Stdio accepted when enabled + allowlisted; env values are NOT leaked
    r = await client.post(
        "/admin/mcp-servers",
        json={
            "slug": "stdio-ok",
            "transport": "stdio",
            "stdio_command": sys.executable,
            "stdio_args": ["-u", "-c", STDIO_SERVER_SCRIPT],
            "stdio_env": {"API_TOKEN": "super-secret-env-value"},
            "refresh": False,
        },
        headers=CSRF,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["transport"] == "stdio"
    assert body["url"] == "stdio://stdio-ok"
    assert body["stdio_command"] == sys.executable
    assert body["stdio_env_keys"] == ["API_TOKEN"]
    assert body["has_secret"] is True
    assert "super-secret-env-value" not in r.text

    # Switching stdio -> sse without url fails with 422
    r = await client.patch(
        "/admin/mcp-servers/stdio-ok",
        json={"transport": "sse"},
        headers=CSRF,
    )
    assert r.status_code == 422

    # Updating stdio_env with masked placeholder preserves existing secret
    from llm_gateway.services.secret_crypto import mask_secret

    r = await client.patch(
        "/admin/mcp-servers/stdio-ok",
        json={"stdio_env": {"API_TOKEN": mask_secret("super-secret-env-value"), "OTHER": "val2"}},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert r.json()["stdio_env_keys"] == ["API_TOKEN", "OTHER"]
    assert "super-secret-env-value" not in r.text
    assert "val2" not in r.text
    stored_srv = await registry.get_server(db_session, "stdio-ok")
    await db_session.refresh(stored_srv)
    assert decrypt_secrets(stored_srv.secrets_enc)["stdio_env"] == {
        "API_TOKEN": "super-secret-env-value",
        "OTHER": "val2",
    }
