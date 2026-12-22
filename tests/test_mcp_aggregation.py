"""Tests for P1B MCP `/mcp` aggregation of prompts/* and resources/*."""

from __future__ import annotations

import json
from typing import Any, Optional

import httpx
import pytest

import llm_gateway.mcp.models  # noqa: F401
from llm_gateway.mcp import protocol as p
from llm_gateway.mcp import registry
from llm_gateway.mcp.client import McpUpstreamClient, set_upstream_client
from llm_gateway.mcp.governance import invalidate_rules_cache
from llm_gateway.mcp.models import McpToolPermission
from llm_gateway.mcp.ssrf import PinnedTransport
from mcp_fakes import (
    FakeAuthService,
    api_key,
    fake_resolver,
    modern_body,
    modern_headers,
)

CSRF = {"x-csrf-token": "test-csrf-token"}
KEY = "sk-gateway-test-key-agg"
KEY_HEADERS = {"x-api-key": KEY}


class AggFakeUpstream:
    """Modern fake upstream with configurable prompts, resources, templates, and errors."""

    def __init__(
        self,
        *,
        prompts: Optional[list[dict]] = None,
        resources: Optional[list[dict]] = None,
        templates: Optional[list[dict]] = None,
        fail_method: Optional[str] = None,
        fail_status: Optional[int] = None,
        method_not_found: Optional[set[str]] = None,
    ):
        self.prompts = prompts if prompts is not None else []
        self.resources = resources if resources is not None else []
        self.templates = templates if templates is not None else []
        self.fail_method = fail_method
        self.fail_status = fail_status
        self.method_not_found = method_not_found or set()
        self.bodies: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.bodies.append(body)
        method = body.get("method")
        mid = body.get("id")
        if self.fail_method == method and self.fail_status:
            return httpx.Response(self.fail_status, text="upstream boom")
        if method == "server/discover":
            caps: dict[str, Any] = {"tools": {}}
            if "prompts/list" not in self.method_not_found:
                caps["prompts"] = {}
            if "resources/list" not in self.method_not_found:
                caps["resources"] = {}
            return httpx.Response(
                200,
                json=p.result(
                    mid,
                    {
                        "resultType": "complete",
                        "supportedVersions": [p.LATEST_MODERN],
                        "capabilities": caps,
                        "_meta": {p.META_SERVER_INFO: {"name": "agg-up", "version": "1"}},
                    },
                ),
            )
        if method == "tools/list":
            return httpx.Response(200, json=p.result(mid, {"tools": []}))
        if method in self.method_not_found:
            return httpx.Response(200, json=p.error(mid, p.METHOD_NOT_FOUND, f"no {method}"))
        if method == "prompts/list":
            return httpx.Response(200, json=p.result(mid, {"prompts": self.prompts}))
        if method == "prompts/get":
            name = (body.get("params") or {}).get("name")
            if name not in {pr["name"] for pr in self.prompts}:
                return httpx.Response(200, json=p.error(mid, p.INVALID_PARAMS, f"Unknown prompt: {name}"))
            return httpx.Response(
                200,
                json=p.result(
                    mid,
                    {
                        "description": f"prompt {name}",
                        "messages": [{"role": "user", "content": {"type": "text", "text": f"rendered:{name}"}}],
                    },
                ),
            )
        if method == "resources/list":
            return httpx.Response(200, json=p.result(mid, {"resources": self.resources}))
        if method == "resources/templates/list":
            return httpx.Response(200, json=p.result(mid, {"resourceTemplates": self.templates}))
        if method == "resources/read":
            uri = (body.get("params") or {}).get("uri")
            if uri not in {r["uri"] for r in self.resources}:
                return httpx.Response(200, json=p.error(mid, p.INVALID_PARAMS, f"Unknown uri: {uri}"))
            return httpx.Response(
                200,
                json=p.result(mid, {"contents": [{"uri": uri, "mimeType": "text/plain", "text": f"content:{uri}"}]}),
            )
        return httpx.Response(200, json=p.error(mid, p.METHOD_NOT_FOUND, "nope"))


