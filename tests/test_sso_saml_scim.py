"""Enterprise SSO: SAML 2.0 SP + SCIM 2.0 provisioning tests.

Generates ephemeral RSA + ECDSA keys and self-signed X.509 certificates with
``cryptography`` and constructs real XMLDSig-signed SAML 2.0 Responses.
No network, no external ``xmlsec`` binary.
"""

from __future__ import annotations

import base64
import hashlib
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from llm_gateway.auth.models import Role, User, UserIdentity
from llm_gateway.auth.sso import saml, scim
from llm_gateway.auth.sso.saml import (
    C14N_EXC,
    NS_DS,
    NS_SAML,
    NS_SAMLP,
    STATUS_SUCCESS,
    TRANSFORM_ENVELOPED,
    SamlError,
    build_authn_request_url,
    build_sp_metadata,
    canonicalize_node,
    parse_safe_xml,
    verify_and_parse_response,
)
from llm_gateway.auth.sso.saml_router import (
    saml_admin_router,
    saml_public_router,
    scim_admin_router,
    scim_router,
)
from llm_gateway.database import get_session
from llm_gateway.licensing.client import get_licencia_client
from llm_gateway.licensing.models import LicenseState, LicenseTier
from llm_gateway.routers.admin import require_admin

IDP_ENTITY_ID = "https://idp.example.test/saml/metadata"
IDP_SSO_URL = "https://idp.example.test/saml/sso"
SP_ENTITY_ID = "https://gateway.example.test/auth/sso/saml/okta/metadata"
ACS_URL = "https://gateway.example.test/auth/sso/saml/okta/acs"


# --------------------------------------------------------------------------- #
# Ephemeral test keys & certs
# --------------------------------------------------------------------------- #
def _make_rsa_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.example.test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return key, cert, pem


def _make_ec_cert():
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ec-idp.example.test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return key, cert, pem


_IDP_KEY, _IDP_CERT, _IDP_CERT_PEM = _make_rsa_cert()
_WRONG_KEY, _WRONG_CERT, _WRONG_CERT_PEM = _make_rsa_cert()
_EC_KEY, _EC_CERT, _EC_CERT_PEM = _make_ec_cert()


def _provider(**over) -> dict:
    base = {
        "provider_id": "okta",
        "label": "Okta SAML",
        "enabled": True,
        "idp_entity_id": IDP_ENTITY_ID,
        "idp_sso_url": IDP_SSO_URL,
        "idp_x509_cert": _IDP_CERT_PEM,
        "sp_entity_id": SP_ENTITY_ID,
        "email_attr": "email",
        "groups_attr": "groups",
        "role_mappings": [
            {"group": "gw-devs", "role": "DEVELOPER"},
            {"group": "gw-admins", "role": "ADMIN"},
        ],
        "default_role": "VIEWER",
        "require_group_match": False,
        "auto_provision": True,
        "link_existing": True,
        "allowed_domains": ["example.test"],
        "want_assertions_signed": True,
        "clock_skew_s": 60,
        "allow_sha1": False,
    }
    base.update(over)
    return base


