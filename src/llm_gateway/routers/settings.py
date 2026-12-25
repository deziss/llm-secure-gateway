import json
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

try:
    from sqlalchemy.ext.asyncio import AsyncSession
    from ..models import SystemSetting, _utcnow
    from ..database import get_session
except (ImportError, ModuleNotFoundError):
    AsyncSession = None  # type: ignore
    SystemSetting = None  # type: ignore
    _utcnow = None  # type: ignore
    def get_session():  # type: ignore
        pass

from .admin import require_admin
from ..licensing import gate
from ..licensing.client import get_licencia_client

router = APIRouter(prefix="/admin", tags=["admin-settings"])

class SettingUpdate(BaseModel):
    value: str

@router.get("/settings")
async def get_settings(
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin)
) -> list:
    from sqlmodel import select
    result = await session.execute(select(SystemSetting))
    settings = result.scalars().all()
    import os
    # Inject env-var defaults for settings not yet in DB
    _defaults = {
        "REQUIRE_INVITE": os.getenv("REQUIRE_INVITE", "false"),
        "ENABLE_AUDIT_DB": os.getenv("ENABLE_AUDIT_DB", "false"),
        "KEY_EXPIRY_DAYS": os.getenv("KEY_EXPIRY_DAYS", "0"),
        "WEBHOOK_URL": os.getenv("WEBHOOK_URL", ""),
        "ENABLE_FAST_PATH_OPTIMIZATIONS": os.getenv("ENABLE_FAST_PATH_OPTIMIZATIONS", "false"),
        "ENABLE_PROTOCOL_TRANSLATION": os.getenv("ENABLE_PROTOCOL_TRANSLATION", "false"),
        "ENABLE_THINKING_NORMALIZATION": os.getenv("ENABLE_THINKING_NORMALIZATION", "false"),
        "ENABLE_SPEND_TRACKING": os.getenv("ENABLE_SPEND_TRACKING", "true"),
        "ENABLE_BUDGET_ENFORCEMENT": os.getenv("ENABLE_BUDGET_ENFORCEMENT", "true"),
        "ENABLE_EXACT_CACHE": os.getenv("ENABLE_EXACT_CACHE", "false"),
        "ENABLE_SEMANTIC_CACHE": os.getenv("ENABLE_SEMANTIC_CACHE", "false"),
        "SEMANTIC_CACHE_THRESHOLD": os.getenv("SEMANTIC_CACHE_THRESHOLD", "0.85"),
        "CACHE_TTL_SECONDS": os.getenv("CACHE_TTL_SECONDS", "3600"),
        "CACHE_SCOPE": os.getenv("CACHE_SCOPE", "project"),
        "VLLM_CACHE_SALT": os.getenv("VLLM_CACHE_SALT", "false"),
        # Routing strategy (proxy_helpers.get_target_backend); prefix_aware tuning.
        "ROUTING_STRATEGY": os.getenv("ROUTING_STRATEGY", ""),
        "PREFIX_AFFINITY_TTL_S": os.getenv("PREFIX_AFFINITY_TTL_S", "600"),
        "PREFIX_AFFINITY_MAX_KV_PCT": os.getenv("PREFIX_AFFINITY_MAX_KV_PCT", "90"),
        "ENABLE_PII_MASKING": os.getenv("ENABLE_PII_MASKING", "false"),
        "ENABLE_GUARDRAILS": os.getenv("ENABLE_GUARDRAILS", "false"),
        "GUARDRAIL_SENSITIVITY": os.getenv("GUARDRAIL_SENSITIVITY", "medium"),
        "GUARDRAIL_PACKS": os.getenv("GUARDRAIL_PACKS", ""),
        "GUARDRAIL_OUTPUT_ENABLED": os.getenv("GUARDRAIL_OUTPUT_ENABLED", ""),
        "GUARDRAIL_OUTPUT_ACTION": os.getenv("GUARDRAIL_OUTPUT_ACTION", "block"),
        "GUARDRAIL_OUTPUT_PII_MASKING": os.getenv("GUARDRAIL_OUTPUT_PII_MASKING", ""),
        "PII_MASK_CATEGORIES": os.getenv("PII_MASK_CATEGORIES", ""),
        "PII_PATTERNS": os.getenv("PII_PATTERNS", ""),
        "PROMPT_VALIDATION_ENABLED": os.getenv("PROMPT_VALIDATION_ENABLED", "false"),
        "PROMPT_VALIDATION_THRESHOLD": os.getenv("PROMPT_VALIDATION_THRESHOLD", "0.60"),
        "PROMPT_VALIDATION_ACTION": os.getenv("PROMPT_VALIDATION_ACTION", "flag"),
        "PROMPT_VALIDATION_MODE": os.getenv("PROMPT_VALIDATION_MODE", "denylist"),
        # Oversized-request recovery (services/context_recovery.py). The
        # reverse-proxy-facing middleware can only read env, so enabling here
        # takes effect for router-side compression; set the env var too if nginx
        # must stop rejecting the body first (docs/REQUEST_SIZE_LIMITS.md).
        "CONTEXT_RECOVERY_ENABLED": os.getenv("CONTEXT_RECOVERY_ENABLED", "false"),
        "CONTEXT_RECOVERY_MODEL": os.getenv("CONTEXT_RECOVERY_MODEL", ""),
        "CONTEXT_RECOVERY_MAX_CHUNKS": os.getenv("CONTEXT_RECOVERY_MAX_CHUNKS", "12"),
        "CONTEXT_RECOVERY_SUMMARY_TOKENS": os.getenv("CONTEXT_RECOVERY_SUMMARY_TOKENS", "512"),
        # Middle trim when the upstream says the prompt is too long (services/context_window).
        "CONTEXT_TRIM_ENABLED": os.getenv("CONTEXT_TRIM_ENABLED", "false"),
        # Gateway-wide rate-limit defaults, used by a key or project whose own
        # limit is unset (services/limits_service.py). 0 = unlimited.
        "DEFAULT_RATE_LIMIT_RPM": os.getenv("DEFAULT_RATE_LIMIT_RPM", "60"),
        "DEFAULT_RATE_LIMIT_TPM": os.getenv("DEFAULT_RATE_LIMIT_TPM", "0"),
        "DEFAULT_MAX_CONCURRENCY": os.getenv("DEFAULT_MAX_CONCURRENCY", "0"),
        # Public contact & support details shown on /guides?tab=support.
        "SUPPORT_CONTACT_NAME": os.getenv("SUPPORT_CONTACT_NAME", ""),
        "SUPPORT_EMAIL": os.getenv("SUPPORT_EMAIL", ""),
        "SUPPORT_URL": os.getenv("SUPPORT_URL", ""),
        "SUPPORT_DOCS_URL": os.getenv("SUPPORT_DOCS_URL", ""),
        "SUPPORT_NOTES": os.getenv("SUPPORT_NOTES", ""),
    }
    existing_keys = {s.key for s in settings}
    for key, default in _defaults.items():
        if key not in existing_keys:
            settings.append(SystemSetting(key=key, value=default))
    return settings

