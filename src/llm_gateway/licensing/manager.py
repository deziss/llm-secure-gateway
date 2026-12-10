import asyncio
import logging
import os
from typing import Optional
from .client import get_licencia_client
from .fingerprint import generate_hardware_id, set_persisted_hardware_id

logger = logging.getLogger(__name__)


async def _ensure_persisted_hardware_id() -> None:
    """Load or persist a stable hardware ID in SystemSettings so container rebuilds
    do not burn new seats on maxActivations=1 licenses."""
    if os.getenv("LICENCIA_HARDWARE_ID", "").strip():
        return
    try:
        from sqlmodel import select
        from ..database import get_session_context
        from ..models import SystemSetting
        async with get_session_context() as session:
            result = await session.execute(
                select(SystemSetting).where(SystemSetting.key == "LICENCIA_HARDWARE_ID")
            )
            setting = result.scalar_one_or_none()
            if setting and setting.value.strip():
                hw_id = setting.value.strip()
                set_persisted_hardware_id(hw_id)
                client = get_licencia_client()
                client.state.hardware_id = hw_id
                logger.info("Loaded persisted Licencia hardware fingerprint")
                return
            hw_id = generate_hardware_id()
            session.add(SystemSetting(key="LICENCIA_HARDWARE_ID", value=hw_id))
            try:
                await session.commit()
            except Exception:
                # Another replica persisted its ID first (key is the PK):
                # adopt that one, so every replica presents a single seat.
                await session.rollback()
                result = await session.execute(
                    select(SystemSetting).where(SystemSetting.key == "LICENCIA_HARDWARE_ID")
                )
                setting = result.scalar_one_or_none()
                if setting is None or not setting.value.strip():
                    raise
                hw_id = setting.value.strip()
            set_persisted_hardware_id(hw_id)
            client = get_licencia_client()
            client.state.hardware_id = hw_id
            logger.info("Persisted new Licencia hardware fingerprint")
    except Exception as exc:
        logger.debug("Could not load/persist Licencia hardware fingerprint: %s", exc)


async def _apply_stored_license_key() -> None:
    """Apply an admin-activated license key from SystemSettings, overriding env config.

    The upgrade flow (Settings > License & Subscription > Upgrade plan) persists the
    accepted key to the database so upgrades survive restarts.
    """
    client = get_licencia_client()
    try:
        from sqlmodel import select
        from ..database import get_session_context
        from ..models import SystemSetting
        async with get_session_context() as session:
            result = await session.execute(
                select(SystemSetting).where(SystemSetting.key == "LICENCIA_LICENSE_KEY")
            )
            setting = result.scalar_one_or_none()
        if setting and setting.value.strip():
            client.license_key = setting.value.strip()
            logger.info("Applied admin-activated Licencia key from system settings")
    except Exception as exc:
        # DB may be unavailable or the table not yet migrated; env config still applies.
        logger.debug("No stored Licencia key applied at startup: %s", exc)


async def start_licensing() -> None:
    """Validate license on gateway startup."""
    client = get_licencia_client()
    await _ensure_persisted_hardware_id()
    await _apply_stored_license_key()
    try:
        state = await client.validate()
        logger.info(
            "Licencia initialized (tier: %s, valid: %s, community: %s)",
            state.tier.value,
            state.is_valid,
            state.is_community,
        )
    except Exception as exc:
        logger.warning("Licencia initial validation error: %s", exc)

async def stop_licensing() -> None:
    """Deactivate license seat on gateway shutdown (single-replica deployments only).

    All replicas share one hardware ID, i.e. one seat. Releasing it when one
    replica stops (a rolling restart) would deactivate the others, so with
    GATEWAY_REPLICAS > 1 the seat is kept; release it from Settings > License.
    """
    try:
        replicas = int(os.getenv("GATEWAY_REPLICAS", "1").strip() or "1")
    except ValueError:
        replicas = 1
    if replicas > 1:
        logger.info("Licencia seat kept on shutdown (GATEWAY_REPLICAS=%d share it)", replicas)
        return
    client = get_licencia_client()
    try:
        await client.deactivate()
        logger.info("Licencia seat released on shutdown")
    except Exception as exc:
        logger.debug("Licencia shutdown deactivation error: %s", exc)

async def licencia_checkin_loop(interval_hours: Optional[int] = 6) -> None:
    """Periodic background task refreshing lease every check_in_interval hours.

    The server-provided ``checkInInterval`` from the latest successful validation
    wins over the startup default, so a licence configured for e.g. 24h check-ins
    is honoured without a gateway restart.
    """
    client = get_licencia_client()

    def _current_hours() -> int:
        return int(client.check_in_interval_hours or interval_hours or 6)

    logger.info("Starting Licencia check-in loop (interval: %dh)", _current_hours())
    while True:
        try:
            await asyncio.sleep(max(60, _current_hours() * 3600))
            logger.info("Executing periodic Licencia check-in...")
            before = _current_hours()
            await client.validate()
            after = _current_hours()
            if after != before:
                logger.info("Licencia check-in interval updated to %dh by server", after)
        except asyncio.CancelledError:
            logger.info("Licencia check-in loop cancelled")
            break
        except Exception as exc:
            logger.warning("Periodic Licencia check-in failed: %s", exc)
