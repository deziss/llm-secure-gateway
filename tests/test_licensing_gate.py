"""Licencia gating: locked routes 403 on community, the Prometheus path and /metrics never do.

Full-app tests use the ``client`` fixture; tests/conftest.py unlocks every gate by default
(enterprise), so each community test pins the singleton state to community explicitly and the
fixture restores it on teardown.
"""
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from llm_gateway.auth.models import Role
from fastapi import HTTPException

from llm_gateway.licensing import gate
from llm_gateway.licensing.client import get_licencia_client
from llm_gateway.licensing.entitlements import (
    check_gpu_host_quota,
    gpu_host_limit,
    resolve_max_gpu_hosts,
)
from llm_gateway.licensing.models import LicenseState, LicenseTier

from test_observability_api import _app, _client  # noqa: F401  (tests/ is on sys.path; it is not a package)


def set_community():
    """Lock every gate (community defaults). conftest's autouse fixture restores the state."""
    get_licencia_client().state = LicenseState()


class _EmptyResult:
    def scalars(self):
        return self

    def all(self):
        return []


class RowsSession:
    """Minimal async session: these catalog tests read no integration rows."""

    def __init__(self):
        self.closed = False

    async def execute(self, *a, **k):
        return _EmptyResult()

    async def get(self, model, key):
        return None

    async def close(self):
        self.closed = True


# --------------------------------------------------------------------------- #
# HTTP behaviour on a community license
# --------------------------------------------------------------------------- #
# /admin/observability/groups is deliberately absent: the live boards (groups included) are open on
# community. /traces is a full-plan route that carries its own observability gate.
@pytest.mark.parametrize("path", ["/admin/observability/traces", "/admin/alerts/rules"])
async def test_gated_admin_apis_locked_on_community(client: AsyncClient, path: str):
    set_community()
    r = await client.get(path)
    assert r.status_code == 403, r.text
    assert "Licencia license" in r.json()["detail"]


async def test_gated_apis_open_on_enterprise(client: AsyncClient):
    """Same endpoints, autouse enterprise license: no gate response."""
    assert (await client.get("/admin/observability/groups")).status_code != 403
    assert (await client.get("/admin/alerts/rules")).status_code != 403


async def test_registration_locked_on_community(client: AsyncClient):
    set_community()
    payload = {"email": "newbee@example.com", "password": "Sup3rSecretPass!"}
    r = await client.post("/auth/register", json=payload, headers={"x-csrf-token": "test-csrf-token"})
    # The gate dependency runs before body validation: 403, never 422.
    assert r.status_code == 403, r.text
    assert "registration" in r.json()["detail"].lower()


async def test_metrics_scrape_never_gated(client: AsyncClient, monkeypatch):
    """Prometheus pull scraping stays open on community: it is env-configured, not licensed."""
    monkeypatch.setenv("OBS_PROMETHEUS", "true")
    monkeypatch.setenv("OBS_METRICS_ALLOW_ANONYMOUS", "true")
    set_community()
    r = await client.get("/metrics")
    assert r.status_code != 403, r.text
    if r.status_code == 200:  # 503 only when prometheus_client is missing in this env
        assert "text/plain" in r.headers["content-type"]


# --------------------------------------------------------------------------- #
# Integrations API on the standalone router: the catalog degrades to the Prometheus
# card on community while every other integration endpoint 403s. main.py owns the
# router-level observability gate, so it is deliberately not asserted here.
# --------------------------------------------------------------------------- #
async def test_integrations_catalog_keeps_only_prometheus_on_community():
    set_community()
    async with _client(_app(Role.ADMIN, RowsSession())) as c:
        r = await c.get("/admin/observability/integrations")
        assert r.status_code == 200, r.text
        body = r.json()
        assert [i["name"] for i in body["integrations"]] == ["prometheus"]
        assert body["gated"] is True

        # Everything else in the integrations API is locked.
        assert (await c.put("/admin/observability/integrations/langfuse",
                            json={"enabled": True})).status_code == 403
        assert (await c.post("/admin/observability/integrations/langfuse/test",
                             json={})).status_code == 403
        assert (await c.post("/admin/observability/integrations/langfuse/enabled",
                             json={"enabled": True})).status_code == 403
        assert (await c.delete("/admin/observability/integrations/langfuse")).status_code == 403


async def test_integrations_writes_open_when_licensed():
    """Autouse enterprise license: the gate lets the request through to the handler (404, not 403)."""
    async with _client(_app(Role.ADMIN, RowsSession())) as c:
        assert (await c.put("/admin/observability/integrations/nope",
                            json={"enabled": True})).status_code == 404
        assert (await c.delete("/admin/observability/integrations/nope")).status_code == 404
        assert (await c.post("/admin/observability/integrations/nope/enabled",
                             json={"enabled": True})).status_code == 404


