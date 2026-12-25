from fastapi import APIRouter, Request, Depends, HTTPException
from starlette.background import BackgroundTask
from fastapi.responses import StreamingResponse, JSONResponse
import httpx
import logging
from sqlalchemy.ext.asyncio import AsyncSession
from opentelemetry import trace
import time
import json

logger = logging.getLogger(__name__)


def _record_cache_usage_from_chunks(chunks: list[bytes] | None, is_streaming: bool) -> None:
    """Safely record upstream APC cache usage from non-streaming JSON or final SSE chunks."""
    if not chunks:
        return
    try:
        from ..context.manager import record_upstream_cache_usage
        if not is_streaming:
            data = json.loads(b"".join(chunks).decode("utf-8", errors="ignore"))
            if isinstance(data, dict) and isinstance(data.get("usage"), dict):
                record_upstream_cache_usage(data["usage"])
            return
        raw = b"".join(chunks[-16:]).decode("utf-8", errors="ignore")
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload_str = line[5:].strip()
            if not payload_str or payload_str == "[DONE]":
                continue
            try:
                ev = json.loads(payload_str)
            except ValueError:
                continue
            if isinstance(ev, dict) and isinstance(ev.get("usage"), dict):
                record_upstream_cache_usage(ev["usage"])
                return
    except Exception:
        pass

from ..services import ConfigService, get_config_service
from ..database import get_session
from ..telemetry import record_request_metrics, stream_with_telemetry, flatten_attributes, PhoenixTraceManager
from ..observability.collect.requests import finish_open_tracker, track_dispatch, track_done
from ..observability.collect.usage import inject_stream_usage
from ..observability.export.semconv import set_llm_attributes
from ..proxy_helpers import (
    backend_type_name,
    served_model_of,
    passthrough_response_headers,
    get_owner_id_from_request,
    apply_rate_limit,
    release_rate_limit_on_completion,
    check_owner_permissions,
    build_backend_auth_headers,
    get_target_backend,
    try_backend_with_fallback,
    try_with_cross_provider_fallback,
    with_backend_auth,
    _get_all_urls,
    clean_target_url,
)
from ..auth.users import set_ui_user
from ..optimizations import try_fast_path
from ..services.url_ledger import record_routed_url
from ..translation import translate_request_body

router = APIRouter(tags=["v2-proxy"], dependencies=[Depends(set_ui_user)])


