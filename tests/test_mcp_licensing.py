"""MCP server quota (2.6.0): Community 2 servers (402 on the third), Pro/Enterprise unlimited, downgrade keeps oldest N."""

from __future__ import annotations

import pytest

import llm_gateway.mcp.models  # noqa: F401
from llm_gateway.licensing.client import get_licencia_client
from llm_gateway.licensing.models import LicenseState, LicenseTier
from llm_gateway.mcp import registry
from llm_gateway.mcp.quota import check_mcp_server_quota, resolve_max_mcp_servers

CSRF = {"x-csrf-token": "test-csrf-token"}


def _state(tier, **kw) -> LicenseState:
    return LicenseState(tier=tier, is_valid=True, is_community=tier == LicenseTier.COMMUNITY,
                        key_masked="" if tier == LicenseTier.COMMUNITY else "LIC-T...T", hardware_id="t",
                        features=kw.get("features", {}), limits=kw.get("limits", {}))


@pytest.fixture
def tier():
    client = get_licencia_client()
    prev = client.state

    def _set(t, **kw):
        client.state = _state(t, **kw)

    yield _set
    client.state = prev


def test_resolution():
    assert resolve_max_mcp_servers(_state(LicenseTier.COMMUNITY)) == 2
    assert resolve_max_mcp_servers(_state(LicenseTier.PRO)) is None
    assert resolve_max_mcp_servers(_state(LicenseTier.ENTERPRISE)) is None
    assert resolve_max_mcp_servers(_state(LicenseTier.COMMUNITY, limits={"max_mcp_servers": 5})) == 5
    assert resolve_max_mcp_servers(_state(LicenseTier.COMMUNITY, limits={"max_mcp_servers": 0})) is None


def test_check_raises_402():
    from fastapi import HTTPException

    check_mcp_server_quota(1, _state(LicenseTier.COMMUNITY))
    with pytest.raises(HTTPException) as ei:
        check_mcp_server_quota(2, _state(LicenseTier.COMMUNITY))
    assert ei.value.status_code == 402
    check_mcp_server_quota(500, _state(LicenseTier.PRO))


async def _create(client, slug):
    return await client.post("/admin/mcp-servers", headers=CSRF,
                             json={"slug": slug, "url": f"https://{slug}.example.com/mcp", "refresh": False})


async def test_third_server_402_on_community(client, tier, monkeypatch):
    monkeypatch.delenv("LICENCIA_COMMUNITY_UNLIMITED", raising=False)
    tier(LicenseTier.COMMUNITY)
    assert (await _create(client, "one")).status_code == 201
    assert (await _create(client, "two")).status_code == 201
    r = await _create(client, "three")
    assert r.status_code == 402 and "MCP server limit" in r.json()["detail"]
    q = (await client.get("/admin/mcp-servers/quota")).json()
    assert q["limit"] == 2 and q["count"] == 2


async def test_unlimited_on_pro_and_downgrade_keeps_oldest(client, tier, db_session, monkeypatch):
    monkeypatch.delenv("LICENCIA_COMMUNITY_UNLIMITED", raising=False)
    tier(LicenseTier.PRO)
    for slug in ("a1", "a2", "a3", "a4"):
        assert (await _create(client, slug)).status_code == 201
    assert (await client.get("/admin/mcp-servers/quota")).json()["limit"] is None

    tier(LicenseTier.COMMUNITY)  # downgrade: nothing deleted, only the oldest 2 stay active
    listed = (await client.get("/admin/mcp-servers")).json()
    assert [(s["slug"], s["active"]) for s in listed] == [("a1", True), ("a2", True), ("a3", False), ("a4", False)]
    servers = await registry.list_servers(db_session)
    assert len(await registry.active_server_ids(db_session, servers)) == 2


async def test_slug_rules_and_ssrf_on_create(client):
    for bad in ("a__b", "-x", "x-", "quota", "a" * 33, "with space"):
        r = await client.post("/admin/mcp-servers", headers=CSRF,
                              json={"slug": bad, "url": "https://ok.example.com/mcp", "refresh": False})
        assert r.status_code == 422, bad
    r = await client.post("/admin/mcp-servers", headers=CSRF,
                          json={"slug": "meta", "url": "https://169.254.169.254/latest", "refresh": False})
    assert r.status_code == 422
    r = await client.post("/admin/mcp-servers", headers=CSRF,
                          json={"slug": "local", "url": "http://127.0.0.1:9000/mcp", "refresh": False, "allow_private": True})
    assert r.status_code == 422  # env switch MCP_ALLOW_PRIVATE_UPSTREAMS is off
    r = await client.post("/admin/mcp-servers", headers=CSRF,
                          json={"slug": "later", "url": "https://ok.example.com/mcp", "refresh": False,
                                "auth_mode": "oauth_user"})
    assert r.status_code == 422  # oauth_user needs MCP_PUBLIC_URL (the callback), unset here
