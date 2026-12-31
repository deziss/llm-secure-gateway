import asyncio
import json
import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.routing import APIRoute
from fastapi.responses import StreamingResponse
from typing import List, Optional
from pydantic import BaseModel, model_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from ..models import LLMBackend, BackendType
from ..services import ConfigService, get_config_service
from ..database import get_session
from ..pagination import pagination_params
from .admin import require_admin, require_manager, current_active_user
from ..services.federation_service import openai_models_url, ray_serve_apps, ray_serve_routes_url  # noqa: F401
from ..services.secret_crypto import mask_secret, is_masked, upgrade_plaintext_keys

logger = logging.getLogger(__name__)


def _masked(backend: LLMBackend) -> LLMBackend:
    """Return a copy of *backend* whose api_key is masked for API responses.

    Never mutate the ORM/cached object -- list_backends returns TTL-cached
    copies shared between requests.
    """
    if backend is None:
        return backend
    return backend.model_copy(update={
        "api_key": mask_secret(backend.api_key),
        "provider_secrets": _mask_provider_secrets(getattr(backend, "provider_secrets", None)),
    })


_SECRET_MASK = "********"


def _mask_provider_secrets(raw) -> Optional[str]:
    """provider_secrets as returned by the API: the key names, every value masked."""
    from ..providers.auth import parse_secrets

    names = sorted(parse_secrets(raw))
    return json.dumps({k: _SECRET_MASK for k in names}) if names else None


def _merge_provider_secrets(existing_raw, incoming) -> Optional[str]:
    """Apply an update to the stored secrets: masked values keep the stored one,
    empty values delete it, anything else replaces it."""
    from ..providers.auth import parse_secrets

    current = parse_secrets(existing_raw)
    if isinstance(incoming, str):
        try:
            incoming = json.loads(incoming) if incoming.strip() else {}
        except ValueError:
            raise HTTPException(status_code=422, detail="provider_secrets must be a JSON object")
    if not isinstance(incoming, dict):
        raise HTTPException(status_code=422, detail="provider_secrets must be a JSON object")
    for k, v in incoming.items():
        if v is None or (isinstance(v, str) and not v.strip()):
            current.pop(k, None)
        elif isinstance(v, str) and (v == _SECRET_MASK or is_masked(v)):
            continue
        else:
            current[k] = v if isinstance(v, str) else json.dumps(v)
    return json.dumps(current) if current else None


def _apply_provider(spec, config: dict, secrets_raw: Optional[str], base_url: Optional[str]):
    """Validate provider settings against ``spec``; move secret fields out of config.

    Returns (config, secrets_raw, base_url). ``base_url`` is rendered from the
    spec template when blank.
    """
    from ..providers.auth import parse_secrets
    from ..providers.catalog import AUTH_STYLES

    config = dict(config or {})
    secrets = parse_secrets(secrets_raw)
    for f in spec.fields:
        if f.target == "secret" and f.name in config:
            val = config.pop(f.name)
            if val:
                secrets[f.name] = val
    style = config.get("auth_style")
    if style is not None and (style not in AUTH_STYLES or style not in spec.all_auth_styles()):
        raise HTTPException(status_code=422, detail=f"auth_style must be one of {list(spec.all_auth_styles())}")
    deps = config.get("deployments")
    if deps is not None and not (isinstance(deps, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in deps.items())):
        raise HTTPException(status_code=422, detail="deployments must map model names to deployment names")
    if not (base_url or "").strip():
        try:
            base_url = spec.render_base_url(config)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
    return config, (json.dumps(secrets) if secrets else None), base_url

router = APIRouter(prefix="/admin/backends", tags=["admin-backends"])

_MODEL_OPTION_FIELDS = {"text_only", "max_context", "context_fallback"}
_MAX_CONTEXT_RANGE = (256, 10_000_000)


