"""MCP M6 tests: SSE streaming on GET /mcp, subscription hub, subscriptions/listen."""

from __future__ import annotations

import asyncio
import json

import pytest

import llm_gateway.mcp.models  # noqa: F401
from llm_gateway.mcp import protocol as p
from llm_gateway.mcp import registry
from llm_gateway.mcp import subscriptions as subs
from llm_gateway.mcp.client import set_upstream_client
from llm_gateway.mcp.governance import invalidate_rules_cache
from mcp_fakes import FakeAuthService, FakeUpstream, api_key, client_for, modern_body, modern_headers

CSRF = {"x-csrf-token": "test-csrf-token"}
KEY = "sk-gateway-test-key-sse"
KEY_HEADERS = {"x-api-key": KEY}
SSE_HEADERS = {**KEY_HEADERS, "Accept": "text/event-stream"}


@pytest.fixture(autouse=True)
def _reset():
    subs.get_subscription_hub().clear()
    registry.invalidate_tools_cache()
    invalidate_rules_cache()
    yield
    subs.get_subscription_hub().clear()
    set_upstream_client(None)
    registry.invalidate_tools_cache()
    invalidate_rules_cache()


@pytest.fixture
def auth(monkeypatch):
    keys = {KEY: api_key("hash-sse", "proj-sse")}
    svc = FakeAuthService(keys)
    monkeypatch.setattr("llm_gateway.services.get_auth_service", lambda: svc)
    return keys


async def _register(client, slug="files") -> dict:
    set_upstream_client(client_for(FakeUpstream()))
    r = await client.post(
        "/admin/mcp-servers",
        json={"slug": slug, "url": f"https://{slug}.example.com/mcp", "refresh": True},
        headers=CSRF,
    )
    assert r.status_code == 201, r.text
    return r.json()


# --------------------------------------------------------------------------- #
# Unit tests: SubscriptionHub & SSE formatting
# --------------------------------------------------------------------------- #
async def test_hub_subscribe_publish_and_filtering():
    hub = subs.SubscriptionHub()
    s_all = hub.subscribe(owner_id="owner-a", slug=None)
    s_files = hub.subscribe(owner_id="owner-a", slug="files")
    s_other_slug = hub.subscribe(owner_id="owner-a", slug="db")
    s_other_owner = hub.subscribe(owner_id="owner-b", slug="files")

    delivered = hub.notify_tools_list_changed("files", owner_id="owner-a")
    assert delivered == 2

    seq1, msg1 = s_all.queue.get_nowait()
    seq2, msg2 = s_files.queue.get_nowait()
    assert seq1 == seq2 == 1
    assert msg1["method"] == "notifications/tools/list_changed"
    assert msg1["params"] == {"server": "files"}
    assert msg2 == msg1
    assert s_other_slug.queue.empty()
    assert s_other_owner.queue.empty()


async def test_hub_max_streams_cap_and_cleanup():
    hub = subs.SubscriptionHub()
    s1 = hub.subscribe(max_streams=2)
    s2 = hub.subscribe(max_streams=2)
    assert hub.active_count == 2
    with pytest.raises(subs.SubscriptionLimitError):
        hub.subscribe(max_streams=2)
    hub.unsubscribe(s1)
    assert hub.active_count == 1
    s3 = hub.subscribe(max_streams=2)
    assert hub.active_count == 2
    hub.unsubscribe(s2)
    hub.unsubscribe(s3)
    assert hub.active_count == 0


async def test_hub_queue_overflow_drops_oldest():
    hub = subs.SubscriptionHub()
    sub = hub.subscribe()
    for i in range(subs.DEFAULT_QUEUE_SIZE + 5):
        hub.publish(subs.TOOLS_LIST_CHANGED, {"n": i})
    assert sub.dropped == 5
    seq, payload = sub.queue.get_nowait()
    assert payload["params"]["n"] == 5
    assert seq == 6


async def test_iter_sse_events_retry_event_keepalive_cleanup():
    hub = subs.SubscriptionHub()
    sub = hub.subscribe(owner_id="o1", slug="files")
    hub.notify_tools_list_changed("files", owner_id="o1")

    frames = []
    async for frame in subs.iter_sse_events(
        sub,
        hub=hub,
        keepalive_seconds=0.02,
        retry_ms=5000,
        max_frames=3,
    ):
        frames.append(frame)

    assert frames[0] == "retry: 5000\n\n"
    assert "id: 1\n" in frames[1]
    assert "event: message\n" in frames[1]
    data_line = next(line for line in frames[1].splitlines() if line.startswith("data: "))
    parsed = json.loads(data_line[len("data: "):])
    assert parsed["jsonrpc"] == "2.0"
    assert parsed["method"] == "notifications/tools/list_changed"
    assert frames[2] == ": keepalive\n\n"
    assert hub.active_count == 0


# --------------------------------------------------------------------------- #
# Endpoint tests: GET /mcp & GET /mcp/{slug}
# --------------------------------------------------------------------------- #
async def test_get_without_sse_accept_returns_405(client, auth):
    r = await client.get("/mcp", headers=KEY_HEADERS)
    assert r.status_code == 405
    assert r.headers["allow"] == "POST, GET, DELETE"

    r2 = await client.get("/mcp/files", headers=KEY_HEADERS)
    assert r2.status_code == 405
    assert r2.headers["allow"] == "POST, GET, DELETE"


