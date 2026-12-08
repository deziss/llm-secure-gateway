import os
import sys
import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from llm_gateway.licensing.models import LicenseState, LicenseTier
from llm_gateway.licensing.entitlements import (
    check_backend_quota,
    check_key_quota,
    check_project_quota,
    require_feature,
)

def test_backend_quota_enforcement():
    community_state = LicenseState(
        tier=LicenseTier.COMMUNITY,
        limits={"max_backends": 2},
    )
    # Allowed at 1 backend
    check_backend_quota(current_count=1, state=community_state)

    # Blocked at 2 backends
    with pytest.raises(HTTPException) as exc:
        check_backend_quota(current_count=2, state=community_state)
    assert exc.value.status_code == 402
    assert "upgrade your Licencia plan" in exc.value.detail

def test_key_quota_enforcement():
    community_state = LicenseState(
        tier=LicenseTier.COMMUNITY,
        limits={"max_keys": 5},
    )
    # Allowed at 4 keys
    check_key_quota(current_count=4, state=community_state)

    # Blocked at 5 keys
    with pytest.raises(HTTPException) as exc:
        check_key_quota(current_count=5, state=community_state)
    assert exc.value.status_code == 402

def test_enterprise_unlimited():
    enterprise_state = LicenseState(
        tier=LicenseTier.ENTERPRISE,
        limits={"max_backends": 0, "max_keys": 0},
    )
    # Unlimited allows any count
    check_backend_quota(current_count=100, state=enterprise_state)
    check_key_quota(current_count=5000, state=enterprise_state)

def test_require_feature_guard():
    pro_state = LicenseState(
        tier=LicenseTier.PRO,
        features={"audit_logs": True, "phoenix": True, "semantic_cache": False},
    )
    require_feature("audit_logs", state=pro_state)

    with pytest.raises(HTTPException) as exc:
        require_feature("semantic_cache", state=pro_state)
    assert exc.value.status_code == 403
    assert "semantic_cache" in exc.value.detail

    enterprise_state = LicenseState(tier=LicenseTier.ENTERPRISE)
    require_feature("semantic_cache", state=enterprise_state)


# --- LICENCIA_COMMUNITY_UNLIMITED (self-hosted quota override) --------------
# The flag is consulted only when the caller passes no explicit state (the
# real enforcement path); a license key being set disables the override so a
# paid/expired/revoked seat can never be widened by an env var.

def _set_env_state(monkeypatch, *, community=True, license_key="", flag="true"):
    from llm_gateway.licensing.client import get_licencia_client

    client = get_licencia_client()
    prev_state, prev_key = client.state, client.license_key
    client.state = (
        LicenseState() if community else
        LicenseState(tier=LicenseTier.PRO, is_valid=True, is_community=False,
                     limits={"max_backends": 5})
    )
    client.license_key = license_key
    monkeypatch.setenv("LICENCIA_COMMUNITY_UNLIMITED", flag)
    return prev_state, prev_key, client


def test_community_unlimited_flag_lifts_quotas(monkeypatch):
    prev_state, prev_key, client = _set_env_state(monkeypatch)
    try:
        check_backend_quota(current_count=99)   # was blocked at 2
        check_key_quota(current_count=99)       # was blocked at 5
    finally:
        client.state, client.license_key = prev_state, prev_key


def test_community_unlimited_flag_never_applies_with_license_key(monkeypatch):
    prev_state, prev_key, client = _set_env_state(
        monkeypatch, community=True, license_key="LIC-XXXX-SEAT-KEY"
    )
    try:
        with pytest.raises(HTTPException):
            check_backend_quota(current_count=2)
    finally:
        client.state, client.license_key = prev_state, prev_key


def test_community_unlimited_flag_never_applies_to_paid_tier(monkeypatch):
    prev_state, prev_key, client = _set_env_state(monkeypatch, community=False)
    try:
        with pytest.raises(HTTPException):
            check_backend_quota(current_count=5)
    finally:
        client.state, client.license_key = prev_state, prev_key


def test_project_quota_enforcement():
    community_state = LicenseState(tier=LicenseTier.COMMUNITY)
    check_project_quota(current_count=0, state=community_state)
    with pytest.raises(HTTPException) as exc:
        check_project_quota(current_count=1, state=community_state)
    assert exc.value.status_code == 402
    assert "Project limit reached (1 on community tier)" in exc.value.detail

    # Pro and Enterprise allow unlimited projects unless explicitly capped
    check_project_quota(current_count=50, state=LicenseState(tier=LicenseTier.PRO, is_community=False))
    check_project_quota(current_count=50, state=LicenseState(tier=LicenseTier.ENTERPRISE, is_community=False))

    # Explicit override caps
    capped = LicenseState(tier=LicenseTier.PRO, is_community=False, limits={"max_projects": 3})
    check_project_quota(current_count=2, state=capped)
    with pytest.raises(HTTPException) as exc2:
        check_project_quota(current_count=3, state=capped)
    assert exc2.value.status_code == 402


def test_community_unlimited_flag_off_blocks(monkeypatch):
    prev_state, prev_key, client = _set_env_state(monkeypatch, flag="false")
    try:
        with pytest.raises(HTTPException) as exc:
            check_backend_quota(current_count=2)
        assert exc.value.status_code == 402
    finally:
        client.state, client.license_key = prev_state, prev_key
