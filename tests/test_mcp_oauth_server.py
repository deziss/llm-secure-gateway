"""MCP OAuth authorization + resource server (2.6.0 M3).

Covers discovery (RFC 9728 / 8414), the authorization request checks (bad
client or redirect never redirects, PKCE S256 only, resource must be ours),
the consent API (login + CSRF + cookie binding + project membership), code
single use with replay revocation, PKCE, refresh rotation with reuse
revocation, audience binding, algorithm pinning, the /mcp 401 header, the
login cookie being refused on /mcp, and OAuth staying off without an https
MCP_PUBLIC_URL.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from sqlmodel import select

import llm_gateway.mcp.models  # noqa: F401  (register tables before create_all)
from llm_gateway.auth.models import Role, User
from llm_gateway.mcp import registry
from llm_gateway.mcp import tokens as tk
from llm_gateway.mcp.client import set_upstream_client
from llm_gateway.mcp.governance import invalidate_rules_cache
from llm_gateway.mcp.models import McpOAuthClient, McpOAuthGrant, McpServer, McpToolPermission
from llm_gateway.middleware import LoginRateLimitMiddleware
from llm_gateway.models import Owner, OwnerType
from mcp_fakes import FakeUpstream, client_for, modern_body, modern_headers

BASE = "https://gw.example.com"
CSRF = {"x-csrf-token": "test-csrf-token"}
REDIRECT = "https://app.example.com/callback"
CLIENT_ID = "mcpc_testclient"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, _b64(hashlib.sha256(verifier.encode()).digest())


@pytest.fixture(autouse=True)
def _oauth_env(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", BASE)
    monkeypatch.delenv("MCP_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("MCP_OAUTH_DCR_ENABLED", raising=False)
    # Many deliberate failures at /oauth/token: keep the login limiter out of the way.
    monkeypatch.setattr(LoginRateLimitMiddleware, "MAX_ATTEMPTS", 10_000)
    tk.reset_key_caches()
    tk.invalidate_grant()
    registry.invalidate_tools_cache()
    invalidate_rules_cache()
    yield
    tk.reset_key_caches()
    tk.invalidate_grant()
    set_upstream_client(None)


@pytest.fixture
async def env(client, db_session, monkeypatch):
    """A real user + project in the DB, the consent API signed in as that user,
    and the /mcp auth path reading the test database."""
    from llm_gateway.auth.users import current_active_user
    from llm_gateway.main import app

    user = User(id=uuid.uuid4(), email="dev@test.local", hashed_password="x", is_active=True,
                is_superuser=False, role=Role.ADMIN, is_verified=True)
    db_session.add(user)
    db_session.add(Owner(id="proj-a", type=OwnerType.PROJECT, name="Project A", user_id=str(user.id)))
    db_session.add(Owner(id="proj-b", type=OwnerType.PROJECT, name="Project B", user_id="someone-else"))
    db_session.add(McpOAuthClient(client_id=CLIENT_ID, kind="preregistered", client_name="Test App",
                                  redirect_uris=[REDIRECT, "http://127.0.0.1/cb"],
                                  grant_types=["authorization_code", "refresh_token"],
                                  token_endpoint_auth_method="none", trusted=True))
    await db_session.commit()
    app.dependency_overrides[current_active_user] = lambda: user

    @asynccontextmanager
    async def _factory():
        yield db_session

    monkeypatch.setattr("llm_gateway.middleware._async_session", _factory)
    yield {"user": user, "app": app, "db": db_session, "client": client}
    # Failed /oauth/token calls land in the shared login limiter; leave it clean
    # for the next test module (the SSO tests log in many times).
    node = app.middleware_stack
    while node is not None:
        if isinstance(node, LoginRateLimitMiddleware):
            node._attempts.clear()
            node._oauth_failures.clear()
        node = getattr(node, "app", None)


def _authz_params(challenge: str, **over) -> dict:
    params = {
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "st-123",
        "resource": f"{BASE}/mcp", "scope": "mcp:tools",
    }
    params.update(over)
    return {k: v for k, v in params.items() if v is not None}


async def _start(client, challenge: str, **over) -> str:
    r = await client.get("/oauth/authorize", params=_authz_params(challenge, **over))
    assert r.status_code == 303, r.text
    loc = r.headers["location"]
    assert loc.startswith("/oauth/consent?rid=")
    return parse_qs(urlsplit(loc).query)["rid"][0]


async def _view(client, rid: str):
    r = await client.get("/auth/mcp/consent", params={"rid": rid})
    assert r.status_code == 200, r.text
    name = "__Host-mcp_consent"
    cookie = r.cookies.get(name)
    assert cookie and "httponly" in r.headers["set-cookie"].lower()
    client.cookies.set(name, cookie)
    return r.json()


async def _approve(client, rid: str, owner_id: str = "proj-a", decision: str = "approve"):
    return await client.post("/auth/mcp/consent", json={"rid": rid, "decision": decision, "owner_id": owner_id},
                             headers=CSRF)


async def _code(client, challenge: str, **over) -> dict:
    rid = await _start(client, challenge, **over)
    await _view(client, rid)
    r = await _approve(client, rid)
    assert r.status_code == 200, r.text
    target = r.json()["redirect_to"]
    q = parse_qs(urlsplit(target).query)
    return {k: v[0] for k, v in q.items()}


async def _token(client, **data):
    return await client.post("/oauth/token", data=data)


async def _tokens(client, resource: str = f"{BASE}/mcp") -> dict:
    verifier, challenge = pkce()
    q = await _code(client, challenge, resource=resource)
    r = await _token(client, grant_type="authorization_code", code=q["code"], redirect_uri=REDIRECT,
                     client_id=CLIENT_ID, code_verifier=verifier, resource=resource)
    assert r.status_code == 200, r.text
    return r.json()


async def _discover(client, token: str, path: str = "/mcp"):
    h = {**modern_headers("server/discover"), "Authorization": f"Bearer {token}"}
    return await client.post(path, json=modern_body("server/discover"), headers=h)


# --------------------------------------------------------------------------- discovery
async def test_protected_resource_and_as_metadata(env):
    c = env["client"]
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        r = await c.get(path)
        assert r.status_code == 200
        assert r.json()["resource"] == f"{BASE}/mcp"
        assert r.json()["authorization_servers"] == [BASE]
        assert r.json()["scopes_supported"] == ["mcp:tools"]
    r = await c.get("/.well-known/oauth-protected-resource/mcp/files")
    assert r.json()["resource"] == f"{BASE}/mcp/files"

    md = (await c.get("/.well-known/oauth-authorization-server")).json()
    assert md["issuer"] == BASE
    assert md["response_types_supported"] == ["code"]
    assert md["code_challenge_methods_supported"] == ["S256"]
    assert md["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert md["client_id_metadata_document_supported"] is True
    assert md["authorization_response_iss_parameter_supported"] is True
    assert "registration_endpoint" not in md  # DCR off by default

    jwks = (await c.get("/oauth/jwks.json")).json()
    assert jwks["keys"] and all(k["kty"] == "EC" and k["alg"] == "ES256" and "d" not in k for k in jwks["keys"])


@pytest.mark.parametrize("url", ["", "http://gw.example.com", "https://gw.example.com/sub", "ftp://x"])
async def test_oauth_disabled_without_https_public_url(env, monkeypatch, url):
    monkeypatch.setenv("MCP_PUBLIC_URL", url)
    c = env["client"]
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server",
                 "/oauth/jwks.json"):
        assert (await c.get(path)).status_code == 404
    assert (await c.get("/oauth/authorize", params={"client_id": CLIENT_ID})).status_code == 404
    assert (await c.post("/oauth/token", data={"grant_type": "x"})).status_code == 404
    r = await c.post("/mcp", json=modern_body("tools/list"), headers=modern_headers("tools/list"))
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == 'Bearer realm="mcp"'


async def test_loopback_http_public_url_is_allowed(env, monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://127.0.0.1:6130")
    r = await env["client"].get("/.well-known/oauth-authorization-server")
    assert r.status_code == 200 and r.json()["issuer"] == "http://127.0.0.1:6130"


# --------------------------------------------------------------------------- 401 header
async def test_www_authenticate_header_format(env):
    c = env["client"]
    r = await c.post("/mcp", json=modern_body("tools/list"), headers=modern_headers("tools/list"))
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == (
        f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp", scope="mcp:tools"'
    )
    r = await c.post("/mcp/files", json=modern_body("tools/list"),
                     headers={**modern_headers("tools/list"), "Authorization": "Bearer a.b.c"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == (
        f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp/files", '
        f'scope="mcp:tools", error="invalid_token"'
    )


async def test_mcp_rejects_login_cookie(env):
    c = env["client"]
    r = await c.post("/mcp", json=modern_body("server/discover"), headers=modern_headers("server/discover"),
                     cookies={"fastapiusersauth": "a-valid-looking-session-cookie"})
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers["www-authenticate"]


# --------------------------------------------------------------------------- authorize
async def test_authorize_unknown_client_shows_error_page(env):
    _, challenge = pkce()
    r = await env["client"].get("/oauth/authorize", params=_authz_params(challenge, client_id="mcpc_nope"))
    assert r.status_code == 400 and "location" not in r.headers
    assert r.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("redirect", [
    "https://evil.example.com/callback",
    "https://app.example.com/callback/../x",
    "https://app.example.com/callback?x=1",
    "http://127.0.0.1/other",
    None,
])
async def test_authorize_bad_redirect_never_redirects(env, redirect):
    _, challenge = pkce()
    r = await env["client"].get("/oauth/authorize", params=_authz_params(challenge, redirect_uri=redirect))
    assert r.status_code == 400
    assert "location" not in r.headers
    assert "evil" not in r.text


async def test_authorize_loopback_redirect_matches_any_port(env):
    _, challenge = pkce()
    rid = await _start(env["client"], challenge, redirect_uri="http://127.0.0.1:53111/cb")
    assert rid


async def _authz_error(c, challenge, **over) -> dict:
    r = await c.get("/oauth/authorize", params=_authz_params(challenge, **over))
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(REDIRECT + "?")
    q = parse_qs(urlsplit(loc).query)
    assert "state" not in q  # state is echoed only after consent
    assert q["iss"] == [BASE]
    return {k: v[0] for k, v in q.items()}


async def test_authorize_plain_and_missing_pkce_rejected(env):
    c = env["client"]
    _, challenge = pkce()
    assert (await _authz_error(c, challenge, code_challenge_method="plain"))["error"] == "invalid_request"
    assert (await _authz_error(c, challenge, code_challenge_method=None))["error"] == "invalid_request"
    assert (await _authz_error(c, None))["error"] == "invalid_request"
    assert (await _authz_error(c, "short"))["error"] == "invalid_request"


async def test_authorize_wrong_resource_and_scope(env):
    c = env["client"]
    _, challenge = pkce()
    for resource in ("https://other.example.com/mcp", f"{BASE}/v1/chat/completions", f"{BASE}/mcp/unknown",
                     f"{BASE}/mcp/"):
        assert (await _authz_error(c, challenge, resource=resource))["error"] == "invalid_target"
    assert (await _authz_error(c, challenge, scope="admin:*"))["error"] == "invalid_scope"
    assert (await _authz_error(c, challenge, response_type="token"))["error"] == "unsupported_response_type"


async def test_authorize_duplicate_param_is_an_error_page(env):
    _, challenge = pkce()
    url = "/oauth/authorize?" + "&".join(
        f"{k}={v}" for k, v in _authz_params(challenge).items()) + "&redirect_uri=https://evil.example.com/cb"
    r = await env["client"].get(url)
    assert r.status_code == 400 and "location" not in r.headers


# --------------------------------------------------------------------------- consent
async def test_consent_details_show_client_and_projects(env):
    c = env["client"]
    _, challenge = pkce()
    rid = await _start(c, challenge)
    body = await _view(c, rid)
    assert body["client"]["name"] == "Test App" and body["client"]["trusted"] is True
    assert body["scopes"] == ["mcp:tools"] and body["resource_path"] == "/mcp"
    assert {p["id"] for p in body["projects"]} == {"proj-a", "proj-b"}  # admin sees every project
    assert "state" not in body and "code_challenge" not in str(body)


async def test_consent_requires_login(env):
    from llm_gateway.auth.users import current_active_user

    c = env["client"]
    _, challenge = pkce()
    rid = await _start(c, challenge)
    env["app"].dependency_overrides.pop(current_active_user, None)
    assert (await c.get("/auth/mcp/consent", params={"rid": rid})).status_code == 401
    assert (await _approve(c, rid)).status_code == 401


async def test_consent_requires_csrf(env):
    c = env["client"]
    _, challenge = pkce()
    rid = await _start(c, challenge)
    await _view(c, rid)
    r = await c.post("/auth/mcp/consent", json={"rid": rid, "decision": "approve", "owner_id": "proj-a"})
    assert r.status_code == 403
    r = await c.post("/auth/mcp/consent", json={"rid": rid, "decision": "approve", "owner_id": "proj-a"},
                     headers={"x-csrf-token": "wrong"})
    assert r.status_code == 403
    # A stray Bearer header makes CSRFMiddleware skip; the handler still checks.
    r = await c.post("/auth/mcp/consent", json={"rid": rid, "decision": "approve", "owner_id": "proj-a"},
                     headers={"Authorization": "Bearer junk"})
    assert r.status_code in (401, 403)


async def test_consent_cookie_is_bound_to_request_and_client(env):
    c = env["client"]
    _, challenge = pkce()
    rid = await _start(c, challenge)
    # Never viewed: no binding cookie.
    assert (await _approve(c, rid)).status_code == 403
    # A cookie minted for another request does not carry over.
    other = await _start(c, challenge)
    await _view(c, other)
    assert (await _approve(c, rid)).status_code == 403
    # Viewing this request binds it.
    await _view(c, rid)
    assert (await _approve(c, rid)).status_code == 200
    # Single use.
    await _view(c, other)
    assert (await _approve(c, other)).status_code == 200
    assert (await _approve(c, rid)).status_code == 404


async def test_consent_project_must_belong_to_user(env):
    from llm_gateway.auth.users import current_active_user

    c = env["client"]
    dev = User(id=uuid.uuid4(), email="d2@test.local", hashed_password="x", is_active=True, role=Role.DEVELOPER)
    env["db"].add(dev)
    env["db"].add(Owner(id="proj-d", type=OwnerType.PROJECT, name="Dev project", user_id=str(dev.id)))
    await env["db"].commit()
    env["app"].dependency_overrides[current_active_user] = lambda: dev
    _, challenge = pkce()
    rid = await _start(c, challenge)
    body = await _view(c, rid)
    assert [p["id"] for p in body["projects"]] == ["proj-d"]
    assert (await _approve(c, rid, owner_id="proj-a")).status_code == 400
    assert (await _approve(c, rid, owner_id=None)).status_code == 400
    assert (await _approve(c, rid, owner_id="proj-d")).status_code == 200


async def test_deny_returns_access_denied_with_state(env):
    c = env["client"]
    _, challenge = pkce()
    rid = await _start(c, challenge)
    await _view(c, rid)
    r = await _approve(c, rid, decision="deny")
    q = parse_qs(urlsplit(r.json()["redirect_to"]).query)
    assert q["error"] == ["access_denied"] and q["state"] == ["st-123"] and q["iss"] == [BASE]
    assert "code" not in q


# --------------------------------------------------------------------------- token endpoint
async def test_full_flow_issues_audience_bound_es256_token(env):
    c = env["client"]
    verifier, challenge = pkce()
    q = await _code(c, challenge)
    assert q["state"] == "st-123" and q["iss"] == BASE
    r = await _token(c, grant_type="authorization_code", code=q["code"], redirect_uri=REDIRECT,
                     client_id=CLIENT_ID, code_verifier=verifier, resource=f"{BASE}/mcp")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    tok = r.json()
    assert tok["token_type"] == "Bearer" and tok["expires_in"] == 600 and tok["scope"] == "mcp:tools"
    assert tok["refresh_token"].startswith("mcprt_")
    header = jwt.get_unverified_header(tok["access_token"])
    assert header["alg"] == "ES256" and header["typ"] == "at+jwt" and header["kid"]
    claims = jwt.decode(tok["access_token"], options={"verify_signature": False})
    assert claims["aud"] == f"{BASE}/mcp" and claims["iss"] == BASE
    assert claims["sub"] == str(env["user"].id) and claims["client_id"] == CLIENT_ID
    assert claims["owner_id"] == "proj-a" and claims["gid"].startswith("g_")
    assert claims["exp"] - claims["iat"] == 600 and claims["jti"]

    r = await _discover(c, tok["access_token"])
    assert r.status_code == 200, r.text
    # The refresh token is stored hashed only.
    from llm_gateway.mcp.models import McpOAuthRefreshToken

    rows = (await env["db"].execute(select(McpOAuthRefreshToken))).scalars().all()
    assert rows and all(row.token_hash != tok["refresh_token"] for row in rows)


async def test_code_is_single_use_and_replay_revokes_grant(env):
    c = env["client"]
    verifier, challenge = pkce()
    q = await _code(c, challenge)
    data = dict(grant_type="authorization_code", code=q["code"], redirect_uri=REDIRECT, client_id=CLIENT_ID,
                code_verifier=verifier)
    first = await _token(c, **data)
    assert first.status_code == 200
    access = first.json()["access_token"]
    assert (await _discover(c, access)).status_code == 200

    replay = await _token(c, **data)
    assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
    grant = (await env["db"].execute(select(McpOAuthGrant))).scalars().one()
    await env["db"].refresh(grant)
    assert grant.revoked_at is not None and grant.revoked_reason == "authorization_code_replay"
    # Tokens from the first redemption are dead too.
    assert (await _discover(c, access)).status_code == 401
    r = await _token(c, grant_type="refresh_token", refresh_token=first.json()["refresh_token"], client_id=CLIENT_ID)
    assert r.status_code == 400


async def test_pkce_mismatch_and_redirect_mismatch(env):
    c = env["client"]
    _, challenge = pkce()
    q = await _code(c, challenge)
    r = await _token(c, grant_type="authorization_code", code=q["code"], redirect_uri=REDIRECT,
                     client_id=CLIENT_ID, code_verifier=pkce()[0])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"

    verifier, challenge = pkce()
    q = await _code(c, challenge)
    r = await _token(c, grant_type="authorization_code", code=q["code"], redirect_uri="http://127.0.0.1/cb",
                     client_id=CLIENT_ID, code_verifier=verifier)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


async def test_token_endpoint_rejects_unknown_client_and_grant_type(env):
    c = env["client"]
    r = await _token(c, grant_type="authorization_code", code="x", client_id="mcpc_nope")
    assert r.status_code == 401 and r.json()["error"] == "invalid_client"
    r = await _token(c, grant_type="password", client_id=CLIENT_ID)
    assert r.json()["error"] == "unsupported_grant_type"
    r = await c.post("/oauth/token", json={"grant_type": "authorization_code"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"


async def test_refresh_rotation_and_reuse_revokes_grant(env):
    c = env["client"]
    tok = await _tokens(c)
    rt1 = tok["refresh_token"]
    r = await _token(c, grant_type="refresh_token", refresh_token=rt1, client_id=CLIENT_ID)
    assert r.status_code == 200, r.text
    rt2 = r.json()["refresh_token"]
    assert rt2 != rt1
    access2 = r.json()["access_token"]
    assert (await _discover(c, access2)).status_code == 200

    reuse = await _token(c, grant_type="refresh_token", refresh_token=rt1, client_id=CLIENT_ID)
    assert reuse.status_code == 400 and reuse.json()["error"] == "invalid_grant"
    # The whole grant is gone: the newest refresh token and live access tokens included.
    assert (await _token(c, grant_type="refresh_token", refresh_token=rt2, client_id=CLIENT_ID)).status_code == 400
    assert (await _discover(c, access2)).status_code == 401


async def test_refresh_with_wrong_resource_does_not_burn_token(env):
    c = env["client"]
    tok = await _tokens(c)
    r = await _token(c, grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=CLIENT_ID,
                     resource=f"{BASE}/mcp/files")
    assert r.json()["error"] == "invalid_target"
    r = await _token(c, grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=CLIENT_ID)
    assert r.status_code == 200


async def test_token_audience_mismatch_rejected_on_other_resource(env):
    c = env["client"]
    env["db"].add(McpServer(slug="files", name="files", url="https://files.example.com/mcp"))
    await env["db"].commit()
    tok = await _tokens(c, resource=f"{BASE}/mcp/files")
    claims = jwt.decode(tok["access_token"], options={"verify_signature": False})
    assert claims["aud"] == f"{BASE}/mcp/files"
    r = await _discover(c, tok["access_token"], "/mcp")
    assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
    r = await _discover(c, tok["access_token"], "/mcp/other")
    assert r.status_code == 401


async def test_forged_tokens_rejected(env):
    c = env["client"]
    tok = await _tokens(c)
    claims = jwt.decode(tok["access_token"], options={"verify_signature": False})
    kid = jwt.get_unverified_header(tok["access_token"])["kid"]
    from llm_gateway.auth.manager import SECRET

    hs = jwt.encode(claims, SECRET, algorithm="HS256", headers={"kid": kid, "typ": "at+jwt"})
    assert (await _discover(c, hs)).status_code == 401

    def b64j(obj) -> str:
        import json

        return _b64(json.dumps(obj).encode())

    none_tok = f"{b64j({'alg': 'none', 'typ': 'at+jwt', 'kid': kid})}.{b64j(claims)}."
    assert (await _discover(c, none_tok + "x")).status_code == 401
    # Signed by a key the gateway does not know, but claiming its kid.
    from cryptography.hazmat.primitives.asymmetric import ec

    rogue = jwt.encode(claims, ec.generate_private_key(ec.SECP256R1()), algorithm="ES256",
                       headers={"kid": kid, "typ": "at+jwt"})
    assert (await _discover(c, rogue)).status_code == 401
    # Wrong typ (an ID token, say) is refused even when the signature is ours.
    kid_, priv = await tk.get_active_key(env["db"])
    idt = jwt.encode(claims, priv, algorithm="ES256", headers={"kid": kid_, "typ": "JWT"})
    assert (await _discover(c, idt)).status_code == 401
    # Expired.
    old = {**claims, "iat": int(time.time()) - 4000, "exp": int(time.time()) - 3000}
    assert (await _discover(c, jwt.encode(old, priv, algorithm="ES256",
                                          headers={"kid": kid_, "typ": "at+jwt"}))).status_code == 401
    # The genuine one still works.
    assert (await _discover(c, tok["access_token"])).status_code == 200


async def test_mcp_token_is_not_accepted_off_mcp(env):
    tok = await _tokens(env["client"])
    from llm_gateway.auth.users import current_active_user

    env["app"].dependency_overrides.pop(current_active_user, None)
    r = await env["client"].get("/admin/mcp/me/connections", headers={"Authorization": f"Bearer {tok['access_token']}"})
    assert r.status_code == 401


async def test_revoke_endpoint_and_disabled_client(env):
    c = env["client"]
    tok = await _tokens(c)
    r = await c.post("/oauth/revoke", data={"token": tok["refresh_token"], "client_id": CLIENT_ID})
    assert r.status_code == 200
    assert (await _discover(c, tok["access_token"])).status_code == 401

    tok = await _tokens(c)
    r = await c.patch(f"/admin/mcp-clients/{CLIENT_ID}", json={"disabled": True}, headers=CSRF)
    assert r.status_code == 200 and r.json()["disabled"] is True
    assert (await _discover(c, tok["access_token"])).status_code == 401
    _, challenge = pkce()
    r = await c.get("/oauth/authorize", params=_authz_params(challenge))
    assert r.status_code == 400 and "location" not in r.headers


async def test_oauth_principal_uses_owner_rules_only(env):
    c = env["client"]
    up = FakeUpstream()
    set_upstream_client(client_for(up))
    r = await c.post("/admin/mcp-servers", json={"slug": "files", "url": "https://files.example.com/mcp",
                                                 "refresh": True}, headers=CSRF)
    assert r.status_code == 201, r.text
    env["db"].add(McpToolPermission(subject_type="owner", subject_id="proj-a", tool="search", effect="allow"))
    await env["db"].commit()
    invalidate_rules_cache()
    tok = await _tokens(c)
    h = {**modern_headers("tools/list"), "Authorization": f"Bearer {tok['access_token']}"}
    r = await c.post("/mcp", json=modern_body("tools/list"), headers=h)
    assert r.status_code == 200, r.text
    assert [t["name"] for t in r.json()["result"]["tools"]] == ["files__search"]
    # The upstream never sees the gateway token.
    assert all("authorization" not in {k.lower() for k in req.headers.keys()} for req in up.requests)


async def test_rate_limit_keyed_by_grant(env, monkeypatch):
    monkeypatch.setenv("MCP_OAUTH_RATE_LIMIT_RPM", "2")
    c = env["client"]
    tok = await _tokens(c)
    codes = [(await _discover(c, tok["access_token"])).status_code for _ in range(4)]
    assert codes[:2] == [200, 200] and 429 in codes[2:]


# --------------------------------------------------------------------------- admin + self-service
async def test_admin_clients_grants_and_connected_apps(env):
    c = env["client"]
    r = await c.post("/admin/mcp-clients", json={"name": "CI bot", "redirect_uris": ["https://ci.example.com/cb"],
                                                 "confidential": True}, headers=CSRF)
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["client_secret"].startswith("mcps_") and created["confidential"] is True
    listing = (await c.get("/admin/mcp-clients")).json()
    assert listing["oauth_enabled"] is True
    assert all("client_secret" not in x and "client_secret_hash" not in x for x in listing["clients"])
    r = await c.post("/admin/mcp-clients", json={"name": "bad", "redirect_uris": ["javascript:alert(1)"]},
                     headers=CSRF)
    assert r.status_code == 422

    tok = await _tokens(c)
    mine = (await c.get("/admin/mcp/me/connections")).json()
    assert len(mine) == 1 and mine[0]["client_name"] == "Test App" and mine[0]["owner_id"] == "proj-a"
    assert (await c.delete(f"/admin/mcp/me/connections/{mine[0]['id']}", headers=CSRF)).status_code == 204
    assert (await _discover(c, tok["access_token"])).status_code == 401
    assert (await c.get("/admin/mcp/me/connections")).json() == []

    tok = await _tokens(c)
    grants = (await c.get("/admin/mcp-grants")).json()
    assert len(grants) == 1
    assert (await c.delete(f"/admin/mcp-grants/{grants[0]['id']}", headers=CSRF)).status_code == 204
    assert (await _discover(c, tok["access_token"])).status_code == 401


async def test_confidential_client_needs_secret(env):
    c = env["client"]
    created = (await c.post("/admin/mcp-clients", json={"name": "Conf", "redirect_uris": [REDIRECT],
                                                        "confidential": True}, headers=CSRF)).json()
    cid, secret = created["client_id"], created["client_secret"]
    r = await _token(c, grant_type="authorization_code", code="x", client_id=cid)
    assert r.status_code == 401
    basic = base64.b64encode(f"{cid}:wrong".encode()).decode()
    r = await c.post("/oauth/token", data={"grant_type": "authorization_code", "code": "x"},
                     headers={"Authorization": f"Basic {basic}"})
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    r = await c.post("/oauth/token", data={"grant_type": "authorization_code", "code": "x"},
                     headers={"Authorization": f"Basic {basic}"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


async def test_signing_key_rotation_keeps_old_tokens_valid(env):
    c = env["client"]
    tok = await _tokens(c)
    old_kid = jwt.get_unverified_header(tok["access_token"])["kid"]
    r = await c.post("/admin/mcp-clients/signing-keys/rotate", headers=CSRF)
    assert r.status_code == 200 and r.json()["kid"] != old_kid
    kids = {k["kid"] for k in (await c.get("/oauth/jwks.json")).json()["keys"]}
    assert {old_kid, r.json()["kid"]} <= kids
    assert (await _discover(c, tok["access_token"])).status_code == 200
    new = await _tokens(c)
    assert jwt.get_unverified_header(new["access_token"])["kid"] == r.json()["kid"]


async def test_signing_key_private_pem_is_encrypted_at_rest(env):
    await tk.get_active_key(env["db"])
    from sqlalchemy import text

    raw = (await env["db"].execute(text("SELECT private_key_enc FROM mcp_signing_keys"))).scalars().all()
    assert raw and all("PRIVATE KEY" not in v and v.startswith("enc:") for v in raw)


# --------------------------------------------------------------------------- CORS + DCR
async def test_cors_only_for_configured_origins(env, monkeypatch):
    c = env["client"]
    pre = {"Origin": "https://inspector.example.com", "Access-Control-Request-Method": "POST",
           "Access-Control-Request-Headers": "authorization, content-type, mcp-protocol-version"}
    r = await c.options("/mcp", headers=pre)
    assert "access-control-allow-origin" not in r.headers
    monkeypatch.setenv("MCP_CORS_ORIGINS", "https://inspector.example.com")
    r = await c.options("/mcp", headers=pre)
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "https://inspector.example.com"
    assert "access-control-allow-credentials" not in r.headers
    r = await c.post("/mcp", json=modern_body("tools/list"),
                     headers={**modern_headers("tools/list"), "Origin": "https://inspector.example.com"})
    assert r.status_code == 401
    assert "WWW-Authenticate" in r.headers["access-control-expose-headers"]
    r = await c.options("/admin/users", headers=pre)
    assert "access-control-allow-origin" not in r.headers


async def test_dcr_off_by_default_then_rate_limited(env, monkeypatch):
    c = env["client"]
    meta = {"client_name": "Dyn", "redirect_uris": ["http://127.0.0.1/cb"]}
    assert (await c.post("/oauth/register", json=meta)).status_code == 404
    monkeypatch.setenv("MCP_OAUTH_DCR_ENABLED", "true")
    from llm_gateway.mcp import clients as cl

    cl._dcr_hits.clear()
    md = (await c.get("/.well-known/oauth-authorization-server")).json()
    assert md["registration_endpoint"] == f"{BASE}/oauth/register"
    r = await c.post("/oauth/register", json=meta)
    assert r.status_code == 201 and r.json()["client_id"].startswith("mcpd_")
    row = await env["db"].get(McpOAuthClient, r.json()["client_id"])
    assert row.kind == "dcr" and row.trusted is False
    assert (await c.post("/oauth/register", json={**meta, "token_endpoint_auth_method": "client_secret_basic"})
            ).status_code == 400
    for _ in range(cl.DCR_MAX_PER_HOUR):
        await c.post("/oauth/register", json=meta)
    assert (await c.post("/oauth/register", json=meta)).status_code == 429
    cl._dcr_hits.clear()


async def test_retention_purges_expired_transients(env):
    from datetime import timedelta

    from llm_gateway.mcp.models import McpOAuthTransient
    from llm_gateway.services.retention_service import run_retention_cleanup

    db = env["db"]
    past = tk._utcnow() - timedelta(days=2)
    db.add(McpOAuthTransient(key_hash="a" * 64, kind="auth_code", payload={}, created_at=past, expires_at=past))
    db.add(McpOAuthTransient(key_hash="b" * 64, kind="auth_code", payload={}, created_at=past,
                             expires_at=tk._utcnow() + timedelta(minutes=1)))
    await db.commit()
    counts = await run_retention_cleanup(session=db)
    assert counts.get("mcp_oauth_transients") == 1
    left = (await db.execute(select(McpOAuthTransient.key_hash))).scalars().all()
    assert left == ["b" * 64]


async def test_token_failures_are_rate_limited_in_their_own_bucket(env, monkeypatch):
    c = env["client"]
    monkeypatch.setattr(LoginRateLimitMiddleware, "MAX_ATTEMPTS", 3)
    for _ in range(3):
        assert (await _token(c, grant_type="authorization_code", code="nope", client_id=CLIENT_ID)).status_code == 400
    assert (await _token(c, grant_type="authorization_code", code="nope", client_id=CLIENT_ID)).status_code == 429
    # Password sign-in from the same address is not locked by a broken MCP client.
    r = await c.post("/auth/cookie/login", data={"username": "nobody@test.local", "password": "x"})
    assert r.status_code != 429
