"""Admin API and shared proxy admission helpers for predictive GPU-aware throttling."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_session
from ..models import Owner, _utcnow
from ..proxy_helpers import (
    backend_type_name,
    build_backend_auth_headers,
    get_backend_avg_latency,
    get_backend_in_flight,
)
from ..services.backpressure_service import throttle_headers
from ..services.gpu_forecaster import get_gpu_forecaster
from ..services.throttle_service import (
    THROTTLE_SETTING_KEYS,
    get_throttle_controller,
    load_throttle_config,
    resolve_throttle_config,
    validate_throttle_config,
)
from .admin import require_admin, require_manager
from .context import _allowed_owner_ids, _audit, _ensure_owner_access, _is_admin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/throttle", tags=["throttle"])


class ThrottleSettingsIn(BaseModel):
    config: dict[str, Any]


class ThrottleOverrideIn(BaseModel):
    config: Optional[dict[str, Any]] = None


def _serialize_setting_value(val: Any) -> str:
    if isinstance(val, bool):
        return str(val).lower()
    if isinstance(val, (list, dict)):
        return json.dumps(val)
    return str(val)


def _build_status_targets(
    controller_snap: dict[str, Any],
    forecasts_snap: dict[str, Any],
) -> tuple[list[dict[str, Any]], int, int, Optional[float]]:
    inflight_map: dict[str, int] = controller_snap.get("inflight") or {}
    limiters_map: dict[str, dict[str, Any]] = controller_snap.get("limiters") or {}
    queue_depths: dict[str, int] = (controller_snap.get("queue") or {}).get("by_backend") or {}
    pressure_map: dict[str, float] = controller_snap.get("last_pressure") or {}
    reasons_map: dict[str, str] = controller_snap.get("last_reasons") or {}
    servers_fc: dict[str, Any] = forecasts_snap.get("servers") or {}
    gpus_fc: dict[str, Any] = forecasts_snap.get("gpus") or {}

    keys = sorted(set(inflight_map) | set(limiters_map) | set(queue_depths) | set(pressure_map))
    targets: list[dict[str, Any]] = []
    total_inflight = 0
    total_queued = 0
    peak_pressure: Optional[float] = None

    for raw_key in keys:
        backend_name, sep, model_name = raw_key.partition("::")
        if not sep:
            continue
        inflight = int(inflight_map.get(raw_key, 0) or 0)
        queued = int(queue_depths.get(raw_key, 0) or 0)
        lim = limiters_map.get(raw_key) or {}
        pressure = float(pressure_map.get(raw_key, 0.0) or 0.0)
        reason = reasons_map.get(raw_key) or None
        total_inflight += inflight
        total_queued += queued
        peak_pressure = pressure if peak_pressure is None else max(peak_pressure, pressure)

        srv_fc = servers_fc.get(backend_name) or {}
        mdl_fc = (srv_fc.get("models") or {}).get(model_name) or srv_fc
        cur_m = mdl_fc.get("current") or {}
        fc_m = mdl_fc.get("forecast_30s") or {}

        gpu_host = srv_fc.get("gpu_host")
        gpu_indices = srv_fc.get("gpu_indices") or []
        vram_cur = util_cur = temp_cur = vram_fc = util_fc = temp_fc = None
        if gpu_host:
            matched = [
                g
                for g in gpus_fc.values()
                if g.get("host") == gpu_host and (not gpu_indices or g.get("index") in gpu_indices)
            ]
            if matched:
                def _max_field(section: str, field: str) -> Optional[float]:
                    vals = [
                        float(g[section][field])
                        for g in matched
                        if isinstance(g.get(section), dict) and g[section].get(field) is not None
                    ]
                    return max(vals) if vals else None

                vram_cur = _max_field("current", "mem_pct")
                util_cur = _max_field("current", "util_pct")
                temp_cur = _max_field("current", "temp_c")
                vram_fc = _max_field("forecast_30s", "mem_pct")
                util_fc = _max_field("forecast_30s", "util_pct")
                temp_fc = _max_field("forecast_30s", "temp_c")

        adaptive_limit = int(lim.get("current_limit") or lim.get("limit") or 0)
        targets.append(
            {
                "backend": backend_name,
                "model": model_name,
                "adaptive_limit": adaptive_limit,
                "inflight": inflight,
                "queued": queued,
                "pressure_score": pressure,
                "kv_cache_pct": cur_m.get("kv_cache_pct"),
                "vram_pct": vram_cur,
                "util_pct": util_cur,
                "temp_c": temp_cur,
                "queue_depth": cur_m.get("waiting"),
                "throttled": queued > 0 or pressure >= 0.8,
                "reason": reason,
                "forecast": {
                    "horizon_s": 30,
                    "pressure_score": pressure,
                    "kv_cache_pct": fc_m.get("kv_cache_pct"),
                    "vram_pct": vram_fc,
                    "util_pct": util_fc,
                    "temp_c": temp_fc,
                    "queue_depth": fc_m.get("waiting"),
                },
            }
        )

    return targets, total_inflight, total_queued, peak_pressure


@router.get("/status")
async def get_throttle_status(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return current throttle mode, controller state, and live GPU pressure forecasts."""
    from ..services.config_service import get_config_service

    cfg = await load_throttle_config(get_config_service(), session)
    controller_snap = get_throttle_controller().status_snapshot()
    forecasts_snap = get_gpu_forecaster().forecasts_snapshot()
    targets, total_inflight, total_queued, overall_pressure = _build_status_targets(
        controller_snap, forecasts_snap
    )
    return {
        "mode": cfg.mode,
        "controller": controller_snap,
        "forecasts": forecasts_snap,
        "targets": targets,
        "total_inflight": total_inflight,
        "total_queued": total_queued,
        "overall_pressure": overall_pressure,
        "updated_at": forecasts_snap.get("updated_at"),
    }


