import os
import tempfile
import sys
import json
import pytest
from unittest.mock import AsyncMock, patch, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from llm_gateway.licensing.client import LicenciaClient, get_licencia_client
from llm_gateway.licensing.models import LicenseTier, LicenseState

@pytest.mark.asyncio
async def test_client_community_fallback_when_no_key():
    client = LicenciaClient(url="http://mock-licencia", api_key="", license_key="")
    state = await client.validate()
    assert state.is_valid is True
    assert state.tier == LicenseTier.COMMUNITY
    assert state.is_community is True
    assert client.is_feature_enabled("semantic_cache") is False
    assert client.get_limit("max_backends") == 2

@pytest.mark.asyncio
async def test_client_online_validation_success():
    client = LicenciaClient(
        url="http://mock-licencia",
        api_key="lic_live_test_api_key",
        license_key="LIC-1111-2222-3333-4444",
        lease_file=os.path.join(tempfile.gettempdir(), "test_gateway_lease.json"),
    )
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "valid": True,
        "licenseId": "lic-999",
        "entitlements": {
            "product": "llm-secure-gateway",
            "tier": "enterprise",
            "features": {"semantic_cache": True, "complexity_routing": True},
            "limits": {"max_backends": 0, "max_keys": 0},
        },
        "leaseToken": "jwt-lease-token-content",
        "leaseExpiresAt": "2027-01-01T00:00:00Z",
        "checkInInterval": 6,
        "onlineGracePeriod": 168,
    }

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_resp
        state = await client.validate()

        assert state.is_valid is True
        assert state.tier == LicenseTier.ENTERPRISE
        assert state.is_community is False
        assert client.is_feature_enabled("semantic_cache") is True
        assert client.is_feature_enabled("complexity_routing") is True
        assert client.get_limit("max_backends") == 0  # Enterprise unlimited

@pytest.mark.asyncio
async def test_client_deactivate():
    client = LicenciaClient(
        url="http://mock-licencia",
        api_key="lic_live_test_api_key",
        license_key="LIC-1111-2222-3333-4444",
    )
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = MagicMock(status_code=200)
        success = await client.deactivate()
        assert success is True

@pytest.mark.asyncio
async def test_client_offline_lease_fallback():
    import os
    lease_path = os.path.join(tempfile.gettempdir(), "test_offline_lease.json")
    cached_payload = {
        "valid": True,
        "licenseId": "lic-offline-123",
        "entitlements": {
            "product": "llm-secure-gateway",
            "tier": "pro",
            "features": {"audit_logs": True, "phoenix": True},
            "limits": {"max_backends": 10, "max_keys": 50},
        },
        "leaseToken": "offline-token",
        "leaseExpiresAt": "2029-01-01T00:00:00Z",
        "checkInInterval": 6,
        "onlineGracePeriod": 168,
    }
    with open(lease_path, "w") as f:
        json.dump(cached_payload, f)

    try:
        client = LicenciaClient(
            url="http://offline-licencia-unreachable:9999",
            api_key="lic_live_offline",
            license_key="LIC-9999-8888-7777-6666",
            lease_file=lease_path,
        )
        # Network call fails, should fallback to cached lease
        state = await client.validate()
        assert state.is_valid is True
        assert state.tier == LicenseTier.PRO
        assert client.is_feature_enabled("phoenix") is True
        assert client.get_limit("max_backends") == 10
    finally:
        if os.path.exists(lease_path):
            os.remove(lease_path)

def test_singleton_get_licencia_client():
    c1 = get_licencia_client()
    c2 = get_licencia_client()
    assert c1 is c2
    assert isinstance(c1, LicenciaClient)

@pytest.mark.asyncio
async def test_client_deactivate_noop_when_community_mode():
    client = LicenciaClient(
        url="http://mock-licencia",
        api_key="lic_live_test_api_key",
        license_key="LIC-1111-2222-3333-4444",
    )
    client.state.is_community = True
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        success = await client.deactivate()
        assert success is True
        mock_post.assert_not_called()

