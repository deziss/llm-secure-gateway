"""OIDC SSO (2.5.0): ID-token validation, state cookie, provisioning, SSO-only, gate, admin API.

The IdP is an httpx.MockTransport serving discovery, JWKS, token and userinfo,
signing ID tokens with an RSA key generated per test session. No network.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient

from llm_gateway.auth.models import Role, SSOProvider, User
from llm_gateway.auth.sso import oidc, state as sso_state
from llm_gateway.auth.sso.oidc import OIDCError
from llm_gateway.auth.sso.provisioning import provision_user
from llm_gateway.licensing.client import get_licencia_client
from llm_gateway.licensing.models import LicenseState

ISSUER = "https://idp.example.test/realms/acme"
CLIENT_ID = "gateway"
CLIENT_SECRET = "test-client-secret-not-real"  # dummy, never a real credential
KID = "k1"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key, kid=KID) -> dict:
    d = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    d.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return d


def _claims(**over) -> dict:
    now = int(time.time())
    c = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "sub-123",
        "iat": now,
        "exp": now + 300,
        "nonce": "n-1",
        "email": "alice@acme.test",
        "email_verified": True,
        "groups": ["gw-dev"],
    }
    c.update(over)
    return {k: v for k, v in c.items() if v is not None}


def _sign(claims: dict, key=_KEY, alg="RS256", kid=KID) -> str:
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


class FakeIdP:
    def __init__(self):
        self.id_token: str | None = None
        self.userinfo: dict = {}
        self.token_requests: list[dict] = []
        self.token_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == ISSUER + "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": ISSUER + "/auth",
                    "token_endpoint": ISSUER + "/token",
                    "jwks_uri": ISSUER + "/certs",
                    "userinfo_endpoint": ISSUER + "/userinfo",
                    "end_session_endpoint": ISSUER + "/logout",
                    "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        if url == ISSUER + "/certs":
            return httpx.Response(200, json={"keys": [_jwk(_KEY)]})
        if url == ISSUER + "/token":
            self.token_requests.append(
                {"form": parse_qs(request.content.decode()), "auth": request.headers.get("authorization")}
            )
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"id_token": self.id_token, "access_token": "at", "token_type": "Bearer"})
        if url == ISSUER + "/userinfo":
            return httpx.Response(200, json=self.userinfo)
        return httpx.Response(404)


@pytest.fixture
def idp(monkeypatch):
    fake = FakeIdP()
    monkeypatch.setattr(oidc, "_TRANSPORT", httpx.MockTransport(fake.handler))
    oidc.clear_cache()
    yield fake
    oidc.clear_cache()


@pytest.fixture(autouse=True)
def _fresh_settings_cache():
    from llm_gateway.services.config_service import _settings_cache

    _settings_cache.clear()
    yield
    _settings_cache.clear()


def _provider(**over) -> SSOProvider:
    base = dict(
        id="acme",
        label="Acme SSO",
        enabled=True,
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        allowed_algs=["RS256"],
        groups_claim="groups",
        role_mappings=[{"group": "gw-dev", "role": "DEVELOPER"}, {"group": "gw-admin", "role": "ADMIN"}],
        default_role="VIEWER",
        auto_provision=True,
        allowed_domains=[],
        allowed_tenants=[],
    )
    base.update(over)
    return SSOProvider(**base)


# --------------------------------------------------------------------------- #
# ID-token validation
# --------------------------------------------------------------------------- #
async def _validate(token: str, provider=None, nonce="n-1"):
    p = provider or _provider()
    md = await oidc.get_metadata(p)
    return await oidc.validate_id_token(p, md, token, nonce)


async def test_valid_token_accepted(idp):
    claims = await _validate(_sign(_claims()))
    assert claims["sub"] == "sub-123"


async def test_alg_none_rejected(idp):
    token = jwt.encode(_claims(), None, algorithm="none")
    with pytest.raises(OIDCError) as e:
        await _validate(token)
    assert e.value.code == "token"


async def test_hs256_signed_with_client_secret_rejected(idp):
    token = jwt.encode(_claims(), CLIENT_SECRET + "-padding-to-32-bytes-min", algorithm="HS256", headers={"kid": KID})
    with pytest.raises(OIDCError):
        await _validate(token)


async def test_hs256_rejected_even_if_admin_lists_it(idp):
    # Even a stored allowlist containing HS256 is filtered to asymmetric algs.
    p = _provider(allowed_algs=["RS256", "HS256"])
    token = jwt.encode(_claims(), CLIENT_SECRET + "-padding-to-32-bytes-min", algorithm="HS256", headers={"kid": KID})
    with pytest.raises(OIDCError):
        await _validate(token, provider=p)


@pytest.mark.parametrize(
    "over",
    [
        {"aud": "someone-else"},
        {"iss": "https://evil.example.test/realms/acme"},
        {"iss": ISSUER + "/"},
        {"exp": int(time.time()) - 3600},
        {"nonce": "other-nonce"},
        {"nonce": None},
        {"aud": [CLIENT_ID, "other"]},  # several audiences, no azp
        {"azp": "other-client"},
    ],
)
async def test_bad_claims_rejected(idp, over):
    with pytest.raises(OIDCError) as e:
        await _validate(_sign(_claims(**over)))
    assert e.value.code == "token"


async def test_wrong_signing_key_rejected(idp):
    with pytest.raises(OIDCError):
        await _validate(_sign(_claims(), key=_OTHER_KEY))


async def test_unknown_kid_rejected(idp):
    with pytest.raises(OIDCError):
        await _validate(_sign(_claims(), kid="nope"))


async def test_exp_within_leeway_accepted(idp):
    await _validate(_sign(_claims(exp=int(time.time()) - 30)))


async def test_discovery_issuer_mismatch_rejected(idp):
    with pytest.raises(OIDCError) as e:
        await oidc.get_metadata(_provider(issuer="https://idp.example.test/realms/other",
                                          discovery_url=ISSUER + "/.well-known/openid-configuration"))
    assert e.value.code == "unavailable"


def test_http_endpoint_refused_unless_loopback():
    with pytest.raises(OIDCError):
        oidc.check_endpoint_url("http://idp.example.test/auth", "x")
    assert oidc.check_endpoint_url("http://localhost:8080/auth", "x")


def test_claim_path_dotted():
    c = {"realm_access": {"roles": ["a", "b"]}, "https://ns/groups": ["g"]}
    assert oidc.claim_list(c, "realm_access.roles") == ["a", "b"]
    assert oidc.claim_list(c, "https://ns/groups") == ["g"]
    assert oidc.claim_list(c, "missing.path") == []


# --------------------------------------------------------------------------- #
# State cookie and next
# --------------------------------------------------------------------------- #
def test_state_roundtrip_and_tamper():
    st = sso_state.LoginState.new("acme", "/mcp/consent?x=1#f", True)
    token = sso_state.seal(st)
    back = sso_state.unseal(token)
    assert back.state == st.state and back.next == "/mcp/consent?x=1#f" and back.remember
    tampered = token[:-4] + ("AAAA" if token[-4:] != "AAAA" else "BBBB")
    with pytest.raises(sso_state.StateError):
        sso_state.unseal(tampered)
    with pytest.raises(sso_state.StateError):
        sso_state.unseal(None)


def test_state_expiry(monkeypatch):
    token = sso_state.seal(sso_state.LoginState.new("acme", "/", False))
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + sso_state.STATE_TTL_SECONDS + 5)
    with pytest.raises(sso_state.StateError):
        sso_state.unseal(token)


@pytest.mark.parametrize(
    "bad",
    ["https://evil.test/", "//evil.test", "/\\evil.test", "\\\\evil", "javascript:alert(1)",
     "evil.test", "/ok\nSet-Cookie:x", "", None, "/" + "a" * 3000],
)
def test_open_redirect_blocked(bad):
    assert sso_state.safe_next(bad) == "/"


def test_relative_next_kept():
    assert sso_state.safe_next("/settings?tab=sso") == "/settings?tab=sso"


def test_pkce_challenge_is_s256():
    import base64
    import hashlib

    st = sso_state.LoginState.new("acme", "/", False)
    expected = base64.urlsafe_b64encode(hashlib.sha256(st.verifier.encode()).digest()).rstrip(b"=").decode()
    assert st.code_challenge == expected and 43 <= len(st.verifier) <= 128


# --------------------------------------------------------------------------- #
# Provisioning
# --------------------------------------------------------------------------- #
async def _add_user(session, email, role=Role.VIEWER, superuser=False, active=True) -> User:
    u = User(email=email, hashed_password="x", role=role, is_superuser=superuser, is_active=active, is_verified=True)
    session.add(u)
    await session.commit()
    return u


async def _add_provider(session, **over) -> SSOProvider:
    p = _provider(**over)
    session.add(p)
    await session.commit()
    return p


async def test_auto_provision_maps_highest_role(db_session):
    p = await _add_provider(db_session)
    r = await provision_user(db_session, p, _claims(groups=["gw-dev", "gw-admin"]))
    assert r.created and r.user.role == Role.ADMIN and not r.user.is_superuser
    assert r.user.hashed_password and r.user.hashed_password != "x"
    # Second login: same identity, no new user.
    r2 = await provision_user(db_session, p, _claims(groups=["gw-dev", "gw-admin"]))
    assert not r2.created and r2.user.id == r.user.id


async def test_domain_deny(db_session):
    p = await _add_provider(db_session, allowed_domains=["corp.test"])
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims())
    assert e.value.code == "domain_denied"


async def test_tenant_deny(db_session):
    p = await _add_provider(db_session, allowed_tenants=["tenant-a"])
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims(tid="tenant-b"))
    assert e.value.code == "tenant_denied"
    r = await provision_user(db_session, p, _claims(tid="tenant-a"))
    assert r.created


async def test_require_group_match(db_session):
    p = await _add_provider(db_session, require_group_match=True)
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims(groups=["unrelated"]))
    assert e.value.code == "group_required"


async def test_unverified_email_not_linked(db_session):
    await _add_user(db_session, "alice@acme.test")
    p = await _add_provider(db_session, link_existing=True)
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims(email_verified=False))
    assert e.value.code == "email_unverified"


async def test_unverified_email_not_provisioned(db_session):
    p = await _add_provider(db_session)
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims(email_verified=None))
    assert e.value.code == "email_unverified"


async def test_link_off_refuses_existing_email(db_session):
    await _add_user(db_session, "alice@acme.test")
    p = await _add_provider(db_session, link_existing=False)
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims())
    assert e.value.code == "not_linked"


async def test_verified_email_links_existing(db_session):
    u = await _add_user(db_session, "Alice@Acme.test")
    p = await _add_provider(db_session, link_existing=True)
    r = await provision_user(db_session, p, _claims())
    assert r.linked and r.user.id == u.id


async def test_superuser_never_auto_linked(db_session):
    await _add_user(db_session, "alice@acme.test", superuser=True, role=Role.ADMIN)
    p = await _add_provider(db_session, link_existing=True, trust_email=True)
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims())
    assert e.value.code == "superuser_link_blocked"


@pytest.mark.parametrize("role", [Role.ADMIN, Role.MANAGER])
async def test_privileged_role_never_auto_linked(db_session, role):
    await _add_user(db_session, "alice@acme.test", role=role)
    p = await _add_provider(db_session, link_existing=True, trust_email=True)
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims())
    assert e.value.code == "superuser_link_blocked"


async def test_identity_is_bound_to_issuer(db_session):
    p = await _add_provider(db_session, link_existing=False)
    r = await provision_user(db_session, p, _claims())
    assert r.created
    # Same subject from another issuer (e.g. another Entra tenant) is a different identity.
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims(iss="https://idp.example.test/realms/other"))
    assert e.value.code == "not_linked"


async def test_last_admin_never_demoted(db_session):
    p = await _add_provider(db_session)
    r = await provision_user(db_session, p, _claims(groups=["gw-admin"]))
    assert r.user.role == Role.ADMIN
    # Only admin left; IdP drops the admin group -> demotion is blocked.
    r2 = await provision_user(db_session, p, _claims(groups=["gw-dev"]))
    assert r2.demotion_blocked and r2.user.role == Role.ADMIN
    # With another active admin present the re-sync goes through.
    await _add_user(db_session, "other-admin@acme.test", role=Role.ADMIN)
    r3 = await provision_user(db_session, p, _claims(groups=["gw-dev"]))
    assert r3.role_changed and r3.user.role == Role.DEVELOPER


async def test_no_mappings_never_resyncs_manual_role(db_session):
    p = await _add_provider(db_session, role_mappings=[], default_role="VIEWER")
    r = await provision_user(db_session, p, _claims())
    assert r.user.role == Role.VIEWER
    r.user.role = Role.MANAGER  # raised by hand on the Users page
    db_session.add(r.user)
    await db_session.commit()
    r2 = await provision_user(db_session, p, _claims())
    assert r2.user.role == Role.MANAGER and not r2.role_changed


async def test_case_duplicate_emails_never_linked(db_session):
    await _add_user(db_session, "alice@acme.test")
    await _add_user(db_session, "ALICE@acme.test")
    p = await _add_provider(db_session, link_existing=True)
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims())
    assert e.value.code == "not_linked"


async def test_inactive_user_refused(db_session):
    p = await _add_provider(db_session)
    r = await provision_user(db_session, p, _claims())
    r.user.is_active = False
    db_session.add(r.user)
    await db_session.commit()
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims())
    assert e.value.code == "inactive"


async def test_no_auto_provision(db_session):
    p = await _add_provider(db_session, auto_provision=False)
    with pytest.raises(OIDCError) as e:
        await provision_user(db_session, p, _claims())
    assert e.value.code == "no_account"


# --------------------------------------------------------------------------- #
# HTTP: full browser flow
# --------------------------------------------------------------------------- #
@pytest.fixture
async def anon(db_session):
    """Anonymous client (no auth override), DB pinned to the test session."""
    from llm_gateway.database import get_session
    from llm_gateway.main import app

    async def _sess():
        yield db_session

    app.dependency_overrides[get_session] = _sess
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://gw.test", cookies={"csrf_token": "t"}
    ) as ac:
        yield ac
    app.dependency_overrides.clear()


async def _start_login(anon, next_path="/settings?tab=sso", remember=False):
    r = await anon.get("/auth/sso/acme/login", params={"next": next_path, "remember": str(remember).lower()})
    assert r.status_code == 302, r.text
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"][0].endswith("/auth/sso/acme/callback")
    return q["state"][0], q["nonce"][0]


async def test_full_login_flow_sets_session_and_keeps_next(db_session, anon, idp):
    await _add_provider(db_session)
    state, nonce = await _start_login(anon)
    idp.id_token = _sign(_claims(nonce=nonce))
    r = await anon.get("/auth/sso/acme/callback", params={"code": "c1", "state": state})
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/settings?tab=sso"
    assert "fastapiusersauth" in r.headers.get("set-cookie", "")
    sent = idp.token_requests[-1]
    assert sent["form"]["code_verifier"][0] and sent["auth"].startswith("Basic ")
    # The session works for the bootstrap call.
    ctx = (await anon.get("/admin/ui/context")).json()
    assert ctx["user"]["email"] == "alice@acme.test"
    assert ctx["sso_session"] == "acme"
    assert ctx["sso_providers"] == [{"id": "acme", "label": "Acme SSO"}]


async def test_open_redirect_through_flow_blocked(db_session, anon, idp):
    await _add_provider(db_session)
    state, nonce = await _start_login(anon, next_path="//evil.test/x")
    idp.id_token = _sign(_claims(nonce=nonce))
    r = await anon.get("/auth/sso/acme/callback", params={"code": "c1", "state": state})
    assert r.status_code == 303 and r.headers["location"] == "/"


async def test_callback_state_mismatch(db_session, anon, idp):
    await _add_provider(db_session)
    _, nonce = await _start_login(anon)
    idp.id_token = _sign(_claims(nonce=nonce))
    r = await anon.get("/auth/sso/acme/callback", params={"code": "c1", "state": "forged"})
    assert r.status_code == 303 and "sso_error=state" in r.headers["location"]
    assert r.headers.get("x-sso-result") == "fail"
    assert not idp.token_requests  # never reached the IdP


async def test_callback_without_state_cookie(db_session, anon, idp):
    await _add_provider(db_session)
    r = await anon.get("/auth/sso/acme/callback", params={"code": "c1", "state": "s"})
    assert "sso_error=state" in r.headers["location"]


async def test_callback_nonce_replay_rejected(db_session, anon, idp):
    await _add_provider(db_session)
    state, _ = await _start_login(anon)
    idp.id_token = _sign(_claims(nonce="stale"))
    r = await anon.get("/auth/sso/acme/callback", params={"code": "c1", "state": state})
    assert "sso_error=token" in r.headers["location"]
    assert "fastapiusersauth" not in r.headers.get("set-cookie", "")


async def test_idp_error_not_reflected(db_session, anon, idp):
    await _add_provider(db_session)
    r = await anon.get("/auth/sso/acme/callback", params={"error": "<script>", "error_description": "x"})
    assert r.headers["location"] == "/login?sso_error=idp_error"


async def test_userinfo_fills_missing_email(db_session, anon, idp):
    await _add_provider(db_session)
    state, nonce = await _start_login(anon)
    idp.id_token = _sign(_claims(nonce=nonce, email=None, email_verified=None, groups=None))
    idp.userinfo = {"sub": "sub-123", "email": "bob@acme.test", "email_verified": True}
    r = await anon.get("/auth/sso/acme/callback", params={"code": "c", "state": state})
    assert r.headers["location"] == "/settings?tab=sso"


async def test_userinfo_with_other_sub_ignored(db_session, anon, idp):
    await _add_provider(db_session)
    state, nonce = await _start_login(anon)
    idp.id_token = _sign(_claims(nonce=nonce, email=None, email_verified=None))
    idp.userinfo = {"sub": "someone-else", "email": "victim@acme.test", "email_verified": True}
    r = await anon.get("/auth/sso/acme/callback", params={"code": "c", "state": state})
    assert "sso_error=email_missing" in r.headers["location"]


async def test_disabled_provider_404(db_session, anon, idp):
    await _add_provider(db_session, enabled=False)
    r = await anon.get("/auth/sso/acme/login")
    assert r.status_code == 404


async def test_gate_off_public_404_admin_403(db_session, anon, client, idp):
    await _add_provider(db_session)
    get_licencia_client().state = LicenseState()  # community
    assert (await anon.get("/auth/sso/acme/login")).status_code == 404
    assert (await client.get("/admin/sso-providers")).status_code == 403
    ctx = (await anon.get("/admin/ui/context")).json()
    assert ctx["sso_providers"] == [] and ctx["password_login"] is True


async def test_end_session_returns_rp_logout_url(db_session, anon, idp):
    await _add_provider(db_session, rp_logout=True)
    anon.cookies.set("gw_sso", "acme")
    r = await anon.post("/auth/sso/end-session", headers={"x-csrf-token": "t"})
    assert r.status_code == 200
    url = r.json()["redirect"]
    assert url.startswith(ISSUER + "/logout?") and "post_logout_redirect_uri=" in url
    assert "fastapiusersauth" in r.headers.get("set-cookie", "")


async def test_end_session_requires_csrf(db_session, anon, idp):
    r = await anon.post("/auth/sso/end-session")
    assert r.status_code == 403


# --------------------------------------------------------------------------- #
# SSO-only + break-glass
# --------------------------------------------------------------------------- #
async def _pw_user(session, email, superuser=False) -> User:
    from llm_gateway.auth.passwords import password_helper

    u = User(email=email, hashed_password=password_helper.hash("Passw0rd!x"), role=Role.ADMIN if superuser else Role.VIEWER,
             is_superuser=superuser, is_active=True, is_verified=True)
    session.add(u)
    await session.commit()
    return u


async def _set(session, key, value):
    from llm_gateway.models import SystemSetting
    from llm_gateway.services.config_service import _settings_cache

    session.add(SystemSetting(key=key, value=value))
    await session.commit()
    _settings_cache.clear()


async def _pw_login(anon, email):
    return await anon.post(
        "/auth/cookie/login",
        data={"username": email, "password": "Passw0rd!x"},
        headers={"x-csrf-token": "t"},
    )


async def test_sso_only_blocks_password_but_not_break_glass(db_session, anon, monkeypatch):
    monkeypatch.delenv("SSO_EMERGENCY_PASSWORD_LOGIN", raising=False)
    await _pw_user(db_session, "dev@acme.test")
    await _pw_user(db_session, "root@acme.test", superuser=True)
    await _add_provider(db_session)
    await _set(db_session, "SSO_ONLY", "true")

    r = await _pw_login(anon, "dev@acme.test")
    assert r.status_code == 403 and r.json()["detail"] == "SSO_REQUIRED"
    # Wrong password still answers the generic 400 (nothing about SSO leaks).
    bad = await anon.post("/auth/cookie/login", data={"username": "dev@acme.test", "password": "nope"},
                          headers={"x-csrf-token": "t"})
    assert bad.status_code == 400
    # Default break-glass: superusers.
    assert (await _pw_login(anon, "root@acme.test")).status_code == 204
    ctx = (await anon.get("/admin/ui/context")).json()
    assert ctx["password_login"] is False


async def test_break_glass_list_and_emergency_env(db_session, anon, monkeypatch):
    monkeypatch.delenv("SSO_EMERGENCY_PASSWORD_LOGIN", raising=False)
    await _pw_user(db_session, "dev@acme.test")
    await _pw_user(db_session, "root@acme.test", superuser=True)
    await _add_provider(db_session)
    await _set(db_session, "SSO_ONLY", "true")
    await _set(db_session, "SSO_BREAK_GLASS_EMAILS", "dev@acme.test")
    assert (await _pw_login(anon, "dev@acme.test")).status_code == 204
    # The explicit list replaces the superuser default.
    assert (await _pw_login(anon, "root@acme.test")).status_code == 403
    monkeypatch.setenv("SSO_EMERGENCY_PASSWORD_LOGIN", "true")
    assert (await _pw_login(anon, "root@acme.test")).status_code == 204


async def test_sso_only_inactive_without_enabled_provider_or_gate(db_session, anon, monkeypatch):
    monkeypatch.delenv("SSO_EMERGENCY_PASSWORD_LOGIN", raising=False)
    await _pw_user(db_session, "dev@acme.test")
    await _add_provider(db_session, enabled=False)
    await _set(db_session, "SSO_ONLY", "true")
    assert (await _pw_login(anon, "dev@acme.test")).status_code == 204
    p = await db_session.get(SSOProvider, "acme")
    p.enabled = True
    db_session.add(p)
    await db_session.commit()
    get_licencia_client().state = LicenseState()  # gate off -> SSO-only lifted
    assert (await _pw_login(anon, "dev@acme.test")).status_code == 204


# --------------------------------------------------------------------------- #
# Admin API
# --------------------------------------------------------------------------- #
_CREATE = {
    "id": "acme",
    "label": "Acme SSO",
    "issuer": ISSUER,
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
    "role_mappings": [{"group": "gw-admin", "role": "admin"}],
}
_H = {"x-csrf-token": "test-csrf-token"}


async def test_admin_crud_never_returns_secret(client, idp):
    r = await client.post("/admin/sso-providers", json=_CREATE, headers=_H)
    assert r.status_code == 201, r.text
    body = r.json()
    assert CLIENT_SECRET not in json.dumps(body) and body["has_client_secret"]
    assert body["redirect_uri"].endswith("/auth/sso/acme/callback")
    assert body["role_mappings"] == [{"group": "gw-admin", "role": "ADMIN"}]
    listed = (await client.get("/admin/sso-providers")).json()
    assert CLIENT_SECRET not in json.dumps(listed)
    # Echoing the mask back keeps the stored secret.
    r = await client.put("/admin/sso-providers/acme", json={"client_secret": body["client_secret"], "label": "New"},
                         headers=_H)
    assert r.status_code == 200 and r.json()["label"] == "New"
    t = await client.post("/admin/sso-providers/acme/test", headers=_H)
    assert t.json()["ok"] is True and t.json()["signing_keys"] == 1
    assert (await client.delete("/admin/sso-providers/acme", headers=_H)).status_code == 204


async def test_admin_secret_mask_is_fixed(client):
    r = await client.post("/admin/sso-providers", json=_CREATE, headers=_H)
    assert r.json()["client_secret"] == "********"
    assert r.json()["auto_provision"] is False      # off by default


async def test_admin_auto_provision_needs_domain_or_tenant(client):
    body = {**_CREATE, "auto_provision": True}
    r = await client.post("/admin/sso-providers", json=body, headers=_H)
    assert r.status_code == 422 and "allowed email domain" in r.json()["detail"]
    body["allowed_domains"] = ["acme.test"]
    assert (await client.post("/admin/sso-providers", json=body, headers=_H)).status_code == 201
    # Clearing the domains while auto-provisioning stays on is refused too.
    r = await client.put("/admin/sso-providers/acme", json={"allowed_domains": []}, headers=_H)
    assert r.status_code == 422


@pytest.mark.parametrize(
    "patch",
    [{"issuer": "https://other-idp.example.test/realms/acme"}, {"client_id": "other-app"},
     {"discovery_url": "https://other-idp.example.test/.well-known/openid-configuration"}],
)
async def test_admin_identity_namespace_change_resets_links(client, db_session, patch):
    from sqlalchemy import func, select

    from llm_gateway.auth.models import UserIdentity

    async def count():
        return (await db_session.execute(select(func.count()).select_from(UserIdentity))).scalar()

    assert (await client.post("/admin/sso-providers", json=_CREATE, headers=_H)).status_code == 201
    p = await db_session.get(SSOProvider, "acme")
    p.auto_provision, p.allowed_domains = True, ["acme.test"]
    db_session.add(p)
    await db_session.commit()
    await provision_user(db_session, p, _claims())
    assert await count() == 1
    # Unrelated edits keep the links.
    assert (await client.put("/admin/sso-providers/acme", json={"label": "X"}, headers=_H)).status_code == 200
    assert await count() == 1
    assert (await client.put("/admin/sso-providers/acme", json=patch, headers=_H)).status_code == 200
    db_session.expire_all()
    assert await count() == 0


async def test_oversized_idp_response_refused(monkeypatch):
    big = b'{"x":"' + b"a" * (oidc.MAX_RESPONSE_BYTES + 10) + b'"}'
    monkeypatch.setattr(oidc, "_TRANSPORT", httpx.MockTransport(lambda req: httpx.Response(200, content=big)))
    async with oidc.http_client() as c:
        with pytest.raises(OIDCError) as e:
            await oidc.fetch_json(c, ISSUER + "/.well-known/openid-configuration")
    assert e.value.code == "unavailable" and "1 MiB" in e.value.detail


async def test_admin_secret_stored_encrypted(client, db_session):
    from sqlalchemy import text

    await client.post("/admin/sso-providers", json=_CREATE, headers=_H)
    raw = (await db_session.execute(text("select client_secret from sso_provider"))).scalar()
    assert raw.startswith("enc:v1:") and CLIENT_SECRET not in raw


@pytest.mark.parametrize(
    "patch",
    [
        {"id": "Bad Slug"},
        {"issuer": "http://idp.example.test"},
        {"allowed_algs": ["HS256"]},
        {"allowed_algs": ["none"]},
        {"default_role": "ROOT"},
        {"scopes": "email profile"},
        {"role_mappings": [{"group": "g", "role": "superuser"}]},
    ],
)
async def test_admin_validation(client, patch):
    r = await client.post("/admin/sso-providers", json={**_CREATE, **patch}, headers=_H)
    assert r.status_code == 422


async def test_tenant_template_needs_tenants(client):
    body = {**_CREATE, "issuer": "https://login.microsoftonline.com/{tenantid}/v2.0"}
    assert (await client.post("/admin/sso-providers", json=body, headers=_H)).status_code == 422
    body["allowed_tenants"] = ["11111111-2222-3333-4444-555555555555"]
    assert (await client.post("/admin/sso-providers", json=body, headers=_H)).status_code == 201


async def test_sso_only_toggle_lockout_guards(client, db_session):
    # No provider yet -> refused.
    r = await client.put("/admin/sso-providers/settings", json={"sso_only": True}, headers=_H)
    assert r.status_code == 422
    await client.post("/admin/sso-providers", json=_CREATE, headers=_H)
    # Break-glass email that matches nobody -> refused.
    r = await client.put("/admin/sso-providers/settings",
                         json={"sso_only": True, "break_glass_emails": ["ghost@acme.test"]}, headers=_H)
    assert r.status_code == 422
    await _add_user(db_session, "root@acme.test", superuser=True, role=Role.ADMIN)
    r = await client.put("/admin/sso-providers/settings", json={"sso_only": True}, headers=_H)
    assert r.status_code == 200 and r.json()["sso_only"] is True and r.json()["sso_only_active"] is True


async def test_identities_endpoint(client, db_session):
    p = await _add_provider(db_session)
    r = await provision_user(db_session, p, _claims())
    data = (await client.get("/admin/sso-providers/identities")).json()
    assert data == {str(r.user.id): ["acme"]}


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #
async def test_sso_failures_count_toward_login_lockout():
    from starlette.responses import RedirectResponse

    from llm_gateway.middleware import LoginRateLimitMiddleware

    async def app(scope, receive, send):
        resp = RedirectResponse("/login?sso_error=state", status_code=303)
        resp.headers["x-sso-result"] = "fail"
        await resp(scope, receive, send)

    mw = LoginRateLimitMiddleware(app)
    statuses = []

    async def send(msg):
        if msg["type"] == "http.response.start":
            statuses.append(msg["status"])

    async def receive():
        return {"type": "http.request", "body": b""}

    scope = {"type": "http", "method": "GET", "path": "/auth/sso/acme/callback", "client": ("10.0.0.9", 1),
             "headers": [], "query_string": b""}
    for _ in range(mw.MAX_ATTEMPTS + 1):
        await mw(scope, receive, send)
    assert statuses[-1] == 429 and statuses[0] == 303

    # ...but they have their own counter: password sign-in from that IP is not locked.
    pw_scope = {**scope, "method": "POST", "path": "/auth/cookie/login"}
    await mw(pw_scope, receive, send)
    assert statuses[-1] == 303


# --------------------------------------------------------------------------- #
# Migration 027 up/down on SQLite
# --------------------------------------------------------------------------- #
_MIGRATION_DRIVER = """
import json, os, sys
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