async def test_integrations_catalog_full_when_licensed():
    """Autouse enterprise license: the export presets are listed again."""
    async def no_reload():
        return None

    from llm_gateway.observability.export import manager

    monkey = pytest.MonkeyPatch()
    monkey.setattr(manager, "load_and_apply", no_reload)
    try:
        async with _client(_app(Role.ADMIN, RowsSession())) as c:
            r = await c.get("/admin/observability/integrations")
            assert r.status_code == 200, r.text
            names = [i["name"] for i in r.json()["integrations"]]
            assert "prometheus" in names and len(names) > 1
            assert "gated" not in r.json()
    finally:
        monkey.undo()


# --------------------------------------------------------------------------- #
# capability() resolution: tier defaults, features overrides, fail-closed names
# --------------------------------------------------------------------------- #
def _stub(monkeypatch, tier: LicenseTier, features: dict | None = None):
    state = LicenseState(tier=tier, is_valid=True, is_community=tier == LicenseTier.COMMUNITY,
                         features=features or {})
    monkeypatch.setattr(gate, "get_licencia_client", lambda: SimpleNamespace(state=state))


def test_enterprise_enables_everything(monkeypatch):
    _stub(monkeypatch, LicenseTier.ENTERPRISE)
    assert all(gate.capability(name) for name in gate.GATED_FEATURES)


def test_pro_enables_everything_by_default(monkeypatch):
    _stub(monkeypatch, LicenseTier.PRO)
    assert all(gate.capability(name) for name in gate.GATED_FEATURES)


def test_features_blob_switches_one_paid_capability_off(monkeypatch):
    _stub(monkeypatch, LicenseTier.PRO, {"observability": False})
    assert gate.capability("observability") is False
    assert gate.capability("alert_center") is True
    assert gate.capability("integrations") is True


def test_features_blob_switches_one_community_capability_on(monkeypatch):
    _stub(monkeypatch, LicenseTier.COMMUNITY, {"observability": True})
    assert gate.capability("observability") is True
    assert gate.capability("alert_center") is False
    assert gate.capability("registration") is False
    assert gate.capability("projects") is True


def test_community_allows_projects_by_default(monkeypatch):
    _stub(monkeypatch, LicenseTier.COMMUNITY)
    assert gate.capability("projects") is True
    _stub(monkeypatch, LicenseTier.COMMUNITY, {"projects": False})
    assert gate.capability("projects") is False


def test_unknown_gate_name_fails_closed(monkeypatch):
    _stub(monkeypatch, LicenseTier.ENTERPRISE)
    assert gate.capability("observabilityy") is False


def test_broken_licensing_layer_fails_closed(monkeypatch):
    def boom():
        raise RuntimeError("licensing is down")

    monkeypatch.setattr(gate, "get_licencia_client", boom)
    assert gate.capability("observability") is False


# --------------------------------------------------------------------------- #
# effective_limits(): the display mapping behind "0 max" disappearing from Settings
# --------------------------------------------------------------------------- #
def _state(tier: LicenseTier, limits: dict | None = None) -> LicenseState:
    return LicenseState(tier=tier, is_valid=True, is_community=tier == LicenseTier.COMMUNITY,
                        limits=limits if limits is not None else {})


def test_effective_limits_enterprise_is_unlimited():
    assert gate.effective_limits(_state(LicenseTier.ENTERPRISE, {"max_backends": 0, "max_keys": 0})) == {
        "max_backends": None, "max_keys": None, "max_projects": None}
    # Even a stale numeric blob cannot cap enterprise.
    assert gate.effective_limits(_state(LicenseTier.ENTERPRISE, {"max_backends": 3, "max_projects": 2})) == {
        "max_backends": None, "max_keys": None, "max_projects": None}


def test_effective_limits_zero_and_negative_mean_unlimited():
    assert gate.effective_limits(_state(LicenseTier.PRO, {"max_backends": 10, "max_keys": 0})) == {
        "max_backends": 10, "max_keys": None, "max_projects": None}
    assert gate.effective_limits(_state(LicenseTier.PRO, {"max_backends": -1, "max_keys": 50})) == {
        "max_backends": None, "max_keys": 50, "max_projects": None}