@router.get("/forecasts")
async def get_throttle_forecasts(
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return live GPU pressure forecasts from the forecaster."""
    return get_gpu_forecaster().forecasts_snapshot()


@router.get("/settings")
async def get_throttle_settings(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return global resolved throttle configuration."""
    from ..services.config_service import get_config_service

    resolved = await resolve_throttle_config(get_config_service(), session)
    g = resolved.get("global") or {}
    return {**resolved, "mode": g.get("mode", "off"), "config": g}


@router.put("/settings")
async def put_throttle_settings(
    body: ThrottleSettingsIn,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict[str, Any]:
    """Validate and persist global THROTTLE_* SystemSetting overrides."""
    from sqlmodel import select as sqlmodel_select

    from .. import cache_bus
    from ..models import SystemSetting
    from ..services.config_service import _settings_cache, get_config_service

    try:
        cleaned = validate_throttle_config(body.config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    updates: dict[str, str] = {}
    for field_name, val in (cleaned or {}).items():
        setting_key = THROTTLE_SETTING_KEYS.get(field_name)
        if setting_key:
            updates[setting_key] = _serialize_setting_value(val)

    for key, val in updates.items():
        row = (
            await session.execute(sqlmodel_select(SystemSetting).where(SystemSetting.key == key))
        ).scalar_one_or_none()
        if row is None:
            session.add(SystemSetting(key=key, value=val))
        else:
            row.value = val
            row.updated_at = _utcnow()
            session.add(row)

    if updates:
        await session.commit()
        for key in updates:
            _settings_cache.invalidate(key)
            cache_bus.publish_invalidation("config.settings", key)
        _audit(
            user,
            "throttle_settings_updated",
            "throttle_settings",
            changed_keys=sorted(updates.keys()),
        )

    resolved = await resolve_throttle_config(get_config_service(), session)
    g = resolved.get("global") or {}
    return {**resolved, "mode": g.get("mode", "off"), "config": g}


@router.get("/projects/{owner_id}/config")
async def get_project_throttle_config(
    owner_id: str,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return effective resolved throttle config for a project/owner."""
    from ..services.config_service import get_config_service

    owner = (await session.execute(select(Owner).where(Owner.id == owner_id))).scalars().first()
    if owner is None:
        raise HTTPException(status_code=404, detail="Owner not found")
    await _ensure_owner_access(session, user, owner_id)

    resolved = await resolve_throttle_config(get_config_service(), session, owner_id=owner_id)
    return {
        **resolved,
        "owner_id": owner.id,
        "project_name": owner.name,
    }


@router.put("/projects/{owner_id}/config")
async def put_project_throttle_config(
    owner_id: str,
    body: ThrottleOverrideIn,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Set or clear a project/owner throttle config override."""
    from ..services.config_service import get_config_service

    owner = (await session.execute(select(Owner).where(Owner.id == owner_id))).scalars().first()
    if owner is None:
        raise HTTPException(status_code=404, detail="Owner not found")
    await _ensure_owner_access(session, user, owner_id)

    try:
        cleaned = validate_throttle_config(body.config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    owner_id_val = owner.id
    project_name = owner.name
    owner.throttle_config = cleaned
    owner.updated_at = _utcnow()
    session.add(owner)
    await session.commit()
    from ..services.throttle_service import invalidate_project_override

    invalidate_project_override(owner_id_val)

    _audit(
        user,
        "throttle_project_config_updated",
        f"throttle_project:{owner_id_val}",
        owner_id=owner_id_val,
        cleared=cleaned is None,
        override_keys=sorted(cleaned.keys()) if isinstance(cleaned, dict) else [],
    )

    resolved = await resolve_throttle_config(get_config_service(), session, owner_id=owner_id_val)
    return {
        **resolved,
        "owner_id": owner_id_val,
        "project_name": project_name,
    }


# ---------------------------------------------------------------------------
# Shared fail-open admission & fallback helpers for proxy.py / v2_proxy.py
# ---------------------------------------------------------------------------

_HEALTHY_STATUSES = frozenset({None, "ok", "unsupported", "disabled", "unknown"})


@dataclass
class ThrottleGateResult:
    backend: Any
    model: str
    body: Any
    headers: dict[str, Any]
    response_headers: dict[str, str] = field(default_factory=dict)
    ticket: Any = None
    fallback_action: Optional[str] = None


async def release_throttle_ticket(ticket: Any) -> None:
    """Idempotently release an acquired ThrottleTicket without raising."""
    if ticket is None:
        return
    try:
        ticket.release()
    except Exception:
        logger.debug("throttle ticket release failed", exc_info=True)


def record_throttle_completion(
    backend_name: str,
    model: str,
    *,
    ttft_ms: Optional[float] = None,
    itl_ms: Optional[float] = None,
    success: bool = True,
) -> None:
    """Safely report request completion back to the throttle controller."""
    try:
        get_throttle_controller().record_completion(
            backend_name,
            model,
            ttft_ms=ttft_ms,
            itl_ms=itl_ms,
            success=success,
        )
    except Exception:
        logger.debug("throttle record_completion failed", exc_info=True)


async def _load_owner_permissions(session: AsyncSession, owner_id: str) -> dict[str, list[list[str]]]:
    """Map backend_name -> list of allowed_models lists for an owner."""
    from ..models import OwnerPermission

    res = await session.execute(
        select(OwnerPermission).where(OwnerPermission.owner_id == owner_id)
    )
    perms: dict[str, list[list[str]]] = {}
    for p in res.scalars().all():
        perms.setdefault(p.backend_name, []).append(list(p.allowed_models or []))
    return perms


def _perm_allows(
    perms: Optional[dict[str, list[list[str]]]],
    backend_name: str,
    model: Optional[str],
) -> bool:
    if perms is None:
        return True
    model_lists = perms.get(backend_name)
    if not model_lists:
        return False
    if not model:
        return True
    return any(("*" in ms) or (model in ms) for ms in model_lists)


def _backend_hosts_model(backend: Any, model: str) -> bool:
    models = getattr(backend, "models", None) or []
    return ("*" in models) or (model in models)


def _extract_target(target: Any) -> tuple[Optional[str], Optional[str]]:
    if isinstance(target, dict):
        bname = target.get("backend_name") or target.get("backend") or target.get("server")
        tmodel = target.get("model") or target.get("model_name")
        return (str(bname) if bname else None), (str(tmodel) if tmodel else None)
    return None, None


async def admit_or_fallback(
    *,
    session: AsyncSession,
    config_service: Any,
    backend: Any,
    model: str,
    body: Any,
    owner_id: str,
    is_admin_ui: bool,
    headers: dict[str, Any],
    request: Request,
) -> ThrottleGateResult:
    """Evaluate predictive GPU-aware throttle admission and handle fallback/529.

    Fails open on unexpected internal errors so throttling bugs never drop traffic.
    Only intentional overload rejections raise HTTPException(529).
    """
    ticket: Any = None
    try:
        cfg = await load_throttle_config(config_service, session, owner_id=owner_id)
        if getattr(cfg, "mode", "off") == "off":
            return ThrottleGateResult(backend=backend, model=model, body=body, headers=headers)

        try:
            from ..observability.collect.poller import get_snapshot

            snapshot = get_snapshot() or {}
        except Exception:
            snapshot = {}

        forecaster = get_gpu_forecaster()
        forecaster.ingest_snapshot(snapshot)
        pressure = forecaster.get_pressure(
            backend.name,
            model,
            gpu_host=getattr(backend, "gpu_host", None),
            gpu_indices=getattr(backend, "gpu_indices", None),
            snapshot=snapshot,
            cfg=cfg,
        )

        controller = get_throttle_controller()
        decision, ticket = await controller.admit(
            backend.name,
            model,
            owner_id,
            cfg,
            pressure_reading=pressure,
        )
        resp_headers = dict(throttle_headers(decision) or {})

        if getattr(decision, "should_fallback", False):
            import copy

            # Probe fallback candidates with zero queue wait so saturated
            # targets are skipped immediately instead of stalling N * timeout.
            probe_cfg = copy.copy(cfg)
            probe_cfg.queue_timeout_s = 0.0
            perms = None if is_admin_ui else await _load_owner_permissions(session, owner_id)
            all_backends = await config_service.list_backends(session)
            backends_by_name = {b.name: b for b in all_backends}

            # 1) Try an alternate healthy backend hosting the same model.
            alt_candidates = [
                b
                for b in all_backends
                if b.name != backend.name
                and _backend_hosts_model(b, model)
                and _perm_allows(perms, b.name, model)
            ]
            if alt_candidates:
                from ..observability.store import get_live_stats
                from ..routing.gpu_aware import select_gpu_aware

                def _lat(b: Any) -> float:
                    return get_backend_avg_latency(b.base_url)

                def _inflight(b: Any) -> int:
                    return get_backend_in_flight(
                        get_live_stats(),
                        b.name,
                        b.base_url,
                        getattr(b, "fallback_urls", None),
                    )

                _, ranked = select_gpu_aware(alt_candidates, model, snapshot, _lat, _inflight)
                for cand in ranked:
                    if cand.reasons.get("status") not in _HEALTHY_STATUSES:
                        continue
                    alt_b = cand.backend
                    alt_pressure = forecaster.get_pressure(
                        alt_b.name,
                        model,
                        gpu_host=getattr(alt_b, "gpu_host", None),
                        gpu_indices=getattr(alt_b, "gpu_indices", None),
                        snapshot=snapshot,
                        cfg=cfg,
                    )
                    alt_dec, alt_ticket = await controller.admit(
                        alt_b.name,
                        model,
                        owner_id,
                        probe_cfg,
                        pressure_reading=alt_pressure,
                    )
                    if getattr(alt_dec, "allowed", False):
                        await release_throttle_ticket(ticket)
                        new_headers = await build_backend_auth_headers(
                            request, alt_b, session, owner_id, backend_type_name(alt_b)
                        )
                        alt_hdrs = dict(throttle_headers(alt_dec) or {})
                        alt_hdrs["X-Gateway-Throttle-Action"] = "fallback_server"
                        return ThrottleGateResult(
                            backend=alt_b,
                            model=model,
                            body=body,
                            headers=new_headers,
                            response_headers=alt_hdrs,
                            ticket=alt_ticket,
                            fallback_action="fallback_server",
                        )
                    await release_throttle_ticket(alt_ticket)

            # 2) If no alternate server available and model fallback is enabled, try configured targets/chain.
            if getattr(cfg, "allow_model_fallback", False):
                targets = list(getattr(cfg, "fallback_targets", None) or [])
                if not targets and getattr(cfg, "fallback_chain_id", None):
                    from ..services.fallback_service import get_chain_targets, rank_fallback_targets

                    targets = rank_fallback_targets(
                        await get_chain_targets(session, cfg.fallback_chain_id)
                    )

                for target in targets:
                    t_backend_name, t_model = _extract_target(target)
                    if not t_backend_name or not t_model:
                        continue
                    if t_backend_name == backend.name and t_model == model:
                        continue
                    t_backend = backends_by_name.get(t_backend_name)
                    if t_backend is None:
                        continue
                    if not _perm_allows(perms, t_backend.name, t_model):
                        continue

                    t_pressure = forecaster.get_pressure(
                        t_backend.name,
                        t_model,
                        gpu_host=getattr(t_backend, "gpu_host", None),
                        gpu_indices=getattr(t_backend, "gpu_indices", None),
                        snapshot=snapshot,
                        cfg=cfg,
                    )
                    t_dec, t_ticket = await controller.admit(
                        t_backend.name,
                        t_model,
                        owner_id,
                        probe_cfg,
                        pressure_reading=t_pressure,
                    )
                    if getattr(t_dec, "allowed", False):
                        await release_throttle_ticket(ticket)
                        new_body = {**body, "model": t_model} if isinstance(body, dict) else body
                        new_headers = await build_backend_auth_headers(
                            request, t_backend, session, owner_id, backend_type_name(t_backend)
                        )
                        t_hdrs = dict(throttle_headers(t_dec) or {})
                        t_hdrs["X-Gateway-Throttle-Action"] = "fallback_model"
                        return ThrottleGateResult(
                            backend=t_backend,
                            model=t_model,
                            body=new_body,
                            headers=new_headers,
                            response_headers=t_hdrs,
                            ticket=t_ticket,
                            fallback_action="fallback_model",
                        )
                    await release_throttle_ticket(t_ticket)

        if not getattr(decision, "allowed", True):
            await release_throttle_ticket(ticket)
            ticket = None
            retry_after = max(1, int(round(getattr(decision, "retry_after_s", 1) or 1)))
            reason = (
                getattr(decision, "reason", None)
                or getattr(pressure, "reason", None)
                or "pressure"
            )
            exc_headers = {**resp_headers, "Retry-After": str(retry_after)}
            raise HTTPException(
                status_code=529,
                detail=f"Backend throttled ({reason}); retry after {retry_after}s",
                headers=exc_headers,
            )

        return ThrottleGateResult(
            backend=backend,
            model=model,
            body=body,
            headers=headers,
            response_headers=resp_headers,
            ticket=ticket,
        )
    except HTTPException:
        raise
    except Exception:
        await release_throttle_ticket(ticket)
        logger.warning("throttle admission failed open", exc_info=True)
        return ThrottleGateResult(backend=backend, model=model, body=body, headers=headers)
