"""Licencia gating: locked routes 403 on community, the Prometheus path and /metrics never do.

Full-app tests use the ``client`` fixture; tests/conftest.py unlocks every gate by default
(enterprise), so each community test pins the singleton state to community explicitly and the
fixture restores it on teardown.
"""
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from llm_gateway.auth.models import Role
from llm_gateway.licensing import gate
from llm_gateway.licensing.client import get_licencia_client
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
@pytest.mark.parametrize("path", ["/admin/observability/groups", "/admin/alerts/rules"])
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


def test_unknown_gate_name_fails_closed(monkeypatch):
    _stub(monkeypatch, LicenseTier.ENTERPRISE)
    assert gate.capability("observabilityy") is False


def test_broken_licensing_layer_fails_closed(monkeypatch):
    def boom():
        raise RuntimeError("licensing is down")

    monkeypatch.setattr(gate, "get_licencia_client", boom)
    assert gate.capability("observability") is False


def test_poller_capability_shim_resolves():
    """The poller imports the gate safely and follows the active license."""
    from llm_gateway.observability.collect import poller

    assert poller._capability("observability") is True  # autouse enterprise
    set_community()
    assert poller._capability("observability") is False
