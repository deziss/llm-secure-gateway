"""FastAPI router for Universal Inference Intelligence Agent KV-cache inspection.

All read endpoints require ``require_manager`` and expose metadata/metrics only
(never raw KV tensor contents). ``POST /snapshot`` is disabled by default and
requires BOTH ``INFERENCE_KV_SNAPSHOT_ENABLED=true`` AND ``require_admin``.
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..inference_agent.engines.registry import get_default_registry
from ..inference_agent.models import InferenceTelemetrySnapshot
from ..inference_agent.store import get_inference_store
from .admin import require_admin, require_manager

router = APIRouter(prefix="/api/v1/inference/kv-cache", tags=["inference-kv"])

_FORBIDDEN_TENSOR_KEYS = frozenset(
    {
        "tensors",
        "raw_tensors",
        "kv_tensors",
        "key_cache",
        "value_cache",
        "raw_blocks",
        "block_data",
    }
)


def _snapshot_enabled() -> bool:
    return os.getenv("INFERENCE_KV_SNAPSHOT_ENABLED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _reject_raw_tensors(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in _FORBIDDEN_TENSOR_KEYS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Raw KV tensor field '{k}' is forbidden; metadata only.",
                )
            _reject_raw_tensors(v)
    elif isinstance(obj, list):
        for item in obj:
            _reject_raw_tensors(item)


class AgentIngestRequest(BaseModel):
    """Batch of normalized metadata-only inference snapshots from llm-gpu-agent."""

    snapshots: list[InferenceTelemetrySnapshot] = Field(default_factory=list, max_length=256)


@router.post("/ingest")
async def ingest_agent_snapshots(
    body: AgentIngestRequest,
    user=Depends(require_admin),
) -> dict[str, Any]:
    """Ingest normalized metadata-only inference snapshots from a standalone agent."""
    store = get_inference_store()
    ingested = 0
    for snap in body.snapshots:
        _reject_raw_tensors(snap.model_dump())
        store.record_snapshot(snap)
        ingested += 1
    return {"status": "ok", "ingested": ingested}


class SnapshotIngestRequest(BaseModel):
    """Ingest either a normalized snapshot or an engine-specific raw metrics payload."""

    host_id: str = Field(default="local", min_length=1, max_length=128)
    runtime: str = Field(default="native", min_length=1, max_length=64)
    container_id: str | None = Field(default=None, max_length=128)
    engine: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=256)
    payload: str | dict[str, Any] | list[Any] | None = None
    snapshot: InferenceTelemetrySnapshot | None = None


@router.get("")
async def list_kv_snapshots(
    host_id: str | None = Query(default=None),
    engine: str | None = Query(default=None),
    model: str | None = Query(default=None),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return normalized inference telemetry snapshots (metadata only)."""
    snapshots = get_inference_store().list_snapshots(
        host_id=host_id,
        engine=engine,
        model=model,
    )
    return {
        "count": len(snapshots),
        "snapshots": [s.model_dump() for s in snapshots],
    }


@router.get("/pools")
async def get_kv_pools(
    host_id: str | None = Query(default=None),
    engine: str | None = Query(default=None),
    model: str | None = Query(default=None),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return KV cache pools summary per tier and engine."""
    pools = get_inference_store().get_pools(
        host_id=host_id,
        engine=engine,
        model=model,
    )
    return {"count": len(pools), "pools": pools}


@router.get("/blocks")
async def get_kv_blocks(
    host_id: str | None = Query(default=None),
    engine: str | None = Query(default=None),
    model: str | None = Query(default=None),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return KV cache block metadata and counts only (never raw tensors)."""
    blocks = get_inference_store().get_blocks(
        host_id=host_id,
        engine=engine,
        model=model,
    )
    return {"count": len(blocks), "blocks": blocks}


@router.get("/residency")
async def get_kv_residency(
    host_id: str | None = Query(default=None),
    engine: str | None = Query(default=None),
    model: str | None = Query(default=None),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return KV cache residency telemetry availability and samples."""
    return get_inference_store().get_residency(
        host_id=host_id,
        engine=engine,
        model=model,
    )


@router.get("/events")
async def get_kv_events(
    host_id: str | None = Query(default=None),
    engine: str | None = Query(default=None),
    model: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return eviction, preemption, allocation failure, and pressure events."""
    events = get_inference_store().get_events(
        host_id=host_id,
        engine=engine,
        model=model,
        limit=limit,
    )
    return {"count": len(events), "events": events}


@router.get("/transfers")
async def get_kv_transfers(
    host_id: str | None = Query(default=None),
    engine: str | None = Query(default=None),
    model: str | None = Query(default=None),
    user=Depends(require_manager),
) -> dict[str, Any]:
    """Return GPU <-> CPU <-> disk/remote tier transfer stats."""
    transfers = get_inference_store().get_transfers(
        host_id=host_id,
        engine=engine,
        model=model,
    )
    return {"count": len(transfers), "transfers": transfers}


@router.get("/diagnostics")
async def get_kv_diagnostics(user=Depends(require_manager)) -> dict[str, Any]:
    """Return engine coverage, direct vs inferred counts, and confidence breakdown."""
    return get_inference_store().get_diagnostics()


@router.post("/snapshot")
async def trigger_kv_snapshot(
    body: SnapshotIngestRequest,
    user=Depends(require_admin),
) -> dict[str, Any]:
    """Ingest a metadata-only telemetry snapshot (disabled by default)."""
    if not _snapshot_enabled():
        raise HTTPException(
            status_code=403,
            detail=(
                "KV cache snapshot endpoint is disabled by default. "
                "Set INFERENCE_KV_SNAPSHOT_ENABLED=true and authenticate as admin to enable."
            ),
        )

    store = get_inference_store()
    if body.snapshot is not None:
        store.ingest(body.snapshot)
        return {
            "ingested": 1,
            "engine": body.snapshot.engine,
            "model": body.snapshot.model,
            "confidence": body.snapshot.collection.confidence,
        }

    if body.payload is None:
        raise HTTPException(
            status_code=400,
            detail="Provide either 'snapshot' or 'payload'.",
        )

    _reject_raw_tensors(body.payload)

    try:
        ingested = store.ingest_payload(
            body.engine,
            body.payload,
            registry=get_default_registry(),
            host_id=body.host_id,
            runtime=body.runtime,
            container_id=body.container_id,
            model=body.model,
        )
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "ingested": len(ingested),
        "snapshots": [
            {
                "host_id": s.host_id,
                "engine": s.engine,
                "model": s.model,
                "confidence": s.collection.confidence,
                "method": s.collection.method,
            }
            for s in ingested
        ],
    }