async def test_get_sse_requires_auth_and_ignores_cookie(client, auth):
    r = await client.get(
        "/mcp",
        headers={"Accept": "text/event-stream"},
        cookies={"fastapiusersauth": "valid-looking-cookie"},
    )
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


async def test_get_sse_rejects_bad_origin(client, auth):
    r = await client.get("/mcp", headers={**SSE_HEADERS, "Origin": "https://evil.example"})
    assert r.status_code == 403


async def test_get_sse_unknown_slug_404(client, auth):
    r = await client.get("/mcp/nonexistent", headers=SSE_HEADERS)
    assert r.status_code == 404


async def _asgi_stream_sse(
    app,
    path: str,
    headers: dict[str, str],
    *,
    max_body_chunks: int = 3,
    on_open=None,
) -> tuple[int, dict[str, str], list[str]]:
    """Invoke the ASGI app incrementally (unlike httpx.ASGITransport, which buffers)."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    disconnected = asyncio.Event()
    status = 0
    resp_headers: dict[str, str] = {}
    chunks: list[str] = []

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status, resp_headers
        if message["type"] == "http.response.start":
            status = message["status"]
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in message.get("headers", [])
            }
            if on_open is not None:
                on_open()
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            if body:
                chunks.append(body.decode("utf-8", "replace"))
            if len(chunks) >= max_body_chunks:
                disconnected.set()

    task = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(task, timeout=3.0)
    return status, resp_headers, chunks


async def test_get_sse_streams_retry_notification_keepalive_and_cleans_up(client, auth, monkeypatch):
    monkeypatch.setenv("MCP_SSE_KEEPALIVE_SECONDS", "0.03")
    from llm_gateway.main import app

    hub = subs.get_subscription_hub()
    seen_active = []

    def _on_open():
        seen_active.append(hub.active_count)
        hub.notify_tools_list_changed("files", owner_id="proj-sse")

    status, resp_headers, chunks = await _asgi_stream_sse(
        app,
        "/mcp",
        {**SSE_HEADERS, "Last-Event-ID": "42"},
        max_body_chunks=3,
        on_open=_on_open,
    )
    assert status == 200
    assert "text/event-stream" in resp_headers["content-type"]
    assert resp_headers.get("x-accel-buffering") == "no"
    assert seen_active == [1]

    assert chunks[0] == "retry: 5000\n\n"
    data_line = next(line for line in chunks[1].splitlines() if line.startswith("data: "))
    payload = json.loads(data_line[len("data: "):])
    assert payload["method"] == "notifications/tools/list_changed"
    assert payload["params"] == {"server": "files"}
    assert chunks[2] == ": keepalive\n\n"
    assert hub.active_count == 0


async def test_get_sse_enforces_max_concurrent_streams(client, auth, monkeypatch):
    monkeypatch.setenv("MCP_MAX_SSE_STREAMS", "1")
    hub = subs.get_subscription_hub()
    existing = hub.subscribe(owner_id="proj-sse", slug=None)
    try:
        r = await client.get("/mcp", headers=SSE_HEADERS)
        assert r.status_code == 429
        assert r.headers.get("retry-after")
    finally:
        hub.unsubscribe(existing)


async def test_get_sse_per_slug_streams(client, auth, monkeypatch):
    monkeypatch.setenv("MCP_SSE_KEEPALIVE_SECONDS", "0.05")
    from llm_gateway.main import app

    await _register(client, slug="files")
    hub = subs.get_subscription_hub()
    seen_active = []

    status, resp_headers, chunks = await _asgi_stream_sse(
        app,
        "/mcp/files",
        SSE_HEADERS,
        max_body_chunks=1,
        on_open=lambda: seen_active.append(hub.active_count),
    )
    assert status == 200
    assert "text/event-stream" in resp_headers["content-type"]
    assert seen_active == [1]
    assert chunks[0] == "retry: 5000\n\n"
    assert hub.active_count == 0


# --------------------------------------------------------------------------- #
# JSON-RPC: subscriptions/listen
# --------------------------------------------------------------------------- #
async def test_subscriptions_listen_modern_and_legacy(client, auth):
    # Modern (2026-07-28)
    h = {**modern_headers("subscriptions/listen"), **KEY_HEADERS}
    r = await client.post("/mcp", json=modern_body("subscriptions/listen", {"channels": ["notifications/tools/list_changed"]}), headers=h)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res["resultType"] == "complete"
    assert res["subscribed"] is True
    assert res["transport"] == "sse"
    assert res["endpoint"] == "/mcp"
    assert res["channels"] == ["notifications/tools/list_changed"]

    # Legacy (2025-11-25)
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}},
    }
    ri = await client.post("/mcp", json=init, headers=KEY_HEADERS)
    assert ri.status_code == 200
    sid = ri.headers[p.HDR_SESSION_ID]
    lh = {**KEY_HEADERS, p.HDR_SESSION_ID: sid, p.HDR_PROTOCOL_VERSION: "2025-11-25"}
    r2 = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "subscriptions/listen"}, headers=lh)
    assert r2.status_code == 200
    res2 = r2.json()["result"]
    assert "resultType" not in res2
    assert res2["subscribed"] is True
    assert res2["channels"] == [subs.TOOLS_LIST_CHANGED]