def _routed_client(upstreams: dict[str, AggFakeUpstream]) -> McpUpstreamClient:
    def _dispatch(request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", "")
        slug = host.split(".", 1)[0]
        return upstreams[slug].handler(request)

    return McpUpstreamClient(
        transport_factory=lambda server: PinnedTransport(
            allow_private=False, inner=httpx.MockTransport(_dispatch), resolver=fake_resolver()
        )
    )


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
    svc = FakeAuthService({KEY: api_key("hash-agg", "proj-agg")})
    monkeypatch.setattr("llm_gateway.services.get_auth_service", lambda: svc)


async def _register(client, slug: str) -> dict:
    body = {"slug": slug, "url": f"https://{slug}.example.com/mcp", "refresh": True}
    r = await client.post("/admin/mcp-servers", json=body, headers=CSRF)
    assert r.status_code == 201, r.text
    return r.json()


async def _allow(db_session, tool: str = "*", owner: str = "proj-agg"):
    db_session.add(McpToolPermission(subject_type="owner", subject_id=owner, tool=tool, effect="allow"))
    await db_session.commit()
    invalidate_rules_cache()


async def _post(client, path: str, method: str, params=None, name=None):
    h = {**modern_headers(method, name), **KEY_HEADERS}
    return await client.post(path, json=modern_body(method, params), headers=h)


# --------------------------------------------------------------------------- URI helper tests
@pytest.mark.parametrize(
    "slug,uri",
    [
        ("files", "file:///tmp/readme.md"),
        ("docs-api", "https://example.com/a/b?c=1&d=2#frag"),
        ("wiki", "docs://{section}/{page}"),
        ("s1", "custom://host/path with spaces/café?x=1%202"),
    ],
)
def test_resource_uri_round_trip(slug: str, uri: str):
    wrapped = registry.encode_resource_uri(slug, uri)
    assert wrapped.startswith(f"gw+mcp://{slug}/")
    assert registry.decode_resource_uri(wrapped) == (slug, uri)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        123,
        "",
        "file:///tmp/a",
        "http://files/a",
        "gw+mcp:/files/abc",
        "gw+mcp://files",
        "gw+mcp://files/",
        "gw+mcp:///abc",
        "gw+mcp://BAD_SLUG/abc",
        "gw+mcp://a__b/abc",
        "gw+mcp://admin/abc",  # reserved slug
    ],
)
def test_decode_resource_uri_rejects_invalid(bad):
    assert registry.decode_resource_uri(bad) is None


# --------------------------------------------------------------------------- prompts aggregation
async def test_prompts_list_and_get_with_error_isolation(client, auth, db_session):
    alpha = AggFakeUpstream(prompts=[{"name": "summarize", "description": "Summarize text"}])
    beta = AggFakeUpstream(method_not_found={"prompts/list", "prompts/get"})
    gamma = AggFakeUpstream(fail_method="prompts/list", fail_status=500)
    set_upstream_client(_routed_client({"alpha": alpha, "beta": beta, "gamma": gamma}))
    for slug in ("alpha", "beta", "gamma"):
        await _register(client, slug)
    await _allow(db_session)

    r = await _post(client, "/mcp", "prompts/list")
    assert r.status_code == 200, r.text
    names = [pr["name"] for pr in r.json()["result"]["prompts"]]
    assert names == ["alpha__summarize"]

    alpha.bodies.clear()
    r = await _post(client, "/mcp", "prompts/get", {"name": "alpha__summarize"}, name="alpha__summarize")
    assert r.status_code == 200, r.text
    assert r.json()["result"]["messages"][0]["content"]["text"] == "rendered:summarize"
    assert alpha.bodies[-1]["params"]["name"] == "summarize"

    # Unnamespaced / invalid prompt name rejected with -32602.
    r = await _post(client, "/mcp", "prompts/get", {"name": "summarize"}, name="summarize")
    assert r.json()["error"]["code"] == p.INVALID_PARAMS


async def test_prompts_get_enforces_permissions(client, auth, db_session):
    alpha = AggFakeUpstream(prompts=[{"name": "secret_prompt"}])
    set_upstream_client(_routed_client({"alpha": alpha}))
    await _register(client, "alpha")
    # Allow tools/list only, not prompts/get.
    await _allow(db_session, tool="tools/*")

    r = await _post(client, "/mcp", "prompts/get", {"name": "alpha__secret_prompt"}, name="alpha__secret_prompt")
    assert r.status_code == 404 and r.json()["error"]["code"] == p.METHOD_NOT_FOUND