def _build_signature_xml(
    target_xml: str,
    target_id: str,
    key,
    *,
    alg: str = "rsa-sha256",
) -> str:
    """Compute real Exc-C14N digest + signature and return ``<ds:Signature>`` XML."""
    target_node = parse_safe_xml(target_xml.encode("utf-8"))
    canon_target = canonicalize_node(target_node, exclusive=True, with_comments=False)

    if alg == "rsa-sha256":
        digest_uri = "http://www.w3.org/2001/04/xmlenc#sha256"
        sig_uri = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
        digest_bytes = hashlib.sha256(canon_target).digest()
        hash_obj = hashes.SHA256()
        is_ec = False
    elif alg == "rsa-sha1":
        digest_uri = "http://www.w3.org/2000/09/xmldsig#sha1"
        sig_uri = "http://www.w3.org/2000/09/xmldsig#rsa-sha1"
        digest_bytes = hashlib.sha1(canon_target).digest()
        hash_obj = hashes.SHA1()
        is_ec = False
    elif alg == "ecdsa-sha256":
        digest_uri = "http://www.w3.org/2001/04/xmlenc#sha256"
        sig_uri = "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha256"
        digest_bytes = hashlib.sha256(canon_target).digest()
        hash_obj = hashes.SHA256()
        is_ec = True
    else:
        raise ValueError(alg)

    digest_b64 = base64.b64encode(digest_bytes).decode("ascii")
    signed_info_xml = (
        f'<ds:SignedInfo xmlns:ds="{NS_DS}">'
        f'<ds:CanonicalizationMethod Algorithm="{C14N_EXC}"/>'
        f'<ds:SignatureMethod Algorithm="{sig_uri}"/>'
        f'<ds:Reference URI="#{target_id}">'
        f"<ds:Transforms>"
        f'<ds:Transform Algorithm="{TRANSFORM_ENVELOPED}"/>'
        f'<ds:Transform Algorithm="{C14N_EXC}"/>'
        f"</ds:Transforms>"
        f'<ds:DigestMethod Algorithm="{digest_uri}"/>'
        f"<ds:DigestValue>{digest_b64}</ds:DigestValue>"
        f"</ds:Reference>"
        f"</ds:SignedInfo>"
    )
    si_node = parse_safe_xml(signed_info_xml.encode("utf-8"))
    canon_si = canonicalize_node(si_node, exclusive=True, with_comments=False)

    if is_ec:
        der_sig = key.sign(canon_si, ec.ECDSA(hash_obj))
        r, s = decode_dss_signature(der_sig)
        coord_size = (key.curve.key_size + 7) // 8
        sig_bytes = r.to_bytes(coord_size, "big") + s.to_bytes(coord_size, "big")
    else:
        sig_bytes = key.sign(canon_si, padding.PKCS1v15(), hash_obj)

    sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
    return (
        f'<ds:Signature xmlns:ds="{NS_DS}">'
        f"{signed_info_xml}"
        f"<ds:SignatureValue>{sig_b64}</ds:SignatureValue>"
        f"</ds:Signature>"
    )


def _fmt_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _build_saml_response(
    *,
    key=_IDP_KEY,
    alg: str = "rsa-sha256",
    sign_target: str = "assertion",  # "assertion" | "response" | "none"
    issuer: str = IDP_ENTITY_ID,
    audience: str = SP_ENTITY_ID,
    recipient: str = ACS_URL,
    destination: str = ACS_URL,
    in_response_to: str = "_req-123",
    status: str = STATUS_SUCCESS,
    subject: str = "alice@example.test",
    email: str = "alice@example.test",
    groups: list[str] | None = None,
    not_before_offset: int = -30,
    not_on_or_after_offset: int = 300,
    extra_xml_inside_response: str = "",
    response_id: str = "_resp-1",
    assertion_id: str = "_assert-1",
) -> str:
    now = datetime.now(timezone.utc)
    nb = _fmt_dt(now + timedelta(seconds=not_before_offset))
    noa = _fmt_dt(now + timedelta(seconds=not_on_or_after_offset))
    groups = ["gw-devs", "engineering"] if groups is None else groups

    group_vals = "".join(f"<saml:AttributeValue>{g}</saml:AttributeValue>" for g in groups)
    unsigned_assertion = (
        f'<saml:Assertion xmlns:saml="{NS_SAML}" ID="{assertion_id}" Version="2.0" IssueInstant="{_fmt_dt(now)}">'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        f"<saml:Subject>"
        f'<saml:NameID Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress">{subject}</saml:NameID>'
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData InResponseTo="{in_response_to}" NotOnOrAfter="{noa}" Recipient="{recipient}"/>'
        f"</saml:SubjectConfirmation>"
        f"</saml:Subject>"
        f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{noa}">'
        f"<saml:AudienceRestriction>"
        f"<saml:Audience>{audience}</saml:Audience>"
        f"</saml:AudienceRestriction>"
        f"</saml:Conditions>"
        f'<saml:AuthnStatement AuthnInstant="{_fmt_dt(now)}" SessionIndex="_sess-1">'
        f"<saml:AuthnContext>"
        f"<saml:AuthnContextClassRef>urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport</saml:AuthnContextClassRef>"
        f"</saml:AuthnContext>"
        f"</saml:AuthnStatement>"
        f"<saml:AttributeStatement>"
        f'<saml:Attribute Name="email"><saml:AttributeValue>{email}</saml:AttributeValue></saml:Attribute>'
        f'<saml:Attribute Name="groups">{group_vals}</saml:Attribute>'
        f"</saml:AttributeStatement>"
        f"</saml:Assertion>"
    )

    if sign_target == "assertion":
        sig_xml = _build_signature_xml(unsigned_assertion, assertion_id, key, alg=alg)
        assertion_xml = unsigned_assertion.replace(
            f"</saml:Issuer>", f"</saml:Issuer>{sig_xml}", 1
        )
    else:
        assertion_xml = unsigned_assertion

    unsigned_response = (
        f'<samlp:Response xmlns:samlp="{NS_SAMLP}" xmlns:saml="{NS_SAML}" '
        f'ID="{response_id}" Version="2.0" IssueInstant="{_fmt_dt(now)}" '
        f'Destination="{destination}" InResponseTo="{in_response_to}">'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        f'<samlp:Status><samlp:StatusCode Value="{status}"/></samlp:Status>'
        f"{extra_xml_inside_response}"
        f"{assertion_xml}"
        f"</samlp:Response>"
    )

    if sign_target == "response":
        sig_xml = _build_signature_xml(unsigned_response, response_id, key, alg=alg)
        response_xml = unsigned_response.replace(
            "</saml:Issuer>", f"</saml:Issuer>{sig_xml}", 1
        )
    else:
        response_xml = unsigned_response

    return response_xml


