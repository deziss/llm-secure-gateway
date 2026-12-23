"""Admin API for serving-layer KV-cache block event ingestion and inspection."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..routing.kv_events import KvBlockEvent, get_kv_event_store
from .admin import require_admin, require_manager

router = APIRouter(prefix="/admin/routing/kv-events", tags=["routing"])


class KvEventIn(BaseModel):
    backend: str = Field(min_length=1, max_length=128)
    model: str = Field(default="", max_length=256)
    block_hash: str = Field(default="", max_length=256)
    event: Literal["stored", "evicted", "cleared"]
    timestamp: float | None = None


class KvEventBatchIn(BaseModel):
    events: list[KvEventIn] = Field(min_length=1, max_length=1000)


@router.get("")
async def get_kv_events_snapshot(user=Depends(require_manager)) -> dict[str, Any]:
    """Return tracked KV-cache block counts and event totals per backend."""
    return get_kv_event_store().snapshot()


@router.post("")
async def ingest_kv_events(
    body: KvEventBatchIn,
    user=Depends(require_admin),
) -> dict[str, Any]:
    """Ingest a batch of KV-cache block lifecycle events from serving engines."""
    store = get_kv_event_store()
    events = [
        KvBlockEvent(
            backend=item.backend,
            model=item.model,
            block_hash=item.block_hash,
            event=item.event,
            **({"timestamp": item.timestamp} if item.timestamp is not None else {}),
        )
        for item in body.events
    ]
    applied = store.ingest_batch(events)
    return {"applied": applied, "received": len(events)}
