"""Licencia licensing integration package for LLM Secure Gateway."""

from .fingerprint import generate_hardware_id, is_localhost_bypass
from .models import (
    LicenseTier,
    LicenciaValidateRequest,
    LicenciaValidateResponse,
    LicenciaEntitlements,
    LicenseState,
)
from .client import LicenciaClient, get_licencia_client
from .entitlements import (
    check_backend_quota,
    check_gpu_host_quota,
    check_key_quota,
    gpu_host_limit,
    require_feature,
)
from .gate import (
    GATED_FEATURES,
    capability,
    capabilities,
    effective_limits,
    obs_mode,
    require_any_gate,
    require_gate,
)
from .manager import start_licensing, stop_licensing, licencia_checkin_loop

__all__ = [
    "generate_hardware_id",
    "is_localhost_bypass",
    "LicenseTier",
    "LicenciaValidateRequest",
    "LicenciaValidateResponse",
    "LicenciaEntitlements",
    "LicenseState",
    "LicenciaClient",
    "get_licencia_client",
    "check_backend_quota",
    "check_key_quota",
    "check_gpu_host_quota",
    "gpu_host_limit",
    "require_feature",
    "GATED_FEATURES",
    "capability",
    "capabilities",
    "effective_limits",
    "require_gate",
    "require_any_gate",
    "obs_mode",
    "start_licensing",
    "stop_licensing",
    "licencia_checkin_loop",
]