ROUTING_STRATEGIES = frozenset({
    "", "least_busy", "least-busy", "queue_aware", "queue-aware", "random", "weighted_random",
    "gpu_aware", "gpu-aware", "infra_aware", "infra-aware", "cost_aware", "cost-aware",
    "prefix_aware", "prefix-aware",
})


def _validate_limits_setting(key: str, value: str) -> None:
    """Global rate-limit defaults: a non-negative integer inside each knob's range."""
    from ..services.limits_service import GLOBAL_DEFAULTS

    if key not in GLOBAL_DEFAULTS:
        return
    _default, lo, hi = GLOBAL_DEFAULTS[key]
    try:
        num = int((value or "").strip())
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{key} must be a whole number of requests, tokens or slots")
    if not (lo <= num <= hi):
        raise HTTPException(status_code=422, detail=f"{key} must be between {lo} and {hi} (0 = unlimited)")


def _validate_routing_setting(key: str, value: str) -> None:
    v = (value or "").strip()
    if key == "ROUTING_STRATEGY" and v.lower() not in ROUTING_STRATEGIES:
        raise HTTPException(
            status_code=422,
            detail="ROUTING_STRATEGY must be empty, least_busy, weighted_random, gpu_aware, cost_aware or prefix_aware")
    if key in ("PREFIX_AFFINITY_TTL_S", "PREFIX_AFFINITY_MAX_KV_PCT"):
        lo, hi = (10, 86400) if key == "PREFIX_AFFINITY_TTL_S" else (1, 100)
        try:
            num = int(v) if key == "PREFIX_AFFINITY_TTL_S" else float(v)
        except ValueError:
            num = None
        if num is None or not (lo <= num <= hi):
            raise HTTPException(status_code=422, detail=f"{key} must be a number from {lo} to {hi}")