def _clean_model_options(raw) -> dict:
    """Validate per-model options (2.7.2) and drop entries with nothing set.

    Shape: {"<model>": {"text_only": bool, "max_context": int, "context_fallback": str}}.
    Unknown option keys are rejected so a typo cannot silently do nothing. A model
    whose options are all unset (or text_only false, the default) is dropped.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=422, detail="model_options must be an object keyed by model name")
    out: dict = {}
    for key, opts in raw.items():
        name = str(key).strip() if isinstance(key, str) else ""
        if not name or len(name) > 128:
            raise HTTPException(status_code=422, detail="model_options keys must be model names of 1-128 characters")
        if opts is None:
            continue
        if not isinstance(opts, dict):
            raise HTTPException(status_code=422, detail=f"model_options['{name}'] must be an object")
        unknown = sorted(set(opts) - _MODEL_OPTION_FIELDS)
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"model_options['{name}'] has unknown key(s): {', '.join(unknown)}",
            )
        clean: dict = {}
        text_only = opts.get("text_only")
        if text_only is not None:
            if not isinstance(text_only, bool):
                raise HTTPException(status_code=422, detail=f"model_options['{name}'].text_only must be a boolean")
            if text_only:
                clean["text_only"] = True
        max_context = opts.get("max_context")
        if max_context is not None:
            lo, hi = _MAX_CONTEXT_RANGE
            if isinstance(max_context, bool) or not isinstance(max_context, int) or not lo <= max_context <= hi:
                raise HTTPException(
                    status_code=422,
                    detail=f"model_options['{name}'].max_context must be an integer from {lo} to {hi}",
                )
            clean["max_context"] = max_context
        fallback = opts.get("context_fallback")
        if fallback is not None:
            if not isinstance(fallback, str):
                raise HTTPException(status_code=422, detail=f"model_options['{name}'].context_fallback must be a string")
            fallback = fallback.strip()
            if len(fallback) > 128:
                raise HTTPException(status_code=422, detail=f"model_options['{name}'].context_fallback is longer than 128 characters")
            if fallback == name:
                raise HTTPException(status_code=422, detail=f"model_options['{name}'].context_fallback cannot be the model itself")
            if fallback:
                clean["context_fallback"] = fallback
        if clean:
            out[name] = clean
    return out


class BackendUpdate(BaseModel):
    base_url: Optional[str] = None
    fallback_urls: Optional[List[str]] = None
    api_key: Optional[str] = None
    models: Optional[List[str]] = None
    allowed_endpoints: Optional[List[str]] = None
    metrics_url: Optional[str] = None
    dashboard_url: Optional[str] = None
    backend_type: Optional[BackendType] = None
    server_type: Optional[BackendType] = None
    # Sent by the edit form all along but silently dropped until these were declared.
    translation_mode: Optional[str] = None
    normalize_thinking: Optional[bool] = None
    # Provider catalog (2.7.0). provider_secrets is an object; masked values keep the stored ones.
    provider_id: Optional[str] = None
    provider_config: Optional[dict] = None
    provider_secrets: Optional[dict] = None
    # Per-model options (2.7.2); validated by _clean_model_options.
    model_options: Optional[dict] = None

    @model_validator(mode="before")
    @classmethod
    def _accept_server_type(cls, data):
        if isinstance(data, dict) and "server_type" in data and "backend_type" not in data:
            data = {**data, "backend_type": data["server_type"]}
        return data


def _clean_optional_url(value: Optional[str]) -> Optional[str]:
    """Blank -> None; bare host:port -> http://host:port; trailing slash dropped."""
    if value is None:
        return None
    value = str(value).strip().rstrip("/")
    if not value:
        return None
    if not value.startswith(("http://", "https://")):
        value = f"http://{value}"
    return value

