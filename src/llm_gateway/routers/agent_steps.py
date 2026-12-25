"""Client-side agent step ingestion endpoint (/v1/agents/steps)."""
from __future__ import annotations

import hashlib
import uuid
from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from ..observability.agents import _clean, _header, record_client_step
from ..proxy_helpers import get_owner_id_from_request

router = APIRouter(tags=["agent-steps"])


class ClientStepPayload(BaseModel):
    """Payload accepted by ``POST /v1/agents/steps`` from client SDKs."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    tool: Optional[str] = Field(default=None, min_length=1, max_length=128)
    kind: Literal["tool", "db", "mcp", "compact", "handoff", "cache", "llm"] = "tool"
    duration_ms: float = Field(default=0.0, ge=0.0)
    dur_ms: Optional[float] = Field(default=None, ge=0.0)
    status: Literal["ok", "error", "cancelled"] = "ok"
    run_id: Optional[str] = Field(default=None, max_length=64)
    agent: Optional[str] = Field(default=None, max_length=64)
    parent_agent: Optional[str] = Field(default=None, max_length=64)
    session_id: Optional[str] = Field(default=None, max_length=128)
    model: Optional[str] = Field(default=None, max_length=128)
    error: Optional[str] = Field(default=None, max_length=256)
    metadata: Optional[dict[str, Any]] = None

    @model_validator(mode="after")
    def _ensure_step_name(self) -> "ClientStepPayload":
        if not (self.name or self.tool):
            raise ValueError("name is required")
        return self


@router.post("/v1/agents/steps", status_code=202)
async def ingest_agent_step(request: Request, body: ClientStepPayload) -> dict[str, Any]:
    """Ingest an SDK-reported agent span (tool, db, compact, handoff, cache, etc.)."""
    user = getattr(request.state, "user", None)
    owner_id, _ = get_owner_id_from_request(request)
    if user is None or not owner_id or owner_id == "anonymous":
        raise HTTPException(status_code=401, detail="Authentication required")

    run_id = _clean(_header(request.headers, "run_id"), 64) or _clean(body.run_id, 64)
    agent = _clean(_header(request.headers, "agent"), 64) or _clean(body.agent, 64) or "unknown"
    parent_agent = _clean(_header(request.headers, "parent_agent"), 64) or _clean(body.parent_agent, 64)
    session_id = _clean(_header(request.headers, "session"), 128) or _clean(body.session_id, 128)

    if not run_id:
        if session_id and agent != "unknown":
            seed = f"{owner_id}|{agent}|{session_id}"
            run_id = "ses-" + hashlib.sha1(seed.encode("utf-8", "ignore")).hexdigest()[:16]
        else:
            run_id = f"step-{uuid.uuid4().hex[:16]}"

    step_name = _clean(body.name or body.tool, 128) or body.kind
    dur_ms = body.dur_ms if (body.dur_ms is not None and body.duration_ms == 0.0) else body.duration_ms

    result = record_client_step(
        run_id=run_id,
        agent=agent,
        name=step_name,
        kind=body.kind,
        duration_ms=dur_ms,
        status=body.status,
        model=body.model,
        owner_id=owner_id,
        parent_agent=parent_agent,
        session_id=session_id,
        error=body.error,
    )
    return {
        "accepted": True,
        "run_id": result["run_id"],
        "kind": result["kind"],
    }