def _b64(xml_str: str) -> str:
    return base64.b64encode(xml_str.encode("utf-8")).decode("ascii")


# --------------------------------------------------------------------------- #
# 1. SAML 2.0 unit tests
# --------------------------------------------------------------------------- #
def test_sp_metadata_xml():
    xml = build_sp_metadata(_provider(), acs_url=ACS_URL, entity_id=SP_ENTITY_ID)
    root = ET.fromstring(xml)
    assert root.tag == "{urn:oasis:names:tc:SAML:2.0:metadata}EntityDescriptor"
    assert root.attrib["entityID"] == SP_ENTITY_ID
    sp = root.find("{urn:oasis:names:tc:SAML:2.0:metadata}SPSSODescriptor")
    assert sp is not None
    assert sp.attrib["WantAssertionsSigned"] == "true"
    acs = sp.find("{urn:oasis:names:tc:SAML:2.0:metadata}AssertionConsumerService")
    assert acs is not None
    assert acs.attrib["Binding"] == "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
    assert acs.attrib["Location"] == ACS_URL
    nid = sp.find("{urn:oasis:names:tc:SAML:2.0:metadata}NameIDFormat")
    assert nid is not None and "emailAddress" in nid.text


def test_authn_request_url_deflate_roundtrip():
    url = build_authn_request_url(
        _provider(),
        acs_url=ACS_URL,
        entity_id=SP_ENTITY_ID,
        request_id="_req-999",
        relay_state="relay-abc",
    )
    parts = urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "idp.example.test"
    qs = parse_qs(parts.query)
    assert qs["RelayState"] == ["relay-abc"]
    raw_deflated = base64.b64decode(qs["SAMLRequest"][0])
    xml_bytes = zlib.decompress(raw_deflated, wbits=-15)
    root = ET.fromstring(xml_bytes)
    assert root.attrib["ID"] == "_req-999"
    assert root.attrib["AssertionConsumerServiceURL"] == ACS_URL
    assert root.attrib["Destination"] == IDP_SSO_URL
    issuer = root.find(f"{{{NS_SAML}}}Issuer")
    assert issuer is not None and issuer.text == SP_ENTITY_ID


def test_valid_signed_assertion_accepted():
    xml = _build_saml_response(groups=["gw-devs", "platform"])
    res = verify_and_parse_response(
        _b64(xml),
        _provider(),
        acs_url=ACS_URL,
        expected_entity_id=SP_ENTITY_ID,
        expected_request_id="_req-123",
    )
    assert res.subject == "alice@example.test"
    assert res.email == "alice@example.test"
    assert res.groups == ["gw-devs", "platform"]
    assert res.issuer == IDP_ENTITY_ID
    assert res.signed is True
    assert res.session_index == "_sess-1"


def test_valid_signed_response_accepted():
    xml = _build_saml_response(sign_target="response")
    res = verify_and_parse_response(
        _b64(xml),
        _provider(),
        acs_url=ACS_URL,
        expected_entity_id=SP_ENTITY_ID,
        expected_request_id="_req-123",
    )
    assert res.email == "alice@example.test"
    assert res.signed is True


def test_valid_ecdsa_sha256_assertion_accepted():
    xml = _build_saml_response(key=_EC_KEY, alg="ecdsa-sha256")
    res = verify_and_parse_response(
        _b64(xml),
        _provider(idp_x509_cert=_EC_CERT_PEM),
        acs_url=ACS_URL,
        expected_entity_id=SP_ENTITY_ID,
        expected_request_id="_req-123",
    )
    assert res.email == "alice@example.test"
    assert res.signed is True


def test_sha1_disallowed_by_default_and_allowed_when_opted_in():
    xml = _build_saml_response(alg="rsa-sha1")
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(allow_sha1=False),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "signature"

    res = verify_and_parse_response(
        _b64(xml),
        _provider(allow_sha1=True),
        acs_url=ACS_URL,
        expected_entity_id=SP_ENTITY_ID,
        expected_request_id="_req-123",
    )
    assert res.signed is True


