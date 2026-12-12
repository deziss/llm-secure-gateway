"""CIMD clients (OAuth Client ID Metadata Documents) for the MCP OAuth server (2.6.0 M3).

The metadata host is an httpx.MockTransport behind the real PinnedTransport
with a fake resolver, so every fetch goes through the SSRF guard.
"""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

import llm_gateway.mcp.models  # noqa: F401
from llm_gateway.mcp import clients as cl
from llm_gateway.mcp.models import McpOAuthClient
from llm_gateway.mcp.ssrf import PinnedTransport
from mcp_fakes import PUBLIC_IP, fake_resolver

CID = "https://app.example.com/oauth/client.json"
REDIRECT = "http://127.0.0.1/callback"


class MetaHost:
    def __init__(self, doc=None, status: int = 200, headers=None):
        self.doc = doc if doc is not None else {
            "client_id": CID, "client_name": "Example Agent", "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none",
            "client_uri": "https://app.example.com",
        }
        self.status = status
        self.headers = headers or {}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = self.doc if isinstance(self.doc, (bytes, str)) else json.dumps(self.doc)
        return httpx.Response(self.status, content=body, headers={"content-type": "application/json", **self.headers})


def _install(host: MetaHost, ip: str = PUBLIC_IP):
    cl.set_transport_factory(lambda: PinnedTransport(
        allow_private=False, inner=httpx.MockTransport(host.handler), resolver=fake_resolver(ip)))


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://gw.example.com")
    monkeypatch.delenv("MCP_CIMD_ALLOWED_HOSTS", raising=False)
    yield
    cl.set_transport_factory(None)


async def test_cimd_fetch_validates_and_caches(db_session):
    host = MetaHost()
    _install(host)
    rc = await cl.resolve_client(db_session, CID)
    assert rc.row.kind == "cimd" and rc.row.trusted is False
    assert rc.display_name == "Example Agent" and rc.domain == "app.example.com"
    assert rc.row.redirect_uris == [REDIRECT]
    # Fetched pinned to the vetted IP, with the real Host and SNI.
    sent = host.requests[0]
    assert sent.url.host == PUBLIC_IP and sent.headers["host"] == "app.example.com"

    await cl.resolve_client(db_session, CID)
    assert len(host.requests) == 1  # served from the cache

    row = await db_session.get(McpOAuthClient, CID)
    row.metadata_fetched_at = row.metadata_fetched_at - timedelta(hours=2)
    db_session.add(row)
    await db_session.commit()
    host.doc = {**host.doc, "client_name": "Renamed"}
    rc = await cl.resolve_client(db_session, CID)
    assert len(host.requests) == 2 and rc.row.client_name == "Renamed"


async def test_cimd_document_client_id_must_match_url(db_session):
    host = MetaHost(doc={"client_id": "https://evil.example.com/client.json", "redirect_uris": [REDIRECT]})
    _install(host)
    with pytest.raises(cl.ClientError, match="does not match"):
        await cl.resolve_client(db_session, CID)
    assert await db_session.get(McpOAuthClient, CID) is None


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::ffff:10.0.0.1", "100.64.0.1"])
async def test_cimd_ssrf_blocked_resolution(db_session, ip):
    host = MetaHost()
    _install(host, ip=ip)
    with pytest.raises(cl.ClientError, match="not allowed"):
        await cl.resolve_client(db_session, CID)
    assert host.requests == []


@pytest.mark.parametrize("client_id", [
    "https://127.0.0.1/client.json",
    "https://169.254.169.254/latest/meta-data",
    "https://localhost/client.json",
    "https://user:pw@app.example.com/client.json",
    "https://app.example.com/",
    "https://app.example.com/client.json?x=1",
])
async def test_cimd_bad_client_id_urls(db_session, client_id):
    host = MetaHost()
    _install(host)
    with pytest.raises(cl.ClientError):
        await cl.resolve_client(db_session, client_id)
    assert host.requests == []


async def test_cimd_http_client_id_is_just_unknown(db_session):
    with pytest.raises(cl.ClientError, match="unknown client_id"):
        await cl.resolve_client(db_session, "http://app.example.com/client.json")


async def test_cimd_redirects_are_not_followed(db_session):
    host = MetaHost(status=302, headers={"location": "http://169.254.169.254/"})
    _install(host)
    with pytest.raises(cl.ClientError, match="HTTP 302"):
        await cl.resolve_client(db_session, CID)
    assert len(host.requests) == 1