@pytest.mark.asyncio
async def test_client_server_rejection_falls_back_to_community_without_cached_lease():
    lease_path = os.path.join(tempfile.gettempdir(), "test_rejection_lease.json")
    cached_payload = {
        "valid": True,
        "licenseId": "lic-cached-valid",
        "entitlements": {
            "product": "llm-secure-gateway",
            "tier": "enterprise",
            "features": {"semantic_cache": True},
            "limits": {"max_backends": 0},
        },
        "leaseToken": "cached-token",
        "leaseExpiresAt": "2029-01-01T00:00:00Z",
        "checkInInterval": 6,
        "onlineGracePeriod": 168,
    }
    with open(lease_path, "w") as f:
        json.dump(cached_payload, f)

    try:
        # 1. Test HTTP 401 rejection
        client_401 = LicenciaClient(
            url="http://mock-licencia",
            api_key="lic_invalid_api_key",
            license_key="LIC-REVOKED",
            lease_file=lease_path,
        )
        mock_resp_401 = MagicMock(status_code=401)
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp_401
            state = await client_401.validate()
            assert state.is_valid is True
            assert state.tier == LicenseTier.COMMUNITY
            assert state.is_community is True
            assert client_401.is_feature_enabled("semantic_cache") is False
            assert not os.path.exists(lease_path)

        # Re-create cached lease for valid: False test
        with open(lease_path, "w") as f:
            json.dump(cached_payload, f)

        # 2. Test 200 OK with valid: False rejection
        client_invalid = LicenciaClient(
            url="http://mock-licencia",
            api_key="lic_valid_api_key",
            license_key="LIC-REVOKED-2",
            lease_file=lease_path,
        )
        mock_resp_invalid = MagicMock()
        mock_resp_invalid.status_code = 200
        mock_resp_invalid.json.return_value = {
            "valid": False,
            "error": "License key revoked or suspended",
        }
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp_invalid
            state = await client_invalid.validate()
            assert state.is_valid is True
            assert state.tier == LicenseTier.COMMUNITY
            assert state.is_community is True
            assert client_invalid.is_feature_enabled("semantic_cache") is False
            assert not os.path.exists(lease_path)
    finally:
        if os.path.exists(lease_path):
            os.remove(lease_path)


@pytest.mark.asyncio
async def test_client_server_error_falls_back_to_offline_lease():
    lease_path = os.path.join(tempfile.gettempdir(), "test_500_lease.json")
    cached_payload = {
        "valid": True,
        "licenseId": "lic-cached-500",
        "entitlements": {
            "product": "llm-secure-gateway",
            "tier": "enterprise",
            "features": {"semantic_cache": True},
            "limits": {"max_backends": 0},
        },
        "leaseToken": "cached-token",
        "leaseExpiresAt": "2029-01-01T00:00:00Z",
        "checkInInterval": 6,
        "onlineGracePeriod": 168,
    }
    with open(lease_path, "w") as f:
        json.dump(cached_payload, f)

    try:
        client_500 = LicenciaClient(
            url="http://mock-licencia",
            api_key="lic_valid_api_key",
            license_key="LIC-500",
            lease_file=lease_path,
        )
        mock_resp_500 = MagicMock(status_code=500)
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp_500
            state = await client_500.validate()
            assert state.is_valid is True
            assert state.tier == LicenseTier.ENTERPRISE
            assert state.is_community is False
            assert client_500.is_feature_enabled("semantic_cache") is True
            # Lease file should still exist
            assert os.path.exists(lease_path)
    finally:
        if os.path.exists(lease_path):
            os.remove(lease_path)