@router.get("/v1/models")
@release_rate_limit_on_completion
async def get_federated_models(
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Federated discoverable model catalog in standard OpenAI format."""
    await apply_rate_limit(request)
    backends = await config_service.list_backends(session)
    models_set = set()
    models_list = []

    for backend in backends:
        for model in backend.models:
            if model not in models_set:
                models_set.add(model)
                models_list.append({
                    "id": model,
                    "object": "model",
                    "created": int(backend.created_at.timestamp()),
                    "owned_by": backend.name,
                })
    return {"object": "list", "data": models_list}


@router.api_route("/v1/models", methods=["POST", "PUT", "DELETE", "PATCH"], include_in_schema=False)
async def disallow_v2_models_mutations() -> None:
    """Explicitly reject non-GET methods on /v1/models before catch-all dynamic routes."""
    raise HTTPException(
        status_code=405,
        detail="Method Not Allowed on /v1/models; use GET",
        headers={"Allow": "GET"},
    )


@router.api_route("/direct/{backend_name}/{path:path}", methods=["GET"])
@router.api_route("/direct/{backend_name}/{path:path}", methods=["POST"])
@router.api_route("/direct/{backend_name}/{path:path}", methods=["PUT"])
@router.api_route("/direct/{backend_name}/{path:path}", methods=["DELETE"])
@router.api_route("/direct/{backend_name}/{path:path}", methods=["PATCH"])
@release_rate_limit_on_completion
async def direct_proxy(
    backend_name: str,
    path: str,
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
):
    """Direct Proxy: routes /direct/{backend_name}/{path} to the named backend."""
    await apply_rate_limit(request)

    body = None
    model = None
    if request.method in ["POST", "PUT", "PATCH"]:
        try:
            body = await request.json()
            model = body.get("model") if isinstance(body, dict) else None
        except (json.JSONDecodeError, ValueError):
            pass

    owner_id, is_admin_ui = get_owner_id_from_request(request)

    # Guardrails run here too — /direct is an operator-facing escape hatch around
    # *model selection*, not around content safety. Without this, the path that the
    # Port Access tab exists to police (traffic that dodges the gateway's routing)
    # was also dodging the gateway's scanning, while README claimed every prompt is
    # scrubbed before reaching upstream models.
    if isinstance(body, dict) and "messages" in body:
        enable_guardrails = await config_service.get_setting(session, "ENABLE_GUARDRAILS", "false")
        if str(enable_guardrails).lower() == "true":
            from ..services.guardrails_service import (
                evaluate_guardrail, GuardrailPhase, enabled_guardrail_packs,
            )
            sensitivity = await config_service.get_setting(session, "GUARDRAIL_SENSITIVITY", "medium")
            packs = await enabled_guardrail_packs(session, config_service=config_service)
            decision = evaluate_guardrail(
                GuardrailPhase.PRE_CALL,
                body["messages"],
                sensitivity=sensitivity,
                enabled_packs=packs,
            )
            if not decision.is_allowed:
                logger.warning("Guardrail blocked /direct request: %s", decision.matches)
                raise HTTPException(status_code=400, detail=f"Guardrail violation: {decision.reason}")
            from ..services.guardrail_external import evaluate_external_guardrail, is_external_guardrail_enabled
            if is_external_guardrail_enabled():
                from ..services.guardrails_service import _extract_messages_text
                ext_dec = await evaluate_external_guardrail(
                    GuardrailPhase.PRE_CALL,
                    _extract_messages_text(body["messages"]),
                    model=model or "",
                    owner_id=owner_id,
                )
                if not ext_dec.is_allowed:
                    logger.warning("External guardrail blocked /direct request: %s", ext_dec.matches)
                    raise HTTPException(status_code=400, detail=f"Guardrail violation: {ext_dec.reason}")

    backend = await config_service.get_backend(session, backend_name)
    if not backend:
        raise HTTPException(status_code=404, detail=f"Backend '{backend_name}' not found")

    # Direct mode targets one named backend explicitly, so there is no model
    # alias to resolve and therefore no fallback chain. The provider and legacy
    # routes set this while resolving aliases; it was never set here, so every
    # /direct/... request raised NameError and returned 500.
    fallback_chain_id = None
    # Direct mode neither consults nor populates the response cache.

    # 1. Fast-Path Optimization check
    enable_fast_path = await config_service.get_setting(session, "ENABLE_FAST_PATH_OPTIMIZATIONS", "false")
    if str(enable_fast_path).lower() == "true":
        fast_response = await try_fast_path(body, path)
        if fast_response:
            return fast_response

    # 2. Protocol Translation request mapping
    enable_translation = await config_service.get_setting(session, "ENABLE_PROTOCOL_TRANSLATION", "false")
    translation_mode = "none"
    if str(enable_translation).lower() == "true" and hasattr(backend, "translation_mode"):
        translation_mode = backend.translation_mode
        if translation_mode != "none":
            body = translate_request_body(translation_mode, body)
            if isinstance(body, dict):
                model = body.get("model", model)

    if not is_admin_ui:
        await check_owner_permissions(session, owner_id, backend, path, model)

    provider = backend.backend_type.value if hasattr(backend.backend_type, "value") else str(backend.backend_type)
    tenant_tracer = PhoenixTraceManager.get_tracer(owner_id, provider)
    headers = await build_backend_auth_headers(request, backend, session, owner_id, provider)

    tracker = None  # live-stats handle, set once the request is dispatched
    span_name = f"direct {model}" if model else "llm_request_direct"
    span = PhoenixTraceManager.start_root_span(owner_id, provider, span_name)
    try:
        span.set_attribute("openinference.span.kind", "LLM")
        if model:
            span.set_attribute("llm.model_name", model)
        span.set_attribute("http.method", request.method)
        from ..services.agent_detector import detect_client
        agent_name, agent_version = detect_client(request.headers)
        span.set_attribute("agent.client", agent_name)
        span.set_attribute("agent.version", agent_version)
        span.set_attribute("owner.id", owner_id)
        span.set_attribute("backend.name", backend.name)
        span.set_attribute("backend.url", backend.base_url)
        span.set_attribute("routing_mode", "direct")
        span.set_attribute("model", model or "unknown")
        span.set_attribute("provider", provider)
        span.set_attribute("translation_mode", translation_mode)

        if isinstance(body, dict):
            messages = body.get("messages", [])
            prompt = body.get("prompt")
            if messages:
                input_val = json.dumps(messages) if isinstance(messages, (list, dict)) else str(messages)
                span.set_attribute("llm.input_messages", input_val)
                span.set_attribute("input.value", input_val)
                span.set_attribute("input.mime_type", "application/json")
            elif prompt:
                span.set_attribute("input.value", str(prompt))
                span.set_attribute("input.mime_type", "text/plain")
            params = {k: v for k, v in body.items() if k not in ("messages", "model", "prompt")}
            if params:
                span.set_attribute("llm.invocation_parameters", json.dumps(params))

        start_time = time.time()
        raw_body = None
        if not body and request.method in ["POST", "PUT", "PATCH"]:
            raw_body = await request.body()

        is_retry = await config_service.get_setting(session, "ENABLE_RETRY_BACKOFF", "false")
        enable_retry = str(is_retry).lower() == "true"

        # Determine thinking block normalization setting
        enable_thinking_global = await config_service.get_setting(session, "ENABLE_THINKING_NORMALIZATION", "false")
        normalize_thinking = (str(enable_thinking_global).lower() == "true")
        if hasattr(backend, "normalize_thinking") and backend.normalize_thinking:
            normalize_thinking = True

        body = inject_stream_usage(body, backend_type_name(backend))
        from ..services import client_profiles
        client_profile = await client_profiles.resolve(session, config_service, agent_name, owner_id)
        body, _profile_applied = client_profiles.apply_request(body, client_profile, style="openai")
        if _profile_applied:
            span.set_attribute("client.profile", ",".join(_profile_applied))
        normalize_thinking, _strip_thinking = client_profiles.stream_flags(client_profile, normalize_thinking)
        from ..services import multimodal_recovery
        _image_ctx = {"request": request, "session": session, "config_service": config_service,
                      "owner_id": owner_id}
        body, _ = await multimodal_recovery.prepare(body, server=backend.name, model=model, ctx=_image_ctx)
        from ..services import audio_bridge
        _tts_plan = None
        if isinstance(body, dict) and audio_bridge.wants_audio(body):
            _acfg = await audio_bridge.load_config(session, config_service)
            if audio_bridge.should_synthesize(_acfg, body, target_model=model, path=path):
                body, _tts_plan = audio_bridge.plan_tts(body, _acfg)
        set_llm_attributes(
            span, model=model or "unknown", provider=provider, operation="chat",
            server_name=backend.name, server_type=backend_type_name(backend), user_id=owner_id,
        )
        from ..observability.agents import extract_run_context
        run_ctx = extract_run_context(request.headers, body if isinstance(body, dict) else None,
                                      agent_name, owner_id)
        tracker = track_dispatch(backend.name, backend_type_name(backend), model or "unknown",
                                 run_ctx=run_ctx, capture_body=body if isinstance(body, dict) else None)

        _replayed = False  # set when a recovery hook re-sent a different body
        try:
            _primary_backend = backend
            r, used_url, backend, client = await try_with_cross_provider_fallback(
                backend, path, request.method, headers, body, raw_body, session, config_service,
                fallback_chain_id=fallback_chain_id, enable_retry=enable_retry, owner_id=owner_id,
            )
            if backend is not _primary_backend:
                # A chain target answered: replays below must carry its key, not the primary's.
                headers = await with_backend_auth(headers, backend, session, owner_id, backend_type_name(backend))
            if r.status_code >= 400 and isinstance(body, dict) and "messages" in body:
                img_retry = await multimodal_recovery.retry_without_images(
                    client=client, r=r, used_url=used_url, body=body, path=path, model=model,
                    backend=backend, headers=headers, ctx=_image_ctx,
                )
                if img_retry is not None:
                    r, used_url, client = img_retry.response, img_retry.used_url, img_retry.client
                    _replayed = img_retry.recovered
            if r.status_code == 200 and not _replayed and _tts_plan is None:
                from ..services import empty_reply_recovery
                empty_retry = await empty_reply_recovery.retry_if_empty(
                    client=client, r=r, used_url=used_url, body=body, path=path, model=model,
                    backend=backend, headers=headers,
                )
                if empty_retry is not None:
                    r, used_url, client = empty_retry.response, empty_retry.used_url, empty_retry.client
            served_model = served_model_of(r, model or "unknown")
            tracker.retarget(backend.name, backend_type_name(backend), served_model)
            target_url = clean_target_url(used_url, path)
            span.set_attribute("http.url", target_url)
            span.set_attribute("backend.used_url", used_url)
            # Remember the upstream URL the gateway actually used, so the Port-Access panel
            # can tell gateway traffic from someone hitting the model port directly.
            record_routed_url(used_url, request=request, owner_id=owner_id, model=model)

            api_key_hash = getattr(request.state.user, "key_hash", None) if hasattr(request.state, "user") else None
            enable_spend = await config_service.get_setting(session, "ENABLE_SPEND_TRACKING", "true")
            is_streaming = isinstance(body, dict) and body.get("stream", False)

            async def on_stream_complete(in_tokens: int, out_tokens: int, chunks: list[bytes], cancelled: bool = False):
                _record_cache_usage_from_chunks(chunks, is_streaming)
                if str(enable_spend).lower() == "true":
                    try:
                        from ..services.spend_service import (
                            enqueue_spend,
                            is_async_spend_flush_enabled,
                            record_spend,
                        )
                        queued = False
                        if is_async_spend_flush_enabled():
                            queued = await enqueue_spend(
                                None,
                                owner_id=owner_id,
                                api_key_hash=api_key_hash,
                                model=model or "unknown",
                                provider=provider or "unknown",
                                input_tokens=in_tokens,
                                output_tokens=out_tokens,
                            )
                        if not queued:
                            from ..database import get_session_context
                            async with get_session_context() as db_sess:
                                await record_spend(
                                    db_sess,
                                    owner_id=owner_id,
                                    api_key_hash=api_key_hash,
                                    model=model or "unknown",
                                    provider=provider or "unknown",
                                    input_tokens=in_tokens,
                                    output_tokens=out_tokens,
                                )
                                await db_sess.commit()
                    except Exception as e:
                        logger.warning("Failed to record spend: %s", e)


            from ..proxy_helpers import output_guardrail_kwargs, output_pii_kwargs
            _gen = stream_with_telemetry(
                r, start_time, used_url, served_model, path, owner_id, span, client,
                translation_mode=translation_mode, normalize_thinking=normalize_thinking,
                strip_thinking=_strip_thinking,
                on_complete=on_stream_complete,
                server_name=backend.name, server_type=backend_type_name(backend), tracker=tracker,
                **{**(await output_guardrail_kwargs(session, model=served_model)),
                   **(await output_pii_kwargs(session, model=served_model, owner_id=owner_id))},
            )
            _resp_headers = passthrough_response_headers(r.headers)
            if (
                r.status_code == 200
                and is_streaming
                and isinstance(body, dict)
                and body.get("tools")
                and translation_mode == "none"
                and _tts_plan is None
                and "text/event-stream" in (r.headers.get("content-type") or "").lower()
            ):
                from ..services import tool_name_guard
                _gen = tool_name_guard.guard_sse_stream(_gen, body=body, model=served_model)
            if _tts_plan is not None and translation_mode == "none":
                _gen = audio_bridge.wrap_response(_gen, _tts_plan, status_code=r.status_code, **_image_ctx)
                _resp_headers[audio_bridge.TTS_HEADER] = _tts_plan["model"]
            return StreamingResponse(
                _gen,
                status_code=r.status_code,
                headers=_resp_headers,
                background=BackgroundTask(finish_open_tracker, tracker),
            )

        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RequestError) as exc:
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(exc)))
            duration = time.time() - start_time
            track_done(tracker, success=False, status_code=502, error_type="upstream_failure")
            record_request_metrics(
                backend_url=backend.base_url, model=model or "unknown",
                endpoint_uri=path, user_name=owner_id, success=False, request_duration=duration,
                server=backend.name, server_type=backend_type_name(backend),
            )
            span.end()
            logger.error("All backend URLs failed: %s. Last error: %s", _get_all_urls(backend), exc)
            raise HTTPException(
                status_code=502,
                detail="All backend URLs failed",
            )

    except Exception as e:
        if tracker is not None and not tracker.finished:
            track_done(tracker, success=False, status_code=500, error_type="upstream_failure")
            record_request_metrics(
                backend_url=backend.base_url, model=model or "unknown", endpoint_uri=path,
                user_name=owner_id, success=False, request_duration=time.time() - start_time,
                server=backend.name, server_type=backend_type_name(backend),
            )
        if span.is_recording():
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
            span.end()
        raise


@router.get("/provider/{provider}/api/tags")
@release_rate_limit_on_completion
async def aggregate_v2_ollama_tags(
    provider: str,
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Federated Aggregation: provider-scoped /api/tags."""
    is_enabled = await config_service.get_setting(session, "ENABLE_MODEL_FEDERATION", "false")
    if str(is_enabled).lower() != "true":
        raise HTTPException(status_code=404, detail="Federation disabled. Query /direct/{backend}/api/tags instead.")

    await apply_rate_limit(request)

    backends = await config_service.list_backends(session)
    models_set: set = set()
    models_list = []

    for backend in backends:
        if backend.backend_type.value == provider or backend.backend_type == provider:
            for model in backend.models:
                if model not in models_set:
                    models_set.add(model)
                    models_list.append({
                        "name": model,
                        "model": model,
                        "modified_at": backend.updated_at.isoformat() if backend.updated_at else backend.created_at.isoformat(),
                        "size": 0,
                        "digest": f"federated-{provider}",
                        "details": {
                            "parent_model": "",
                            "format": "gguf",
                            "family": "federated",
                            "families": ["federated"],
                            "parameter_size": "unknown",
                            "quantization_level": "unknown",
                        },
                    })
    return {"models": models_list}


@router.get("/provider/{provider}/v1/models")
@release_rate_limit_on_completion
async def aggregate_v2_openai_models(
    provider: str,
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Federated Aggregation: provider-scoped /v1/models."""
    is_enabled = await config_service.get_setting(session, "ENABLE_MODEL_FEDERATION", "false")
    if str(is_enabled).lower() != "true":
        raise HTTPException(status_code=404, detail="Federation disabled. Query /direct/{backend}/v1/models instead.")

    await apply_rate_limit(request)

    backends = await config_service.list_backends(session)
    models_set: set = set()
    models_list = []

    for backend in backends:
        if backend.backend_type.value == provider or backend.backend_type == provider:
            for model in backend.models:
                if model not in models_set:
                    models_set.add(model)
                    models_list.append({
                        "id": model,
                        "object": "model",
                        "created": int(backend.created_at.timestamp()),
                        "owned_by": backend.name,
                    })
    return {"object": "list", "data": models_list}


@router.api_route("/provider/{provider}/v1/models", methods=["POST", "PUT", "DELETE", "PATCH"], include_in_schema=False)
async def disallow_provider_models_mutations(provider: str) -> None:
    """Explicitly reject non-GET methods on /provider/{provider}/v1/models."""
    raise HTTPException(
        status_code=405,
        detail=f"Method Not Allowed on /provider/{provider}/v1/models; use GET",
        headers={"Allow": "GET"},
    )


@router.api_route("/provider/{provider}/{path:path}", methods=["GET"])
@router.api_route("/provider/{provider}/{path:path}", methods=["POST"])
@router.api_route("/provider/{provider}/{path:path}", methods=["PUT"])
@router.api_route("/provider/{provider}/{path:path}", methods=["DELETE"])
@router.api_route("/provider/{provider}/{path:path}", methods=["PATCH"])
@release_rate_limit_on_completion
async def dynamic_proxy(
    provider: str,
    path: str,
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """Flexible Proxy (v2): routes /provider/{provider}/{path} to the appropriate backend."""
    await apply_rate_limit(request)

    body = None
    model = None
    if request.method in ["POST", "PUT", "PATCH"]:
        try:
            body = await request.json()
            model = body.get("model") if isinstance(body, dict) else None
        except (json.JSONDecodeError, ValueError):
            pass

    if not model and "chat/completions" in path and request.method == "POST":
        raise HTTPException(status_code=400, detail="Model field is required in body")

    # 0. Alias resolution
    fallback_chain_id = None
    if model:
        try:
            from ..services.fallback_service import resolve_alias
            alias_b, real_m, fallback_chain_id = await resolve_alias(session, model)
            if alias_b or real_m != model:
                model = real_m
                if isinstance(body, dict):
                    body["model"] = real_m
        except Exception as e:
            logger.debug("Alias resolution error: %s", e)

    # 0a. Complexity / intelligent optimizer auto-routing
    if model and model.lower() in ("auto", "smart-route", "auto-router"):
        from ..routing.model_optimizer import resolve_auto_model
        early_owner, _ = get_owner_id_from_request(request)
        early_kh = getattr(getattr(request.state, "user", None), "key_hash", None)
        model, opt_backend = await resolve_auto_model(
            request=request,
            session=session,
            config_service=config_service,
            model=model,
            body=body if isinstance(body, dict) else None,
            owner_id=early_owner,
            api_key_hash=early_kh if isinstance(early_kh, str) else None,
            provider=provider,
        )
        if opt_backend and not provider:
            provider = opt_backend

    owner_id, is_admin_ui = get_owner_id_from_request(request)

    # 0a. Budget enforcement
    enable_budget = await config_service.get_setting(session, "ENABLE_BUDGET_ENFORCEMENT", "true")
    if str(enable_budget).lower() == "true":
        from ..services.spend_authority import authorize_request
        api_key_hash = getattr(request.state.user, "key_hash", None) if hasattr(request.state, "user") else None
        await authorize_request(request, session, owner_id, api_key_hash,
                                model or "unknown", provider, body)

    # 0. Multimodal inlining
    from ..services.image_inliner import inline_remote_images
    if isinstance(body, dict) and "messages" in body:
        try:
            body["messages"] = await inline_remote_images(body["messages"])
        except Exception as e:
            logger.debug("Image inlining skipped: %s", e)

    # 0b. Guardrails & PII redaction
    if isinstance(body, dict) and "messages" in body:
        enable_guardrails = await config_service.get_setting(session, "ENABLE_GUARDRAILS", "false")
        if str(enable_guardrails).lower() == "true":
            from ..services.guardrails_service import (
                evaluate_guardrail, GuardrailPhase, enabled_guardrail_packs,
            )
            sensitivity = await config_service.get_setting(session, "GUARDRAIL_SENSITIVITY", "medium")
            packs = await enabled_guardrail_packs(session, config_service=config_service)
            decision = evaluate_guardrail(
                GuardrailPhase.PRE_CALL,
                body["messages"],
                sensitivity=sensitivity,
                enabled_packs=packs,
            )
            if not decision.is_allowed:
                logger.warning("Guardrail blocked request: %s", decision.matches)
                raise HTTPException(status_code=400, detail=f"Guardrail violation: {decision.reason}")
            from ..services.guardrail_external import evaluate_external_guardrail, is_external_guardrail_enabled
            if is_external_guardrail_enabled():
                from ..services.guardrails_service import _extract_messages_text
                ext_dec = await evaluate_external_guardrail(
                    GuardrailPhase.PRE_CALL,
                    _extract_messages_text(body["messages"]),
                    model=model or "",
                    owner_id=owner_id,
                )
                if not ext_dec.is_allowed:
                    logger.warning("External guardrail blocked request: %s", ext_dec.matches)
                    raise HTTPException(status_code=400, detail=f"Guardrail violation: {ext_dec.reason}")

        enable_pii = await config_service.get_setting(session, "ENABLE_PII_MASKING", "false")
        if str(enable_pii).lower() == "true":
            from ..services.pii_service import get_pii_scanner_async
            scanner = await get_pii_scanner_async(session)
            redacted, pii_matches = scanner.scan_messages(body["messages"])
            if pii_matches:
                body["messages"] = redacted

        from ..services.prompt_validation_service import validate_prompt
        verdict = await validate_prompt(session, body.get("messages", []),
                                        owner_id=owner_id, model=model or "")
        if not verdict.get("ok", True) and verdict.get("action") == "block":
            raise HTTPException(status_code=400,
                                detail=f"Semantic prompt validation: {verdict.get('reason', 'blocked')}")

    # 1. Fast-Path Optimization check
    enable_fast_path = await config_service.get_setting(session, "ENABLE_FAST_PATH_OPTIMIZATIONS", "false")
    if str(enable_fast_path).lower() == "true":
        fast_response = await try_fast_path(body, path)
        if fast_response:
            return fast_response

    # vLLM prefix-cache isolation salt, computed before routing so prefix_aware
    # affinity keys are partitioned exactly like vLLM's cache (only when on).
    from ..services import cache_service
    _key_hash = getattr(getattr(request.state, "user", None), "key_hash", None)
    _key_hash = _key_hash if isinstance(_key_hash, str) else None
    _vllm_salt = None
    if (isinstance(body, dict) and "cache_salt" not in body
            and str(await config_service.get_setting(session, "VLLM_CACHE_SALT", "false")).lower() == "true"):
        _vllm_salt = cache_service.upstream_salt(owner_id, _key_hash,
                                                 await cache_service.scope_setting(session, config_service))

    from ..routing import decision as route_decision
    from ..routing.prefix_aware import AffinityRequest, session_from_headers
    route_decision.begin()
    backend = await get_target_backend(
        model or "unknown",
        config_service,
        session,
        provider=provider,
        owner_id=owner_id if not is_admin_ui else None,
        messages=body.get("messages", []) if isinstance(body, dict) else None,
        body=body if isinstance(body, dict) else None,
        affinity=AffinityRequest(
            salt=(body.get("cache_salt") if isinstance(body, dict) else None) or _vllm_salt,
            session_id=session_from_headers(request.headers),
            tenant=str(owner_id or "")),
    )

    # 2. Protocol Translation request mapping
    enable_translation = await config_service.get_setting(session, "ENABLE_PROTOCOL_TRANSLATION", "false")
    translation_mode = "none"
    if str(enable_translation).lower() == "true" and hasattr(backend, "translation_mode"):
        translation_mode = backend.translation_mode
        if translation_mode != "none":
            body = translate_request_body(translation_mode, body)
            if isinstance(body, dict):
                model = body.get("model", model)

    tenant_tracer = PhoenixTraceManager.get_tracer(owner_id, provider)
    tracker = None  # live-stats handle, set once the request is dispatched
    span_name = f"chat {model}" if model else "llm_request"
    span = PhoenixTraceManager.start_root_span(owner_id, provider, span_name)

    try:
        span.set_attribute("openinference.span.kind", "LLM")
        if model:
            span.set_attribute("llm.model_name", model)
        span.set_attribute("http.method", request.method)
        from ..services.agent_detector import detect_client
        agent_name, agent_version = detect_client(request.headers)
        span.set_attribute("agent.client", agent_name)
        span.set_attribute("agent.version", agent_version)
        span.set_attribute("http.url", str(request.url))
        span.set_attribute("owner.id", owner_id)
        span.set_attribute("provider", provider)
        span.set_attribute("model", model or "unknown")
        span.set_attribute("endpoint", path)
        span.set_attribute("backend.name", backend.name)
        span.set_attribute("backend.url", backend.base_url)
        span.set_attribute("backend.type", str(backend.backend_type.value) if hasattr(backend.backend_type, "value") else str(backend.backend_type))
        span.set_attribute("translation_mode", translation_mode)

        if not is_admin_ui:
            await check_owner_permissions(session, owner_id, backend, path, model)

        # Cache lookup only once the caller may use this model and endpoint,
        # scoped to the caller's project.
        cache_lookup = await cache_service.lookup(
            body, model, owner_id, session, config_service,
            key_hash=_key_hash, namespace=cache_service.namespace_from(request.headers))
        # vLLM prefix-cache isolation: blocks are reused only within one cache partition.
        if _vllm_salt and isinstance(body, dict) and backend_type_name(backend) == "vllm":
            body = {**body, "cache_salt": _vllm_salt}
        if cache_lookup.hit is not None:
            span.set_attribute("cache", cache_lookup.headers.get("X-Cache", "HIT"))
            return JSONResponse(content=cache_lookup.hit, headers=cache_lookup.headers)

        headers = await build_backend_auth_headers(request, backend, session, owner_id, provider)

        # Context window (services/context_window): fall back, trim, digest, or a clear 400
        # before dispatch, so a prompt that cannot fit never waits on the upstream.
        ctx_report: dict = {}
        if isinstance(body, dict) and isinstance(body.get("messages"), list):
            from ..context import prepare_context
            _rcm = await prepare_context(
                request=request, body=body, model=model or "unknown", backend=backend,
                headers=headers, session=session, owner_id=owner_id,
                config_service=config_service,
            )
            body = _rcm.body
            ctx_report.update(_rcm.headers)

            from ..services.context_recovery_dispatch import preflight_context, record_context_reject
            ctx = await preflight_context(
                request=request, body=body, path=path, model=model or "unknown", backend=backend,
                headers=headers, session=session, owner_id=owner_id, config_service=config_service,
                provider_id=provider or "",
            )
            if ctx.reject is not None:
                record_context_reject(backend, model or "unknown", path, owner_id)
                return ctx.reject
            if ctx.action != "none":
                backend, model, headers, body = ctx.backend, ctx.model, ctx.headers, ctx.body
                ctx_report = dict(ctx.report)

        # Tool-call loop circuit breaker (services/loop_guard).
        if isinstance(body, dict) and "chat/completions" in path:
            from ..services import loop_guard
            body, _loop, _loop_stop = await loop_guard.guard(
                body, request=request, session=session, config_service=config_service,
                model=model or "unknown", owner_id=owner_id, span=span)
            if _loop_stop is not None:
                return _loop_stop
            ctx_report.update(_loop.headers)

        if isinstance(body, dict):
            messages = body.get("messages", [])
            prompt = body.get("prompt", "")
            if messages:
                input_val = json.dumps(messages) if isinstance(messages, (list, dict)) else str(messages)
                span.set_attribute("llm.input_messages", input_val)
                span.set_attribute("input.value", input_val)
                span.set_attribute("input.mime_type", "application/json")
            elif prompt:
                span.set_attribute("input.value", str(prompt))
                span.set_attribute("input.mime_type", "text/plain")
            params = {k: v for k, v in body.items() if k not in ("messages", "model", "prompt")}
            if params:
                span.set_attribute("llm.invocation_parameters", json.dumps(params))

        start_time = time.time()
        raw_body = None
        if not body and request.method in ["POST", "PUT", "PATCH"]:
            raw_body = await request.body()

        is_retry = await config_service.get_setting(session, "ENABLE_RETRY_BACKOFF", "false")
        enable_retry = str(is_retry).lower() == "true"

        # Determine thinking block normalization setting
        enable_thinking_global = await config_service.get_setting(session, "ENABLE_THINKING_NORMALIZATION", "false")
        normalize_thinking = (str(enable_thinking_global).lower() == "true")
        if hasattr(backend, "normalize_thinking") and backend.normalize_thinking:
            normalize_thinking = True

        body = inject_stream_usage(body, backend_type_name(backend))
        from ..services import client_profiles
        client_profile = await client_profiles.resolve(session, config_service, agent_name, owner_id)
        body, _profile_applied = client_profiles.apply_request(body, client_profile, style="openai")
        if _profile_applied:
            span.set_attribute("client.profile", ",".join(_profile_applied))
        normalize_thinking, _strip_thinking = client_profiles.stream_flags(client_profile, normalize_thinking)
        from ..services import multimodal_recovery
        _image_ctx = {"request": request, "session": session, "config_service": config_service,
                      "owner_id": owner_id}
        body, _ = await multimodal_recovery.prepare(body, server=backend.name, model=model, ctx=_image_ctx)
        from ..services import audio_bridge
        _tts_plan = None
        if isinstance(body, dict) and audio_bridge.wants_audio(body):
            _acfg = await audio_bridge.load_config(session, config_service)
            if audio_bridge.should_synthesize(_acfg, body, target_model=model, path=path):
                body, _tts_plan = audio_bridge.plan_tts(body, _acfg)
        set_llm_attributes(
            span, model=model or "unknown", provider=provider, operation="chat",
            server_name=backend.name, server_type=backend_type_name(backend), user_id=owner_id,
        )
        from .throttle import admit_or_fallback, record_throttle_completion, release_throttle_ticket
        _throttle_ticket = None
        _throttle_handed_off = False
        _tgate = await admit_or_fallback(
            session=session,
            config_service=config_service,
            backend=backend,
            model=model or "unknown",
            body=body,
            owner_id=owner_id,
            is_admin_ui=is_admin_ui,
            headers=headers,
            request=request,
        )
        _throttle_ticket = _tgate.ticket
        ctx_report.update(_tgate.response_headers)
        if _tgate.fallback_action:
            backend = _tgate.backend
            model = _tgate.model
            body = _tgate.body
            headers = _tgate.headers
            body = inject_stream_usage(body, backend_type_name(backend))
            span.set_attribute("throttle.action", _tgate.fallback_action)
            span.set_attribute("backend.name", backend.name)
            span.set_attribute("backend.url", backend.base_url)
            span.set_attribute("model", model or "unknown")
            span.set_attribute("llm.model_name", model or "unknown")

        from ..observability.agents import extract_run_context
        run_ctx = extract_run_context(request.headers, body if isinstance(body, dict) else None,
                                      agent_name, owner_id)
        tracker = track_dispatch(backend.name, backend_type_name(backend), model or "unknown",
                                 run_ctx=run_ctx, capture_body=body if isinstance(body, dict) else None)

        _replayed = False  # set when a recovery hook re-sent a different body
        _empty_replayed = False  # empty-reply replay used a fresh cache_salt: do not learn affinity
        try:
            _primary_backend = backend
            r, used_url, backend, client = await try_with_cross_provider_fallback(
                backend, path, request.method, headers, body, raw_body, session, config_service,
                fallback_chain_id=fallback_chain_id, enable_retry=enable_retry, owner_id=owner_id,
            )
            if backend is not _primary_backend:
                # A chain target answered: replays below must carry its key, not the primary's.
                headers = await with_backend_auth(headers, backend, session, owner_id, backend_type_name(backend))
            if r.status_code >= 400 and isinstance(body, dict) and "messages" in body:
                img_retry = await multimodal_recovery.retry_without_images(
                    client=client, r=r, used_url=used_url, body=body, path=path, model=model,
                    backend=backend, headers=headers, ctx=_image_ctx,
                )
                if img_retry is not None:
                    r, used_url, client = img_retry.response, img_retry.used_url, img_retry.client
                    _replayed = img_retry.recovered
            if r.status_code >= 400 and isinstance(body, dict) and "messages" in body:
                from ..services.context_recovery_dispatch import postflight_context, record_context_reject
                ctx = await postflight_context(
                    client=client, r=r, used_url=used_url, body=body, path=path, model=model,
                    backend=backend, headers=headers, session=session, owner_id=owner_id,
                    request=request, config_service=config_service, provider_id=provider or "",
                )
                r, used_url, client = ctx.response, ctx.used_url, ctx.client
                if ctx.reject is not None:
                    span.set_attribute("context.recovery", "rejected")
                    record_context_reject(backend, model or "unknown", path, owner_id)
                    track_done(tracker, success=False, status_code=400, error_type="bad_request")
                    span.end()
                    await release_throttle_ticket(_throttle_ticket)
                    return ctx.reject
                if ctx.action != "none":
                    backend, model, headers, body = ctx.backend, ctx.model, ctx.headers, ctx.body
                    ctx_report.update(ctx.report)
                    _replayed = True  # the answer no longer matches the request as sent
                    span.set_attribute("context.recovery", ctx.action)
            if r.status_code == 200 and not _replayed and _tts_plan is None:
                from ..services import empty_reply_recovery
                empty_retry = await empty_reply_recovery.retry_if_empty(
                    client=client, r=r, used_url=used_url, body=body, path=path, model=model,
                    backend=backend, headers=headers,
                )
                if empty_retry is not None:
                    _empty_replayed = True
                    r, used_url, client = empty_retry.response, empty_retry.used_url, empty_retry.client
            is_streaming = isinstance(body, dict) and bool(body.get("stream", False))
            if r.status_code == 200 and not is_streaming and isinstance(body, dict) and body.get("tools"):
                from ..services import tool_name_guard
                r, _tg_report = await tool_name_guard.guard_response(
                    r=r, body=body, model=model or "unknown",
                )
                ctx_report.update(_tg_report.headers())
            # prefix_aware: remember which backend (fallback-aware) now holds this prefix.
            if r.status_code < 400 and not (_replayed or _empty_replayed):
                route_decision.learn(backend.name)
            served_model = served_model_of(r, model or "unknown")
            tracker.retarget(backend.name, backend_type_name(backend), served_model)
            target_url = clean_target_url(used_url, path)
            span.set_attribute("http.url", target_url)
            span.set_attribute("backend.used_url", used_url)
            # Remember the upstream URL the gateway actually used, so the Port-Access panel
            # can tell gateway traffic from someone hitting the model port directly.
            record_routed_url(used_url, request=request, owner_id=owner_id, model=model)

            api_key_hash = getattr(request.state.user, "key_hash", None) if hasattr(request.state, "user") else None
            enable_spend = await config_service.get_setting(session, "ENABLE_SPEND_TRACKING", "true")

            async def on_stream_complete(in_tokens: int, out_tokens: int, chunks: list[bytes], cancelled: bool = False):
                await release_throttle_ticket(_throttle_ticket)
                record_throttle_completion(
                    backend.name,
                    served_model,
                    success=(not cancelled and r.status_code < 400),
                )
                _record_cache_usage_from_chunks(chunks, is_streaming)
                if str(enable_spend).lower() == "true":
                    try:
                        from ..services.spend_service import (
                            enqueue_spend,
                            is_async_spend_flush_enabled,
                            record_spend,
                        )
                        queued = False
                        if is_async_spend_flush_enabled():
                            queued = await enqueue_spend(
                                None,
                                owner_id=owner_id,
                                api_key_hash=api_key_hash,
                                model=model or "unknown",
                                provider=provider or "unknown",
                                input_tokens=in_tokens,
                                output_tokens=out_tokens,
                            )
                        if not queued:
                            from ..database import get_session_context
                            async with get_session_context() as db_sess:
                                await record_spend(
                                    db_sess,
                                    owner_id=owner_id,
                                    api_key_hash=api_key_hash,
                                    model=model or "unknown",
                                    provider=provider or "unknown",
                                    input_tokens=in_tokens,
                                    output_tokens=out_tokens,
                                )
                                await db_sess.commit()
                    except Exception as e:
                        logger.warning("Failed to record spend: %s", e)

                if not cancelled and not is_streaming and _tts_plan is None and cache_lookup.active:
                    try:
                        from ..services.cache_service import store_cached
                        full_body_str = b"".join(chunks).decode("utf-8", errors="ignore")
                        from ..services.json_healer import heal_json
                        ok, parsed_json, _ = heal_json(full_body_str)
                        resp_json = parsed_json if (ok and isinstance(parsed_json, dict)) else json.loads(full_body_str)
                        await store_cached(
                            cache_key=cache_lookup.key,
                            response=resp_json,
                            model=model or "unknown",
                            input_tokens=in_tokens,
                            output_tokens=out_tokens,
                            prompt=cache_lookup.prompt,
                            tenant=cache_lookup.tenant,
                        )
                    except Exception as e:
                        logger.debug("Failed to store cache: %s", e)

            async def _finish_v2_proxy(trk, tkt):
                if trk is not None:
                    finish_open_tracker(trk)
                await release_throttle_ticket(tkt)

            from ..proxy_helpers import output_guardrail_kwargs, output_pii_kwargs
            _gen = stream_with_telemetry(
                r, start_time, used_url, served_model, path, owner_id, span, client,
                translation_mode=translation_mode, normalize_thinking=normalize_thinking,
                strip_thinking=_strip_thinking,
                on_complete=on_stream_complete,
                server_name=backend.name, server_type=backend_type_name(backend), tracker=tracker,
                **{**(await output_guardrail_kwargs(session, model=served_model)),
                   **(await output_pii_kwargs(session, model=served_model, owner_id=owner_id))},
            )
            _resp_headers = passthrough_response_headers(r.headers)
            _resp_headers.update(ctx_report)
            _route_reason = route_decision.header_value(admin_ui=is_admin_ui)
            if _route_reason:
                _resp_headers[route_decision.ROUTE_REASON_HEADER] = _route_reason
            if (
                r.status_code == 200
                and is_streaming
                and isinstance(body, dict)
                and body.get("tools")
                and translation_mode == "none"
                and _tts_plan is None
                and "text/event-stream" in (r.headers.get("content-type") or "").lower()
            ):
                from ..services import tool_name_guard
                _gen = tool_name_guard.guard_sse_stream(_gen, body=body, model=served_model)
            if _tts_plan is not None and translation_mode == "none":
                _gen = audio_bridge.wrap_response(_gen, _tts_plan, status_code=r.status_code, **_image_ctx)
                _resp_headers[audio_bridge.TTS_HEADER] = _tts_plan["model"]
            _throttle_handed_off = True
            return StreamingResponse(
                _gen,
                status_code=r.status_code,
                headers=_resp_headers,
                background=BackgroundTask(_finish_v2_proxy, tracker, _throttle_ticket),
            )

        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RequestError) as exc:
            await release_throttle_ticket(_throttle_ticket)
            record_throttle_completion(backend.name, model or "unknown", success=False)
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(exc)))
            duration = time.time() - start_time
            track_done(tracker, success=False, status_code=502, error_type="upstream_failure")
            record_request_metrics(
                backend_url=backend.base_url, model=model or "unknown",
                endpoint_uri=path, user_name=owner_id, success=False, request_duration=duration,
                server=backend.name, server_type=backend_type_name(backend),
            )
            span.end()
            logger.error("All backend URLs failed: %s. Last error: %s", _get_all_urls(backend), exc)
            raise HTTPException(
                status_code=502,
                detail="All backend URLs failed",
            )

    except Exception as e:
        if "_throttle_handed_off" in locals() and not _throttle_handed_off:
            await release_throttle_ticket(_throttle_ticket)
        if tracker is not None and not tracker.finished:
            track_done(tracker, success=False, status_code=500, error_type="upstream_failure")
            record_request_metrics(
                backend_url=backend.base_url, model=model or "unknown", endpoint_uri=path,
                user_name=owner_id, success=False, request_duration=time.time() - start_time,
                server=backend.name, server_type=backend_type_name(backend),
            )
        if span.is_recording():
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
            span.end()
        raise