@pytest.mark.parametrize(
    "payload",
    [
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol">&xxe;</samlp:Response>',
        '<!ENTITY lol "lol"><samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"/>',
        '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><samlp:Response/>',
        '<!DOCTYPE foo PUBLIC "-//W3C//DTD" "http://evil.test/x.dtd"><samlp:Response/>',
    ],
)
def test_xxe_and_dtd_rejected(payload):
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(payload),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
        )
    assert exc.value.code == "xml_invalid"


def test_oversized_xml_rejected():
    huge = "<samlp:Response>" + ("A" * (saml.MAX_XML_BYTES + 10)) + "</samlp:Response>"
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(huge),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
        )
    assert exc.value.code == "xml_too_large"


def test_tampered_signature_rejected():
    xml = _build_saml_response()
    tampered = xml.replace("alice@example.test", "mallory@example.test", 1)
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(tampered),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "signature"


def test_wrong_cert_rejected():
    xml = _build_saml_response(key=_WRONG_KEY)
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(idp_x509_cert=_IDP_CERT_PEM),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "signature"


def test_unsigned_assertion_rejected_when_required():
    xml = _build_saml_response(sign_target="none")
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(want_assertions_signed=True),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "signature"


def test_wrong_audience_rejected():
    xml = _build_saml_response(audience="https://other-sp.example.test")
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "audience"


def test_wrong_issuer_rejected():
    xml = _build_saml_response(issuer="https://evil-idp.example.test")
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "issuer"


def test_expired_assertion_rejected():
    xml = _build_saml_response(not_before_offset=-600, not_on_or_after_offset=-120)
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "expired"


def test_duplicate_assertion_xsw_rejected():
    evil_assertion = (
        f'<saml:Assertion xmlns:saml="{NS_SAML}" ID="_evil-1" Version="2.0">'
        f"<saml:Issuer>{IDP_ENTITY_ID}</saml:Issuer>"
        f"<saml:Subject><saml:NameID>admin@example.test</saml:NameID></saml:Subject>"
        f"</saml:Assertion>"
    )
    xml = _build_saml_response(extra_xml_inside_response=evil_assertion)
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "assertion"


def test_duplicate_id_xsw_rejected():
    xml = _build_saml_response(extra_xml_inside_response='<saml:Extensions ID="_assert-1"/>')
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "signature"


def test_in_response_to_mismatch_rejected():
    xml = _build_saml_response(in_response_to="_wrong-req")
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "in_response_to"


def test_non_success_status_rejected():
    xml = _build_saml_response(status="urn:oasis:names:tc:SAML:2.0:status:AuthnFailed")
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "status"


# --------------------------------------------------------------------------- #
# 2. SCIM helper unit tests
# --------------------------------------------------------------------------- #
def test_scim_filter_parser():
    assert scim.parse_user_filter(None) is None
    assert scim.parse_user_filter('userName eq "alice@example.test"') == ("userName", "alice@example.test")
    assert scim.parse_user_filter('EXTERNALID EQ "ext-42"') == ("externalId", "ext-42")
    assert scim.parse_user_filter('emails.value eq "bob@example.test"') == ("emails.value", "bob@example.test")
    with pytest.raises(scim.ScimError):
        scim.parse_user_filter('userName co "alice"')
    with pytest.raises(scim.ScimError):
        scim.parse_user_filter('password eq "secret"')
    with pytest.raises(scim.ScimError):
        scim.parse_user_filter("1=1; DROP TABLE user")


# --------------------------------------------------------------------------- #
# 3. End-to-end router tests (SAML + SCIM + Admin CRUD + Licensing gate)
# --------------------------------------------------------------------------- #
@pytest.fixture
async def sso_app_env(monkeypatch):
    monkeypatch.setenv("SSO_PUBLIC_BASE_URL", "https://gateway.example.test")
    from llm_gateway.auth.sso import saml_router as _saml_router
    from llm_gateway.services.config_service import _settings_cache

    _settings_cache.clear()
    _saml_router._replay_cache.clear()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    SessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    admin_user = User(
        email="root-admin@example.test",
        hashed_password="x",
        is_active=True,
        is_superuser=True,
        is_verified=True,
        role=Role.ADMIN,
    )
    async with SessionLocal() as s:
        s.add(admin_user)
        await s.commit()
        await s.refresh(admin_user)

    app = FastAPI()
    app.include_router(saml_public_router)
    app.include_router(saml_admin_router)
    app.include_router(scim_admin_router)
    app.include_router(scim_router)

    async def _override_session():
        async with SessionLocal() as s:
            yield s

    async def _override_admin():
        return admin_user

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[require_admin] = _override_admin

    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://gateway.example.test") as client:
        yield client, SessionLocal

    _settings_cache.clear()
    await engine.dispose()


