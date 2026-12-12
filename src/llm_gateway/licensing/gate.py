"""License gating primitives.

Maps Licencia entitlements to the feature areas the gateway gates:

  observability  Observability module (live/GPU/agent pages + /admin/observability API,
                 poller). The Prometheus pull endpoint /metrics is *never* gated.
  alert_center   Alert rules, incidents and notification providers (/admin/alerts,
                 /admin/notifications).
  integrations   Export integrations catalog (Phoenix, Langfuse, OTLP, ...). Prometheus
                 stays available regardless: it is env-configured pull scraping.
  registration   Self-service account registration (/auth/register).
  invites        Invite-code management (Settings > Access, /admin/invites writes).
  projects       Projects (owners) management (/admin/projects, /admin/owners).

Resolution order for each capability:
  1. enterprise tier  -> always enabled;
  2. explicit ``features`` entry in the license entitlements blob -> that boolean;
  3. paid tier (pro)  -> enabled by default;
  4. community        -> disabled.

This means an operator can provision any combination per-customer through the
Licencia entitlements blob without a gateway release, while sensible tier
defaults keep a plain pro key fully working out of the box.
"""

from typing import Any, Dict, Optional

from fastapi import HTTPException

from .client import get_licencia_client
from .models import LicenseState, LicenseTier

# Capability name -> description for error messages. Order is cosmetic.
GATED_FEATURES: Dict[str, str] = {
    "observability": "Observability & live metrics",
    "alert_center": "Alert center & notification providers",
    "integrations": "Export integrations",
    "registration": "Self-service registration",
    "invites": "Invite codes",
    "projects": "Projects",
    "observability_live": "Live model & GPU boards",
    "sso": "Single sign-on (OIDC)",
}

# Defaults for tiers whose license blob does not mention the capability.
_PAID_DEFAULTS_ON = set(GATED_FEATURES)


def _tier_default(tier: LicenseTier, name: str) -> bool:
    if tier == LicenseTier.ENTERPRISE:
        return True
    if tier == LicenseTier.PRO:
        return name in _PAID_DEFAULTS_ON
    # Community includes project management (capped at 1 project via entitlements)
    # and the live (no-history) observability boards.
    return name in ("projects", "observability_live")


def capability(name: str) -> bool:
    """True when the currently active license enables the named gated feature."""
    try:
        state = get_licencia_client().state
    except Exception:
        # Licensing layer must never take the gateway down; treat as community.
        return False
    if name not in GATED_FEATURES:
        # Unknown gate names fail closed (a typo must not open a gate).
        return False
    if state.tier == LicenseTier.ENTERPRISE:
        return True
    if name in state.features:
        return bool(state.features[name])
    return _tier_default(state.tier, name)


def capabilities() -> Dict[str, bool]:
    """Snapshot of every gated capability, for template context and the UI bootstrap."""
    return {name: capability(name) for name in GATED_FEATURES}


def _limit_or_none(raw: Any) -> Optional[int]:
    """Resolve one raw license limit: ``None`` means unlimited.

    The Licencia blob encodes unlimited as ``0`` (see ``LicenciaClient.get_limit``)
    and enterprise plans return 0 for every axis; negative or non-numeric values
    are treated the same way, so the UI can never be handed a literal ``0`` to
    print as "0 max".
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def effective_limits(state: LicenseState) -> Dict[str, Optional[int]]:
    """Display-ready quota map for the admin UI: ``None`` means unlimited.

    Pure function on a ``LicenseState`` so it is unit-testable without the
    licensing singleton. Community defaults (2 backends / 5 keys / 1 project) stay
    numbers; enterprise is unlimited on every axis.
    """
    from .entitlements import resolve_max_projects

    if state.tier == LicenseTier.ENTERPRISE:
        return {"max_backends": None, "max_keys": None, "max_projects": None}
    # Absent keys must mirror entitlements.check_*_quota, which caps at these
    # tier defaults — the display may never promise more than enforcement grants.
    limits = state.limits if isinstance(state.limits, dict) else {}
    return {
        "max_backends": _limit_or_none(limits.get("max_backends", 2)),
        "max_keys": _limit_or_none(limits.get("max_keys", 5)),
        "max_projects": resolve_max_projects(state),
    }


def require_gate(name: str):
    """FastAPI dependency factory: 403 unless the license enables ``name``."""

    async def _dep() -> None:
        if not capability(name):
            label = GATED_FEATURES.get(name, name)
            tier = get_licencia_client().state.tier.value
            raise HTTPException(
                status_code=403,
                detail=(
                    f"{label} requires a Licencia license upgrade on this gateway "
                    f"(current plan: {tier}). Activate a key or upgrade from "
                    "Settings > License & Subscription."
                ),
            )

    return _dep