@pytest.mark.asyncio
async def test_client_offline_lease_naive_datetime():
    lease_path = os.path.join(tempfile.gettempdir(), "test_naive_lease.json")
    cached_payload = {
        "valid": True,
        "licenseId": "lic-naive",
        "entitlements": {
            "product": "llm-secure-gateway",
            "tier": "pro",
            "features": {"audit_logs": True},
            "limits": {"max_backends": 5},
        },
        "leaseToken": "naive-token",
        "leaseExpiresAt": "2029-01-01T00:00:00",
        "checkInInterval": 6,
        "onlineGracePeriod": 168,
    }
    with open(lease_path, "w") as f:
        json.dump(cached_payload, f)

    try:
        client = LicenciaClient(
            url="http://offline-licencia:9999",
            api_key="lic_key",
            license_key="LIC-NAIVE",
            lease_file=lease_path,
        )
        state = await client.validate()
        assert state.is_valid is True
        assert state.tier == LicenseTier.PRO
        assert client.is_feature_enabled("audit_logs") is True
    finally:
        if os.path.exists(lease_path):
            os.remove(lease_path)


@pytest.mark.asyncio
async def test_client_expired_lease_falls_back_to_community():
    lease_path = os.path.join(tempfile.gettempdir(), "test_expired_lease.json")
    expired_payload = {
        "valid": True,
        "licenseId": "lic-expired",
        "entitlements": {
            "product": "llm-secure-gateway",
            "tier": "enterprise",
            "features": {"semantic_cache": True},
            "limits": {"max_backends": 0},
        },
        "leaseToken": "expired-token",
        "leaseExpiresAt": "2020-01-01T00:00:00Z",
        "checkInInterval": 6,
        "onlineGracePeriod": 24,
    }
    with open(lease_path, "w") as f:
        json.dump(expired_payload, f)

    try:
        client = LicenciaClient(
            url="http://unreachable-host:9999",
            api_key="lic_key",
            license_key="LIC-123",
            lease_file=lease_path,
        )
        state = await client.validate()
        assert state.is_valid is True
        assert state.tier == LicenseTier.COMMUNITY
        assert state.is_community is True
    finally:
        if os.path.exists(lease_path):
            os.remove(lease_path)



@pytest.mark.asyncio
async def test_upgrade_without_api_key_reports_misconfiguration_without_network():
    """A missing LICENCIA_API_KEY must fail fast with an explicit reason and must not
    contact the server; the failure must not be blamed on the licensing server."""
    client = LicenciaClient(url="http://mock-licencia", api_key="", license_key="",
                            lease_file=os.path.join(tempfile.gettempdir(), "test_no_api_key_lease.json"))
    with patch("llm_gateway.licensing.client.httpx.AsyncClient") as mock_http:
        upgraded, state = await client.upgrade("LIC-NEW-KEY")
        mock_http.assert_not_called()
    assert upgraded is False
    assert state.last_error and "LICENCIA_API_KEY" in state.last_error
    assert "was NOT contacted" in state.last_error


@pytest.mark.asyncio
async def test_community_state_exposes_real_hardware_fingerprint():
    """The Upgrade dialog prints state.hardware_id as the fingerprint to activate;
    it must be the real fingerprint even in Community mode, never 'localhost'."""
    from llm_gateway.licensing.fingerprint import generate_hardware_id
    client = LicenciaClient(url="http://mock-licencia", api_key="", license_key="")
    assert client.state.hardware_id == generate_hardware_id()
    state = await client.validate()
    assert state.hardware_id == generate_hardware_id()


@pytest.mark.asyncio
async def test_validate_rejection_reason_is_recorded():
    client = LicenciaClient(url="http://mock-licencia", api_key="lic_key",
                            license_key="LIC-123", lease_file=os.path.join(tempfile.gettempdir(), "test_reason_lease.json"))
    mock_resp = MagicMock()
    mock_resp.status_code = 403
    with patch("llm_gateway.licensing.client.httpx.AsyncClient") as mock_http:
        mock_http.return_value.__aenter__.return_value.post = AsyncMock(return_value=mock_resp)
        state = await client.validate(lease_fallback=False)
    assert state.is_community is True
    assert state.last_error and "403" in state.last_error and "mock-licencia" in state.last_error