async def test_saml_admin_crud_and_login_flow(sso_app_env):
    client, SessionLocal = sso_app_env

    # Validation failures
    bad_cert = await client.post(
        "/admin/sso-providers/saml",
        json={**_provider(), "idp_x509_cert": "not-a-cert"},
    )
    assert bad_cert.status_code == 422

    bad_url = await client.post(
        "/admin/sso-providers/saml",
        json={**_provider(), "idp_sso_url": "http://evil.example.test/sso"},
    )
    assert bad_url.status_code == 422

    bad_slug = await client.post(
        "/admin/sso-providers/saml",
        json={**_provider(), "provider_id": "BAD_ID!"},
    )
    assert bad_slug.status_code == 422

    no_domains = await client.post(
        "/admin/sso-providers/saml",
        json={**_provider(), "auto_provision": True, "allowed_domains": []},
    )
    assert no_domains.status_code == 422

    # Create
    created = await client.post("/admin/sso-providers/saml", json=_provider())
    assert created.status_code == 201, created.text
    assert created.json()["acs_url"] == ACS_URL

    # Duplicate -> 409
    dup = await client.post("/admin/sso-providers/saml", json=_provider())
    assert dup.status_code == 409

    # List & Get
    listed = await client.get("/admin/sso-providers/saml")
    assert listed.status_code == 200
    assert len(listed.json()) == 1

    fetched = await client.get("/admin/sso-providers/saml/okta")
    assert fetched.status_code == 200
    assert fetched.json()["idp_entity_id"] == IDP_ENTITY_ID

    # Update
    updated = await client.put("/admin/sso-providers/saml/okta", json={"label": "Okta Enterprise"})
    assert updated.status_code == 200
    assert updated.json()["label"] == "Okta Enterprise"

    # Metadata XML
    md = await client.get("/auth/sso/saml/okta/metadata")
    assert md.status_code == 200
    assert "application/samlmetadata+xml" in md.headers["content-type"]
    assert SP_ENTITY_ID in md.text

    # Login redirect sets HttpOnly sealed state cookie and SAMLRequest
    login = await client.get("/auth/sso/saml/okta/login?next=/dashboard", follow_redirects=False)
    assert login.status_code == 302
    assert "gw_sso_state" in login.cookies
    qs = parse_qs(urlsplit(login.headers["location"]).query)
    relay_state = qs["RelayState"][0]
    req_xml = zlib.decompress(base64.b64decode(qs["SAMLRequest"][0]), wbits=-15)
    req_id = ET.fromstring(req_xml).attrib["ID"]

    # ACS with valid signed SAMLResponse provisions user & issues session cookie
    resp_xml = _build_saml_response(in_response_to=req_id, email="alice@example.test", groups=["gw-devs"])
    saved_state_cookie = login.cookies["gw_sso_state"]
    acs = await client.post(
        "/auth/sso/saml/okta/acs",
        data={"SAMLResponse": _b64(resp_xml), "RelayState": relay_state},
        follow_redirects=False,
    )
    assert acs.status_code == 303
    assert acs.headers["location"] == "/dashboard"
    set_cookies = " ".join(acs.headers.get_list("set-cookie"))
    assert "gw_sso=saml:okta" in set_cookies

    # Replay the exact same (SAMLResponse, STATE_COOKIE, RelayState) -> rejected with sso_error=replay
    client.cookies.set("gw_sso_state", saved_state_cookie)
    replay = await client.post(
        "/auth/sso/saml/okta/acs",
        data={"SAMLResponse": _b64(resp_xml), "RelayState": relay_state},
        follow_redirects=False,
    )
    assert replay.status_code == 303
    assert "sso_error=replay" in replay.headers["location"]

    async with SessionLocal() as s:
        u = (await s.execute(select(User).where(User.email == "alice@example.test"))).scalar_one()
        assert u.role == Role.DEVELOPER
        assert u.is_active is True
        ident = (await s.execute(select(UserIdentity).where(UserIdentity.user_id == u.id))).scalar_one()
        assert ident.provider_id == "saml:okta"

    # ACS with mismatched RelayState fails closed
    bad_relay = await client.post(
        "/auth/sso/saml/okta/acs",
        data={"SAMLResponse": _b64(resp_xml), "RelayState": "wrong"},
        follow_redirects=False,
    )
    assert bad_relay.status_code == 303
    assert "sso_error=state" in bad_relay.headers["location"]

    # Delete provider cleans up config & shadow identity
    deleted = await client.delete("/admin/sso-providers/saml/okta")
    assert deleted.status_code == 204
    assert (await client.get("/auth/sso/saml/okta/metadata")).status_code == 404