@router.post("", response_model=LLMBackend)
async def register_backend(
    backend: LLMBackend,
    service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager)
) -> LLMBackend:
    try:
        # Check Licencia backend quota
        from ..licensing.entitlements import check_backend_quota
        from sqlalchemy import func, select as sa_select
        from ..models import LLMBackend
        count_res = await session.execute(sa_select(func.count()).select_from(LLMBackend))
        backend_count = count_res.scalar() or 0
        check_backend_quota(backend_count)

        # Provider catalog preset: validate, render the base URL, keep secrets out of config.
        if backend.provider_id:
            from ..providers.catalog import get_spec
            spec = get_spec(backend.provider_id)
            if spec is None:
                raise HTTPException(status_code=422, detail=f"Unknown provider_id '{backend.provider_id}'")
            backend.provider_id = spec.id
            backend.backend_type = BackendType(spec.backend_type)
            backend.provider_config, backend.provider_secrets, backend.base_url = _apply_provider(
                spec, backend.provider_config or {}, backend.provider_secrets, backend.base_url)
        else:
            backend.provider_id = None

        # Sanitize inputs
        backend.name = backend.name.strip()
        backend.base_url = backend.base_url.strip().rstrip("/")
        if not backend.base_url.startswith("http://") and not backend.base_url.startswith("https://"):
            backend.base_url = f"http://{backend.base_url}"
        if backend.api_key is not None and not str(backend.api_key).strip():
            backend.api_key = None
        # A masked key echoed back from the UI means "unchanged" -> store nothing.
        if backend.api_key is not None and is_masked(str(backend.api_key)):
            backend.api_key = None
        backend.metrics_url = _clean_optional_url(backend.metrics_url)
        backend.dashboard_url = _clean_optional_url(backend.dashboard_url)
        if not backend.allowed_endpoints:
            backend.allowed_endpoints = ["*"]
        if backend.models is None:
            backend.models = []
        backend.model_options = _clean_model_options(backend.model_options)

        new_backend = await service.register_backend(session, backend)
        await session.commit()
        await session.refresh(new_backend)

        # Attempt background auto-discovery of models if none provided
        if not new_backend.models:
            try:
                from ..services.federation_service import fetch_models_from_backend
                from ..providers.auth import backend_spec
                if backend_spec(new_backend) is not None:
                    from ..providers.runtime import list_models as provider_list_models
                    models_found, _ = await provider_list_models(new_backend)
                else:
                    async with httpx.AsyncClient() as client:
                        models_found = await fetch_models_from_backend(
                            client, new_backend.base_url, new_backend.backend_type, new_backend.api_key,
                        )
                if models_found:
                    new_backend.models = models_found
                    session.add(new_backend)
                    await session.commit()
                    await session.refresh(new_backend)
            except Exception as fe:
                logger.debug("Auto-discovery on backend register skipped: %s", fe)

        # Auto-seed pricing catalog for this provider if known
        try:
            from ..services.pricing_catalog import auto_seed_pricing_for_provider
            b_type = new_backend.backend_type.value if hasattr(new_backend.backend_type, "value") else str(new_backend.backend_type)
            await auto_seed_pricing_for_provider(session, new_backend.provider_id or b_type)
        except Exception as fe:
            logger.debug("Auto-seeding pricing for backend skipped: %s", fe)

        # Email Alert
        from ..services.email_service import get_email_service
        try:
            get_email_service().send_admin_alert_background(
                "New Backend Added",
                f"Name: {backend.name}\nType: {backend.backend_type}\nURL: {backend.base_url}"
            )
        except Exception as e:
            logger.warning("Failed to send backend alert: %s", e)
        return _masked(new_backend)
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail=f"Backend with name '{backend.name}' already exists")
    except HTTPException:
        await session.rollback()
        raise
    except Exception as e:
        await session.rollback()
        logger.error("Error registering backend %s: %s", backend.name, e)
        raise HTTPException(status_code=500, detail=f"Error registering backend: {str(e)}")

@router.get("/providers")
async def list_providers(user=Depends(current_active_user)) -> dict:
    """The provider catalog: presets, their fields and auth styles (no secrets)."""
    from ..providers.catalog import GROUPS, public_catalog

    return {"groups": list(GROUPS), "providers": public_catalog()}


