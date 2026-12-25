"""Admin API for Pillar 2: Intelligent Model Optimization (`AI Cost & Capacity Optimizer`)."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.models import Role
from ..database import get_session
from ..models import Owner
from ..routing.model_optimizer import (
    PRESET_WEIGHTS,
    VALID_PRESETS,
    ModelMetadata,
    OptimizerPolicy,
    OptimizerWeights,
    ProjectOptimizerOverride,
    format_optimizer_header,
    load_optimizer_policy,
    save_optimizer_policy,
    select_optimal_model_and_backend,
)
from .admin import require_admin, require_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/optimizer", tags=["admin-optimizer"])


def _is_admin(user: Any) -> bool:
    role_val = user.role.value if hasattr(user.role, "value") else str(getattr(user, "role", ""))
    return bool(getattr(user, "is_superuser", False)) or str(role_val).upper() == Role.ADMIN.value


async def _ensure_owner_access(session: AsyncSession, user: Any, owner_id: str) -> None:
    if _is_admin(user):
        return
    res = await session.execute(select(Owner).where(Owner.id == owner_id))
    owner_obj = res.scalars().first()
    if not owner_obj or owner_obj.user_id != str(user.id):
        raise HTTPException(status_code=403, detail="Not authorized for this owner")


def _audit_optimizer(user: Any, event: str, resource: str, **meta: Any) -> None:
    try:
        from ..audit import get_audit_logger

        role_val = user.role.value if hasattr(user.role, "value") else str(getattr(user, "role", ""))
        get_audit_logger().log(
            event,
            getattr(user, "email", None),
            resource,
            "allow",
            metadata={"by": getattr(user, "email", None), "role": str(role_val), **meta},
        )
    except Exception:  # pragma: no cover - audit failures must never break admin API
        logger.debug("optimizer admin audit failed", exc_info=True)


def _policy_response(policy: OptimizerPolicy, *, owner_id: Optional[str] = None) -> Dict[str, Any]:
    resolved = policy.resolve_for_project(owner_id) if owner_id else policy
    payload = resolved.model_dump()
    payload["effective_weights"] = resolved.effective_weights().model_dump()
    payload["presets"] = {k: v.model_dump() for k, v in PRESET_WEIGHTS.items()}
    if owner_id:
        payload["owner_id"] = owner_id
        payload["global_policy"] = policy.model_dump()
    return payload


class OptimizerPolicyUpdate(BaseModel):
    enabled: Optional[bool] = None
    preset: Optional[str] = None
    weights: Optional[OptimizerWeights] = None
    w_cost: Optional[float] = None
    w_latency: Optional[float] = None
    w_quality: Optional[float] = None
    w_capacity: Optional[float] = None
    budget_ceiling_steering: Optional[bool] = None
    max_cost_per_request_usd: Optional[float] = Field(default=None, ge=0.0)
    allowed_models: Optional[List[str]] = None
    excluded_models: Optional[List[str]] = None
    model_metadata: Optional[Dict[str, ModelMetadata]] = None
    project_overrides: Optional[Dict[str, ProjectOptimizerOverride]] = None


class OptimizerSimulateRequest(BaseModel):
    body: Optional[Dict[str, Any]] = None
    messages: Optional[List[Dict[str, Any]]] = None
    model: Optional[str] = None
    tools: Optional[List[Dict[str, Any]]] = None
    max_tokens: Optional[int] = Field(default=None, gt=0)
    owner_id: Optional[str] = None
    preset: Optional[str] = None
    weights: Optional[OptimizerWeights] = None
    remaining_budget_usd: Optional[float] = Field(default=None, ge=0.0)
    restrict_to_requested_model: bool = False


@router.get("/policy")
async def get_optimizer_policy(
    owner_id: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> Dict[str, Any]:
    """Return the active global optimizer policy (or project-resolved view)."""
    if owner_id:
        await _ensure_owner_access(session, user, owner_id)
    global_policy = await load_optimizer_policy(session)
    return _policy_response(global_policy, owner_id=owner_id)


@router.put("/policy")
async def put_optimizer_policy(
    body: OptimizerPolicyUpdate,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> Dict[str, Any]:
    """Validate, persist, cache-invalidate, and audit an OptimizerPolicy update."""
    current = await load_optimizer_policy(session)
    updates = body.model_dump(exclude_unset=True)

    flat_keys = ("w_cost", "w_latency", "w_quality", "w_capacity")
    has_flat_weights = any(k in updates for k in flat_keys)
    has_nested_weights = "weights" in updates and updates["weights"] is not None

    merged_data = current.model_dump()

    try:
        if has_flat_weights and not has_nested_weights:
            base_w = dict(merged_data.get("weights") or PRESET_WEIGHTS["balanced"].model_dump())
            for fk in flat_keys:
                if fk in updates and updates[fk] is not None:
                    base_w[fk] = updates[fk]
            updates["weights"] = OptimizerWeights.model_validate(base_w).model_dump()
        for fk in flat_keys:
            updates.pop(fk, None)

        if "preset" in updates and updates["preset"] is not None:
            preset_clean = str(updates["preset"]).strip().lower()
            if preset_clean not in VALID_PRESETS:
                raise ValueError(f"Invalid preset '{updates['preset']}'; must be one of {sorted(VALID_PRESETS)}")
            updates["preset"] = preset_clean
            if preset_clean == "custom":
                if not has_nested_weights and not has_flat_weights and current.preset != "custom":
                    raise ValueError("weights must be provided when preset is 'custom'")
            elif not has_nested_weights and not has_flat_weights:
                updates["weights"] = PRESET_WEIGHTS[preset_clean].model_dump()
        elif has_nested_weights or has_flat_weights:
            updates["preset"] = "custom"

        for key, value in updates.items():
            merged_data[key] = value

        new_policy = OptimizerPolicy.model_validate(merged_data)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    saved = await save_optimizer_policy(session, new_policy)
    _audit_optimizer(
        user,
        "optimizer_policy_updated",
        "optimizer_policy",
        preset=saved.preset,
        enabled=saved.enabled,
        weights=saved.effective_weights().model_dump(),
        model_metadata_count=len(saved.model_metadata),
        project_override_count=len(saved.project_overrides),
    )
    return _policy_response(saved)


@router.post("/simulate")
async def simulate_optimizer(
    req: OptimizerSimulateRequest,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_manager),
) -> Dict[str, Any]:
    """Dry-run optimization ranking breakdown without dispatching any upstream request."""
    if req.owner_id:
        await _ensure_owner_access(session, user, req.owner_id)

    sim_body: Dict[str, Any] = dict(req.body) if isinstance(req.body, dict) else {}
    if req.messages is not None:
        sim_body["messages"] = req.messages
    if req.model is not None:
        sim_body["model"] = req.model
    if req.tools is not None:
        sim_body["tools"] = req.tools
    if req.max_tokens is not None:
        sim_body["max_tokens"] = req.max_tokens

    try:
        result = await select_optimal_model_and_backend(
            session=session,
            body=sim_body,
            messages=sim_body.get("messages"),
            owner_id=req.owner_id,
            requested_model=sim_body.get("model"),
            restrict_to_requested_model=req.restrict_to_requested_model,
            preset=req.preset,
            weights=req.weights,
            remaining_budget_usd=req.remaining_budget_usd,
            raise_on_empty=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    selected: Optional[Dict[str, Any]] = None
    if result.backend is not None:
        selected = {
            "backend": result.backend_name,
            "model": result.model,
            "total_score": round(result.total_score, 4),
            "scores": result.scores,
            "estimated_cost_usd": result.estimated_cost_usd,
            "header": format_optimizer_header(result),
        }

    return {
        "selected": selected,
        "preset": result.preset,
        "weights": result.weights.model_dump(),
        "complexity_tier": result.complexity_tier,
        "estimated_prompt_tokens": result.estimated_prompt_tokens,
        "requires_tools": result.requires_tools,
        "requires_vision": result.requires_vision,
        "remaining_budget_usd": result.remaining_budget_usd,
        "reason": result.reason,
        "candidates": [c.to_dict() for c in result.candidates],
        "excluded": [e.to_dict() for e in result.excluded],
    }
