"""Upstream OAuth (2.6.0 M4/M5): client_credentials, oauth_user, token_exchange.

The upstream MCP server and its authorization server are one httpx.MockTransport
behind the real PinnedTransport (fake resolver), so every outbound call still
goes through the SSRF guard. Covered: client_credentials caching and single
flight, discovery from the upstream's 401, oauth_user connect only by a
signed-in user with CSRF, state bound to user + server and single use, the
RFC 9207 iss check, encrypted token storage, refresh once on an upstream 401,
not-connected handling in tools/list and tools/call (isError link or URL-mode
elicitation), single-flight refresh, RFC 8693 token exchange with a
gateway-signed assertion, and that the caller's token never reaches upstream.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from sqlalchemy import text

import llm_gateway.mcp.models  # noqa: F401  (register tables before create_all)
from llm_gateway.auth.models import Role, User
from llm_gateway.mcp import protocol as p
from llm_gateway.mcp import registry
from llm_gateway.mcp import tokens as tk
from llm_gateway.mcp import upstream_oauth as uo
from llm_gateway.mcp.client import McpUpstreamClient, set_upstream_client
from llm_gateway.mcp.governance import invalidate_rules_cache
from llm_gateway.mcp.models import McpServer, McpToolPermission, McpUpstreamToken
from llm_gateway.mcp.ssrf import PinnedTransport
from llm_gateway.mcp.upstream_auth import (
    UpstreamNotConnected,
    UserRef,
    encrypt_secrets,
    upstream_auth_headers,
)
from llm_gateway.models import Owner, OwnerType
from mcp_fakes import FakeAuthService, api_key, fake_resolver, modern_body, modern_headers, tool

BASE = "https://gw.example.com"
AS = "https://as.example.com"
MCP_URL = "https://files.example.com/mcp"
CSRF = {"x-csrf-token": "test-csrf-token"}
KEY = "sk-gateway-test-key-a"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class FakeWorld:
    """An upstream MCP server (files.example.com) and its authorization server (as.example.com)."""

    def __init__(self):
        self.valid_tokens: set[str] = set()
        self.token_requests: list[dict] = []
        self.token_headers: list[httpx.Headers] = []
        self.mcp_requests: list[httpx.Request] = []
        self.issued = 0
        self.refresh_ok = True
        self.as_issuer = AS
        self.expires_in = 3600
        self.reject_all = False
        self.token_delay = 0.0

    def _new_token(self, prefix: str) -> str:
        self.issued += 1
        tok = f"{prefix}-{self.issued}"
        self.valid_tokens.add(tok)
        return tok

    async def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", "")
        path = request.url.path
        if host == "as.example.com":
            if path == "/.well-known/oauth-authorization-server":
                return httpx.Response(200, json={
                    "issuer": self.as_issuer, "authorization_endpoint": f"{AS}/authorize",
                    "token_endpoint": f"{AS}/token", "registration_endpoint": f"{AS}/register",
                    "code_challenge_methods_supported": ["S256"],
                    "authorization_response_iss_parameter_supported": True,
                    "client_id_metadata_document_supported": True,
                })
            if path == "/token":
                form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
                self.token_requests.append(form)
                self.token_headers.append(request.headers)
                if self.token_delay:
                    await asyncio.sleep(self.token_delay)
                gt = form.get("grant_type")
                if gt == "client_credentials":
                    return httpx.Response(200, json={"access_token": self._new_token("cc"), "token_type": "Bearer",
                                                     "expires_in": self.expires_in})
                if gt == "authorization_code":
                    return httpx.Response(200, json={"access_token": self._new_token("at"), "token_type": "bearer",
                                                     "refresh_token": "rt-1", "expires_in": self.expires_in,
                                                     "scope": "files.read"})
                if gt == "refresh_token":
                    if not self.refresh_ok:
                        return httpx.Response(400, json={"error": "invalid_grant"})
                    return httpx.Response(200, json={"access_token": self._new_token("at"), "token_type": "Bearer",
                                                     "refresh_token": f"rt-{self.issued}",
                                                     "expires_in": self.expires_in})
                if gt == uo.GRANT_TOKEN_EXCHANGE:
                    return httpx.Response(200, json={"access_token": self._new_token("tx"), "token_type": "Bearer",
                                                     "issued_token_type": uo.TOKEN_TYPE_ACCESS, "expires_in": 300})
                return httpx.Response(400, json={"error": "unsupported_grant_type"})
            return httpx.Response(404)
        if host == "files.example.com":
            if path == "/.well-known/oauth-protected-resource/mcp":
                return httpx.Response(200, json={"resource": MCP_URL, "authorization_servers": [AS]})
            self.mcp_requests.append(request)
            auth = request.headers.get("authorization", "")
            if self.reject_all or not auth.startswith("Bearer ") or auth[7:] not in self.valid_tokens:
                return httpx.Response(401, headers={
                    "WWW-Authenticate": 'Bearer resource_metadata="https://files.example.com/.well-known/'
                                        'oauth-protected-resource/mcp"'})
            body = json.loads(request.content or b"{}")
            mid, method = body.get("id"), body.get("method")
            if method == "server/discover":
                return httpx.Response(200, json=p.result(mid, {
                    "resultType": "complete", "supportedVersions": [p.LATEST_MODERN], "capabilities": {"tools": {}}}))
            if method == "tools/list":
                return httpx.Response(200, json=p.result(mid, {"tools": [tool("search")]}))
            if method == "tools/call":
                return httpx.Response(200, json=p.result(mid, {"content": [{"type": "text", "text": "ok"}],
                                                               "isError": False}))
            return httpx.Response(200, json=p.error(mid, p.METHOD_NOT_FOUND, "nope"))
        return httpx.Response(404)

    def transport(self, allow_private: bool = False) -> PinnedTransport:
        return PinnedTransport(allow_private=False, inner=httpx.MockTransport(self.handler),
                               resolver=fake_resolver())

    def mcp_client(self) -> McpUpstreamClient:
        return McpUpstreamClient(transport_factory=lambda server: self.transport())


@pytest.fixture
def world():
    return FakeWorld()


@pytest.fixture(autouse=True)
def _env(monkeypatch, world):
    monkeypatch.setenv("MCP_PUBLIC_URL", BASE)
    uo.set_transport_factory(world.transport)
    registry.invalidate_tools_cache()
    invalidate_rules_cache()
    tk.reset_key_caches()
    for cache in (uo._discovery_cache, uo._cc_cache, uo._xchg_cache, uo._user_cache, uo._owner_user_cache):
        cache.clear()
    yield
    uo.set_transport_factory(None)
    uo.set_session_factory(None)
    set_upstream_client(None)
    tk.reset_key_caches()


@pytest.fixture
async def env(client, db_session, monkeypatch, world):
    from llm_gateway.auth.users import current_active_user
    from llm_gateway.main import app

    user = User(id=uuid.uuid4(), email="dev@test.local", hashed_password="x", is_active=True,
                is_superuser=False, role=Role.ADMIN, is_verified=True)
    db_session.add(user)
    db_session.add(Owner(id="proj-a", type=OwnerType.PROJECT, name="Project A", user_id=str(user.id)))
    db_session.add(McpToolPermission(subject_type="owner", subject_id="proj-a", tool="*", effect="allow"))
    await db_session.commit()
    app.dependency_overrides[current_active_user] = lambda: user

    @asynccontextmanager
    async def _factory():
        yield db_session

    monkeypatch.setattr("llm_gateway.middleware._async_session", _factory)
    uo.set_session_factory(_factory)
    svc = FakeAuthService({KEY: api_key("hash-a", "proj-a")})
    monkeypatch.setattr("llm_gateway.services.get_auth_service", lambda: svc)
    set_upstream_client(world.mcp_client())
    yield {"user": user, "app": app, "db": db_session, "client": client}


def _server(**over) -> SimpleNamespace:
    base = dict(id=7, slug="files", url=MCP_URL, auth_mode="client_credentials", allow_private=False,
                updated_at=None, auth_config={"client_id": "gw-client", "token_endpoint": f"{AS}/token"},
                secrets_enc=encrypt_secrets({"client_secret": "s3cret"}))
    base.update(over)
    return SimpleNamespace(**base)


async def _add_server(db, **over) -> McpServer:
    fields = dict(slug="files", name="Files", url=MCP_URL, auth_mode="oauth_user", auth_config={},
                  server_info={}, capabilities={})
    fields.update(over)
    server = McpServer(**fields)
    db.add(server)
    await db.commit()
    await db.refresh(server)
    await registry.sync_tools(db, server, [tool("search")])
    await db.commit()
    registry.invalidate_tools_cache()
    return server


async def _mcp(client, method, params=None, name=None, meta_caps=None):
    body = modern_body(method, params)
    if meta_caps is not None:
        body["params"]["_meta"][p.META_CLIENT_CAPABILITIES] = meta_caps
    return await client.post("/mcp", json=body, headers={**modern_headers(method, name), "x-api-key": KEY})


# --------------------------------------------------------------------------- client_credentials
async def test_client_credentials_cached_and_single_flight(world):
    world.token_delay = 0.05
    server = _server()
    results = await asyncio.gather(*(upstream_auth_headers(server) for _ in range(10)))
    assert {r["Authorization"] for r in results} == {"Bearer cc-1"}
    assert len(world.token_requests) == 1  # one fetch for ten concurrent callers
    req = world.token_requests[0]
    assert req["grant_type"] == "client_credentials"
    assert req["resource"] == MCP_URL
    assert "client_secret" not in req  # basic auth by default
    basic = base64.b64decode(world.token_headers[0]["authorization"][6:]).decode()
    assert basic == "gw-client:s3cret"
    # Cached afterwards.
    assert (await upstream_auth_headers(server))["Authorization"] == "Bearer cc-1"
    assert len(world.token_requests) == 1
    # A 401 forces one new token, shared by concurrent callers holding the stale one.
    forced = await asyncio.gather(*(upstream_auth_headers(server, force_refresh=True, stale="cc-1")
                                    for _ in range(5)))
    assert {r["Authorization"] for r in forced} == {"Bearer cc-2"}
    assert len(world.token_requests) == 2


async def test_client_credentials_near_expiry_is_refetched(world):
    world.expires_in = 30  # inside the 60 s skew: never reused for long
    server = _server()
    await upstream_auth_headers(server)
    uo._cc_cache[(server.id, str(server.updated_at))] = (0.0, "cc-1")  # simulate expiry
    assert (await upstream_auth_headers(server))["Authorization"] == "Bearer cc-2"


async def test_discovery_from_upstream_401_and_issuer_check(world):
    server = _server(auth_config={"client_id": "gw-client"})
    assert (await upstream_auth_headers(server))["Authorization"] == "Bearer cc-1"
    md = await uo.discover(server)
    assert md.issuer == AS and md.token_endpoint == f"{AS}/token" and md.discovered
    # An AS whose metadata names another issuer is refused (RFC 8414 §3.3).
    uo._discovery_cache.clear()
    uo._cc_cache.clear()
    world.as_issuer = "https://evil.example.com"
    with pytest.raises(Exception, match="different issuer"):
        await upstream_auth_headers(server)


async def test_client_credentials_through_mcp_never_passes_caller_token(env, world):
    db = env["db"]
    server = await _add_server(db, auth_mode="client_credentials",
                               auth_config={"client_id": "gw-client", "token_endpoint": f"{AS}/token"},
                               secrets_enc=encrypt_secrets({"client_secret": "s3cret"}))
    r = await _mcp(env["client"], "tools/call", {"name": "files__search", "arguments": {"q": "x"}}, "files__search")
    assert r.status_code == 200 and r.json()["result"]["isError"] is False, r.text
    assert world.mcp_requests
    for req in world.mcp_requests:
        assert req.headers["authorization"] == "Bearer cc-1"
        assert KEY not in json.dumps(dict(req.headers))
        assert "x-api-key" not in req.headers and "cookie" not in req.headers
    assert server.id


async def test_admin_api_accepts_oauth_modes_and_masks_secret(env):
    c = env["client"]
    r = await c.post("/admin/mcp-servers", headers=CSRF, json={
        "slug": "cc", "url": MCP_URL, "refresh": False, "auth_mode": "client_credentials", "secret": "s3cret",
        "oauth": {"client_id": "gw-client", "token_endpoint": f"{AS}/token", "scope": "files.read"}})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["auth_mode"] == "client_credentials" and out["has_secret"] and "s3cret" not in json.dumps(out)
    assert out["oauth"] == {"client_id": "gw-client", "token_endpoint": f"{AS}/token", "scope": "files.read"}
    r = await c.post("/admin/mcp-servers", headers=CSRF, json={
        "slug": "cc2", "url": MCP_URL, "refresh": False, "auth_mode": "client_credentials"})
    assert r.status_code == 422  # needs a client id
    r = await c.post("/admin/mcp-servers", headers=CSRF, json={
        "slug": "cc3", "url": MCP_URL, "refresh": False, "auth_mode": "client_credentials",
        "oauth": {"client_id": "x", "token_endpoint": "https://169.254.169.254/token"}})
    assert r.status_code == 422  # SSRF guard on endpoint overrides


# --------------------------------------------------------------------------- oauth_user connect
async def test_connect_requires_login_and_csrf(env, world):
    await _add_server(env["db"])
    c = env["client"]
    r = await c.post("/auth/mcp/upstream/files/connect")  # no x-csrf-token header
    assert r.status_code == 403
    from llm_gateway.auth.users import current_active_user

    env["app"].dependency_overrides.pop(current_active_user)
    r = await c.post("/auth/mcp/upstream/files/connect", headers=CSRF)
    assert r.status_code == 401
    assert not world.token_requests


async def _connect(c) -> dict:
    r = await c.post("/auth/mcp/upstream/files/connect", headers=CSRF)
    assert r.status_code == 200, r.text
    url = r.json()["authorize_url"]
    assert url.startswith(f"{AS}/authorize?")
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def test_oauth_user_full_flow_stores_encrypted_tokens(env, world):
    db, c = env["db"], env["client"]
    server = await _add_server(db)
    q = await _connect(c)
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert q["resource"] == MCP_URL
    assert q["client_id"] == f"{BASE}/oauth/client-metadata.json"  # the gateway's CIMD
    assert q["redirect_uri"] == f"{BASE}/auth/mcp/upstream/callback"

    r = await c.get("/auth/mcp/upstream/callback", params={"code": "c1", "state": q["state"], "iss": AS})
    assert r.status_code == 303 and "status=connected" in r.headers["location"], r.headers["location"]
    req = world.token_requests[-1]
    assert req["grant_type"] == "authorization_code" and req["resource"] == MCP_URL
    digest = base64.urlsafe_b64encode(hashlib.sha256(req["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert digest == q["code_challenge"]

    raw = (await db.execute(text("SELECT access_token_enc, refresh_token_enc, subject FROM mcp_upstream_tokens")
                            )).first()
    assert raw[2] == str(env["user"].id)
    assert "at-1" not in raw[0] and "rt-1" not in raw[1]  # encrypted at rest
    assert raw[0].startswith("enc:")

    # The state is single use.
    r = await c.get("/auth/mcp/upstream/callback", params={"code": "c1", "state": q["state"], "iss": AS})
    assert "reason=expired" in r.headers["location"]

    # tools/list now shows the server's tools; the upstream sees the user's token, not the API key.
    r = await _mcp(c, "tools/list")
    assert [t["name"] for t in r.json()["result"]["tools"]] == ["files__search"]
    r = await _mcp(c, "tools/call", {"name": "files__search", "arguments": {}}, "files__search")
    assert r.json()["result"]["isError"] is False
    assert world.mcp_requests[-1].headers["authorization"] == "Bearer at-1"

    r = await c.get("/admin/mcp/me/upstream-accounts")
    assert r.json()[0]["connected"] is True and r.json()[0]["slug"] == "files"
    assert (await c.delete("/admin/mcp/me/upstream-accounts/files", headers=CSRF)).status_code == 204
    r = await _mcp(c, "tools/list")
    assert r.json()["result"]["tools"] == []
    assert server.id


async def test_state_is_bound_to_the_user_who_started(env, world):
    db, c = env["db"], env["client"]
    await _add_server(db)
    q = await _connect(c)
    from llm_gateway.auth.users import current_active_user

    other = User(id=uuid.uuid4(), email="other@test.local", hashed_password="x", is_active=True,
                 role=Role.VIEWER, is_verified=True)
    env["app"].dependency_overrides[current_active_user] = lambda: other
    r = await c.get("/auth/mcp/upstream/callback", params={"code": "c1", "state": q["state"], "iss": AS})
    assert "reason=mismatch" in r.headers["location"]
    assert not [t for t in world.token_requests if t.get("grant_type") == "authorization_code"]
    assert (await db.execute(text("SELECT count(*) FROM mcp_upstream_tokens"))).scalar() == 0


async def test_iss_mismatch_and_missing_iss_rejected(env, world):
    db, c = env["db"], env["client"]
    await _add_server(db)
    q = await _connect(c)
    r = await c.get("/auth/mcp/upstream/callback",
                    params={"code": "c1", "state": q["state"], "iss": "https://evil.example.com"})
    assert "status=error" in r.headers["location"] and "reason=issuer" in r.headers["location"]
    q = await _connect(c)
    r = await c.get("/auth/mcp/upstream/callback", params={"code": "c1", "state": q["state"]})
    assert "reason=issuer" in r.headers["location"]  # AS advertises iss support, so it is required
    assert not world.token_requests
    assert (await db.execute(text("SELECT count(*) FROM mcp_upstream_tokens"))).scalar() == 0


async def test_connect_only_for_oauth_user_servers(env):
    await _add_server(env["db"], auth_mode="none")
    r = await env["client"].post("/auth/mcp/upstream/files/connect", headers=CSRF)
    assert r.status_code == 404


async def test_client_metadata_document(env):
    r = await env["client"].get("/oauth/client-metadata.json")
    assert r.status_code == 200
    doc = r.json()
    assert doc["client_id"] == f"{BASE}/oauth/client-metadata.json"
    assert doc["redirect_uris"] == [f"{BASE}/auth/mcp/upstream/callback"]
    assert doc["token_endpoint_auth_method"] == "none"


# --------------------------------------------------------------------------- not connected / refresh
async def _store_token(db, server, user, token="at-old", refresh="rt-old", expires_in=3600):
    db.add(McpUpstreamToken(server_id=server.id, subject=str(user.id), user_id=user.id, access_token_enc=token,
                            refresh_token_enc=refresh, token_type="Bearer",
                            expires_at=_utcnow() + timedelta(seconds=expires_in),
                            token_meta={"issuer": AS, "token_endpoint": f"{AS}/token",
                                        "client_id": f"{BASE}/oauth/client-metadata.json", "client_kind": "cimd",
                                        "auth_method": "none", "resource": MCP_URL},
                            created_at=_utcnow()))
    await db.commit()


async def test_deleting_user_deletes_their_upstream_tokens(env):
    """mcp_upstream_tokens.user_id is an FK to user.id with ON DELETE CASCADE."""

    db, c, user = env["db"], env["client"], env["user"]
    server = await _add_server(db)
    other = User(id=uuid.uuid4(), email="gone@test.local", hashed_password="x", is_active=True,
                 is_superuser=False, role=Role.VIEWER, is_verified=True)
    db.add(other)
    await db.commit()
    await _store_token(db, server, user)
    await _store_token(db, server, other)

    fks = [fk for fk in McpUpstreamToken.__table__.foreign_keys if fk.column.table.name == "user"]
    assert len(fks) == 1 and fks[0].ondelete == "CASCADE" and fks[0].parent.name == "user_id"
    assert not McpUpstreamToken.__table__.c.user_id.nullable

    # SQLite only enforces foreign keys when asked; Postgres always does.
    await db.execute(text("PRAGMA foreign_keys=ON"))
    assert (await db.execute(text("PRAGMA foreign_keys"))).scalar() == 1
    r = await c.delete(f"/admin/users/{other.id}", headers=CSRF)
    assert r.status_code == 200, r.text

    rows = (await db.execute(text("SELECT subject FROM mcp_upstream_tokens"))).scalars().all()
    assert rows == [str(user.id)]  # only the deleted user's account is gone
    assert (await db.execute(text("SELECT count(*) FROM mcp_servers"))).scalar() == 1


async def test_not_connected_tools_list_meta_and_call_error(env, world):
    c = env["client"]
    await _add_server(env["db"])
    r = await _mcp(c, "tools/list")
    res = r.json()["result"]
    assert res["tools"] == []
    unconnected = res["_meta"]["io.llm-secure-gateway/unconnectedServers"]
    assert unconnected[0]["server"] == "files"
    assert unconnected[0]["connectUrl"] == f"{BASE}/connected-apps?connect=files"

    # tools/list hides it, but a direct call still says how to connect (isError result).
    from llm_gateway.mcp.client import get_upstream_client

    r = await _mcp(c, "tools/call", {"name": "files__search", "arguments": {}}, "files__search")
    res = r.json()["result"]
    assert res["isError"] is True and f"{BASE}/connected-apps?connect=files" in res["content"][0]["text"]
    assert not world.mcp_requests  # never called upstream without a credential

    # A modern-era client that declared URL-mode elicitation gets a 2026-07-28 InputRequiredResult
    # (mrtr.md / client/elicitation.md), never the retired -32042 error and no elicitationId.
    r = await _mcp(c, "tools/call", {"name": "files__search", "arguments": {}}, "files__search",
                   meta_caps={"elicitation": {"form": {}, "url": {}}})
    body = r.json()
    assert "error" not in body, r.text
    res = body["result"]
    assert res["resultType"] == "input_required" and "isError" not in res and "content" not in res
    (key, req), = res["inputRequests"].items()
    assert req["method"] == "elicitation/create"
    assert req["params"]["mode"] == "url" and req["params"]["url"] == f"{BASE}/connected-apps?connect=files"
    assert req["params"]["message"]
    assert "elicitationId" not in req["params"] and "elicitationId" not in json.dumps(body)
    assert not world.mcp_requests

    # Modern client that only declared form mode must not get a URL-mode request.
    r = await _mcp(c, "tools/call", {"name": "files__search", "arguments": {}}, "files__search",
                   meta_caps={"elicitation": {"form": {}}})
    res = r.json()["result"]
    assert res["resultType"] == "complete" and res["isError"] is True
    assert f"{BASE}/connected-apps?connect=files" in res["content"][0]["text"]
    assert get_upstream_client() is not None


async def _legacy_call(c, version, caps):
    """initialize at ``version`` declaring ``caps``, then call the not-connected tool."""
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": caps,
                       "clientInfo": {"name": "old", "version": "1"}}}
    base = {"x-api-key": KEY, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    r = await c.post("/mcp", json=init, headers=base)
    assert r.status_code == 200 and r.json()["result"]["protocolVersion"] == version, r.text
    h = {**base, p.HDR_SESSION_ID: r.headers[p.HDR_SESSION_ID], p.HDR_PROTOCOL_VERSION: version}
    r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                   "params": {"name": "files__search", "arguments": {}}}, headers=h)
    return r.json()


async def test_not_connected_legacy_era_elicitation(env, world):
    c = env["client"]
    await _add_server(env["db"])
    link = f"{BASE}/connected-apps?connect=files"

    # 2025-11-25 + elicitation.url declared at initialize -> URLElicitationRequiredError (-32042).
    body = await _legacy_call(c, "2025-11-25", {"elicitation": {"form": {}, "url": {}}})
    assert body["error"]["code"] == p.URL_ELICITATION_REQUIRED == -32042
    eli = body["error"]["data"]["elicitations"][0]
    assert eli["mode"] == "url" and eli["url"] == link and eli["elicitationId"] and eli["message"]
    assert "result" not in body

    # No URL capability -> isError tool result with the link, and no resultType in the legacy era.
    body = await _legacy_call(c, "2025-11-25", {"elicitation": {"form": {}}})
    res = body["result"]
    assert res["isError"] is True and link in res["content"][0]["text"] and "resultType" not in res

    # URL mode only exists from 2025-11-25: an older version never gets -32042.
    body = await _legacy_call(c, "2025-06-18", {"elicitation": {"url": {}}})
    assert body["result"]["isError"] is True and "error" not in body
    assert not world.mcp_requests  # never called upstream without a credential


async def test_never_emit_retired_url_elicitation_error_to_modern(env):
    c = env["client"]
    await _add_server(env["db"])
    for caps in ({"elicitation": {"url": {}}}, {"elicitation": {"form": {}, "url": {}}}, {}, None):
        r = await _mcp(c, "tools/call", {"name": "files__search", "arguments": {}}, "files__search",
                       meta_caps=caps)
        body = r.json()
        assert body.get("error", {}).get("code") != p.URL_ELICITATION_REQUIRED, (caps, r.text)
        assert "error" not in body, (caps, r.text)


async def test_refresh_once_on_upstream_401(env, world):
    db, c, user = env["db"], env["client"], env["user"]
    server = await _add_server(db)
    await _store_token(db, server, user)  # at-old is not valid upstream
    r = await _mcp(c, "tools/call", {"name": "files__search", "arguments": {}}, "files__search")
    assert r.json()["result"]["isError"] is False, r.text
    auths = [q.headers["authorization"] for q in world.mcp_requests]
    assert auths == ["Bearer at-old", "Bearer at-1"]
    refreshes = [t for t in world.token_requests if t["grant_type"] == "refresh_token"]
    assert len(refreshes) == 1 and refreshes[0]["refresh_token"] == "rt-old"
    row = (await db.execute(text("SELECT refresh_token_enc FROM mcp_upstream_tokens"))).first()
    assert "rt-1" not in row[0]  # rotated refresh token, still encrypted


async def test_refresh_then_still_401_asks_to_connect(env, world):
    db, c, user = env["db"], env["client"], env["user"]
    server = await _add_server(db)
    await _store_token(db, server, user)
    world.reject_all = True
    r = await _mcp(c, "tools/call", {"name": "files__search", "arguments": {}}, "files__search")
    res = r.json()["result"]
    assert res["isError"] is True and "connected-apps?connect=files" in res["content"][0]["text"]
    assert len([t for t in world.token_requests if t["grant_type"] == "refresh_token"]) == 1  # once, not a loop
    assert len(world.mcp_requests) == 2


async def test_refused_refresh_deletes_account(env, world):
    db, user = env["db"], env["user"]
    server = await _add_server(db)
    await _store_token(db, server, user, expires_in=10)  # expiring: refreshed before use
    world.refresh_ok = False
    with pytest.raises(UpstreamNotConnected):
        await upstream_auth_headers(server, principal=UserRef(str(user.id)))
    assert (await db.execute(text("SELECT count(*) FROM mcp_upstream_tokens"))).scalar() == 0


async def test_refresh_single_flight(env, world):
    db, user = env["db"], env["user"]
    server = await _add_server(db)
    await _store_token(db, server, user)
    world.token_delay = 0.05
    out = await asyncio.gather(*(uo.refresh_user_token(server, str(user.id), stale="at-old") for _ in range(5)))
    assert set(out) == {"at-1"}
    assert len([t for t in world.token_requests if t["grant_type"] == "refresh_token"]) == 1


async def test_api_key_without_user_is_not_connected(env, world, monkeypatch):
    db = env["db"]
    server = await _add_server(db)
    with pytest.raises(UpstreamNotConnected):
        await upstream_auth_headers(server, principal=api_key("hash-z", "no-such-project"))
    assert server.id


# --------------------------------------------------------------------------- token_exchange
async def test_token_exchange_sends_signed_user_assertion(env, world):
    db, user = env["db"], env["user"]
    server = await _add_server(db, auth_mode="token_exchange",
                               auth_config={"token_endpoint": f"{AS}/token", "issuer": AS, "client_id": "gw",
                                            "audience": "files-api"},
                               secrets_enc=encrypt_secrets({"client_secret": "s3cret"}))
    h = await upstream_auth_headers(server, principal=UserRef(str(user.id)))
    assert h["Authorization"] == "Bearer tx-1"
    req = world.token_requests[-1]
    assert req["grant_type"] == uo.GRANT_TOKEN_EXCHANGE
    assert req["subject_token_type"] == uo.TOKEN_TYPE_JWT
    assert req["requested_token_type"] == uo.TOKEN_TYPE_ACCESS
    assert req["resource"] == MCP_URL and req["audience"] == "files-api"
    # The assertion verifies against the gateway's published JWKS.
    jwks = await tk.jwks(db)
    header = jwt.get_unverified_header(req["subject_token"])
    assert header["alg"] == "ES256" and header["typ"] == "JWT"
    key = jwt.PyJWKSet.from_dict(jwks)[header["kid"]].key
    claims = jwt.decode(req["subject_token"], key, algorithms=["ES256"], audience=AS)
    assert claims["sub"] == str(user.id) and claims["iss"] == BASE and claims["email"] == "dev@test.local"
    assert claims["exp"] - claims["iat"] <= uo.ASSERTION_TTL_S
    # Cached per user.
    assert (await upstream_auth_headers(server, principal=UserRef(str(user.id))))["Authorization"] == "Bearer tx-1"
    assert len(world.token_requests) == 1
    # The assertion is not a gateway access token.
    assert await tk.decode_access_token(db, req["subject_token"], audience=f"{BASE}/mcp") is None