# --------------------------------------------------------------------------- resources aggregation
async def test_resources_list_templates_and_read_with_error_isolation(client, auth, db_session):
    orig_uri = "file:///docs/guide.md"
    orig_tmpl = "docs://{section}/{page}"
    docs = AggFakeUpstream(
        resources=[{"uri": orig_uri, "name": "Guide"}],
        templates=[{"uriTemplate": orig_tmpl, "name": "Doc page"}],
    )
    no_res = AggFakeUpstream(method_not_found={"resources/list", "resources/templates/list"})
    broken = AggFakeUpstream(fail_method="resources/list", fail_status=502)
    set_upstream_client(_routed_client({"docs": docs, "no-res": no_res, "broken": broken}))
    for slug in ("docs", "no-res", "broken"):
        await _register(client, slug)
    await _allow(db_session)

    r = await _post(client, "/mcp", "resources/list")
    assert r.status_code == 200, r.text
    wrapped_uri = registry.encode_resource_uri("docs", orig_uri)
    assert [x["uri"] for x in r.json()["result"]["resources"]] == [wrapped_uri]

    r = await _post(client, "/mcp", "resources/templates/list")
    assert r.status_code == 200, r.text
    wrapped_tmpl = registry.encode_resource_uri("docs", orig_tmpl)
    assert [x["uriTemplate"] for x in r.json()["result"]["resourceTemplates"]] == [wrapped_tmpl]

    docs.bodies.clear()
    r = await _post(client, "/mcp", "resources/read", {"uri": wrapped_uri}, name=wrapped_uri)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["contents"][0]["text"] == f"content:{orig_uri}"
    assert docs.bodies[-1]["params"]["uri"] == orig_uri

    # Unwrapped and invalid URIs rejected with -32602.
    for bad in (orig_uri, "gw+mcp://admin/abc", "gw+mcp://BAD/abc", "gw+mcp://missing/file%3A%2F%2F%2Fx"):
        r = await _post(client, "/mcp", "resources/read", {"uri": bad}, name=bad)
        assert r.json()["error"]["code"] == p.INVALID_PARAMS, bad


async def test_resources_read_enforces_permissions(client, auth, db_session):
    orig_uri = "file:///secret.txt"
    docs = AggFakeUpstream(resources=[{"uri": orig_uri, "name": "Secret"}])
    set_upstream_client(_routed_client({"docs": docs}))
    await _register(client, "docs")
    await _allow(db_session, tool="tools/*")

    wrapped_uri = registry.encode_resource_uri("docs", orig_uri)
    r = await _post(client, "/mcp", "resources/read", {"uri": wrapped_uri}, name=wrapped_uri)
    assert r.status_code == 404 and r.json()["error"]["code"] == p.METHOD_NOT_FOUND


# --------------------------------------------------------------------------- /mcp/<slug> stays unwrapped
async def test_single_server_endpoint_stays_unwrapped(client, auth, db_session):
    orig_uri = "file:///notes.md"
    orig_tmpl = "notes://{id}"
    docs = AggFakeUpstream(
        prompts=[{"name": "draft"}],
        resources=[{"uri": orig_uri, "name": "Notes"}],
        templates=[{"uriTemplate": orig_tmpl, "name": "Note template"}],
    )
    set_upstream_client(_routed_client({"docs": docs}))
    await _register(client, "docs")
    await _allow(db_session)

    r = await _post(client, "/mcp/docs", "prompts/list")
    assert [pr["name"] for pr in r.json()["result"]["prompts"]] == ["draft"]

    r = await _post(client, "/mcp/docs", "prompts/get", {"name": "draft"}, name="draft")
    assert r.json()["result"]["messages"][0]["content"]["text"] == "rendered:draft"

    r = await _post(client, "/mcp/docs", "resources/list")
    assert [x["uri"] for x in r.json()["result"]["resources"]] == [orig_uri]

    r = await _post(client, "/mcp/docs", "resources/templates/list")
    assert [x["uriTemplate"] for x in r.json()["result"]["resourceTemplates"]] == [orig_tmpl]

    r = await _post(client, "/mcp/docs", "resources/read", {"uri": orig_uri}, name=orig_uri)
    assert r.json()["result"]["contents"][0]["text"] == f"content:{orig_uri}"