@router.get("", response_model=List[LLMBackend])
async def list_backends(
    service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(current_active_user),
    pagination: tuple = Depends(pagination_params),
) -> list:
    skip, limit = pagination
    backends = await service.list_backends(session, skip=skip, limit=limit)
    return [_masked(b) for b in backends]

@router.patch("/{name}", response_model=LLMBackend)
async def update_backend(
    name: str,
    update: BackendUpdate,
    service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager)
) -> LLMBackend:
    updates = update.model_dump(exclude_unset=True) if hasattr(update, "model_dump") else update.dict(exclude_unset=True)
    updates.pop("server_type", None)
    if "backend_type" in updates and updates["backend_type"] is None:
        updates.pop("backend_type")
    # A masked api_key (e.g. "sk-...cdef" from the UI) means "no change".
    if is_masked(str(updates.get("api_key") or "")):
        updates.pop("api_key", None)
    if updates.get("translation_mode") is not None and updates["translation_mode"] not in (
        "none", "anthropic_to_openai", "openai_to_anthropic"
    ):
        raise HTTPException(status_code=422, detail="translation_mode must be none, anthropic_to_openai or openai_to_anthropic")
    for url_field in ("metrics_url", "dashboard_url"):
        if url_field in updates:
            updates[url_field] = _clean_optional_url(updates[url_field])
    if "model_options" in updates:
        updates["model_options"] = _clean_model_options(updates["model_options"])
    existing = await service.get_backend(session, name)
    if not existing:
        raise HTTPException(status_code=404, detail="Backend not found")
    if any(k in updates for k in ("provider_id", "provider_config", "provider_secrets")):
        from ..providers.catalog import get_spec
        pid = updates.get("provider_id", existing.provider_id)
        secrets_raw = existing.provider_secrets
        if "provider_secrets" in updates:
            secrets_raw = _merge_provider_secrets(existing.provider_secrets, updates["provider_secrets"] or {})
        if pid:
            spec = get_spec(pid)
            if spec is None:
                raise HTTPException(status_code=422, detail=f"Unknown provider_id '{pid}'")
            config = updates.get("provider_config")
            if config is None:
                config = existing.provider_config or {}
            config, secrets_raw, base_url = _apply_provider(
                spec, config, secrets_raw, updates.get("base_url", existing.base_url))
            updates.update(provider_id=spec.id, provider_config=config, provider_secrets=secrets_raw)
            if base_url:
                updates["base_url"] = base_url.strip().rstrip("/")
            if "provider_id" in updates and "backend_type" not in updates:
                updates["backend_type"] = BackendType(spec.backend_type)
        else:
            # Removing the preset removes its credentials too, unless new ones came with it.
            if existing.provider_id and "provider_secrets" not in updates:
                secrets_raw = None
            updates.update(provider_id=None, provider_secrets=secrets_raw,
                           provider_config=updates.get("provider_config") or {})
    old_type = getattr(existing.backend_type, "value", str(existing.backend_type))
    type_changed = False
    if "backend_type" in updates:
        new_type = getattr(updates["backend_type"], "value", str(updates["backend_type"]))
        type_changed = new_type != old_type
    backend = await service.update_backend(session, name, updates)
    if not backend:
        raise HTTPException(status_code=404, detail="Backend not found")
    await session.commit()
    await session.refresh(backend)
    if type_changed:
        from ..observability.collect.servers import drop_rate_state
        drop_rate_state(name)
    return _masked(backend)

@router.delete("/{name}")
async def delete_backend(
    name: str,
    service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager)
) -> dict:
    try:
        success = await service.delete_backend(session, name)
    except IntegrityError:
        # Any FK we didn't think to clean up (a newer dependent table, etc.)
        # should read as a conflict with a real reason, not a 500.
        await session.rollback()
        logger.exception("Failed to delete backend %s (referenced elsewhere)", name)
        raise HTTPException(
            status_code=409,
            detail=f"Backend '{name}' is still referenced by other records and could not be deleted.",
        )
    if not success:
        raise HTTPException(status_code=404, detail="Backend not found")
    await session.commit()
    return {"status": "deleted"}

