"""Admin API for serving-layer KV-cache block event ingestion and inspection."""
from __future__ import annotations

import hmac
import os
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..routing.k8s_kv_sync import build_pod_backend_index, normalize_vllm_kv_events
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


def _verify_kv_ingest_token(request: Request) -> None:
    expected = os.getenv("KV_EVENTS_INGEST_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=403, detail="KV_EVENTS_INGEST_TOKEN is not configured")
    auth = (request.headers.get("authorization") or "").strip()
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip(), expected):
        raise HTTPException(status_code=401, detail="Invalid or missing KV events ingest token")


@router.post("/vllm")
async def ingest_vllm_k8s_kv_events(
    request: Request,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Ingest vLLM / llm-d KV-Events (BlockStored/BlockRemoved/AllBlocksCleared) from K8s pods.

    Protected by ``Authorization: Bearer $KV_EVENTS_INGEST_TOKEN`` (no admin cookie needed).
    """
    _verify_kv_ingest_token(request)
    try:
        from ..observability.collect.poller import get_snapshot

        snapshot = get_snapshot() or {}
    except Exception:
        snapshot = {}
    pod_index = build_pod_backend_index(snapshot)
    events = normalize_vllm_kv_events(payload, pod_index=pod_index)
    applied = get_kv_event_store().ingest_batch(events)
    return {"applied": applied, "normalized": len(events)}
