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

from typing import Dict

from fastapi import HTTPException

from .client import get_licencia_client
from .models import LicenseTier

# Capability name -> description for error messages. Order is cosmetic.
GATED_FEATURES: Dict[str, str] = {
    "observability": "Observability & live metrics",
    "alert_center": "Alert center & notification providers",
    "integrations": "Export integrations",
    "registration": "Self-service registration",
    "invites": "Invite codes",
    "projects": "Projects",
}

# Defaults for tiers whose license blob does not mention the capability.
_PAID_DEFAULTS_ON = set(GATED_FEATURES)


def _tier_default(tier: LicenseTier, name: str) -> bool:
    if tier == LicenseTier.ENTERPRISE:
        return True
    if tier == LicenseTier.PRO:
        return name in _PAID_DEFAULTS_ON
    return False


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