# Health probing budget.
#
# A silently-dropping backend (firewalled host, dead VLAN) never sends a TCP
# reset, so every probe costs the full connect timeout.  Probing four candidate
# paths at 10s each used to cost 40s per backend, during which the request held
# a pooled DB connection and one of the browser's six per-origin sockets.  With
# several unreachable backends the admin UI and the connection pool both
# stalled.  Keep the total bounded and well under any sane client timeout.
_HEALTH_PROBE_PATHS = ["/api/tags", "/v1/models", "/health", "/"]
_HEALTH_TIMEOUT = httpx.Timeout(connect=2.0, read=3.0, write=3.0, pool=2.0)
_HEALTH_TOTAL_BUDGET = 6.0  # seconds, across all probed paths combined


def _probe_urls(url: str) -> list[tuple[str, str]]:
    """(label, absolute URL) to try, in priority order.

    A base URL may be an endpoint itself (Ray Serve app at ``/tts``), so the base
    URL as given and the server root (Ray Serve's ``/-/healthz``) count too.
    """
    from urllib.parse import urlsplit

    out = [(p, f"{url}{p}") for p in _HEALTH_PROBE_PATHS]
    parts = urlsplit(url)
    if parts.path.strip("/"):
        origin = f"{parts.scheme}://{parts.netloc}"
        out.append((parts.path, url))
        out += [(p, f"{origin}{p}") for p in ("/-/healthz", "/health", "/")]
    seen, uniq = set(), []
    for label, u in out:
        if u not in seen:
            seen.add(u)
            uniq.append((label, u))
    return uniq


async def _probe_backend(url: str) -> Optional[tuple]:
    """Probe every candidate path at once within one overall deadline.

    Returns (path, status_code) for the highest-priority path that answered
    below 500, or None if nothing answered before the budget expired.
    """
    candidates = _probe_urls(url)
    results: dict[int, int] = {}
    try:
        async with asyncio.timeout(_HEALTH_TOTAL_BUDGET):
            async with httpx.AsyncClient(timeout=_HEALTH_TIMEOUT) as client:
                async def _one(i: int, target: str) -> None:
                    try:
                        r = await client.get(target)
                    except Exception:
                        return
                    if r.status_code < 500:
                        results[i] = r.status_code

                await asyncio.gather(*(_one(i, u) for i, (_, u) in enumerate(candidates)))
    except (TimeoutError, asyncio.TimeoutError):
        pass
    except Exception:
        pass
    if not results:
        return None
    best = min(results)
    return candidates[best][0], results[best]


@router.get("/{name}/health")
async def backend_health(
    name: str,
    service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager)
) -> dict:
    backend = await service.get_backend(session, name)
    if not backend:
        raise HTTPException(status_code=404, detail=f"Backend '{name}' not found")

    # Copy everything needed off the ORM object, then hand the pooled DB
    # connection back before doing any network I/O.  Otherwise a slow or
    # unreachable backend pins a connection for the whole probe, and enough
    # concurrent probes exhaust the pool (pool_size=10, max_overflow=20).
    base_url = backend.base_url
    backend_type = backend.backend_type.value
    models = backend.models
    snapshot = backend.model_copy()
    await session.close()

    from ..providers.runtime import health as provider_health
    adapter_result = await provider_health(snapshot)
    if adapter_result is not None:
        return {"backend": name, "base_url": base_url, "backend_type": backend_type,
                "models": adapter_result.pop("models", None) or models, **adapter_result}

    result = await _probe_backend(base_url.rstrip("/"))

    if result is not None:
        path, http_status = result
        return {
            "backend": name,
            "status": "healthy",
            "base_url": base_url,
            "backend_type": backend_type,
            "checked_path": path,
            "http_status": http_status,
            "models": models,
        }

    return {
        "backend": name,
        "status": "unreachable",
        "base_url": base_url,
        "backend_type": backend_type,
        "models": models,
    }

