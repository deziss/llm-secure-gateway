"""Admin API for 3-state automated provider verification (verified / unverified / failed)."""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..mcp.ssrf import SSRFError, validate_url
from ..providers.verify import get_verification_store, verify_provider
from .admin import require_admin, require_manager

router = APIRouter(prefix="/admin/providers", tags=["providers"])


class ProviderVerifyIn(BaseModel):
    api_key: Optional[str] = Field(default=None, max_length=4096)
    base_url: Optional[str] = Field(default=None, max_length=2048)
    model: Optional[str] = Field(default=None, max_length=256)
    allow_private: bool = False


@router.get("/verification")
async def list_provider_verifications(user=Depends(require_manager)) -> Dict[str, Any]:
    """Return 3-state verification status (verified / unverified / failed) for all presets."""
    items = get_verification_store().snapshot()
    counts = {"verified": 0, "unverified": 0, "failed": 0}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"counts": counts, "total": len(items), "providers": items}


@router.post("/{provider_id}/verify")
async def run_provider_verification(
    provider_id: str,
    body: ProviderVerifyIn,
    user=Depends(require_admin),
) -> Dict[str, Any]:
    """Run live /models + minimal inference verification for a provider preset or URL."""
    if body.base_url:
        try:
            validate_url(body.base_url, allow_private=body.allow_private)
        except SSRFError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid base_url: {exc}") from exc
    rec = await verify_provider(
        provider_id,
        api_key=body.api_key,
        base_url=body.base_url,
        model=body.model,
    )
    return rec.to_dict()