def test_effective_limits_missing_keys_mirror_enforcement_defaults():
    """check_backend_quota/check_key_quota cap at 2/5 when the blob omits limits;
    the display must never promise unlimited where enforcement would 402."""
    assert gate.effective_limits(_state(LicenseTier.PRO, {})) == {
        "max_backends": 2, "max_keys": 5, "max_projects": None}
    assert gate.effective_limits(_state(LicenseTier.PRO, {"max_backends": 4})) == {
        "max_backends": 4, "max_keys": 5, "max_projects": None}
    # explicit 0 stays unlimited — that is the blob saying "no cap"
    assert gate.effective_limits(_state(LicenseTier.PRO, {"max_backends": 0, "max_keys": 0})) == {
        "max_backends": None, "max_keys": None, "max_projects": None}


def test_effective_limits_community_defaults_stay_numeric():
    """Rents client default blob: community must still show numbers, not 'Unlimited'."""
    assert gate.effective_limits(_state(LicenseTier.COMMUNITY, {"max_backends": 2, "max_keys": 5})) == {
        "max_backends": 2, "max_keys": 5, "max_projects": 1}


def test_effective_limits_ignores_garbage_values():
    """LicenseState coerces limits, so the raw resolver is checked directly."""
    assert gate._limit_or_none("many") is None
    assert gate._limit_or_none(None) is None
    assert gate._limit_or_none(True) is None  # a bool is never a quota
    assert gate._limit_or_none(0) is None
    assert gate._limit_or_none(-5) is None
    assert gate._limit_or_none("7") == 7
    assert gate._limit_or_none(3) == 3


def test_poller_capability_shim_resolves():
    """The poller imports the gate safely and follows the active license."""
    from llm_gateway.observability.collect import poller

    assert poller._capability("observability") is True  # autouse enterprise
    set_community()
    assert poller._capability("observability") is False


# --------------------------------------------------------------------------- #
# Tier matrix: every capability on every tier (2.3.0 adds observability_live + sso)
# --------------------------------------------------------------------------- #
_ALL = set(gate.GATED_FEATURES)
_COMMUNITY_ON = {"projects", "observability_live"}


def test_gated_feature_names_cover_the_2_3_0_capabilities():
    assert {"observability", "observability_live", "sso"} <= _ALL


@pytest.mark.parametrize("name", sorted(_ALL))
def test_tier_matrix_default_per_capability(monkeypatch, name):
    _stub(monkeypatch, LicenseTier.COMMUNITY)
    assert gate.capability(name) is (name in _COMMUNITY_ON)
    _stub(monkeypatch, LicenseTier.PRO)
    assert gate.capability(name) is True
    _stub(monkeypatch, LicenseTier.ENTERPRISE)
    assert gate.capability(name) is True


def test_community_defaults_are_exactly_projects_and_live_boards(monkeypatch):
    _stub(monkeypatch, LicenseTier.COMMUNITY)
    assert {n for n, on in gate.capabilities().items() if on} == _COMMUNITY_ON


def test_sso_is_off_on_community_and_on_for_paid_tiers(monkeypatch):
    _stub(monkeypatch, LicenseTier.COMMUNITY)
    assert gate.capability("sso") is False
    _stub(monkeypatch, LicenseTier.COMMUNITY, {"sso": True})  # licence blob can still grant it
    assert gate.capability("sso") is True
    _stub(monkeypatch, LicenseTier.PRO, {"sso": False})
    assert gate.capability("sso") is False


def test_enterprise_ignores_a_stale_features_blob(monkeypatch):
    _stub(monkeypatch, LicenseTier.ENTERPRISE, {"observability": False, "observability_live": False})
    assert gate.obs_mode() == "full"


@pytest.mark.parametrize(
    ("tier", "features", "mode"),
    [
        (LicenseTier.COMMUNITY, {}, "live"),
        (LicenseTier.COMMUNITY, {"observability": True}, "full"),
        (LicenseTier.COMMUNITY, {"observability_live": False}, "off"),
        (LicenseTier.PRO, {}, "full"),
        (LicenseTier.PRO, {"observability": False}, "live"),
        (LicenseTier.PRO, {"observability": False, "observability_live": False}, "off"),
        (LicenseTier.ENTERPRISE, {}, "full"),
    ],
)
def test_obs_mode_resolution(monkeypatch, tier, features, mode):
    _stub(monkeypatch, tier, features)
    assert gate.obs_mode() == mode


def test_obs_mode_fails_closed_when_licensing_is_down(monkeypatch):
    def boom():
        raise RuntimeError("licensing is down")

    monkeypatch.setattr(gate, "get_licencia_client", boom)
    assert gate.obs_mode() == "off"