db_path = sys.argv[1]
cfg = Config(os.path.join(os.getcwd(), "alembic.ini"))

def tables():
    eng = create_engine(f"sqlite:///{db_path}")
    t = set(inspect(eng).get_table_names())
    eng.dispose()
    return t

command.upgrade(cfg, "027_sso")
up = tables()
command.upgrade(cfg, "027_sso")
command.downgrade(cfg, "026_policy_client_profiles")
down = tables()
command.upgrade(cfg, "027_sso")
reup = tables()
print("RESULT=" + json.dumps({
    "up": sorted(t for t in up if t in ("sso_provider", "user_identity")),
    "down": sorted(t for t in down if t in ("sso_provider", "user_identity")),
    "reup": sorted(t for t in reup if t in ("sso_provider", "user_identity")),
}))
"""


def test_migration_027_upgrade_downgrade_sqlite(tmp_path):
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    db = tmp_path / "mig.db"
    env = {**os.environ, "REDIS_URL": "", "DATABASE_URL": f"sqlite:///{db}"}
    res = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_MIGRATION_DRIVER), str(db)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=240,
    )
    assert res.returncode == 0, res.stderr[-3000:]
    line = next(ln for ln in res.stdout.splitlines() if ln.startswith("RESULT="))
    data = json.loads(line[len("RESULT="):])
    assert data["up"] == ["sso_provider", "user_identity"]
    assert data["down"] == []
    assert data["reup"] == ["sso_provider", "user_identity"]


def test_effective_algs_drops_symmetric_and_none():
    ns = SimpleNamespace(allowed_algs=["RS256", "HS256", "none"])
    assert oidc.effective_algs(ns) == {"RS256"}
