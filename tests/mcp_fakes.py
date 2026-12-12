"""Shared fakes for the MCP gateway tests: an upstream MCP server on httpx.MockTransport.

``FakeUpstream`` speaks either era. Every request it receives is kept in
``requests`` so tests can assert what the gateway sent (and did not send).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Optional

import httpx

from llm_gateway.mcp import protocol as p
from llm_gateway.mcp.client import McpUpstreamClient
from llm_gateway.mcp.ssrf import PinnedTransport

PUBLIC_IP = "93.184.216.34"


def tool(name: str, description: str = "does things", **schema_props) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": schema_props or {"q": {"type": "string"}}},
    }


class FakeUpstream:
    def __init__(self, *, era: str = "modern", tools: Optional[list[dict]] = None, session_id: str = "up-sess-1"):
        self.era = era
        self.tools = tools if tools is not None else [tool("search"), tool("delete_all", "dangerous")]
        self.session_id = session_id
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []
        self.initialized = False
        self.status_override: Optional[int] = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content or b"{}")
        self.bodies.append(body)
        if self.status_override:
            return httpx.Response(self.status_override, text="boom")
        method = body.get("method")
        mid = body.get("id")
        if self.era == "legacy":
            if method == "initialize":
                self.initialized = True
                return httpx.Response(
                    200,
                    json=p.result(mid, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                        "serverInfo": {"name": "legacy-up", "version": "1"}}),
                    headers={p.HDR_SESSION_ID: self.session_id},
                )
            if request.headers.get(p.HDR_SESSION_ID) != self.session_id:
                return httpx.Response(400, text="Bad Request: No valid session ID provided")
            if "id" not in body:
                return httpx.Response(202)
        else:
            if request.headers.get(p.HDR_PROTOCOL_VERSION) != p.LATEST_MODERN:
                return httpx.Response(400, json=p.error(mid, p.HEADER_MISMATCH, "missing version"))
            if method == "server/discover":
                return httpx.Response(200, json=p.result(mid, {
                    "resultType": "complete", "supportedVersions": [p.LATEST_MODERN], "capabilities": {"tools": {}},
                    "_meta": {p.META_SERVER_INFO: {"name": "modern-up", "version": "2"}},
                }))
        if method == "tools/list":
            return httpx.Response(200, json=p.result(mid, {"tools": self.tools}))
        if method == "tools/call":
            name = body["params"]["name"]
            if name not in {t["name"] for t in self.tools}:
                return httpx.Response(200, json=p.error(mid, p.INVALID_PARAMS, f"Unknown tool: {name}"))
            return httpx.Response(200, json=p.result(mid, {
                "content": [{"type": "text", "text": f"called {name} with {json.dumps(body['params'].get('arguments'))}"}],
                "isError": False,
            }))
        return httpx.Response(200, json=p.error(mid, p.METHOD_NOT_FOUND, "nope"))


def fake_resolver(ip: str = PUBLIC_IP):
    async def _resolve(host: str, port: int) -> list[str]:
        return [ip]

    return _resolve


def client_for(upstream: FakeUpstream, *, ip: str = PUBLIC_IP) -> McpUpstreamClient:
    return McpUpstreamClient(
        transport_factory=lambda server: PinnedTransport(
            allow_private=False, inner=httpx.MockTransport(upstream.handler), resolver=fake_resolver(ip)
        )
    )


def api_key(key_hash: str = "hash-a", owner_id: str = "proj-a", scopes=("mcp:tools",)) -> SimpleNamespace:
    return SimpleNamespace(key_hash=key_hash, owner_id=owner_id, scopes=list(scopes), prefix="sk-gateway-abcd...")


class FakeAuthService:
    def __init__(self, keys: dict):
        self.keys = keys

    async def validate_key(self, session, raw_key):
        return self.keys.get(raw_key)


def modern_headers(method: str, name: Optional[str] = None, **extra) -> dict:
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN,
        p.HDR_METHOD: method,
    }
    if name is not None:
        h[p.HDR_NAME] = p.encode_header_value(name)
    h.update(extra)
    return h


def modern_body(method: str, params: Optional[dict] = None, msg_id=1) -> dict:
    params = dict(params or {})
    params["_meta"] = p.modern_meta("test-client", "1")
    return {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}