async def test_require_any_gate_passes_when_any_capability_is_on(monkeypatch):
    dep = gate.require_any_gate("observability", "observability_live")
    _stub(monkeypatch, LicenseTier.COMMUNITY)
    assert await dep() is None  # live boards are on
    _stub(monkeypatch, LicenseTier.COMMUNITY, {"observability_live": False})
    with pytest.raises(HTTPException) as exc:
        await dep()
    assert exc.value.status_code == 403
    # the 403 names the first (broadest) capability
    assert "Observability & live metrics" in exc.value.detail


async def test_require_any_gate_unknown_names_fail_closed(monkeypatch):
    _stub(monkeypatch, LicenseTier.ENTERPRISE)
    with pytest.raises(HTTPException):
        await gate.require_any_gate("nope", "also-nope")()
    with pytest.raises(ValueError):
        gate.require_any_gate()


def test_gate_dependencies_expose_their_capability_names():
    assert gate.require_gate("observability").gate_names == ("observability",)
    assert gate.require_any_gate("observability", "observability_live").gate_names == (
        "observability", "observability_live")


# --------------------------------------------------------------------------- #
# max_gpu_hosts: Community 1, licence-overridable, same shape as max_projects
# --------------------------------------------------------------------------- #
def _gpu_state(tier, *, limits=None, features=None) -> LicenseState:
    return LicenseState(tier=tier, is_valid=True, is_community=tier == LicenseTier.COMMUNITY,
                        limits=limits or {}, features=features or {})


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (_gpu_state(LicenseTier.COMMUNITY), 1),
        (_gpu_state(LicenseTier.COMMUNITY, limits={"max_backends": 2, "max_keys": 5}), 1),
        (_gpu_state(LicenseTier.COMMUNITY, limits={"max_gpu_hosts": 3}), 3),
        (_gpu_state(LicenseTier.COMMUNITY, features={"max_gpu_hosts": True}), 1),  # a bool is no quota
        (_gpu_state(LicenseTier.COMMUNITY, limits={"max_gpu_hosts": 0}), None),
        (_gpu_state(LicenseTier.PRO), None),
        (_gpu_state(LicenseTier.PRO, limits={"max_gpu_hosts": 4}), 4),
        (_gpu_state(LicenseTier.PRO, limits={"max_gpu_hosts": -1}), None),
        (_gpu_state(LicenseTier.ENTERPRISE, limits={"max_gpu_hosts": 2}), None),
    ],
)
def test_resolve_max_gpu_hosts(state, expected):
    assert resolve_max_gpu_hosts(state) == expected


def test_check_gpu_host_quota_is_402_at_the_limit():
    community = _gpu_state(LicenseTier.COMMUNITY)
    check_gpu_host_quota(0, state=community)
    with pytest.raises(HTTPException) as exc:
        check_gpu_host_quota(1, state=community)
    assert exc.value.status_code == 402
    assert "GPU host limit reached (1 on community tier)" in exc.value.detail

    check_gpu_host_quota(99, state=_gpu_state(LicenseTier.PRO))
    capped = _gpu_state(LicenseTier.PRO, limits={"max_gpu_hosts": 2})
    check_gpu_host_quota(1, state=capped)
    with pytest.raises(HTTPException):
        check_gpu_host_quota(2, state=capped)


def test_gpu_host_limit_honours_community_unlimited_only_when_never_licensed(monkeypatch):
    client = get_licencia_client()
    monkeypatch.setenv("LICENCIA_COMMUNITY_UNLIMITED", "true")
    monkeypatch.setattr(client, "state", LicenseState())
    monkeypatch.setattr(client, "license_key", "")
    assert gpu_host_limit() is None
    check_gpu_host_quota(50)  # never-licensed community box: quota lifted

    monkeypatch.setattr(client, "license_key", "LIC-XXXX")  # a key was ever set: enforced again
    assert gpu_host_limit() == 1
    with pytest.raises(HTTPException):
        check_gpu_host_quota(1)


async def test_ui_context_reports_gpu_host_limit_and_usage(client: AsyncClient):
    set_community()
    body = (await client.get("/admin/ui/context")).json()
    assert body["limits"]["max_gpu_hosts"] == 1
    assert body["usage"]["gpu_hosts"] == 0
    assert body["caps"]["observability_live"] is True
    assert body["caps"]["observability"] is False


def test_full_observability_implies_live_boards():
    from unittest.mock import MagicMock, patch
    from llm_gateway.licensing import gate
    from llm_gateway.licensing.models import LicenseState, LicenseTier
    client = MagicMock()
    client.state = LicenseState(tier=LicenseTier.PRO, is_valid=True, is_community=False,
                                features={"observability": True, "observability_live": False})
    with patch.object(gate, "get_licencia_client", return_value=client):
        assert gate.capability("observability_live") is True
