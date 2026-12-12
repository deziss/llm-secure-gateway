import os

from fastapi import HTTPException
from typing import Optional
from .models import LicenseState, LicenseTier
from .client import get_licencia_client


def _community_quota_unlimited() -> bool:
    """True when LICENCIA_COMMUNITY_UNLIMITED lifts seat quotas on a *never-licensed* box.

    Self-hosted escape hatch for community-edition deployments only: the flag
    applies when no license key was ever configured (pure community edition).
    It never applies while a license key is set — a paid, downgraded, expired or
    revoked state stays fully enforced, including fallbacks to community after
    server rejection. Feature gating (gate.py) is untouched by this flag.
    """
    try:
        enabled = os.getenv("LICENCIA_COMMUNITY_UNLIMITED", "false").lower() in ("1", "true", "yes")
        if not enabled:
            return False
        client = get_licencia_client()
        return bool(client.state.is_community) and not client.license_key
    except Exception:
        return False


def check_backend_quota(current_count: int, state: Optional[LicenseState] = None) -> None:
    """Enforce max_backends quota based on active Licencia tier."""
    if state is None and _community_quota_unlimited():
        return
    client_state = state or get_licencia_client().state
    if client_state.tier == LicenseTier.ENTERPRISE:
        return
    max_backends = client_state.limits.get("max_backends", 2)
    if max_backends > 0 and current_count >= max_backends:
        raise HTTPException(
            status_code=402,
            detail=f"Backend limit reached ({max_backends} on {client_state.tier.value} tier). Please upgrade your Licencia plan for additional backends.",
        )

def check_key_quota(current_count: int, state: Optional[LicenseState] = None) -> None:
    """Enforce max_keys quota based on active Licencia tier."""
    if state is None and _community_quota_unlimited():
        return
    client_state = state or get_licencia_client().state
    if client_state.tier == LicenseTier.ENTERPRISE:
        return
    max_keys = client_state.limits.get("max_keys", 5)
    if max_keys > 0 and current_count >= max_keys:
        raise HTTPException(
            status_code=402,
            detail=f"API key limit reached ({max_keys} on {client_state.tier.value} tier). Please upgrade your Licencia plan for additional keys.",
        )

def resolve_max_projects(state: LicenseState) -> Optional[int]:
    """Resolve effective max_projects limit (None = unlimited).

    Resolution: Enterprise -> None; Pro -> unlimited (None) unless explicitly capped;
    Community -> 1 unless overridden by ``features.max_projects`` or ``limits.max_projects``.
    0 or negative means unlimited.
    """
    if state.tier == LicenseTier.ENTERPRISE:
        return None
    features = state.features if isinstance(state.features, dict) else {}
    limits = state.limits if isinstance(state.limits, dict) else {}
    raw_feat = features.get("max_projects")
    if raw_feat is not None and not isinstance(raw_feat, bool):
        try:
            v = int(raw_feat)
            return v if v > 0 else None
        except (TypeError, ValueError):
            pass
    if "max_projects" in limits:
        raw_lim = limits["max_projects"]
        if raw_lim is not None and not isinstance(raw_lim, bool):
            try:
                v = int(raw_lim)
                return v if v > 0 else None
            except (TypeError, ValueError):
                return None
    if state.tier == LicenseTier.PRO:
        return None
    return 1


def check_project_quota(current_count: int, state: Optional[LicenseState] = None) -> None:
    """Enforce max_projects quota based on active Licencia tier (1 on Community by default)."""
    if state is None and _community_quota_unlimited():
        return
    client_state = state or get_licencia_client().state
    max_projects = resolve_max_projects(client_state)
    if max_projects is not None and current_count >= max_projects:
        raise HTTPException(
            status_code=402,
            detail=(
                f"Project limit reached ({max_projects} on {client_state.tier.value} tier). "
                "Upgrade from Settings › License."
            ),
        )


def resolve_max_gpu_hosts(state: LicenseState) -> Optional[int]:
    """Resolve the effective max_gpu_hosts limit (None = unlimited).

    Same shape as ``resolve_max_projects``: Enterprise -> None; an explicit
    ``features.max_gpu_hosts`` / ``limits.max_gpu_hosts`` wins (0 or negative = unlimited);
    otherwise Pro -> unlimited and Community -> 1 (the live boards cover one GPU host).
    """
    if state.tier == LicenseTier.ENTERPRISE:
        return None
    features = state.features if isinstance(state.features, dict) else {}
    limits = state.limits if isinstance(state.limits, dict) else {}
    raw_feat = features.get("max_gpu_hosts")
    if raw_feat is not None and not isinstance(raw_feat, bool):
        try:
            v = int(raw_feat)
            return v if v > 0 else None
        except (TypeError, ValueError):
            pass
    if "max_gpu_hosts" in limits:
        raw_lim = limits["max_gpu_hosts"]
        if raw_lim is not None and not isinstance(raw_lim, bool):
            try:
                v = int(raw_lim)
                return v if v > 0 else None
            except (TypeError, ValueError):
                return None
    if state.tier == LicenseTier.PRO:
        return None
    return 1


def gpu_host_limit(state: Optional[LicenseState] = None) -> Optional[int]:
    """GPU host quota in force right now (None = unlimited), honouring the community escape hatch."""
    if state is None and _community_quota_unlimited():
        return None
    return resolve_max_gpu_hosts(state or get_licencia_client().state)


def check_gpu_host_quota(current_count: int, state: Optional[LicenseState] = None) -> None:
    """Enforce max_gpu_hosts (1 on Community by default); 402 when adding another would exceed it."""
    limit = gpu_host_limit(state)
    if limit is not None and current_count >= limit:
        tier = (state or get_licencia_client().state).tier.value
        raise HTTPException(
            status_code=402,
            detail=(
                f"GPU host limit reached ({limit} on {tier} tier). "
                "Upgrade from Settings › License to monitor more hosts."
            ),
        )


def require_feature(feature_name: str, state: Optional[LicenseState] = None) -> None:
    """Enforce feature entitlement based on active Licencia tier."""
    client_state = state or get_licencia_client().state
    if client_state.tier == LicenseTier.ENTERPRISE:
        return
    if not client_state.features.get(feature_name, False):
        raise HTTPException(
            status_code=403,
            detail=f"Feature '{feature_name}' is not enabled on your {client_state.tier.value} plan. Please upgrade your Licencia license.",
        )
