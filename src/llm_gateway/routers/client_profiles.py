"""Admin API for per-client-agent output profiles (Settings > Routing, Projects)."""

from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import cache_bus
from ..database import get_session
from ..services import client_profiles as cp
from ..licensing.gate import require_gate
from .admin import require_admin, require_manager

router = APIRouter(prefix="/admin", tags=["client-profiles"])


class ProfilesIn(BaseModel):
    profiles: Optional[dict] = None


async def _global_set(session: AsyncSession) -> dict:
    from ..services.config_service import get_config_service

    raw = await get_config_service().get_setting(session, cp.SETTING_KEY, "")
    return cp.parse_setting(raw)


def _effective_all(global_set: dict, project_set: Optional[dict] = None) -> dict:
    return {a: cp.effective(a, global_set, project_set) for a in cp.AGENT_IDS}


@router.get("/client-profiles")
async def get_client_profiles(session: AsyncSession = Depends(get_session),
                              user=Depends(require_manager)) -> dict:
    g = await _global_set(session)
    return {"clients": cp.catalog(), "thinking_modes": list(cp.THINKING_MODES),
            "concise_instruction": cp.CONCISE_INSTRUCTION, "profiles": _effective_all(g)}


@router.put("/client-profiles")
async def put_client_profiles(body: ProfilesIn, session: AsyncSession = Depends(get_session),
                              user=Depends(require_admin)) -> dict:
    from sqlmodel import select

    from ..models import SystemSetting, _utcnow
    from ..services.config_service import _settings_cache

    try:
        cleaned = cp.validate(body.profiles or {}, partial=False)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    value = json.dumps(cleaned, sort_keys=True)
    row = (await session.execute(select(SystemSetting).where(SystemSetting.key == cp.SETTING_KEY))).scalar_one_or_none()
    if row is None:
        session.add(SystemSetting(key=cp.SETTING_KEY, value=value))
    else:
        row.value = value
        row.updated_at = _utcnow()
        session.add(row)
    await session.commit()
    _settings_cache.invalidate(cp.SETTING_KEY)
    cache_bus.publish_invalidation("config.settings", cp.SETTING_KEY)
    return {"profiles": _effective_all(cleaned)}


@router.get("/projects/{owner_id}/client-profiles")
async def get_project_client_profiles(owner_id: str, session: AsyncSession = Depends(get_session),
                                      user=Depends(require_manager)) -> dict:
    from ..models import Owner, PolicyProfile

    if await session.get(Owner, owner_id) is None:
        raise HTTPException(status_code=404, detail=f"Project '{owner_id}' not found")
    pp = await session.get(PolicyProfile, owner_id)
    overrides = (pp.client_profiles if pp is not None else None) or {}
    g = await _global_set(session)
    try:
        project_set = cp.validate(overrides, partial=True)
    except ValueError:
        project_set = {}
    return {"overrides": project_set, "global": _effective_all(g),
            "effective": _effective_all(g, project_set)}


@router.put("/projects/{owner_id}/client-profiles", dependencies=[Depends(require_gate("projects"))])
async def put_project_client_profiles(owner_id: str, body: ProfilesIn,
                                      session: AsyncSession = Depends(get_session),
                                      user=Depends(require_admin)) -> dict:
    from ..models import Owner, PolicyProfile, _utcnow
    from ..services.policy_profiles import invalidate_profile_cache

    if await session.get(Owner, owner_id) is None:
        raise HTTPException(status_code=404, detail=f"Project '{owner_id}' not found")
    try:
        cleaned = cp.validate(body.profiles or {}, partial=True)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    pp = await session.get(PolicyProfile, owner_id)
    if pp is None:
        pp = PolicyProfile(owner_id=owner_id, client_profiles=cleaned or None)
        session.add(pp)
    else:
        pp.client_profiles = cleaned or None
        pp.updated_at = _utcnow()
        session.add(pp)
    await session.commit()
    invalidate_profile_cache(owner_id)
    g = await _global_set(session)
    return {"overrides": cleaned, "effective": _effective_all(g, cleaned)}