def _valid_payload(check_in_interval: int = 6) -> dict:
    return {
        "valid": True,
        "licenseId": "lic-interval-1",
        "entitlements": {
            "product": "llm-secure-gateway",
            "tier": "enterprise",
            "features": {"semantic_cache": True},
            "limits": {"max_backends": 0},
        },
        "leaseToken": "token-interval-1",
        "leaseExpiresAt": "2029-01-01T00:00:00Z",
        "checkInInterval": check_in_interval,
        "onlineGracePeriod": 168,
    }


@pytest.mark.asyncio
async def test_successful_validation_stores_server_check_in_interval():
    """The checkInInterval from the server is exposed for the check-in loop to honour."""
    client = LicenciaClient(url="http://mock-licencia", api_key="lic_key",
                            license_key="LIC-123", lease_file=os.path.join(tempfile.gettempdir(), "test_interval_lease.json"))
    assert client.check_in_interval_hours is None

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = _valid_payload(check_in_interval=24)
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_resp
        state = await client.validate()

    assert state.is_valid is True
    assert client.check_in_interval_hours == 24
    if os.path.exists(os.path.join(tempfile.gettempdir(), "test_interval_lease.json")):
        os.remove(os.path.join(tempfile.gettempdir(), "test_interval_lease.json"))


@pytest.mark.asyncio
async def test_rate_limited_429_keeps_offline_lease():
    """429 is transient throttling, not a revocation: the cached lease must survive."""
    lease_path = os.path.join(tempfile.gettempdir(), "test_429_lease.json")
    with open(lease_path, "w") as f:
        json.dump(_valid_payload(), f)

    try:
        client = LicenciaClient(url="http://mock-licencia", api_key="lic_key",
                                license_key="LIC-429", lease_file=lease_path)
        mock_resp_429 = MagicMock(status_code=429)
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp_429
            state = await client.validate()

        # Lease file must NOT be removed on rate limiting
        assert os.path.exists(lease_path)
    finally:
        if os.path.exists(lease_path):
            os.remove(lease_path)


@pytest.mark.asyncio
async def test_validate_accepts_custom_owner_plan_slug():
    """Custom Licencia plan slugs like 'llm-secure-owner' must normalize cleanly
    instead of triggering a Pydantic ValidationError."""
    lease_path = os.path.join(tempfile.gettempdir(), "test_owner_slug_lease.json")
    try:
        client = LicenciaClient(
            url="http://mock-licencia",
            api_key="lic_key",
            license_key="LIC-NAQAQJG5-27NX26AA-QFTRKZ4Q-UEFQR7HN",
            lease_file=lease_path,
        )
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "valid": True,
            "licenseId": "lic-owner-1",
            "product": "llmgateway",
            "entitlements": {
                "product": "llmgateway",
                "tier": "llm-secure-owner",
                "features": {},
                "limits": {},
            },
            "leaseToken": "lea.token",
            "leaseExpiresAt": "2027-01-01T00:00:00Z",
        }
        with patch("llm_gateway.licensing.client.httpx.AsyncClient") as mock_http:
            mock_http.return_value.__aenter__.return_value.post = AsyncMock(return_value=mock_resp)
            state = await client.validate(lease_fallback=False)
        assert state.is_valid is True
        assert state.is_community is False
        assert state.tier == LicenseTier.ENTERPRISE
        assert client.is_feature_enabled("semantic_cache") is True
    finally:
        if os.path.exists(lease_path):
            os.remove(lease_path)