_BRIDGE_MODE_KEYS = frozenset({"VISION_BRIDGE_MODE", "STT_BRIDGE_MODE", "TTS_BRIDGE_MODE"})
_BRIDGE_BOOL_KEYS = frozenset({"VISION_BRIDGE_ENABLED", "STT_BRIDGE_ENABLED", "TTS_BRIDGE_ENABLED"})
_SUPPORT_URL_KEYS = frozenset({"SUPPORT_URL", "SUPPORT_DOCS_URL"})
_SUPPORT_TEXT_LIMITS = {
    "SUPPORT_CONTACT_NAME": 128,
    "SUPPORT_EMAIL": 256,
    "SUPPORT_URL": 512,
    "SUPPORT_DOCS_URL": 512,
    "SUPPORT_NOTES": 500,
}


def _validate_support_setting(key: str, value: str) -> None:
    max_len = _SUPPORT_TEXT_LIMITS.get(key)
    if max_len is None:
        return
    v = (value or "").strip()
    if len(v) > max_len:
        raise HTTPException(status_code=422, detail=f"{key} must be at most {max_len} characters")
    if not v:
        return
    if key in _SUPPORT_URL_KEYS and not (v.startswith("https://") or v.startswith("http://") or v.startswith("/")):
        raise HTTPException(
            status_code=422,
            detail=f"{key} must start with https://, http://, or /",
        )
    if key == "SUPPORT_EMAIL" and ("@" not in v or " " in v):
        raise HTTPException(status_code=422, detail="SUPPORT_EMAIL must be a valid email address")


@router.get("/settings/guardrail-packs")
async def get_guardrail_packs(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict:
    """List bundled guardrail packs and the currently enabled pack IDs."""
    from ..services.guardrails_service import enabled_guardrail_packs, list_guardrail_packs

    return {
        "packs": list_guardrail_packs(),
        "enabled": await enabled_guardrail_packs(session),
    }


@router.patch("/settings/{key}")
async def update_setting(
    key: str, 
    update: SettingUpdate, 
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin)
) -> SystemSetting:
    from sqlmodel import select
    from ..services import client_profiles as _cp

    if key == _cp.SETTING_KEY:
        try:
            _cp.validate(json.loads(update.value or "{}"), partial=True)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=f"{key}: {exc}") from exc
    if key in _BRIDGE_MODE_KEYS and (update.value or "") not in ("text_only", "always"):
        raise HTTPException(status_code=422, detail=f"{key} must be 'text_only' or 'always'")
    if key == "CACHE_SCOPE" and (update.value or "") not in ("project", "key", "shared"):
        raise HTTPException(status_code=422, detail="CACHE_SCOPE must be 'project', 'key' or 'shared'")
    if key == "VLLM_CACHE_SALT" and (update.value or "").lower() not in ("true", "false"):
        raise HTTPException(status_code=422, detail="VLLM_CACHE_SALT must be 'true' or 'false'")
    _validate_routing_setting(key, update.value)
    _validate_limits_setting(key, update.value)
    _validate_support_setting(key, update.value)
    if key in _BRIDGE_BOOL_KEYS and (update.value or "").lower() not in ("true", "false"):
        raise HTTPException(status_code=422, detail=f"{key} must be 'true' or 'false'")
    result = await session.execute(select(SystemSetting).where(SystemSetting.key == key))
    setting = result.scalar_one_or_none()
    if not setting:
        setting = SystemSetting(key=key, value=update.value)
        session.add(setting)
    else:
        setting.value = update.value
        setting.updated_at = _utcnow()
        session.add(setting)
    from sqlalchemy.exc import IntegrityError

    try:
        await session.commit()
        await session.refresh(setting)
    except IntegrityError:
        await session.rollback()
        retry = await session.execute(select(SystemSetting).where(SystemSetting.key == key))
        setting = retry.scalar_one_or_none()
        if setting is None:
            raise
        setting.value = update.value
        setting.updated_at = _utcnow()
        session.add(setting)
        await session.commit()
        await session.refresh(setting)
    # Other replicas hold their own copies of these caches; tell them too.
    from .. import cache_bus
    from ..services.config_service import _settings_cache

    _settings_cache.invalidate(key)
    cache_bus.publish_invalidation("config.settings", key)
    if key == "SCOPE_RULES":
        from ..policy import _rules_cache

        _rules_cache.clear()
        cache_bus.publish_invalidation("policy.rules", None)
    return setting

