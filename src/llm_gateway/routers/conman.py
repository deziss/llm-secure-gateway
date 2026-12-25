"""Admin router for optional Conman (deziss/conman) fleet & Kubernetes integration."""

from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.models import User
from ..database import get_session
from ..services import conman_client
from ..services.conman_client import (
    ConmanError,
    VALID_CONTAINER_ACTIONS,
    VALID_K8S_ACTIONS,
    VALID_STACK_ACTIONS,
)
from .admin import require_admin, require_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/conman", tags=["admin-conman"])


class SwarmScaleRequest(BaseModel):
    replicas: int = Field(ge=0, le=100)


class ConmanConfigIn(BaseModel):
    url: Optional[str] = None
    api_key: Optional[str] = None
    master_key: Optional[str] = None
    timeout_s: Optional[float] = Field(default=None, ge=0.1, le=60.0)
    auto_remediate_enabled: Optional[bool] = None
    remediate_cooldown_s: Optional[float] = Field(default=None, ge=60.0, le=86400.0)
    clear: bool = False


class K8sWorkloadActionIn(BaseModel):
    key: str = Field(min_length=1, max_length=256)
    workload: str = Field(min_length=1, max_length=256)
    replicas: Optional[int] = Field(default=None, ge=0, le=100)


class RemediateIn(BaseModel):
    target_key: str = Field(min_length=1, max_length=256)
    agent_id: Optional[str] = None
    container_id: Optional[str] = None
    scope_key: Optional[str] = None
    workload: Optional[str] = None
    reason: str = Field(default="", max_length=500)


def _who(user: Any) -> str:
    return getattr(user, "email", None) or str(getattr(user, "id", "admin"))


def _client_ip(request: Request) -> Optional[str]:
    return request.client.host if request.client else None


def _audit(
    user: Any,
    event: str,
    resource: str,
    decision: str,
    *,
    ip_address: Optional[str] = None,
    **meta: Any,
) -> None:
    try:
        from ..audit import get_audit_logger

        get_audit_logger().log(
            event,
            user,
            resource,
            decision,
            metadata={"by": _who(user), **meta},
            ip_address=ip_address,
        )
    except Exception:  # pragma: no cover - audit must never break admin paths
        logger.debug("conman admin audit failed", exc_info=True)


@router.get("/config")
async def get_conman_config(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_manager),
) -> dict[str, Any]:
    """Return effective Conman configuration (secrets masked)."""
    return await conman_client.load_config_from_db(session)