@pytest.mark.asyncio
async def test_4xx_denial_clears_stale_check_in_interval_and_lease():
    """After a 4xx denial the gateway is Community again: no lease, no server interval."""
    lease_path = os.path.join(tempfile.gettempdir(), "test_denial_interval_lease.json")
    client = LicenciaClient(url="http://mock-licencia", api_key="lic_key",
                            license_key="LIC-DENIED", lease_file=lease_path)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = _valid_payload(check_in_interval=24)
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_resp
        await client.validate()
    assert client.check_in_interval_hours == 24
    assert os.path.exists(lease_path)

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = MagicMock(status_code=401)
        state = await client.validate()

    assert state.is_community is True
    assert state.tier == LicenseTier.COMMUNITY
    assert not os.path.exists(lease_path)
    assert client.check_in_interval_hours is None


@pytest.mark.asyncio
async def test_upgrade_400_max_activations_preserves_exact_error_without_double_validate():
    """HTTP 400 MAX_ACTIVATIONS_REACHED must surface the real message and code,
    and upgrade() must not issue a redundant second validate() call on failure."""
    client = LicenciaClient(
        url="http://mock-licencia",
        api_key="lic_key",
        license_key="",
        lease_file=os.path.join(tempfile.gettempdir(), "test_max_act_lease.json"),
    )
    mock_resp = MagicMock()
    mock_resp.status_code = 400
    mock_resp.json.return_value = {
        "code": "MAX_ACTIVATIONS_REACHED",
        "message": "Max activations (1) reached. Please deactivate another machine or reactivate this license.",
    }
    with patch("llm_gateway.licensing.client.httpx.AsyncClient") as mock_http:
        post_mock = AsyncMock(return_value=mock_resp)
        mock_http.return_value.__aenter__.return_value.post = post_mock
        upgraded, state = await client.upgrade("LIC-NAQAQJG5-27NX26AA-QFTRKZ4Q-UEFQR7HN")
    assert upgraded is False
    assert post_mock.await_count == 1
    assert state.last_error_code == "MAX_ACTIVATIONS_REACHED"
    assert "Max activations (1) reached" in (state.last_error or "")
    assert "invalid key or bad/expired" not in (state.last_error or "")


@pytest.mark.asyncio
async def test_upgrade_replace_seat_calls_reactivate_endpoint():
    lease_path = os.path.join(tempfile.gettempdir(), "test_reactivate_lease.json")
    try:
        client = LicenciaClient(
            url="http://mock-licencia",
            api_key="lic_key",
            license_key="",
            lease_file=lease_path,
        )
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "valid": True,
            "entitlements": {"product": "llmgateway", "tier": "enterprise"},
            "leaseToken": "lea.tok",
            "leaseExpiresAt": "2027-01-01T00:00:00Z",
        }
        with patch("llm_gateway.licensing.client.httpx.AsyncClient") as mock_http:
            post_mock = AsyncMock(return_value=mock_resp)
            mock_http.return_value.__aenter__.return_value.post = post_mock
            upgraded, state = await client.upgrade(
                "LIC-NAQAQJG5-27NX26AA-QFTRKZ4Q-UEFQR7HN",
                replace_seat=True,
            )
        assert upgraded is True
        assert state.tier == LicenseTier.ENTERPRISE
        called_url = post_mock.call_args.args[0]
        assert called_url.endswith("/api/v1/licenses/reactivate")
    finally:
        if os.path.exists(lease_path):
            os.remove(lease_path)


def test_lease_file_default_lives_in_os_temp_dir(monkeypatch):
    """The default lease path must exist on Windows too.

    A hardcoded /tmp default resolves to `<cwd-drive>:\\tmp` on Windows, which normally
    does not exist: the offline lease (the only thing that keeps a gated gateway running
    when the licensing server is unreachable) would silently fail to persist.
    """
    monkeypatch.delenv("LICENCIA_LEASE_FILE", raising=False)
    client = LicenciaClient(url="http://mock-licencia", api_key="", license_key="")
    assert os.path.dirname(client.lease_file) == tempfile.gettempdir()
    assert client.lease_file.endswith("gateway_license_lease.json")
    assert os.path.isdir(os.path.dirname(client.lease_file))