@router.post("/cache/purge")
async def purge_response_cache(session: AsyncSession = Depends(get_session), user=Depends(require_admin)):
    """Delete every cached response (Redis, DB, and each replica's memory)."""
    from ..services.cache_service import purge

    counts = await purge(session)
    from ..audit import get_audit_logger
    get_audit_logger().log("response_cache_purged", getattr(user, "email", None), "response-cache",
                           "info", counts)
    return {"purged": counts}


@router.get("/license/status")
async def get_license_status(user = Depends(require_admin)):
    client = get_licencia_client()
    payload = client.state.model_dump()
    # Extra display fields on top of the backward-compatible LicenseState dump:
    # the raw blob encodes unlimited as 0 and its legacy `features` map is not
    # what the gateway actually gates, so the UI needs the resolved values.
    payload["effective_limits"] = gate.effective_limits(client.state)
    try:
        payload["capabilities"] = gate.capabilities()
    except Exception:
        # Same contract as routers/ui.py: licensing problems cost the lock states only.
        payload["capabilities"] = {}
    payload["capability_labels"] = dict(gate.GATED_FEATURES)
    return payload

@router.post("/license/refresh")
async def refresh_license(user = Depends(require_admin)):
    client = get_licencia_client()
    state = await client.validate()
    return state.model_dump()

class LicenseUpgrade(BaseModel):
    license_key: str
    replace_seat: bool = False

@router.post("/license/upgrade")
async def upgrade_license(
    update: LicenseUpgrade,
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin),
):
    """Validate a new (upgraded) license key online and adopt it, persisting the key
    in SystemSettings so the seat survives restarts without redeploying env vars."""
    client = get_licencia_client()
    upgraded, state = await client.upgrade(update.license_key, replace_seat=update.replace_seat)
    if not upgraded:
        reason = getattr(state, "last_error", None)
        error_code = getattr(state, "last_error_code", None)
        if reason:
            detail = reason
        else:
            detail = (
                "Could not validate the new license key. Verify the key, ensure the "
                "licensing server is reachable, and confirm this gateway's hardware "
                "fingerprint is activated against that plan."
            )
        raise HTTPException(
            status_code=400,
            detail=detail,
            headers={"X-License-Error-Code": error_code} if error_code else None,
        )
    # Persist the accepted key; start_licensing() applies it on next boot.
    new_key = update.license_key.strip()
    try:
        from sqlmodel import select
        result = await session.execute(
            select(SystemSetting).where(SystemSetting.key == "LICENCIA_LICENSE_KEY")
        )
        setting = result.scalar_one_or_none()
        if not setting:
            setting = SystemSetting(key="LICENCIA_LICENSE_KEY", value=new_key)
        else:
            setting.value = new_key
            setting.updated_at = _utcnow()
        session.add(setting)
        await session.commit()
    except Exception:
        # Upgrade is already live in-memory; persistence failure must not undo it.
        await session.rollback()
    return state.model_dump()

@router.post("/license/deactivate")
async def deactivate_license_seat(
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin),
):
    client = get_licencia_client()
    success = await client.deactivate()
    # Drop any admin-activated key so Community mode persists across restarts.
    try:
        from sqlmodel import select
        result = await session.execute(
            select(SystemSetting).where(SystemSetting.key == "LICENCIA_LICENSE_KEY")
        )
        setting = result.scalar_one_or_none()
        if setting:
            await session.delete(setting)
            await session.commit()
    except Exception:
        await session.rollback()
    return {"success": success}