@pytest.mark.parametrize("doc_patch", [
    {"redirect_uris": ["javascript:alert(1)"]},
    {"redirect_uris": ["http://app.example.com/cb"]},  # plain http off loopback
    {"redirect_uris": []},
    {"token_endpoint_auth_method": "client_secret_basic"},
    {"client_secret": "s3cret"},
    {"grant_types": ["client_credentials"]},
    {"response_types": ["token"]},
])
async def test_cimd_bad_metadata_rejected(db_session, doc_patch):
    host = MetaHost()
    host.doc = {**host.doc, **doc_patch}
    _install(host)
    with pytest.raises(cl.ClientError):
        await cl.resolve_client(db_session, CID)


async def test_cimd_oversized_or_non_json_document(db_session):
    host = MetaHost(doc=b"x" * (cl.MAX_DOC_BYTES + 10))
    _install(host)
    with pytest.raises(cl.ClientError):
        await cl.resolve_client(db_session, CID)
    host.doc = "<html>not json</html>"
    with pytest.raises(cl.ClientError, match="not JSON"):
        await cl.resolve_client(db_session, CID)


async def test_cimd_allowed_hosts(db_session, monkeypatch):
    host = MetaHost()
    _install(host)
    monkeypatch.setenv("MCP_CIMD_ALLOWED_HOSTS", "claude.ai, *.vscode.dev")
    with pytest.raises(cl.ClientError, match="MCP_CIMD_ALLOWED_HOSTS"):
        await cl.resolve_client(db_session, CID)
    assert host.requests == []
    assert cl.cimd_host_allowed("insiders.vscode.dev") and not cl.cimd_host_allowed("vscode.dev")
    monkeypatch.setenv("MCP_CIMD_ALLOWED_HOSTS", "*.example.com")
    assert (await cl.resolve_client(db_session, CID)).row.kind == "cimd"


async def test_cimd_disabled_client_refused(db_session):
    host = MetaHost()
    _install(host)
    rc = await cl.resolve_client(db_session, CID)
    rc.row.disabled = True
    db_session.add(rc.row)
    await db_session.commit()
    with pytest.raises(cl.ClientError, match="disabled"):
        await cl.resolve_client(db_session, CID)


def test_redirect_uri_matching():
    reg = ["http://127.0.0.1/callback", "https://app.example.com/cb", "cursor://anysphere.cursor-retrieval/oauth"]
    assert cl.redirect_uri_matches(reg, "http://127.0.0.1:49152/callback")
    assert cl.redirect_uri_matches(reg, "https://app.example.com/cb")
    assert cl.redirect_uri_matches(reg, "cursor://anysphere.cursor-retrieval/oauth")
    assert not cl.redirect_uri_matches(reg, "https://app.example.com:8443/cb")  # port matters off loopback
    assert not cl.redirect_uri_matches(reg, "https://app.example.com/cb/")
    assert not cl.redirect_uri_matches(reg, "http://localhost:49152/callback")  # host must match too
    assert not cl.redirect_uri_matches(reg, "http://127.0.0.1:49152/callback/x")
    assert not cl.redirect_uri_matches(reg, "")


async def test_cimd_client_through_authorize_is_unverified(client, db_session):
    import base64
    import hashlib
    import secrets
    import uuid
    from urllib.parse import parse_qs, urlsplit

    from llm_gateway.auth.models import Role, User
    from llm_gateway.auth.users import current_active_user
    from llm_gateway.main import app
    from llm_gateway.models import Owner, OwnerType

    user = User(id=uuid.uuid4(), email="c@test.local", hashed_password="x", role=Role.ADMIN)
    db_session.add(user)
    db_session.add(Owner(id="p1", type=OwnerType.PROJECT, name="P1", user_id=str(user.id)))
    await db_session.commit()
    app.dependency_overrides[current_active_user] = lambda: user
    host = MetaHost()
    _install(host)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = await client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": CID, "redirect_uri": "http://127.0.0.1:5555/callback",
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": "https://gw.example.com/mcp",
    })
    assert r.status_code == 303, r.text
    rid = parse_qs(urlsplit(r.headers["location"]).query)["rid"][0]
    body = (await client.get("/auth/mcp/consent", params={"rid": rid})).json()
    assert body["client"]["trusted"] is False and body["client"]["kind"] == "cimd"
    assert body["client"]["domain"] == "app.example.com"

    # Mismatched document: error page, never a redirect.
    host.doc = {**host.doc, "client_id": "https://other.example.com/c.json"}
    row = await db_session.get(McpOAuthClient, CID)
    await db_session.delete(row)
    await db_session.commit()
    r = await client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": CID, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256",
    })
    assert r.status_code == 400 and "location" not in r.headers
