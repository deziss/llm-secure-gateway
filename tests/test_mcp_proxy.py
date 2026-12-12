"""MCP gateway endpoints (2.6.0 M1): auth, aggregation, passthrough, both eras, no token passthrough.

The upstream MCP server is an httpx.MockTransport (tests/mcp_fakes.py) behind
the real PinnedTransport with a fake resolver, so SSRF pinning is exercised
on every call.
"""

from __future__ import annotations

import pytest

import llm_gateway.mcp.models  # noqa: F401  (register tables before create_all)
from llm_gateway.mcp import protocol as p
from llm_gateway.mcp import registry
from llm_gateway.mcp.client import set_upstream_client
from llm_gateway.mcp.governance import invalidate_rules_cache
from llm_gateway.mcp.models import McpToolPermission
from mcp_fakes import (
    PUBLIC_IP,
    FakeAuthService,
    FakeUpstream,
    api_key,
    client_for,
    modern_body,
    modern_headers,
)

CSRF = {"x-csrf-token": "test-csrf-token"}
KEY = "sk-gateway-test-key-a"
KEY_HEADERS = {"x-api-key": KEY}


@pytest.fixture(autouse=True)
def _reset_caches():
    registry.invalidate_tools_cache()
    invalidate_rules_cache()
    yield
    set_upstream_client(None)
    registry.invalidate_tools_cache()
    invalidate_rules_cache()


@pytest.fixture
def auth(monkeypatch):
    keys = {KEY: api_key("hash-a", "proj-a"), "sk-gateway-llm-only": api_key("hash-b", "proj-a", scopes=("llm:*",))}
    svc = FakeAuthService(keys)
    monkeypatch.setattr("llm_gateway.services.get_auth_service", lambda: svc)
    return keys


async def _register(client, upstream: FakeUpstream, slug="files", **extra) -> dict:
    set_upstream_client(client_for(upstream))
    body = {"slug": slug, "url": f"https://{slug}.example.com/mcp", "refresh": True, **extra}
    r = await client.post("/admin/mcp-servers", json=body, headers=CSRF)
    assert r.status_code == 201, r.text
    return r.json()


async def _allow_all(db_session, owner="proj-a"):
    db_session.add(McpToolPermission(subject_type="owner", subject_id=owner, tool="*", effect="allow"))
    await db_session.commit()
    invalidate_rules_cache()


async def _post(client, path, method, params=None, name=None, headers=None, msg_id=1):
    h = {**modern_headers(method, name), **KEY_HEADERS, **(headers or {})}
    return await client.post(path, json=modern_body(method, params, msg_id), headers=h)