@router.post("/{name}/sync-models")
async def sync_backend_models(
    name: str,
    service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager)
) -> dict:
    import httpx
    backend = await service.get_backend(session, name)
    if not backend:
        raise HTTPException(status_code=404, detail=f"Backend '{name}' not found")

    url = backend.base_url.rstrip('/')
    models_found = []
    tried = ""

    btype = backend.backend_type if isinstance(backend.backend_type, BackendType) else BackendType(backend.backend_type)
    from ..providers.auth import backend_spec
    if backend_spec(backend) is not None:
        from ..providers.runtime import list_models as provider_list_models
        try:
            models_found, tried = await provider_list_models(backend)
        except Exception as e:
            logger.error("Provider model list failed for %s: %s", name, e)
            raise HTTPException(status_code=502, detail=f"Backend '{name}' model list failed: {str(e)[:300]}")
        if not models_found:
            return {"backend": name, "synced": False, "skipped": True,
                    "models": list(backend.models or []), "count": len(backend.models or []),
                    "reason": f"{tried}: no model list; configured models kept"}
        await service.update_backend(session, name, {"models": models_found})
        await session.commit()
        return {"backend": name, "synced": True, "models": models_found, "count": len(models_found)}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if btype == BackendType.OLLAMA:
                tried = f"{url}/api/tags"
                r = await client.get(tried)
                if r.status_code == 200:
                    data = r.json()
                    models_found = [m["name"] for m in data.get("models", [])]
            else:
                # Every other type is listed through the OpenAI-compatible GET /v1/models
                # (Ray Serve, SGLang, TGI, NIM, ... included, not only vLLM/OpenAI).
                headers = {}
                key = backend.api_key
                if key:
                    key = key.get_secret_value() if hasattr(key, "get_secret_value") else key
                    headers["Authorization"] = f"Bearer {key}"
                tried = openai_models_url(url)
                r = await client.get(tried, headers=headers)
                if r.status_code == 200:
                    data = r.json()
                    models_found = [m["id"] for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
                if not models_found and btype == BackendType.RAY_SERVE:
                    # Custom Ray Serve apps (TTS, ASR, embeddings) have no /v1/models; the
                    # Serve proxy's GET /-/routes maps route prefixes to application names.
                    routes_url = ray_serve_routes_url(url)
                    rr = await client.get(routes_url, headers=headers)
                    if rr.status_code == 200:
                        apps = ray_serve_apps(rr.json(), url)
                        if apps:
                            models_found, tried, r = apps, routes_url, rr
    except Exception as e:
        logger.error("Failed to reach backend %s: %s", name, e)
        raise HTTPException(status_code=502, detail=f"Backend '{name}' unreachable at {tried or url}")

    if models_found:
        await service.update_backend(session, name, {"models": models_found})
        await session.commit()
        return {"backend": name, "synced": True, "models": models_found, "count": len(models_found)}
    if r.status_code in (404, 405):
        # The base URL is an endpoint (e.g. a Ray Serve TTS app at /tts) with no model
        # list. That is a valid server: keep its configured models and say so.
        return {"backend": name, "synced": False, "skipped": True,
                "models": list(backend.models or []), "count": len(backend.models or []),
                "reason": f"no model list at {tried} (HTTP {r.status_code}); configured models kept"}
    # Reachable but returned no usable model list. Report it as a failure so the
    # UI says so, instead of a 200 the admin page rendered as "Success".
    raise HTTPException(
        status_code=502,
        detail=(f"Backend '{name}' returned no model list (GET {tried} -> HTTP {r.status_code}). "
                "Check its base URL and API key; a server without /v1/models (e.g. a TTS-only "
                "endpoint) needs its model names entered by hand."),
    )

class ModelNameRequest(BaseModel):
    name: str

@router.post("/{name}/pull")
async def pull_backend_model(
    name: str,
    req: ModelNameRequest,
    service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin)
) -> StreamingResponse:
    import httpx
    import json
    from fastapi.responses import StreamingResponse
    backend = await service.get_backend(session, name)
    if not backend:
        raise HTTPException(status_code=404, detail=f"Backend '{name}' not found")

    url = backend.base_url.rstrip('/')
    btype = backend.backend_type.value if hasattr(backend.backend_type, 'value') else backend.backend_type
    if btype != "ollama":
        raise HTTPException(status_code=400, detail="Pulling models is only supported for Ollama backends")
    raw_api_key = None
    if backend.api_key:
        raw_api_key = backend.api_key.get_secret_value() if hasattr(backend.api_key, 'get_secret_value') else backend.api_key
    await session.close()

    async def stream_pull():
        async with httpx.AsyncClient(timeout=300.0) as client:
            headers = {}
            if raw_api_key:
                 headers["Authorization"] = f"Bearer {raw_api_key}"
            try:
                async with client.stream("POST", f"{url}/api/pull", json={"name": req.name, "stream": True}, headers=headers) as response:
                    if response.status_code >= 400:
                        err_bytes = await response.aread()
                        err_msg = err_bytes.decode("utf-8", errors="ignore").strip() or "Backend returned an error"
                        logger.warning("Backend pull failed (%d): %s", response.status_code, err_msg)
                        yield json.dumps({"error": err_msg}) + "\n"
                        return
                    async for chunk in response.aiter_text():
                        yield chunk
            except Exception as e:
                yield json.dumps({"error": "Backend unreachable"}) + "\n"

    return StreamingResponse(stream_pull(), media_type="application/x-ndjson")