@router.put("/config")
async def put_conman_config(
    body: ConmanConfigIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Persist runtime Conman connection & remediation config (admin-only, audited)."""
    try:
        cfg = await conman_client.save_config_to_db(
            session,
            url=body.url,
            api_key=body.api_key,
            master_key=body.master_key,
            timeout_s=body.timeout_s,
            auto_remediate_enabled_flag=body.auto_remediate_enabled,
            remediate_cooldown=body.remediate_cooldown_s,
            clear=body.clear,
        )
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    _audit(
        user,
        "conman.config_updated",
        "conman:config",
        "allow",
        ip_address=_client_ip(request),
        cleared=body.clear,
        configured=cfg.get("configured"),
    )
    return cfg


@router.post("/test")
async def post_conman_test(
    session: AsyncSession = Depends(get_session),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Probe Conman health using the effective DB/env configuration."""
    await conman_client.load_config_from_db(session)
    try:
        return await conman_client.get_status()
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/status")
async def get_conman_status(user: User = Depends(require_manager)) -> dict[str, Any]:
    """Return Conman integration status and upstream health."""
    try:
        return await conman_client.get_status()
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/fleet")
async def get_conman_fleet(user: User = Depends(require_manager)) -> dict[str, Any]:
    """Return Conman agents, Kubernetes scopes, and replica groups."""
    try:
        return await conman_client.get_fleet_summary()
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/agents/{agent_id}/containers")
async def list_agent_containers(
    agent_id: str,
    user: User = Depends(require_manager),
) -> dict[str, Any]:
    """List containers reported by a specific Conman agent."""
    try:
        return await conman_client.list_agent_containers(agent_id)
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/scopes/detail")
async def get_scope_detail(
    key: str = Query(..., min_length=1),
    user: User = Depends(require_manager),
) -> dict[str, Any]:
    """Fetch full Kubernetes scope/workload details via Conman."""
    try:
        return await conman_client.get_scope_detail(key)
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/scopes/logs")
async def get_scope_pod_logs(
    key: str = Query(..., min_length=1),
    pod: str = Query(..., min_length=1),
    tail: int = Query(default=200, ge=1, le=2000),
    container: Optional[str] = Query(default=None),
    user: User = Depends(require_manager),
) -> dict[str, Any]:
    """Tail bounded Kubernetes pod logs via Conman."""
    try:
        return await conman_client.get_scope_pod_logs(key=key, pod=pod, tail=tail, container=container)
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.post("/scopes/workloads/{action}")
async def post_k8s_workload_action(
    action: str,
    body: K8sWorkloadActionIn,
    request: Request,
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Scale, rollout-restart, or delete pod for a Kubernetes workload via Conman."""
    resource = f"conman:k8s:{body.key}:{body.workload}"
    ip = _client_ip(request)
    if action not in VALID_K8S_ACTIONS:
        _audit(user, "conman.k8s_action", resource, "deny", ip_address=ip, action=action)
        raise HTTPException(
            status_code=400,
            detail=f"Invalid action; must be one of: {', '.join(sorted(VALID_K8S_ACTIONS))}",
        )
    try:
        result = await conman_client.k8s_workload_action(
            body.key,
            body.workload,
            action,
            replicas=body.replicas,
        )
    except ConmanError as exc:
        _audit(
            user,
            "conman.k8s_action",
            resource,
            "error",
            ip_address=ip,
            action=action,
            status_code=exc.status_code,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    _audit(
        user,
        "conman.k8s_action",
        resource,
        "allow",
        ip_address=ip,
        action=action,
        replicas=body.replicas,
    )
    return result


@router.get("/agents/{agent_id}/containers/{container_id}/logs")
async def get_container_logs(
    agent_id: str,
    container_id: str,
    tail: int = Query(default=200, ge=1, le=2000),
    since: Optional[str] = Query(default=None),
    user: User = Depends(require_manager),
) -> dict[str, Any]:
    """Tail bounded stdout/stderr logs for a container via Conman."""
    try:
        return await conman_client.get_container_logs(
            agent_id,
            container_id,
            tail=tail,
            since=since,
        )
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/agents/{agent_id}/containers/{container_id}/inspect")
async def inspect_container(
    agent_id: str,
    container_id: str,
    user: User = Depends(require_manager),
) -> dict[str, Any]:
    """Inspect runtime details for a container via Conman."""
    try:
        return await conman_client.inspect_container(agent_id, container_id)
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/stacks")
async def list_stacks(
    agent_id: Optional[str] = Query(default=None),
    user: User = Depends(require_manager),
) -> dict[str, Any]:
    """List multi-container Compose stacks reported by Conman."""
    try:
        return await conman_client.list_stacks(agent_id=agent_id)
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.post("/agents/{agent_id}/stacks/{stack_name}/{action}")
async def post_stack_action(
    agent_id: str,
    stack_name: str,
    action: str,
    request: Request,
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Execute up/start/stop/restart/down on a stack via Conman (admin-only, audited)."""
    resource = f"conman:agent:{agent_id}:stack:{stack_name}"
    ip = _client_ip(request)
    if action not in VALID_STACK_ACTIONS:
        _audit(user, "conman.stack_action", resource, "deny", ip_address=ip, action=action)
        raise HTTPException(
            status_code=400,
            detail=f"Invalid action; must be one of: {', '.join(sorted(VALID_STACK_ACTIONS))}",
        )
    try:
        result = await conman_client.stack_action(agent_id, stack_name, action)
    except ConmanError as exc:
        _audit(
            user,
            "conman.stack_action",
            resource,
            "error",
            ip_address=ip,
            action=action,
            status_code=exc.status_code,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    _audit(user, "conman.stack_action", resource, "allow", ip_address=ip, action=action)
    return result


@router.get("/links")
async def get_fleet_links(user: User = Depends(require_manager)) -> dict[str, Any]:
    """Cross-link gateway model servers & GPU hosts with Conman containers & K8s scopes."""
    if not conman_client.is_configured():
        return {"configured": False, "links": []}
    try:
        from ..observability.collect import poller

        snap = poller.get_snapshot() or {}
        servers = list(snap.get("servers") or [])
        gpu_hosts = list(snap.get("gpu_hosts") or [])
    except Exception:
        servers, gpu_hosts = [], []
    try:
        fleet = await conman_client.get_fleet_summary()
        agent_ctrs: dict[str, list[dict[str, Any]]] = {}
        for ag in fleet.get("agents") or []:
            ag_id = str(ag.get("id") or ag.get("agent_id") or ag.get("name") or "")
            if not ag_id:
                continue
            try:
                ctrs = await conman_client.list_agent_containers(ag_id)
                agent_ctrs[ag_id] = list(ctrs.get("containers") or [])
            except ConmanError:
                continue
        links = conman_client.match_fleet_targets(servers, gpu_hosts, fleet, agent_ctrs)
        return {"configured": True, "links": links}
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.post("/remediate")
async def post_remediate(
    body: RemediateIn,
    request: Request,
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Execute a cooldown-guarded Conman restart for an inference container/workload."""
    resource = f"conman:remediate:{body.target_key}"
    ip = _client_ip(request)
    try:
        result = await conman_client.trigger_remediation(
            target_key=body.target_key,
            agent_id=body.agent_id,
            container_id=body.container_id,
            scope_key=body.scope_key,
            workload=body.workload,
            reason=body.reason,
            automatic=False,
        )
    except ConmanError as exc:
        _audit(user, "conman.remediate", resource, "error", ip_address=ip, status_code=exc.status_code)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    _audit(
        user,
        "conman.remediate",
        resource,
        "allow" if result.get("executed") else "skip",
        ip_address=ip,
        reason=body.reason,
        executed=result.get("executed"),
    )
    return result


@router.get("/scopes/kubectl-hints")
async def get_scope_kubectl_hints(
    key: str = Query(..., min_length=1),
    pod: Optional[str] = Query(default=None),
    workload: Optional[str] = Query(default=None),
    user: User = Depends(require_manager),
) -> dict[str, Any]:
    """Fetch kubectl diagnostic hints for a Kubernetes scope/workload."""
    try:
        return await conman_client.kubectl_hints(key=key, pod=pod, workload=workload)
    except ConmanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.post("/agents/{agent_id}/containers/{container_id}/{action}")
async def post_container_action(
    agent_id: str,
    container_id: str,
    action: str,
    request: Request,
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Start, stop, or restart a container via Conman (admin-only, audited)."""
    resource = f"conman:agent:{agent_id}:container:{container_id}"
    ip = _client_ip(request)
    if action not in VALID_CONTAINER_ACTIONS:
        _audit(
            user,
            "conman.container_action",
            resource,
            "deny",
            ip_address=ip,
            agent_id=agent_id,
            container_id=container_id,
            action=action,
        )
        raise HTTPException(
            status_code=400,
            detail="Invalid action; must be one of: start, stop, restart",
        )

    try:
        result = await conman_client.container_action(agent_id, container_id, action)
    except ConmanError as exc:
        _audit(
            user,
            "conman.container_action",
            resource,
            "error",
            ip_address=ip,
            agent_id=agent_id,
            container_id=container_id,
            action=action,
            status_code=exc.status_code,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    _audit(
        user,
        "conman.container_action",
        resource,
        "allow",
        ip_address=ip,
        agent_id=agent_id,
        container_id=container_id,
        action=action,
    )
    return result


@router.post("/swarm/clusters/{cluster_id}/services/{service_id}/scale")
async def post_swarm_scale(
    cluster_id: str,
    service_id: str,
    body: SwarmScaleRequest,
    request: Request,
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    """Scale a Swarm service via Conman (admin-only, audited)."""
    resource = f"conman:cluster:{cluster_id}:service:{service_id}"
    ip = _client_ip(request)
    try:
        result = await conman_client.swarm_scale(cluster_id, service_id, body.replicas)
    except ConmanError as exc:
        _audit(
            user,
            "conman.swarm_scale",
            resource,
            "error",
            ip_address=ip,
            cluster_id=cluster_id,
            service_id=service_id,
            replicas=body.replicas,
            status_code=exc.status_code,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    _audit(
        user,
        "conman.swarm_scale",
        resource,
        "allow",
        ip_address=ip,
        cluster_id=cluster_id,
        service_id=service_id,
        replicas=body.replicas,
    )
    return result