# --------------------------------------------------------------------------- auth
async def test_mcp_requires_api_key_and_ignores_cookie(client, auth):
    r = await client.post("/mcp", json=modern_body("tools/list"), headers=modern_headers("tools/list"),
                          cookies={"fastapiusersauth": "a-valid-looking-session-cookie"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


async def test_invalid_key_401(client, auth):
    r = await client.post("/mcp", json=modern_body("tools/list"),
                          headers={**modern_headers("tools/list"), "x-api-key": "sk-gateway-nope"})
    assert r.status_code == 401


async def test_key_without_mcp_scope_is_forbidden(client, auth):
    r = await client.post("/mcp", json=modern_body("tools/list"),
                          headers={**modern_headers("tools/list"), "x-api-key": "sk-gateway-llm-only"})
    assert r.status_code == 403


async def test_get_405_delete_204(client, auth):
    r = await client.get("/mcp", headers=KEY_HEADERS)
    assert r.status_code == 405 and "POST" in r.headers["allow"]
    assert (await client.delete("/mcp", headers=KEY_HEADERS)).status_code == 204


# --------------------------------------------------------------------------- modern
async def test_discover_and_aggregated_tools(client, auth, db_session):
    up = FakeUpstream()
    out = await _register(client, up)
    assert out["protocol_era"] == "modern" and out["status"] == "ok"
    await _allow_all(db_session)

    r = await _post(client, "/mcp", "server/discover")
    assert r.status_code == 200
    res = r.json()["result"]
    assert res["resultType"] == "complete" and p.LATEST_MODERN in res["supportedVersions"]

    r = await _post(client, "/mcp", "tools/list")
    names = sorted(t["name"] for t in r.json()["result"]["tools"])
    assert names == ["files__delete_all", "files__search"]


async def test_tools_call_routes_and_never_forwards_inbound_credentials(client, auth, db_session):
    up = FakeUpstream()
    await _register(client, up)
    await _allow_all(db_session)
    up.requests.clear()

    r = await _post(
        client, "/mcp", "tools/call", {"name": "files__search", "arguments": {"q": "hi"}}, name="files__search",
        headers={"Authorization": "Bearer sk-gateway-test-key-a", "Cookie": "fastapiusersauth=secret-session"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == 1 and "called search" in body["result"]["content"][0]["text"]

    assert len(up.requests) == 1
    sent = up.requests[0]
    lowered = {k.lower() for k in sent.headers.keys()}
    assert "authorization" not in lowered and "x-api-key" not in lowered and "cookie" not in lowered
    assert KEY not in str(sent.headers) and "secret-session" not in str(sent.headers)
    # Pinned to the vetted IP with the original Host and SNI.
    assert sent.url.host == PUBLIC_IP
    assert sent.headers["host"] == "files.example.com"
    assert sent.extensions.get("sni_hostname") == "files.example.com"
    # Upstream sees its own name and modern headers; the gateway's id, not the client's.
    assert up.bodies[-1]["params"]["name"] == "search"
    assert sent.headers[p.HDR_NAME] == "search" and sent.headers[p.HDR_METHOD] == "tools/call"


async def test_static_upstream_credential_is_sent(client, auth, db_session):
    up = FakeUpstream()
    out = await _register(client, up, auth_mode="static", header_name="X-Upstream-Key", secret="upstream-secret-123")
    assert out["has_secret"] and out["secret"] != "upstream-secret-123"
    await _allow_all(db_session)
    up.requests.clear()
    await _post(client, "/mcp", "tools/call", {"name": "files__search", "arguments": {}}, name="files__search",
                headers={"Authorization": "Bearer inbound"})
    assert up.requests[0].headers["x-upstream-key"] == "upstream-secret-123"
    assert "authorization" not in {k.lower() for k in up.requests[0].headers.keys()}


async def test_header_mismatch_and_unsupported_version(client, auth, db_session):
    await _register(client, FakeUpstream())
    h = {**modern_headers("tools/call", "files__other"), **KEY_HEADERS}
    r = await client.post("/mcp", json=modern_body("tools/call", {"name": "files__search"}), headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == -32020

    body = modern_body("tools/list")
    body["params"]["_meta"][p.META_PROTOCOL_VERSION] = "2099-01-01"
    h = {**modern_headers("tools/list"), p.HDR_PROTOCOL_VERSION: "2099-01-01", **KEY_HEADERS}
    r = await client.post("/mcp", json=body, headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == -32022


async def test_unknown_method_is_404_on_modern(client, auth):
    r = await _post(client, "/mcp", "resources/list")
    assert r.status_code == 404 and r.json()["error"]["code"] == -32601


async def test_bad_origin_rejected(client, auth):
    r = await _post(client, "/mcp", "tools/list", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


async def test_passthrough_endpoint_uses_original_names(client, auth, db_session):
    await _register(client, FakeUpstream())
    await _allow_all(db_session)
    r = await _post(client, "/mcp/files", "tools/list")
    assert sorted(t["name"] for t in r.json()["result"]["tools"]) == ["delete_all", "search"]
    r = await _post(client, "/mcp/files", "tools/call", {"name": "search", "arguments": {}}, name="search")
    assert "called search" in r.json()["result"]["content"][0]["text"]
    assert (await _post(client, "/mcp/nope", "tools/list")).status_code == 404


async def test_upstream_failure_is_generic(client, auth, db_session):
    up = FakeUpstream()
    await _register(client, up)
    await _allow_all(db_session)
    up.status_override = 500
    r = await _post(client, "/mcp", "tools/call", {"name": "files__search", "arguments": {}}, name="files__search")
    err = r.json()["error"]
    assert err["code"] == p.INTERNAL_ERROR and "unavailable" in err["message"]


# --------------------------------------------------------------------------- legacy
async def test_legacy_client_against_legacy_upstream(client, auth, db_session):
    up = FakeUpstream(era="legacy")
    out = await _register(client, up)
    assert out["protocol_era"] == "legacy"
    await _allow_all(db_session)

    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "old", "version": "1"}}}
    r = await client.post("/mcp", json=init, headers=KEY_HEADERS)
    assert r.status_code == 200 and r.json()["result"]["protocolVersion"] == "2025-06-18"
    sid = r.headers[p.HDR_SESSION_ID]

    h = {**KEY_HEADERS, p.HDR_SESSION_ID: sid, p.HDR_PROTOCOL_VERSION: "2025-06-18"}
    assert (await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=h)).status_code == 202
    r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=h)
    assert "files__search" in {t["name"] for t in r.json()["result"]["tools"]}
    assert "resultType" not in r.json()["result"]

    r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                        "params": {"name": "files__search", "arguments": {"q": "x"}}}, headers=h)
    assert "called search" in r.json()["result"]["content"][0]["text"]
    # The upstream got its own session, never the client's.
    assert all(req.headers.get(p.HDR_SESSION_ID) in (None, "up-sess-1") for req in up.requests)

    # Missing session -> 400; forged or other-key session -> 404.
    r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, headers=KEY_HEADERS)
    assert r.status_code == 400
    forged = {**h, p.HDR_SESSION_ID: p.sign_session("hash-other", "2025-06-18")}
    assert (await client.post("/mcp", json={"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, headers=forged)).status_code == 404


async def test_passthrough_methods_follow_permissions(client, auth, db_session):
    up = FakeUpstream()
    await _register(client, up)
    db_session.add(McpToolPermission(subject_type="owner", subject_id="proj-a", tool="search", effect="allow"))
    await db_session.commit()
    invalidate_rules_cache()
    r = await _post(client, "/mcp/files", "resources/list")
    assert r.status_code == 404 and r.json()["error"]["code"] == -32601  # not allowed -> looks absent
    db_session.add(McpToolPermission(subject_type="owner", subject_id="proj-a", tool="resources/*", effect="allow"))
    await db_session.commit()
    invalidate_rules_cache()
    up.requests.clear()
    r = await _post(client, "/mcp/files", "resources/list")
    assert len(up.requests) == 1 and up.bodies[-1]["method"] == "resources/list"
