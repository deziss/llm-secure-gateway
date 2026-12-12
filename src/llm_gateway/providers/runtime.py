"""Glue between the catalog/adapters and the proxy: path rewrite, request
quirks, pooled-client keys, model listing and health for provider backends."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .adapters import adapter_kind, make_transport
from .auth import apply_auth, backend_spec, raw_api_key
from .catalog import get_spec


def rewrite_path(backend: Any, path: str) -> str:
    """Drop the gateway's leading ``v1/`` for OpenAI-protocol presets whose base URL is the API root.

    ``https://api.perplexity.ai`` + ``v1/chat/completions`` would 404; the
    preset's base URL already names the versioned root, so only
    ``chat/completions`` is appended. Backends without a provider_id are untouched.
    """
    spec = get_spec(getattr(backend, "provider_id", None))
    if spec is None or spec.protocol != "openai" or not spec.strip_v1:
        return path
    stripped = path.lstrip("/")
    if stripped.startswith("v1/"):
        return stripped[3:]
    return path


def apply_param_quirks(body: Dict[str, Any], provider_id: Optional[str]) -> Dict[str, Any]:
    spec = get_spec(provider_id)
    if spec is None:
        return body
    for src, dst in spec.rename_params.items():
        if src in body:
            val = body.pop(src)
            body.setdefault(dst, val)
    for name in spec.drop_params:
        body.pop(name, None)
    return body


def needs_adapter(backend: Any) -> bool:
    try:
        return adapter_kind(backend) is not None
    except Exception:
        return False


def client_key(backend: Any) -> str:
    """Pool key for an adapter client: changes whenever settings or secrets change."""
    bt = getattr(backend, "backend_type", None)
    material = json.dumps({
        "type": str(getattr(bt, "value", bt)),
        "provider": getattr(backend, "provider_id", None),
        "base": getattr(backend, "base_url", None),
        "config": getattr(backend, "provider_config", None),
        "secrets": getattr(backend, "provider_secrets", None) if isinstance(getattr(backend, "provider_secrets", None), (str, type(None))) else str(getattr(backend, "provider_secrets", None)),
        "key": raw_api_key(backend),
        "models": list(getattr(backend, "models", None) or []),
    }, sort_keys=True, default=str)
    return f"adapter:{getattr(backend, 'name', '?')}:{hashlib.sha256(material.encode()).hexdigest()[:24]}"


def models_url(backend: Any) -> Optional[str]:
    spec = backend_spec(backend)
    if spec is None or spec.models_path is None:
        return None
    return f"{str(backend.base_url).rstrip('/')}/{spec.models_path.lstrip('/')}"


async def list_models(backend: Any, client: Optional[httpx.AsyncClient] = None) -> Tuple[List[str], str]:
    """``(model ids, what was tried)`` for a provider backend. Raises on transport/HTTP failure."""
    if needs_adapter(backend):
        transport = make_transport(backend)
        try:
            return await transport.list_models(), f"{getattr(backend, 'name', '?')} adapter"
        finally:
            await transport.aclose()
    spec = backend_spec(backend)
    url = models_url(backend)
    if url is None:
        return list(spec.model_hints) if spec else [], "catalog hints"
    headers = apply_auth({}, backend, raw_api_key(backend))
    own = client is None
    client = client or httpx.AsyncClient(timeout=15.0)
    try:
        r = await client.get(url, headers=headers)
    finally:
        if own:
            await client.aclose()
    if r.status_code != 200:
        raise RuntimeError(f"GET {url} -> HTTP {r.status_code}")
    data = r.json()
    items = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
    ids = [m.get("id") or m.get("name") for m in items if isinstance(m, dict)]
    return [i for i in ids if i], url


async def health(backend: Any) -> Optional[Dict[str, Any]]:
    """Adapter health for native-adapter backends; None means use the plain HTTP probe."""
    if not needs_adapter(backend) or adapter_kind(backend) == "query":
        return None
    transport = make_transport(backend)
    try:
        return await transport.health()
    except Exception as e:
        return {"status": "unreachable", "error": str(e)[:300]}
    finally:
        await transport.aclose()
