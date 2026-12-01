from enum import Enum
from typing import Optional, Dict, Any, List
from pydantic import BaseModel, ConfigDict, Field, field_validator


class LicenseTier(str, Enum):
    COMMUNITY = "community"
    PRO = "pro"
    ENTERPRISE = "enterprise"


def normalize_license_tier(raw: Any) -> LicenseTier:
    """Map arbitrary Licencia plan slugs (e.g. 'llm-secure-owner', 'enterprise-annual')
    into one of the gateway's recognized tiers without crashing validation."""
    if isinstance(raw, LicenseTier):
        return raw
    if raw is None:
        return LicenseTier.COMMUNITY
    slug = str(raw).strip().lower()
    if not slug or slug in ("community", "free", "starter", "hobby"):
        return LicenseTier.COMMUNITY
    if any(tok in slug for tok in ("enterprise", "owner", "unlimited", "internal", "business")):
        return LicenseTier.ENTERPRISE
    if "pro" in slug:
        return LicenseTier.PRO
    # Any other non-community paid plan slug validates at least as PRO while
    # relying on explicit features/limits maps for granular gating.
    return LicenseTier.PRO


class LicenciaValidateRequest(BaseModel):
    key: str
    hardwareId: str
    macAddress: Optional[str] = None
    deviceName: str
    os: str
    appVersion: str


class LicenciaEntitlements(BaseModel):
    model_config = ConfigDict(extra="ignore")

    product: str = "llm-secure-gateway"
    tier: LicenseTier = LicenseTier.COMMUNITY
    features: Dict[str, bool] = Field(default_factory=dict)
    limits: Dict[str, int] = Field(default_factory=dict)
    metered: Dict[str, int] = Field(default_factory=dict)
    softLimits: List[str] = Field(default_factory=list)

    @field_validator("tier", mode="before")
    @classmethod
    def _coerce_tier(cls, v: Any) -> LicenseTier:
        return normalize_license_tier(v)

    @field_validator("features", "limits", "metered", mode="before")
    @classmethod
    def _coerce_dict(cls, v: Any) -> dict:
        return v if isinstance(v, dict) else {}

    @field_validator("softLimits", mode="before")
    @classmethod
    def _coerce_list(cls, v: Any) -> list:
        return v if isinstance(v, list) else []


class LicenciaValidateResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    valid: bool
    licenseId: Optional[str] = None
    type: Optional[str] = "ONLINE"
    expiresAt: Optional[str] = None
    product: Optional[str] = "llm-secure-gateway"
    entitlements: LicenciaEntitlements = Field(default_factory=LicenciaEntitlements)
    leaseToken: Optional[str] = None
    leaseExpiresAt: Optional[str] = None
    checkInInterval: int = 6  # hours
    onlineGracePeriod: int = 168  # hours (7 days)
    error: Optional[str] = None

    @field_validator("entitlements", mode="before")
    @classmethod
    def _coerce_entitlements(cls, v: Any) -> Any:
        return {} if v is None else v


class LicenseState(BaseModel):
    tier: LicenseTier = LicenseTier.COMMUNITY
    is_valid: bool = True
    is_community: bool = True
    key_masked: str = "COMMUNITY-EDITION"
    hardware_id: str = "localhost"
    # Why the last validation/upgrade failed, for operators: distinguishes our own
    # misconfiguration (no creds, server never contacted) from a real server rejection.
    last_error: Optional[str] = None
    last_error_code: Optional[str] = None
    lease_expires_at: Optional[str] = None
    grace_expires_at: Optional[str] = None
    features: Dict[str, bool] = Field(default_factory=dict)
    limits: Dict[str, int] = Field(default_factory=dict)
    last_validated_at: Optional[str] = None