@router.delete("/{name}/models/{model_name:path}")
async def delete_backend_model(
    name: str,
    model_name: str,
    service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin)
) -> dict:
    import httpx
    backend = await service.get_backend(session, name)
    if not backend:
        raise HTTPException(status_code=404, detail=f"Backend '{name}' not found")

    url = backend.base_url.rstrip('/')
    btype = backend.backend_type.value if hasattr(backend.backend_type, 'value') else backend.backend_type
    if btype != "ollama":
        raise HTTPException(status_code=400, detail="Deleting models is only supported for Ollama backends")

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            headers = {}
            if backend.api_key:
                 headers["Authorization"] = f"Bearer {backend.api_key.get_secret_value() if hasattr(backend.api_key, 'get_secret_value') else backend.api_key}"
            r = await client.request("DELETE", f"{url}/api/delete", json={"name": model_name}, headers=headers)
            if r.status_code >= 400:
                raise HTTPException(status_code=r.status_code, detail="Backend returned an error")
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to reach backend %s: %s", name, e)
        raise HTTPException(status_code=502, detail="Backend unreachable")

    if backend.models and model_name in backend.models:
        new_models = [m for m in backend.models if m != model_name]
        await service.update_backend(session, name, {"models": new_models})
        await session.commit()

    return {"status": "deleted", "model": model_name}


@router.post("/encrypt-keys")
async def encrypt_backend_keys(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict:
    """Lazily upgrade legacy plaintext backend api_keys to encrypted storage."""
    try:
        upgraded = await upgrade_plaintext_keys(session)
    except Exception as e:
        logger.error("Backend api_key upgrade failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Key upgrade failed: {e}")
    return {"status": "ok", "upgraded": upgraded, "count": len(upgraded)}


# "Backends" are presented as "model servers". The same handlers (and guards)
# are served under /admin/servers; /admin/backends stays for existing clients
# and is marked deprecated in the OpenAPI schema.
servers_router = APIRouter(prefix="/admin/servers", tags=["admin-servers"])
for _route in list(router.routes):
    if isinstance(_route, APIRoute):
        servers_router.add_api_route(
            _route.path[len(router.prefix):],
            _route.endpoint,
            methods=sorted(_route.methods),
            response_model=_route.response_model,
            status_code=_route.status_code,
            name=f"{_route.name}__server",
        )
        _route.deprecated = True