async def test_scim_token_lifecycle_and_users_crud(sso_app_env):
    client, SessionLocal = sso_app_env

    # Unauthenticated -> 401
    r = await client.get("/scim/v2/ServiceProviderConfig")
    assert r.status_code == 401
    assert "application/scim+json" in r.headers["content-type"]

    # Create SCIM token (raw returned once)
    tok_resp = await client.post("/admin/sso-providers/scim/tokens", json={"label": "Okta SCIM"})
    assert tok_resp.status_code == 201
    tok_data = tok_resp.json()
    raw_token = tok_data["token"]
    tok_id = tok_data["id"]
    assert raw_token.startswith("gw_scim_")

    # List tokens omits raw token and token_hash
    tok_list = await client.get("/admin/sso-providers/scim/tokens")
    assert tok_list.status_code == 200
    assert len(tok_list.json()) == 1
    assert "token" not in tok_list.json()[0]
    assert "token_hash" not in tok_list.json()[0]

    # Bad token -> 401
    bad = await client.get("/scim/v2/Users", headers={"Authorization": "Bearer wrong-token"})
    assert bad.status_code == 401

    auth = {"Authorization": f"Bearer {raw_token}"}

    # Discovery docs
    spc = await client.get("/scim/v2/ServiceProviderConfig", headers=auth)
    assert spc.status_code == 200
    assert spc.json()["patch"]["supported"] is True

    schemas = await client.get("/scim/v2/Schemas", headers=auth)
    assert schemas.status_code == 200
    assert schemas.json()["totalResults"] == 1

    rts = await client.get("/scim/v2/ResourceTypes", headers=auth)
    assert rts.status_code == 200
    assert rts.json()["Resources"][0]["endpoint"] == "/Users"

    # POST /Users
    created = await client.post(
        "/scim/v2/Users",
        headers=auth,
        json={
            "schemas": [scim.SCHEMA_USER],
            "userName": "bob@example.test",
            "externalId": "ext-bob-1",
            "displayName": "Bob Builder",
            "name": {"givenName": "Bob", "familyName": "Builder"},
            "active": True,
        },
    )
    assert created.status_code == 201, created.text
    assert "application/scim+json" in created.headers["content-type"]
    bob = created.json()
    bob_id = bob["id"]
    assert bob["userName"] == "bob@example.test"
    assert bob["externalId"] == "ext-bob-1"
    assert bob["active"] is True
    assert f"/scim/v2/Users/{bob_id}" in created.headers["location"]

    # Duplicate email -> 409 uniqueness
    dup = await client.post(
        "/scim/v2/Users",
        headers=auth,
        json={"userName": "BOB@example.test"},
    )
    assert dup.status_code == 409
    assert dup.json()["scimType"] == "uniqueness"

    # GET /Users with filters
    flt_user = await client.get('/scim/v2/Users?filter=userName eq "bob@example.test"', headers=auth)
    assert flt_user.status_code == 200
    assert flt_user.json()["totalResults"] == 1
    assert flt_user.json()["Resources"][0]["id"] == bob_id

    flt_ext = await client.get('/scim/v2/Users?filter=externalId eq "ext-bob-1"', headers=auth)
    assert flt_ext.status_code == 200
    assert flt_ext.json()["totalResults"] == 1

    flt_email = await client.get('/scim/v2/Users?filter=emails.value eq "bob@example.test"', headers=auth)
    assert flt_email.status_code == 200
    assert flt_email.json()["totalResults"] == 1

    bad_flt = await client.get('/scim/v2/Users?filter=userName sw "b"', headers=auth)
    assert bad_flt.status_code == 400
    assert bad_flt.json()["scimType"] == "invalidFilter"

    # GET /Users/{id}
    got = await client.get(f"/scim/v2/Users/{bob_id}", headers=auth)
    assert got.status_code == 200
    assert got.json()["displayName"] == "Bob Builder"

    # PUT /Users/{id}
    put = await client.put(
        f"/scim/v2/Users/{bob_id}",
        headers=auth,
        json={
            "userName": "robert@example.test",
            "externalId": "ext-bob-2",
            "displayName": "Robert Builder",
            "name": {"givenName": "Robert", "familyName": "Builder"},
            "active": True,
        },
    )
    assert put.status_code == 200
    assert put.json()["userName"] == "robert@example.test"
    assert put.json()["externalId"] == "ext-bob-2"

    # PATCH /Users/{id} -> deactivate + update name
    patch = await client.patch(
        f"/scim/v2/Users/{bob_id}",
        headers=auth,
        json={
            "schemas": [scim.SCHEMA_PATCH],
            "Operations": [
                {"op": "replace", "path": "active", "value": False},
                {"op": "replace", "path": "name.givenName", "value": "Rob"},
                {"op": "replace", "path": "displayName", "value": "Rob Builder"},
            ],
        },
    )
    assert patch.status_code == 200
    assert patch.json()["active"] is False
    assert patch.json()["name"]["givenName"] == "Rob"
    assert patch.json()["displayName"] == "Rob Builder"

    # Pathless PATCH -> re-activate
    patch2 = await client.patch(
        f"/scim/v2/Users/{bob_id}",
        headers=auth,
        json={
            "schemas": [scim.SCHEMA_PATCH],
            "Operations": [{"op": "replace", "value": {"active": True}}],
        },
    )
    assert patch2.status_code == 200
    assert patch2.json()["active"] is True

    # DELETE /Users/{id} -> deactivates (row preserved!)
    deact = await client.delete(f"/scim/v2/Users/{bob_id}", headers=auth)
    assert deact.status_code == 204
    async with SessionLocal() as s:
        import uuid

        u = await s.get(User, uuid.UUID(bob_id))
        assert u is not None
        assert u.is_active is False

    # Revoke token -> 401
    rev = await client.delete(f"/admin/sso-providers/scim/tokens/{tok_id}")
    assert rev.status_code == 204
    after = await client.get("/scim/v2/Users", headers=auth)
    assert after.status_code == 401


