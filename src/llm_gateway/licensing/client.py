import json
import logging
import os
import platform
import tempfile
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple

import httpx
from pydantic import ValidationError

try:
    from ..config import (
        LICENCIA_URL,
        LICENCIA_API_KEY,
        LICENCIA_LICENSE_KEY,
        LICENCIA_LEASE_FILE,
    )
except ImportError:
    LICENCIA_URL = os.getenv("LICENCIA_URL", "https://licencia.deziss.com")
    LICENCIA_API_KEY = os.getenv("LICENCIA_API_KEY", "")
    LICENCIA_LICENSE_KEY = os.getenv("LICENCIA_LICENSE_KEY", "")
    LICENCIA_LEASE_FILE = os.getenv(
        "LICENCIA_LEASE_FILE",
        os.path.join(tempfile.gettempdir(), "gateway_license_lease.json"),
    )

try:
    from ..observability import VERSION
except ImportError:
    VERSION = "0.19.0"

from .fingerprint import generate_hardware_id
from .models import (
    LicenseState,
    LicenseTier,
    LicenciaValidateRequest,
    LicenciaValidateResponse,
    normalize_license_tier,
)

logger = logging.getLogger(__name__)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_error_detail(res: httpx.Response) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Extract structured (code, message, reason) from a Licencia HTTP error response."""
    try:
        payload = res.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        code = payload.get("code") if isinstance(payload.get("code"), str) else None
        msg = payload.get("message")
        if isinstance(msg, list):
            msg = "; ".join(str(m) for m in msg)
        elif not isinstance(msg, str):
            err_val = payload.get("error")
            msg = err_val if isinstance(err_val, str) and err_val != code else None
        reason = payload.get("reason") if isinstance(payload.get("reason"), str) else None
        return code, msg, reason
    return None, None, None


class LicenciaClient:
    """Async client managing validation, lease caching, and entitlement queries for Licencia."""

    def __init__(
        self,
        url: Optional[str] = None,
        api_key: Optional[str] = None,
        license_key: Optional[str] = None,
        lease_file: Optional[str] = None,
    ):
        base_url = url or LICENCIA_URL or "https://licencia.deziss.com"
        self.url = base_url.rstrip("/")
        self.api_key = api_key if api_key is not None else LICENCIA_API_KEY
        self.license_key = license_key if license_key is not None else LICENCIA_LICENSE_KEY
        self.lease_file = (lease_file or LICENCIA_LEASE_FILE
                           or os.path.join(tempfile.gettempdir(), "gateway_license_lease.json"))
        if self.license_key and self.api_key:
            self.state = LicenseState(is_community=False, hardware_id=generate_hardware_id())
        else:
            self.state = LicenseState(is_community=True, hardware_id=generate_hardware_id())
        # Hours between check-ins as last reported by the licensing server
        # (Licencia default 24h when the response omits it). The manager loop
        # re-reads this after every validation so server-side changes apply live.
        self.check_in_interval_hours: Optional[int] = None

    def _mask_key(self, key: str) -> str:
        if not key or len(key) < 12:
            return "COMMUNITY-EDITION"
        return f"{key[:8]}...{key[-4:]}"

    def _apply_community_defaults(self, reason: str = "", error_code: Optional[str] = None) -> LicenseState:
        # Show the *real* fingerprint even in Community mode: the Upgrade dialog prints
        # this value as "Hardware fingerprint for activation", and a placeholder there
        # sends operators to activate the wrong seat against the licensing server.
        self.state = LicenseState(
            tier=LicenseTier.COMMUNITY,
            is_valid=True,
            is_community=True,
            key_masked="COMMUNITY-EDITION",
            hardware_id=generate_hardware_id(),
            last_error=reason or None,
            last_error_code=error_code or None,
            features={
                "basic_routing": True,
                "token_rate_limits": True,
                "audit_logs": True,
                "semantic_cache": False,
                "complexity_routing": False,
                "live_traces": False,
            },
            limits={"max_backends": 2, "max_keys": 5},
            last_validated_at=_utcnow_iso(),
        )
        return self.state

    def _build_active_state(self, data: dict, validated: LicenciaValidateResponse, hw_id: str) -> LicenseState:
        tier_val = normalize_license_tier(validated.entitlements.tier)
        grace_expires_at = None
        if validated.leaseExpiresAt:
            try:
                exp_dt = datetime.fromisoformat(validated.leaseExpiresAt.replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                grace_dt = exp_dt + timedelta(hours=validated.onlineGracePeriod or 168)
                grace_expires_at = grace_dt.isoformat()
            except Exception:
                pass

        return LicenseState(
            tier=tier_val,
            is_valid=True,
            is_community=False,
            key_masked=self._mask_key(self.license_key),
            hardware_id=hw_id,
            lease_expires_at=validated.leaseExpiresAt,
            grace_expires_at=grace_expires_at,
            features=validated.entitlements.features,
            limits=validated.entitlements.limits,
            last_validated_at=_utcnow_iso(),
        )

    async def validate(self, lease_fallback: bool = True, reactivate: bool = False) -> LicenseState:
        """Validate license with Licencia server, falling back to local cached lease only on network errors.

        Pass ``lease_fallback=False`` when validating a *new* key (upgrade flow): a cached
        lease for the old key must never make an unverified key look valid.
        Pass ``reactivate=True`` to transfer/replace an existing seat via ``/licenses/reactivate``.
        """
        if not self.license_key or not self.api_key:
            missing = ", ".join(n for n, v in (("LICENCIA_API_KEY", self.api_key), ("license key", self.license_key)) if not v)
            reason = (
                f"Licensing is not configured on this gateway: {missing} is not set, so the "
                f"licensing server at {self.url} was never contacted."
            )
            logger.warning("%s Running in Community mode.", reason)
            return self._apply_community_defaults(reason)

        hw_id = generate_hardware_id()
        req_payload = LicenciaValidateRequest(
            key=self.license_key,
            hardwareId=hw_id,
            deviceName=platform.node(),
            os=platform.system().lower(),
            appVersion=VERSION,
        )

        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
        }
        endpoint = "reactivate" if reactivate else "validate"

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(
                    f"{self.url}/api/v1/licenses/{endpoint}",
                    json=req_payload.model_dump(),
                    headers=headers,
                )
        except (httpx.HTTPError, OSError) as exc:
            logger.warning("Licencia API unreachable (%s), attempting offline lease load", exc)
            cached = self._load_lease_cache() if lease_fallback else None
            if cached:
                return cached
            return self._apply_community_defaults(
                f"Could not reach the licensing server at {self.url} ({type(exc).__name__}). "
                "Check LICENCIA_URL, network/DNS from this container, and the provider's status."
            )
        except Exception as exc:
            logger.warning("Unexpected error contacting Licencia API (%s): %s", type(exc).__name__, exc)
            cached = self._load_lease_cache() if lease_fallback else None
            if cached:
                return cached
            return self._apply_community_defaults(
                f"Could not contact the licensing server at {self.url} ({type(exc).__name__})."
            )

        if res.status_code == 200:
            try:
                data = res.json()
                validated = LicenciaValidateResponse(**data)
            except (ValueError, ValidationError, TypeError) as exc:
                logger.error("Invalid license payload from %s: %s", self.url, exc)
                self._remove_lease_file()
                self.check_in_interval_hours = None
                return self._apply_community_defaults(
                    f"Licensing server {self.url} returned an unexpected response payload ({type(exc).__name__})."
                )

            if validated.valid:
                self.state = self._build_active_state(data, validated, hw_id)
                self.check_in_interval_hours = max(1, int(validated.checkInInterval or 6))
                self._save_lease_cache(data)
                logger.info("Licencia validated successfully. Tier: %s", self.state.tier.value)
                return self.state
            else:
                logger.warning("Licencia rejected key: valid=False")
                self._remove_lease_file()
                self.check_in_interval_hours = None
                return self._apply_community_defaults(
                    f"Licensing server {self.url} rejected this key (valid=false). "
                    "Check the key, its seat activation, and the hardware fingerprint on the provider side."
                )
        elif res.status_code == 429:
            # Rate limiting is transient, not a revocation: keep the lease
            # and ride it out like a server-side error.
            logger.warning("Licencia rate limited (429), attempting offline lease fallback")
            cached = self._load_lease_cache() if lease_fallback else None
            if cached:
                return cached
            return self._apply_community_defaults(
                f"Licensing server {self.url} rate limited the request (HTTP 429)."
            )
        elif 400 <= res.status_code < 500:
            err_code, err_msg, err_reason = _extract_error_detail(res)
            logger.warning(
                "Licencia rejected key with status %d (code=%s, msg=%s)",
                res.status_code,
                err_code,
                err_msg,
            )
            self._remove_lease_file()
            self.check_in_interval_hours = None
            if err_code == "MAX_ACTIVATIONS_REACHED":
                detail = (
                    f"Licensing server {self.url} refused activation (HTTP {res.status_code}: {err_msg}). "
                    f"Current hardware fingerprint: {hw_id}. "
                    "Deactivate the stale seat in Licencia or replace the existing seat."
                )
            elif err_msg:
                code_tag = f" [{err_code}]" if err_code else ""
                reason_tag = f" ({err_reason})" if err_reason else ""
                detail = f"Licensing server {self.url} refused the request (HTTP {res.status_code}{code_tag}: {err_msg}{reason_tag})."
            else:
                detail = (
                    f"Licensing server {self.url} refused the request with HTTP {res.status_code} "
                    "(invalid key or bad/expired API credentials)."
                )
            return self._apply_community_defaults(detail, error_code=err_code)
        elif res.status_code >= 500:
            logger.warning("Licencia server error %d, attempting offline lease fallback", res.status_code)
            cached = self._load_lease_cache() if lease_fallback else None
            if cached:
                return cached
            return self._apply_community_defaults(
                f"Licensing server {self.url} returned HTTP {res.status_code} (server-side error)."
            )
        else:
            logger.warning("Licencia returned unexpected status %d", res.status_code)
            return self._apply_community_defaults(
                f"Licensing server {self.url} returned unexpected HTTP {res.status_code}."
            )

    async def upgrade(self, new_key: str, replace_seat: bool = False) -> tuple:
        """Validate a new/upgrade license key strictly online and adopt it on success.

        On failure (invalid key, rejected seat, unreachable server) the previously
        configured key and its live tier are preserved without making a redundant
        duplicate request to Licencia. Returns ``(upgraded: bool, state: LicenseState)``.
        """
        new_key = (new_key or "").strip()
        if not new_key:
            return False, self.state
        if not self.api_key:
            reason = (
                "No LICENCIA_API_KEY is configured on this gateway, so the key could not be "
                f"checked against the licensing server at {self.url}. Set LICENCIA_API_KEY "
                "(and LICENCIA_URL if it differs from the default), then retry. The license "
                "was NOT contacted, so this is a gateway configuration issue, not a server rejection."
            )
            logger.warning("%s", reason)
            return False, self.state.model_copy(update={
                "last_error": reason,
                "hardware_id": generate_hardware_id(),
            })
        previous_key = self.license_key
        previous_state = self.state.model_copy(deep=True)
        was_licensed = previous_state.is_valid and not previous_state.is_community

        self.license_key = new_key
        state = await self.validate(lease_fallback=False, reactivate=replace_seat)
        if state.is_valid and not state.is_community:
            logger.info("License upgraded successfully. New tier: %s", state.tier.value)
            return True, state

        # Restore prior key & active license state on failure without overwriting
        # the failed upgrade's actionable last_error / last_error_code.
        self.license_key = previous_key
        if was_licensed:
            self.state = previous_state
            return False, previous_state.model_copy(update={
                "last_error": state.last_error,
                "last_error_code": state.last_error_code,
            })
        return False, state

    async def deactivate(self) -> bool:
        """Gracefully release license seat on shutdown."""
        if not self.license_key or not self.api_key or self.state.is_community:
            return True
        try:
            hw_id = generate_hardware_id()
            headers = {"Content-Type": "application/json", "x-api-key": self.api_key}
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.post(
                    f"{self.url}/api/v1/licenses/deactivate",
                    json={"key": self.license_key, "hardwareId": hw_id},
                    headers=headers,
                )
                return res.status_code in (200, 204)
        except Exception as exc:
            logger.debug("Licencia deactivation error: %s", exc)
            return False

    def is_feature_enabled(self, feature_name: str) -> bool:
        if self.state.tier == LicenseTier.ENTERPRISE:
            return True
        return bool(self.state.features.get(feature_name, False))

    def get_limit(self, limit_name: str, default: int = 0) -> int:
        """Get tier limit (0 means unlimited)."""
        if self.state.tier == LicenseTier.ENTERPRISE:
            return 0
        return self.state.limits.get(limit_name, default)

    def _remove_lease_file(self) -> None:
        if os.path.exists(self.lease_file):
            try:
                os.remove(self.lease_file)
            except OSError as exc:
                logger.debug("Failed to remove lease file %s: %s", self.lease_file, exc)

    def _save_lease_cache(self, data: dict) -> None:
        try:
            parent = os.path.dirname(self.lease_file)
            if parent and not os.path.exists(parent):
                os.makedirs(parent, exist_ok=True)
            with open(self.lease_file, "w") as f:
                json.dump(data, f)
        except Exception as exc:
            logger.debug("Failed to write lease cache: %s", exc)

    def _load_lease_cache(self) -> Optional[LicenseState]:
        if not os.path.exists(self.lease_file):
            return None
        try:
            with open(self.lease_file, "r") as f:
                data = json.load(f)
            validated = LicenciaValidateResponse(**data)
            if validated.valid and validated.leaseExpiresAt:
                exp = datetime.fromisoformat(validated.leaseExpiresAt.replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                grace = timedelta(hours=validated.onlineGracePeriod or 168)
                now = datetime.now(timezone.utc)
                if now <= (exp + grace):
                    tier_val = (
                        validated.entitlements.tier
                        if isinstance(validated.entitlements.tier, LicenseTier)
                        else LicenseTier(str(validated.entitlements.tier).lower())
                    )
                    self.state = LicenseState(
                        tier=tier_val,
                        is_valid=True,
                        is_community=False,
                        key_masked=self._mask_key(self.license_key),
                        hardware_id=generate_hardware_id(),
                        lease_expires_at=validated.leaseExpiresAt,
                        grace_expires_at=(exp + grace).isoformat(),
                        features=validated.entitlements.features,
                        limits=validated.entitlements.limits,
                        last_validated_at=_utcnow_iso(),
                    )
                    logger.info("Loaded active offline lease (valid through grace period)")
                    return self.state
        except Exception as exc:
            logger.debug("Failed reading lease cache: %s", exc)
        return None


_client_instance: Optional[LicenciaClient] = None


def get_licencia_client() -> LicenciaClient:
    global _client_instance
    if _client_instance is None:
        _client_instance = LicenciaClient()
    return _client_instance
