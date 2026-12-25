"""Admin API for AI Security Operations (SecOps) incidents and summaries."""
from __future__ import annotations

import hmac
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..services.secops_service import get_secops_engine
from .admin import require_manager

router = APIRouter(prefix="/admin/secops", tags=["admin-secops"])


def _verify_csrf(request: Request) -> None:
    """Enforce double-submit CSRF cookie/header for cookie-authenticated mutations."""
    if request.headers.get("x-api-key") or (
        request.headers.get("authorization", "").startswith("Bearer ")
    ):
        return
    cookie_token = request.cookies.get("csrf_token") or ""
    header_token = request.headers.get("x-csrf-token") or ""
    if not cookie_token or not hmac.compare_digest(cookie_token.encode(), header_token.encode()):
        raise HTTPException(status_code=403, detail="CSRF token missing or invalid")


class SecOpsIncidentPatch(BaseModel):
    status: Literal["open", "acknowledged", "resolved", "false_positive"]
    note: Optional[str] = Field(default=None, max_length=2000)


@router.get("/summary")
async def get_secops_summary(
    hours: int = Query(24, ge=1, le=24 * 365, description="Lookback window in hours"),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return SecOps incident summary counts over the requested lookback window."""
    return get_secops_engine().summary(hours=hours)


@router.get("/incidents")
async def list_secops_incidents(
    status: Optional[Literal["open", "acknowledged", "resolved", "false_positive"]] = Query(None),
    severity: Optional[Literal["low", "medium", "high", "critical"]] = Query(None),
    category: Optional[str] = Query(None, max_length=64),
    owner_id: Optional[str] = Query(None, max_length=128),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """List correlated SecOps incidents with optional filters and pagination."""
    return get_secops_engine().list_incidents(
        status=status,
        severity=severity,
        category=category,
        owner_id=owner_id,
        limit=limit,
        offset=offset,
    )


@router.get("/incidents/{incident_id}")
async def get_secops_incident(
    incident_id: str,
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Retrieve a single SecOps incident and its chronological event timeline."""
    incident = get_secops_engine().get_incident(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="Security incident not found")
    return incident


@router.patch("/incidents/{incident_id}")
async def patch_secops_incident(
    incident_id: str,
    body: SecOpsIncidentPatch,
    request: Request,
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Update a SecOps incident status (CSRF-protected; writes security_incident audit row)."""
    _verify_csrf(request)
    actor = getattr(user, "email", None) or str(getattr(user, "id", "unknown"))
    updated = get_secops_engine().update_incident_status(
        incident_id,
        body.status,
        actor=actor,
        note=body.note,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Security incident not found")

    from ..audit import get_audit_logger

    get_audit_logger().log(
        event_type="security_incident",
        user=user,
        resource=f"secops:incident:{incident_id}",
        decision=body.status,
        metadata={
            "incident_id": incident_id,
            "status": body.status,
            "severity": updated["severity"],
            "category": updated["category"],
            "owner_id": updated["owner_id"],
            "actor": actor,
            "note": body.note,
        },
        ip_address=request.client.host if request.client else None,
    )
    return updated
