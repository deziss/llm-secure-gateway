"""Admin API for control-plane -> Rust data-plane Redis sync and usage consumption."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_session
from ..services.dataplane_sync import (
    consume_usage_stream,
    get_dataplane_status,
    get_redis_client,
    publish_snapshot,
)
from .admin import require_admin

router = APIRouter(prefix="/admin/dataplane", tags=["dataplane"])


@router.get("/status")
async def dataplane_status(user=Depends(require_admin)) -> dict[str, Any]:
    """Return current control-plane -> data-plane sync status."""
    return get_dataplane_status()


@router.post("/sync")
async def dataplane_sync(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict[str, Any]:
    """Immediately publish a fresh redacted snapshot to Redis and return its metadata."""
    client = await get_redis_client()
    if client is None:
        raise HTTPException(status_code=503, detail="REDIS_URL is not configured")
    try:
        snapshot = await publish_snapshot(session, redis_client=client, reason="manual")
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return snapshot["meta"]


@router.post("/consume-usage")
async def dataplane_consume_usage(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict[str, int]:
    """Trigger one drain of the ``gw:dp:usage`` Redis stream into spend records."""
    client = await get_redis_client()
    if client is None:
        raise HTTPException(status_code=503, detail="REDIS_URL is not configured")
    consumed = await consume_usage_stream(client, session=session)
    return {"consumed": consumed}