async def test_sso_capability_gate_returns_404(sso_app_env):
    client, _ = sso_app_env
    lic = get_licencia_client()
    prev = lic.state
    lic.state = LicenseState(
        tier=LicenseTier.COMMUNITY,
        is_valid=True,
        is_community=True,
        key_masked="",
        hardware_id="test",
        features={},
        limits={},
    )
    try:
        assert (await client.get("/auth/sso/saml/okta/metadata")).status_code == 404
        assert (await client.get("/scim/v2/ServiceProviderConfig")).status_code == 404
    finally:
        lic.state = prev


# --------------------------------------------------------------------------- #
# 4. Security & correctness regression tests
# --------------------------------------------------------------------------- #
def test_saml_missing_subject_confirmation_data_rejected():
    xml = _build_saml_response()
    # Strip <saml:SubjectConfirmationData .../> inside <saml:SubjectConfirmation>.
    import re as _re

    xml_no_scd = _re.sub(r"<saml:SubjectConfirmationData\b[^>]*/?>", "", xml)
    # Re-sign the assertion so signature passes and SubjectConfirmationData check is hit.
    start = xml_no_scd.index("<saml:Assertion")
    end = xml_no_scd.index("</saml:Assertion>") + len("</saml:Assertion>")
    unsigned_assertion = _re.sub(r"<ds:Signature\b.*?</ds:Signature>", "", xml_no_scd[start:end], flags=_re.DOTALL)
    sig_xml = _build_signature_xml(unsigned_assertion, "_assert-1", _IDP_KEY)
    signed_assertion = unsigned_assertion.replace("</saml:Issuer>", f"</saml:Issuer>{sig_xml}", 1)
    tampered = xml_no_scd[:start] + signed_assertion + xml_no_scd[end:]

    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(tampered),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "subject"


