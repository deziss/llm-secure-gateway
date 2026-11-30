"""Admin API for outbound notifications (Com0 provider + in-app inbox)."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..auth.models import User
from ..services import com0_service
from .admin import require_admin, require_manager

router = APIRouter(prefix="/admin/notifications", tags=["admin-notifications"])


class Com0SettingsPatch(BaseModel):
    enabled: bool = False
    base_url: str = ""
    project_id: str = ""
    alert_channel: str = "IN_APP"
    recipients: str = ""
    inbox_workflow: str = ""
    sender: str = ""
    # Blank/absent keeps the stored key (integrations convention);
    # explicit __clear__ removes it.
    api_key: Optional[str] = None
    clear_api_key: bool = False


@router.get("/com0")
async def get_com0(user: User = Depends(require_manager)) -> dict:
    cfg = await com0_service._settings()
    return com0_service.public_config(cfg)


@router.put("/com0")
async def put_com0(
    patch: Com0SettingsPatch, user: User = Depends(require_admin)
) -> dict:
    try:
        return await com0_service.save_settings(
            enabled=patch.enabled,
            base_url=patch.base_url,
            project_id=patch.project_id,
            alert_channel=patch.alert_channel,
            recipients=patch.recipients,
            inbox_workflow=patch.inbox_workflow,
            sender=patch.sender,
            api_key=patch.api_key if patch.api_key != "__clear__" else None,
            clear_api_key=patch.clear_api_key or patch.api_key == "__clear__",
            updated_by=getattr(user, "email", None),
        )
    except com0_service.Com0Error as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class Com0TestRequest(BaseModel):
    # Optional overrides let admin test values before saving them.
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    project_id: Optional[str] = None
    alert_channel: Optional[str] = None
    recipients: Optional[str] = None
    inbox_workflow: Optional[str] = None
    sender: Optional[str] = None


@router.post("/com0/test")
async def test_com0(
    body: Com0TestRequest | None = None, user: User = Depends(require_admin)
) -> dict:
    overrides = {k: v for k, v in (body.model_dump() if body else {}).items() if v is not None}
    return await com0_service.test_send(overrides)


@router.get("/inbox")
async def inbox_feed(
    limit: int = Query(25, ge=1, le=100),
    user: User = Depends(require_manager),
) -> dict:
    try:
        return await com0_service.inbox_list(user, limit=limit)
    except com0_service.Com0Error as exc:
        raise HTTPException(status_code=502, detail=str(exc))


class InboxOp(BaseModel):
    op: str = Field(pattern="^(read|unread|seen|archive)$")


@router.post("/inbox/{notification_id}/op")
async def inbox_item_op(
    notification_id: str, op: InboxOp, user: User = Depends(require_manager)
) -> dict:
    try:
        return await com0_service.inbox_op(user, notification_id, op.op)
    except com0_service.Com0Error as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.post("/inbox/read-all")
async def inbox_mark_all_read(user: User = Depends(require_manager)) -> dict:
    try:
        return await com0_service.inbox_read_all(user)
    except com0_service.Com0Error as exc:
        raise HTTPException(status_code=502, detail=str(exc))
