"""Enterprise-Managed Authorization (2.6.0 M5): the jwt-bearer grant with an ID-JAG.

A fake enterprise IdP signs ID-JAGs with its own key; its JWKS is served
through the SSRF guard (httpx.MockTransport behind PinnedTransport). Covered:
a valid ID-JAG mints a gateway token that works on /mcp; wrong audience,
untrusted issuer, expired, replayed jti, other client, wrong typ and an HS256
token are refused; users map through SSO identities (issuer + subject) or a
verified email only; the grant is advertised only with trusted issuers; and
dynamically registered clients wait for admin approval.
"""

from __future__ import annotations

import json
import time
import uuid
from contextlib import asynccontextmanager

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

import llm_gateway.mcp.models  # noqa: F401
from llm_gateway.auth.models import Role, User, UserIdentity
from llm_gateway.mcp import ema, registry
from llm_gateway.mcp import tokens as tk
from llm_gateway.mcp import upstream_oauth as uo
from llm_gateway.mcp.governance import invalidate_rules_cache
from llm_gateway.mcp.models import McpOAuthClient, McpOAuthGrant
from llm_gateway.mcp.ssrf import PinnedTransport
from llm_gateway.middleware import LoginRateLimitMiddleware
from llm_gateway.models import Owner, OwnerType
from mcp_fakes import fake_resolver, modern_body, modern_headers

BASE = "https://gw.example.com"
IDP = "https://idp.example.com"
CLIENT_ID = "mcpc_agent"

_IDP_KEY = ec.generate_private_key(ec.SECP256R1())
_OTHER_KEY = ec.generate_private_key(ec.SECP256R1())


def _jwks() -> dict:
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(_IDP_KEY.public_key()))
    jwk.update({"kid": "idp-1", "use": "sig", "alg": "ES256"})
    return {"keys": [jwk]}


class IdP:
    def __init__(self):
        self.jwks_fetches = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("host") == "idp.example.com" and request.url.path == "/jwks":
            self.jwks_fetches += 1
            return httpx.Response(200, json=_jwks())
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": IDP, "jwks_uri": f"{IDP}/jwks"})
        return httpx.Response(404)


@pytest.fixture
def idp():
    return IdP()


@pytest.fixture(autouse=True)
def _env(monkeypatch, idp):
    monkeypatch.setenv("MCP_PUBLIC_URL", BASE)
    monkeypatch.setenv("MCP_TRUSTED_ISSUERS", json.dumps([{"issuer": IDP}]))  # jwks_uri discovered
    monkeypatch.setattr(LoginRateLimitMiddleware, "MAX_ATTEMPTS", 10_000)
    uo.set_transport_factory(lambda allow_private=False: PinnedTransport(
        allow_private=False, inner=httpx.MockTransport(idp.handler), resolver=fake_resolver()))
    ema.reset_cache()
    tk.reset_key_caches()
    tk.invalidate_grant()
    registry.invalidate_tools_cache()
    invalidate_rules_cache()
    yield
    uo.set_transport_factory(None)
    ema.reset_cache()
    tk.reset_key_caches()


@pytest.fixture
async def env(client, db_session, monkeypatch):
    from llm_gateway.main import app

    user = User(id=uuid.uuid4(), email="Alice@Corp.example", hashed_password="x", is_active=True,
                role=Role.DEVELOPER, is_verified=True)
    db_session.add(user)
    db_session.add(Owner(id="user:alice", type=OwnerType.USER, name="Alice", user_id=str(user.id)))
    db_session.add(UserIdentity(user_id=user.id, provider_id="corp", issuer=IDP, subject="idp-sub-alice",
                                email="alice@corp.example"))
    db_session.add(McpOAuthClient(client_id=CLIENT_ID, kind="preregistered", client_name="Agent",
                                  redirect_uris=["https://agent.example.com/cb"],
                                  grant_types=["authorization_code", "refresh_token"],
                                  token_endpoint_auth_method="none", trusted=True))
    await db_session.commit()

    @asynccontextmanager
    async def _factory():
        yield db_session

    monkeypatch.setattr("llm_gateway.middleware._async_session", _factory)
    yield {"user": user, "db": db_session, "client": client, "app": app}
    node = app.middleware_stack
    while node is not None:
        if isinstance(node, LoginRateLimitMiddleware):
            node._attempts.clear()
            node._oauth_failures.clear()
        node = getattr(node, "app", None)


def id_jag(*, key=_IDP_KEY, alg="ES256", typ="oauth-id-jag+jwt", kid="idp-1", **over) -> str:
    now = int(time.time())
    claims = {"iss": IDP, "sub": "idp-sub-alice", "aud": BASE, "client_id": CLIENT_ID, "jti": uuid.uuid4().hex,
              "iat": now, "exp": now + 300, "resource": f"{BASE}/mcp", "scope": "mcp:tools"}
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm=alg, headers={"typ": typ, "kid": kid})


async def _token(c, assertion: str, **extra):
    return await c.post("/oauth/token", data={"grant_type": ema.GRANT_JWT_BEARER, "assertion": assertion,
                                              "client_id": CLIENT_ID, **extra})