def test_saml_unsigned_response_issuer_without_assertion_issuer_rejected():
    now = datetime.now(timezone.utc)
    nb = _fmt_dt(now - timedelta(seconds=30))
    noa = _fmt_dt(now + timedelta(seconds=300))
    unsigned_assertion = (
        f'<saml:Assertion xmlns:saml="{NS_SAML}" ID="_assert-no-iss" Version="2.0" IssueInstant="{_fmt_dt(now)}">'
        f"<saml:Subject>"
        f'<saml:NameID Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress">alice@example.test</saml:NameID>'
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData InResponseTo="_req-123" NotOnOrAfter="{noa}" Recipient="{ACS_URL}"/>'
        f"</saml:SubjectConfirmation>"
        f"</saml:Subject>"
        f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{noa}">'
        f"<saml:AudienceRestriction><saml:Audience>{SP_ENTITY_ID}</saml:Audience></saml:AudienceRestriction>"
        f"</saml:Conditions>"
        f"</saml:Assertion>"
    )
    sig_xml = _build_signature_xml(unsigned_assertion, "_assert-no-iss", _IDP_KEY)
    assertion_xml = unsigned_assertion.replace("<saml:Subject>", f"{sig_xml}<saml:Subject>", 1)
    resp_xml = (
        f'<samlp:Response xmlns:samlp="{NS_SAMLP}" xmlns:saml="{NS_SAML}" '
        f'ID="_resp-no-iss" Version="2.0" IssueInstant="{_fmt_dt(now)}" '
        f'Destination="{ACS_URL}" InResponseTo="_req-123">'
        f"<saml:Issuer>{IDP_ENTITY_ID}</saml:Issuer>"
        f'<samlp:Status><samlp:StatusCode Value="{STATUS_SUCCESS}"/></samlp:Status>'
        f"{assertion_xml}"
        f"</samlp:Response>"
    )
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(resp_xml),
            _provider(),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "issuer"


def test_saml_expired_idp_cert_rejected():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "expired-idp.example.test")])
    expired_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=10))
        .not_valid_after(now - timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    expired_pem = expired_cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    xml = _build_saml_response(key=key)
    with pytest.raises(SamlError) as exc:
        verify_and_parse_response(
            _b64(xml),
            _provider(idp_x509_cert=expired_pem),
            acs_url=ACS_URL,
            expected_entity_id=SP_ENTITY_ID,
            expected_request_id="_req-123",
        )
    assert exc.value.code == "cert_expired"


def test_scim_filter_unescape_and_aware_timestamp():
    # \\" in SCIM filter string must unescape to a literal backslash followed by a quote: \"
    assert scim.parse_user_filter(r'userName eq "a\\\"b"') == ("userName", 'a\\"b')
    assert scim.parse_user_filter(r'userName eq "a\\\\b"') == ("userName", r"a\\b")

    aware_dt = datetime(2026, 6, 1, 14, 30, 0, tzinfo=timezone(timedelta(hours=2)))
    u = User(
        email="tz@example.test",
        hashed_password="x",
        is_active=True,
        is_superuser=False,
        is_verified=True,
        role=Role.VIEWER,
        created_at=aware_dt,
        updated_at=aware_dt,
    )
    res = scim.user_to_scim(u, "https://gateway.example.test")
    assert res["meta"]["created"] == "2026-06-01T12:30:00Z"
    assert res["meta"]["lastModified"] == "2026-06-01T12:30:00Z"
    assert "+00:00Z" not in res["meta"]["created"]


async def test_scim_superuser_put_and_patch_protected(sso_app_env):
    client, SessionLocal = sso_app_env
    tok_resp = await client.post("/admin/sso-providers/scim/tokens", json={"label": "SCIM Sec Test"})
    assert tok_resp.status_code == 201
    auth = {"Authorization": f"Bearer {tok_resp.json()['token']}"}

    async with SessionLocal() as s:
        admin = (await s.execute(select(User).where(User.email == "root-admin@example.test"))).scalar_one()
        admin_id = str(admin.id)

    # PUT attempting to deactivate superuser -> 403
    r1 = await client.put(
        f"/scim/v2/Users/{admin_id}",
        headers=auth,
        json={"userName": "root-admin@example.test", "active": False},
    )
    assert r1.status_code == 403

    # PUT attempting to change superuser email -> 403
    r2 = await client.put(
        f"/scim/v2/Users/{admin_id}",
        headers=auth,
        json={"userName": "hijack@example.test", "active": True},
    )
    assert r2.status_code == 403

    # PATCH attempting to deactivate superuser -> 403
    r3 = await client.patch(
        f"/scim/v2/Users/{admin_id}",
        headers=auth,
        json={
            "schemas": [scim.SCHEMA_PATCH],
            "Operations": [{"op": "replace", "path": "active", "value": False}],
        },
    )
    assert r3.status_code == 403

    # PATCH attempting to change superuser email -> 403
    r4 = await client.patch(
        f"/scim/v2/Users/{admin_id}",
        headers=auth,
        json={
            "schemas": [scim.SCHEMA_PATCH],
            "Operations": [{"op": "replace", "path": "userName", "value": "hijack@example.test"}],
        },
    )
    assert r4.status_code == 403

    # Confirm superuser record is untouched
    async with SessionLocal() as s:
        import uuid

        admin = await s.get(User, uuid.UUID(admin_id))
        assert admin is not None
        assert admin.is_active is True
        assert admin.email == "root-admin@example.test"
