"""Automated 3-state provider verification (verified / unverified / failed).

Verifies a provider preset or backend end-to-end:
  1. Checks URL & auth configuration.
  2. Calls ``/models`` (when declared) and validates response structure.
  3. Sends a minimal real chat-completion inference request (``max_tokens=16``)
     and validates OpenAI ``choices[0].message`` structure.
  4. Records timestamp, latency, model count, and error message.

A provider is **never** marked ``verified`` merely because ``/models``
answered 200 OK — the inference check must succeed as well.
"""
from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

import httpx

from .auth import apply_auth
from .catalog import ProviderSpec, get_spec, list_specs

VerifyStatus = Literal["verified", "unverified", "failed"]


@dataclass
class VerificationRecord:
    provider_id: str
    status: VerifyStatus
    checked_at: Optional[str] = None
    models_ok: Optional[bool] = None
    models_count: int = 0
    inference_ok: Optional[bool] = None
    tested_model: Optional[str] = None
    latency_ms: Optional[float] = None
    error: Optional[str] = None
    source: str = "catalog"  # catalog | live_probe

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class VerificationStore:
    """Thread-safe in-memory store for provider verification outcomes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: Dict[str, VerificationRecord] = {}

    def set(self, record: VerificationRecord) -> None:
        with self._lock:
            self._records[record.provider_id] = record

    def get(self, provider_id: str) -> Optional[VerificationRecord]:
        with self._lock:
            return self._records.get(provider_id.strip().lower())

    def snapshot(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        with self._lock:
            recorded = dict(self._records)
        for spec in list_specs():
            rec = recorded.get(spec.id)
            if rec is not None:
                row = rec.to_dict()
            else:
                row = VerificationRecord(
                    provider_id=spec.id,
                    status="verified" if spec.verified and not spec.deprecated else "unverified",
                    source="catalog",
                ).to_dict()
            row["label"] = spec.label
            row["group"] = spec.group
            row["deprecated"] = spec.deprecated
            out.append(row)
        return out


_store_lock = threading.Lock()
_store: Optional[VerificationStore] = None


def get_verification_store() -> VerificationStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = VerificationStore()
    return _store


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_model_ids(data: Any) -> List[str]:
    if isinstance(data, dict):
        items = data.get("data")
        if not isinstance(items, list):
            items = data.get("models")
    elif isinstance(data, list):
        items = data
    else:
        return []
    if not isinstance(items, list):
        return []
    ids: List[str] = []
    for item in items:
        if isinstance(item, dict):
            mid = item.get("id") or item.get("name")
            if mid:
                ids.append(str(mid))
        elif isinstance(item, str) and item:
            ids.append(item)
    return ids


async def verify_provider(
    provider_id: str,
    *,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
    timeout_s: float = 15.0,
    record: bool = True,
) -> VerificationRecord:
    """Run live ``/models`` + minimal chat-completion verification for a provider."""
    pid = provider_id.strip().lower()
    spec: Optional[ProviderSpec] = get_spec(pid)
    checked_at = _now_iso()

    def _finish(rec: VerificationRecord) -> VerificationRecord:
        if record:
            get_verification_store().set(rec)
        return rec

    if spec is None and not base_url:
        return _finish(
            VerificationRecord(
                provider_id=pid,
                status="failed",
                checked_at=checked_at,
                error=f"Unknown provider preset '{pid}' and no base_url provided",
                source="live_probe",
            )
        )

    resolved_base = (base_url or (spec.base_url if spec else "")).rstrip("/")
    if not resolved_base or "{" in resolved_base:
        return _finish(
            VerificationRecord(
                provider_id=pid,
                status="unverified",
                checked_at=checked_at,
                error="Base URL requires template variables before live verification",
                source="live_probe",
            )
        )

    if spec is not None and spec.auth_style != "none" and not api_key:
        return _finish(
            VerificationRecord(
                provider_id=pid,
                status="unverified",
                checked_at=checked_at,
                error="API key required for live verification",
                source="live_probe",
            )
        )

    headers: Dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
    if spec is not None:
        fake_backend = type("_B", (), {"provider_id": pid, "provider_config": {}, "provider_secrets": {}})()
        headers = apply_auth(headers, fake_backend, api_key or "")
    elif api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    own_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_s, follow_redirects=False)
    t0 = time.perf_counter()
    models_ok: Optional[bool] = None
    discovered_models: List[str] = []

    try:
        # Step 1: /models listing (when declared)
        mpath = spec.models_path if spec is not None else "/models"
        if mpath:
            murl = f"{resolved_base}/{mpath.lstrip('/')}"
            mr = await http.get(murl, headers=headers)
            if mr.status_code != 200:
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return _finish(
                    VerificationRecord(
                        provider_id=pid,
                        status="failed",
                        checked_at=checked_at,
                        models_ok=False,
                        inference_ok=False,
                        latency_ms=latency_ms,
                        error=f"GET {mpath} returned HTTP {mr.status_code}",
                        source="live_probe",
                    )
                )
            try:
                discovered_models = _extract_model_ids(mr.json())
            except ValueError as exc:
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return _finish(
                    VerificationRecord(
                        provider_id=pid,
                        status="failed",
                        checked_at=checked_at,
                        models_ok=False,
                        inference_ok=False,
                        latency_ms=latency_ms,
                        error=f"Invalid JSON from GET {mpath}: {exc}",
                        source="live_probe",
                    )
                )
            models_ok = True

        # Step 2: Real inference probe (never mark verified from /models alone)
        chosen_model = (
            model
            or (discovered_models[0] if discovered_models else None)
            or (spec.model_hints[0] if (spec and spec.model_hints) else None)
        )
        if not chosen_model:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return _finish(
                VerificationRecord(
                    provider_id=pid,
                    status="failed",
                    checked_at=checked_at,
                    models_ok=models_ok,
                    models_count=len(discovered_models),
                    inference_ok=False,
                    latency_ms=latency_ms,
                    error="No model id available for inference verification probe",
                    source="live_probe",
                )
            )

        chat_path = "chat/completions" if (spec is None or spec.strip_v1) else "v1/chat/completions"
        curl = f"{resolved_base}/{chat_path}"
        cr = await http.post(
            curl,
            headers=headers,
            json={
                "model": chosen_model,
                "messages": [{"role": "user", "content": "Reply OK"}],
                "max_tokens": 16,
            },
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if cr.status_code != 200:
            return _finish(
                VerificationRecord(
                    provider_id=pid,
                    status="failed",
                    checked_at=checked_at,
                    models_ok=models_ok,
                    models_count=len(discovered_models),
                    inference_ok=False,
                    tested_model=chosen_model,
                    latency_ms=latency_ms,
                    error=f"POST /{chat_path} returned HTTP {cr.status_code}",
                    source="live_probe",
                )
            )
        cdata = cr.json()
        choices = cdata.get("choices") if isinstance(cdata, dict) else None
        valid_choice = (
            isinstance(choices, list)
            and len(choices) > 0
            and isinstance(choices[0], dict)
            and isinstance(choices[0].get("message"), dict)
        )
        if not valid_choice:
            return _finish(
                VerificationRecord(
                    provider_id=pid,
                    status="failed",
                    checked_at=checked_at,
                    models_ok=models_ok,
                    models_count=len(discovered_models),
                    inference_ok=False,
                    tested_model=chosen_model,
                    latency_ms=latency_ms,
                    error="Inference response missing valid choices[0].message object",
                    source="live_probe",
                )
            )

        return _finish(
            VerificationRecord(
                provider_id=pid,
                status="verified",
                checked_at=checked_at,
                models_ok=models_ok,
                models_count=len(discovered_models),
                inference_ok=True,
                tested_model=chosen_model,
                latency_ms=latency_ms,
                source="live_probe",
            )
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return _finish(
            VerificationRecord(
                provider_id=pid,
                status="failed",
                checked_at=checked_at,
                models_ok=models_ok,
                models_count=len(discovered_models),
                inference_ok=False,
                latency_ms=latency_ms,
                error=str(exc)[:300],
                source="live_probe",
            )
        )
    finally:
        if own_client:
            await http.aclose()