async def test_valid_id_jag_mints_working_token(env, idp):
    c = env["client"]
    r = await _token(c, id_jag())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer" and "refresh_token" not in body and body["scope"] == "mcp:tools"
    claims = jwt.decode(body["access_token"], options={"verify_signature": False})
    assert claims["sub"] == str(env["user"].id) and claims["aud"] == f"{BASE}/mcp"
    assert claims["owner_id"] == "user:alice" and claims["client_id"] == CLIENT_ID
    grant = await env["db"].get(McpOAuthGrant, claims["gid"])
    assert grant.grant_type == "jwt-bearer"
    h = {**modern_headers("server/discover"), "Authorization": f"Bearer {body['access_token']}"}
    r = await c.post("/mcp", json=modern_body("server/discover"), headers=h)
    assert r.status_code == 200, r.text
    assert idp.jwks_fetches == 1


async def test_grant_advertised_only_with_trusted_issuers(env, monkeypatch):
    md = (await env["client"].get("/.well-known/oauth-authorization-server")).json()
    assert ema.GRANT_JWT_BEARER in md["grant_types_supported"]
    monkeypatch.delenv("MCP_TRUSTED_ISSUERS")
    md = (await env["client"].get("/.well-known/oauth-authorization-server")).json()
    assert ema.GRANT_JWT_BEARER not in md["grant_types_supported"]
    r = await _token(env["client"], id_jag())
    assert r.status_code == 400 and r.json()["error"] == "unsupported_grant_type"


@pytest.mark.parametrize("over, why", [
    ({"aud": "https://other.example.com"}, "audience"),
    ({"iss": "https://untrusted.example.com"}, "not trusted"),
    ({"exp": int(time.time()) - 120, "iat": int(time.time()) - 400}, "expired"),
    ({"client_id": "mcpc_someone_else"}, "another client"),
    ({"iat": int(time.time()), "exp": int(time.time()) + 7200}, "lifetime"),
    ({"jti": None}, "invalid"),
])
async def test_bad_assertions_rejected(env, over, why):
    r = await _token(env["client"], id_jag(**over))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant", r.text
    assert why in r.json()["error_description"]


async def test_replayed_jti_rejected(env):
    a = id_jag(jti="fixed-jti")
    assert (await _token(env["client"], a)).status_code == 200
    r = await _token(env["client"], a)
    assert r.status_code == 400 and "already used" in r.json()["error_description"]
    r = await _token(env["client"], id_jag(jti="fixed-jti"))  # a new assertion reusing the jti
    assert r.status_code == 400


async def test_wrong_typ_wrong_key_and_hs256_rejected(env):
    c = env["client"]
    r = await _token(c, id_jag(typ="JWT"))
    assert r.status_code == 400 and "typ" in r.json()["error_description"]
    r = await _token(c, id_jag(key=_OTHER_KEY))
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    r = await _token(c, id_jag(key="a-shared-secret-of-sufficient-length-32", alg="HS256"))
    assert r.status_code == 400 and "algorithm" in r.json()["error_description"]


async def test_resource_must_be_ours(env):
    r = await _token(env["client"], id_jag(resource="https://elsewhere.example.com/mcp"))
    assert r.status_code == 400 and r.json()["error"] == "invalid_target"
    r = await _token(env["client"], id_jag(), resource=f"{BASE}/mcp/other")
    assert r.status_code == 400 and r.json()["error"] == "invalid_target"


async def test_user_mapping_by_identity_or_verified_email(env):
    c = env["client"]
    # Unknown subject, no email: nobody.
    r = await _token(c, id_jag(sub="stranger"))
    assert r.status_code == 400 and "no active gateway user" in r.json()["error_description"]
    # Unknown subject, unverified email: still nobody.
    r = await _token(c, id_jag(sub="stranger", email="alice@corp.example"))
    assert r.status_code == 400
    # Verified email maps case-insensitively.
    r = await _token(c, id_jag(sub="stranger", email="alice@corp.example", email_verified=True))
    assert r.status_code == 200, r.text
    # An inactive user gets nothing.
    env["user"].is_active = False
    env["db"].add(env["user"])
    await env["db"].commit()
    r = await _token(c, id_jag())
    assert r.status_code == 400


async def test_unknown_kid_refetches_once(env, idp):
    r = await _token(env["client"], id_jag(kid="rotated-away"))
    assert r.status_code == 400
    assert idp.jwks_fetches == 1  # first fetch; a forced refetch waits a minute
    assert (await _token(env["client"], id_jag())).status_code == 200


# --------------------------------------------------------------------------- DCR (M3 path, verified in M5)
async def test_dcr_clients_need_admin_approval(env, monkeypatch):
    import base64
    import hashlib
    import secrets

    monkeypatch.setenv("MCP_OAUTH_DCR_ENABLED", "true")
    c = env["client"]
    r = await c.post("/oauth/register", json={"client_name": "Self-registered",
                                              "redirect_uris": ["https://dcr.example.com/cb"]})
    assert r.status_code == 201, r.text
    cid = r.json()["client_id"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode()
    params = {"response_type": "code", "client_id": cid, "redirect_uri": "https://dcr.example.com/cb",
              "code_challenge": challenge, "code_challenge_method": "S256", "resource": f"{BASE}/mcp"}
    r = await c.get("/oauth/authorize", params=params)
    assert r.status_code == 403 and "location" not in r.headers  # error page, never a redirect
    row = await env["db"].get(McpOAuthClient, cid)
    row.trusted = True
    env["db"].add(row)
    await env["db"].commit()
    r = await c.get("/oauth/authorize", params=params)
    assert r.status_code == 303
    monkeypatch.setenv("MCP_OAUTH_DCR_REQUIRE_APPROVAL", "false")
    row.trusted = False
    env["db"].add(row)
    await env["db"].commit()
    assert (await c.get("/oauth/authorize", params=params)).status_code == 303
