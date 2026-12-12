"""License quota for MCP servers: Community 2, Pro and Enterprise unlimited.

Same resolution shape as ``licensing.entitlements.resolve_max_gpu_hosts``: an
explicit ``features.max_mcp_servers`` / ``limits.max_mcp_servers`` from the
license wins (0 or negative = unlimited). After a downgrade nothing is
deleted; only the oldest N enabled servers stay active (see
``registry.active_server_ids``).

Lives in the MCP package rather than ``licensing/`` on purpose; it reuses the
licensing helpers without editing them.
"""

from __future__ import annotations

from typing import Optional

from fastapi import HTTPException

from ..licensing.client import get_licencia_client
from ..licensing.entitlements import _community_quota_unlimited
from ..licensing.models import LicenseState, LicenseTier

COMMUNITY_MAX_MCP_SERVERS = 2


def _as_limit(raw) -> tuple[bool, Optional[int]]:
    """(parsed, limit) for a license value; non-positive means unlimited."""
    if raw is None or isinstance(raw, bool):
        return False, None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return False, None
    return True, (v if v > 0 else None)


def resolve_max_mcp_servers(state: LicenseState) -> Optional[int]:
    """Effective max_mcp_servers (None = unlimited)."""
    if state.tier == LicenseTier.ENTERPRISE:
        return None
    features = state.features if isinstance(state.features, dict) else {}
    limits = state.limits if isinstance(state.limits, dict) else {}
    ok, v = _as_limit(features.get("max_mcp_servers"))
    if ok:
        return v
    if "max_mcp_servers" in limits:
        ok, v = _as_limit(limits["max_mcp_servers"])
        return v if ok else None
    if state.tier == LicenseTier.PRO:
        return None
    return COMMUNITY_MAX_MCP_SERVERS


def mcp_server_limit(state: Optional[LicenseState] = None) -> Optional[int]:
    """Quota in force right now (None = unlimited), honouring LICENCIA_COMMUNITY_UNLIMITED."""
    if state is None and _community_quota_unlimited():
        return None
    return resolve_max_mcp_servers(state or get_licencia_client().state)


def check_mcp_server_quota(current_count: int, state: Optional[LicenseState] = None) -> None:
    """402 when registering another server would exceed the quota."""
    limit = mcp_server_limit(state)
    if limit is not None and current_count >= limit:
        tier = (state or get_licencia_client().state).tier.value
        raise HTTPException(
            status_code=402,
            detail=(
                f"MCP server limit reached ({limit} on {tier} tier). "
                "Upgrade from Settings › License to register more MCP servers."
            ),
        )
