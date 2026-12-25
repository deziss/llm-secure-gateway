import httpx
from fastapi import APIRouter, Request, Depends, HTTPException
from starlette.background import BackgroundTask
from fastapi.responses import StreamingResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from opentelemetry import trace
from ..services import ConfigService, get_config_service
from ..database import get_session
from ..telemetry import record_request_metrics, stream_with_telemetry, flatten_attributes, PhoenixTraceManager
from ..observability.collect.requests import finish_open_tracker, track_dispatch, track_done
from ..observability.collect.usage import inject_stream_usage, usage_from_body, usage_from_event, Usage
from ..observability.export.semconv import set_llm_attributes
from ..proxy_helpers import (
    backend_type_name,
    served_model_of,
    passthrough_response_headers,
    get_owner_id_from_request,
    apply_rate_limit,
    release_rate_limit_concurrency,
    record_request_tokens,
    check_owner_permissions,
    build_backend_auth_headers,
    get_target_backend,
    try_backend_with_fallback,
    try_with_cross_provider_fallback,
    with_backend_auth,
    _get_all_urls,
    clean_target_url,
    serialize_json_body,
)
from ..services.url_ledger import record_routed_url
from ..services.error_sanitizer import format_step_error, log_upstream_error, upstream_http_exception
import time
import json
import logging
from ..auth.users import set_ui_user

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

router = APIRouter(tags=["proxy"], dependencies=[Depends(set_ui_user)])

@router.get("/api/tags")
async def aggregate_ollama_tags(
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session)
) -> dict:
    """
    Federated Aggregation: Intercept GET /api/tags and return a unified list of all models
    available across all registered backend servers to simulate a single massive provider.
    """
    # Check if Federation is enabled globally
    is_enabled = await config_service.get_setting(session, "ENABLE_MODEL_FEDERATION", "false")
    if str(is_enabled).lower() != "true":
         raise HTTPException(status_code=404, detail="Federation disabled. Query /direct/{backend}/api/tags instead.")

    await apply_rate_limit(request)
    try:
        backends = await config_service.list_backends(session)
        models_set = set()
        models_list = []

        for backend in backends:
            for model in backend.models:
                if model not in models_set:
                    models_set.add(model)
                    # Create a fake Ollama-compatible model detail block
                    models_list.append({
                        "name": model,
                        "model": model,
                        "modified_at": backend.updated_at.isoformat() if backend.updated_at else backend.created_at.isoformat(),
                        "size": 0,
                        "digest": "federated",
                        "details": {
                            "parent_model": "",
                            "format": "gguf",
                            "family": "federated",
                            "families": ["federated"],
                            "parameter_size": "unknown",
                            "quantization_level": "unknown"
                        }
                    })
        return {"models": models_list}
    finally:
        await release_rate_limit_concurrency(request)

@router.get("/api/version")
async def ollama_version(request: Request) -> dict:
    """Return an Ollama-compatible version payload for CLI and client handshakes."""
    await apply_rate_limit(request)
    try:
        from ..observability import VERSION
        return {"version": VERSION}
    finally:
        await release_rate_limit_concurrency(request)

@router.get("/v1/models")
async def aggregate_openai_models(
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session)
) -> dict:
    """
    Federated Aggregation: Intercept GET /v1/models and return a unified list.
    """
    # Check if Federation is enabled globally
    is_enabled = await config_service.get_setting(session, "ENABLE_MODEL_FEDERATION", "false")
    if str(is_enabled).lower() != "true":
         raise HTTPException(status_code=404, detail="Federation disabled. Query /direct/{backend}/v1/models instead.")
    await apply_rate_limit(request)
    try:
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
                        "owned_by": backend.name
                    })
        return {"object": "list", "data": models_list}
    finally:
        await release_rate_limit_concurrency(request)


@router.api_route("/v1/models", methods=["POST", "PUT", "DELETE", "PATCH"], include_in_schema=False)
async def disallow_v1_models_mutations() -> None:
    """Explicitly reject non-GET methods on /v1/models before the catch-all proxy runs."""
    raise HTTPException(
        status_code=405,
        detail="Method Not Allowed on /v1/models; use GET",
        headers={"Allow": "GET"},
    )


@router.post("/v1/messages")
@router.post("/messages")
async def anthropic_messages_endpoint(
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session)
):
    """Native Anthropic Messages API endpoint (/v1/messages)."""
    await apply_rate_limit(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
        
    raw_model = body.get("model", "unknown")
    if raw_model == "unknown":
        raise HTTPException(status_code=400, detail="Model field is required")
        
    query_prov = request.query_params.get("provider")
    from ..proxy_helpers import resolve_provider_and_model
    prov_hint, clean_model = resolve_provider_and_model(raw_model, query_prov)
    provider = prov_hint or query_prov
    model = clean_model

    # Complexity / intelligent optimizer auto-routing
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

    from ..tracking import record_model
    record_model(request.client.host if request.client else "unknown", model)

    owner_id, is_admin_ui = get_owner_id_from_request(request)
    
    enable_budget = await config_service.get_setting(session, "ENABLE_BUDGET_ENFORCEMENT", "true")
    if str(enable_budget).lower() == "true":
        from ..services.spend_authority import authorize_request
        api_key_hash = getattr(request.state.user, "key_hash", None) if hasattr(request.state, "user") else None
        await authorize_request(request, session, owner_id, api_key_hash,
                                model or "unknown", provider, body)

    backend = await get_target_backend(
        model,
        config_service,
        session,
        provider=provider,
        owner_id=owner_id if not is_admin_ui else None,
        messages=body.get("messages", []) if isinstance(body, dict) else None,
    )
    is_native_anthropic = (
        str(getattr(backend.backend_type, "value", backend.backend_type)).lower() == "anthropic"
    )

    if not is_admin_ui:
        target_perm_ep = "/v1/messages" if is_native_anthropic else "/v1/chat/completions"
        await check_owner_permissions(session, owner_id, backend, target_perm_ep, model)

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
                body.get("messages", []),
                sensitivity=sensitivity,
                enabled_packs=packs,
            )
            if not decision.is_allowed:
                logger.warning("Prompt injection blocked: %s", decision.matches)
                raise HTTPException(status_code=400, detail=f"Guardrail violation: {decision.reason}")
            from ..services.guardrail_external import evaluate_external_guardrail, is_external_guardrail_enabled
            if is_external_guardrail_enabled():
                from ..services.guardrails_service import _extract_messages_text
                ext_dec = await evaluate_external_guardrail(
                    GuardrailPhase.PRE_CALL,
                    _extract_messages_text(body.get("messages", [])),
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
            redacted, pii_matches = scanner.scan_messages(body.get("messages", []))
            if pii_matches:
                body["messages"] = redacted

        from ..services.prompt_validation_service import validate_prompt
        verdict = await validate_prompt(session, body.get("messages", []),
                                        owner_id=owner_id, model=model or "")
        if not verdict.get("ok", True) and verdict.get("action") == "block":
            raise HTTPException(status_code=400,
                                detail=f"Semantic prompt validation: {verdict.get('reason', 'blocked')}")

    is_stream = bool(body.get("stream", False))
    from ..proxy_helpers import _get_client, build_backend_auth_headers, _get_all_urls

    # Context window (services/context_window), before the body is translated for the
    # chosen backend: fall back to a larger model, trim, or answer with a clear 400.
    # Digest is chat-only, so it is not offered on this route.
    _ctx_report: dict = {}
    if isinstance(body, dict) and "messages" in body:
        from ..context import prepare_context
        _rcm = await prepare_context(
            request=request, body=body, model=model, backend=backend,
            headers=dict(request.headers), session=session, owner_id=owner_id,
            config_service=config_service,
        )
        body = _rcm.body
        _ctx_report.update(_rcm.headers)

        from ..services.context_recovery_dispatch import preflight_context, record_context_reject
        ctx = await preflight_context(
            request=request, body=body, path="/v1/messages", model=model, backend=backend,
            headers={}, session=session, owner_id=owner_id, config_service=config_service,
            provider_id=provider or "", anthropic=True, allow_digest=False,
        )
        if ctx.reject is not None:
            record_context_reject(backend, model, "/v1/messages", owner_id)
            await release_rate_limit_concurrency(request)
            return ctx.reject
        if ctx.action != "none":
            backend, model, body = ctx.backend, ctx.model, ctx.body
            _ctx_report = dict(ctx.report)
            is_native_anthropic = (
                str(getattr(backend.backend_type, "value", backend.backend_type)).lower() == "anthropic"
            )

    # Tool-call loop circuit breaker (services/loop_guard): warn the model, then stop
    # the run with a final answer instead of another identical round trip.
    from ..services import loop_guard
    body, _loop, _loop_stop = await loop_guard.guard(
        body, request=request, session=session, config_service=config_service,
        model=model or "unknown", owner_id=owner_id, anthropic=True)
    if _loop_stop is not None:
        await release_rate_limit_concurrency(request)
        return _loop_stop
    _ctx_report.update(_loop.headers)

    headers = await build_backend_auth_headers(request, backend, session, owner_id, backend.name)
    headers["Content-Type"] = "application/json"

    if "anthropic" in backend.name.lower() or "claude" in (model or "").lower() or is_native_anthropic:
        existing_beta = headers.get("anthropic-beta")
        if not existing_beta:
            headers["anthropic-beta"] = "prompt-caching-2024-07-31"
        elif "prompt-caching" not in existing_beta:
            headers["anthropic-beta"] = f"{existing_beta},prompt-caching-2024-07-31"

    if is_native_anthropic:
        forward_body = dict(body)
        forward_body["model"] = model
        target_path = "/v1/messages"
    else:
        from ..translation.anthropic_to_openai import translate_request
        forward_body = translate_request(body)
        forward_body["model"] = model
        target_path = "/v1/chat/completions"

    from ..services import multimodal_recovery
    _image_ctx = {"request": request, "session": session, "config_service": config_service,
                  "owner_id": owner_id}
    forward_body, _image_headers = await multimodal_recovery.prepare(
        forward_body, server=backend.name, model=model, ctx=_image_ctx)

    provider_id = provider if provider else (backend.backend_type.value if hasattr(backend.backend_type, "value") else str(backend.backend_type))

    # Tenant root span decoupled from ambient parent context
    span_name = f"messages {model}" if model else "anthropic_messages"
    span = PhoenixTraceManager.start_root_span(owner_id, provider_id, span_name)
    tracker = None

    try:
        # OpenInference and standard span attributes
        span.set_attribute("openinference.span.kind", "LLM")
        span.set_attribute("llm.model_name", model or "unknown")
        span.set_attribute("http.method", request.method)
        span.set_attribute("http.url", str(request.url))
        span.set_attribute("endpoint", "/v1/messages")
        span.set_attribute("owner.id", owner_id)
        span.set_attribute("provider", provider_id)
        span.set_attribute("model", model or "unknown")
        span.set_attribute("backend.name", backend.name)
        span.set_attribute("backend.url", backend.base_url)
        span.set_attribute("backend.type", str(getattr(backend.backend_type, "value", backend.backend_type)))

        from ..services.agent_detector import detect_client
        agent_name, agent_version = detect_client(request.headers)
        from ..services import client_profiles
        client_profile = await client_profiles.resolve(session, config_service, agent_name, owner_id)
        forward_body, _profile_applied = client_profiles.apply_request(
            forward_body, client_profile, style="anthropic" if is_native_anthropic else "openai")
        if _profile_applied:
            span.set_attribute("client.profile", ",".join(_profile_applied))
        _norm_thinking, _strip_thinking = client_profiles.stream_flags(client_profile, False)
        span.set_attribute("agent.client", agent_name)
        span.set_attribute("agent.version", agent_version)

        input_val = None
        if isinstance(body, dict):
            messages = body.get("messages", [])
            system_prompt = body.get("system")
            input_items = []

            if system_prompt:
                if isinstance(system_prompt, list):
                    sys_text = "\n".join(part.get("text", "") for part in system_prompt if isinstance(part, dict) and part.get("type") == "text")
                    sys_content = sys_text if sys_text else json.dumps(system_prompt)
                elif isinstance(system_prompt, str):
                    sys_content = system_prompt
                else:
                    sys_content = str(system_prompt)
                span.set_attribute("llm.system_prompt", sys_content)
                input_items.append({"role": "system", "content": sys_content})

            if isinstance(messages, list):
                input_items.extend(messages)
                flat_attrs = flatten_attributes(messages, prefix="llm.input_messages")
                for k, v in flat_attrs.items():
                    span.set_attribute(k, v)
                try:
                    span.set_attribute("llm.input_messages", json.dumps(messages))
                except Exception:
                    pass

            if input_items:
                input_val = json.dumps(input_items)
                span.set_attribute("input.value", input_val)
                span.set_attribute("input.mime_type", "application/json")

            params = {k: v for k, v in body.items() if k not in ("messages", "model", "system")}
            if params:
                try:
                    span.set_attribute("llm.invocation_parameters", json.dumps(params))
                except Exception:
                    pass

        set_llm_attributes(
            span,
            model=model or "unknown",
            provider=provider_id,
            operation="chat",
            server_name=backend.name,
            server_type=backend_type_name(backend),
            user_id=owner_id,
            input_value=input_val,
            input_mime_type="application/json" if input_val else None,
        )

        start_time = time.time()
        from ..observability.agents import extract_run_context
        run_ctx = extract_run_context(request.headers, body if isinstance(body, dict) else None,
                                      agent_name, owner_id)
        tracker = track_dispatch(backend.name, backend_type_name(backend), model or "unknown",
                                 is_stream=is_stream, run_ctx=run_ctx,
                                 capture_body=body if isinstance(body, dict) else None)

        api_key_hash = getattr(request.state.user, "key_hash", None) if hasattr(request.state, "user") else None
        enable_spend = await config_service.get_setting(session, "ENABLE_SPEND_TRACKING", "true")

        async def on_stream_complete(in_tokens: int, out_tokens: int, chunks: list[bytes] = None, cancelled: bool = False):
            await release_rate_limit_concurrency(request)
            total_tokens = in_tokens + out_tokens
            await record_request_tokens(request, total_tokens)
            _record_cache_usage_from_chunks(chunks, is_stream)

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
                            provider=provider_id or "unknown",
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
                                provider=provider_id or "unknown",
                                input_tokens=in_tokens,
                                output_tokens=out_tokens,
                            )
                            await db_sess.commit()
                except Exception as e:
                    logger.warning("Failed to record spend: %s", e)

        client = _get_client(backend.base_url, backend)
        all_urls = _get_all_urls(backend)
        from ..providers.runtime import rewrite_path as _rewrite_path

        last_err = None
        for u in all_urls:
            dest_url = clean_target_url(u, _rewrite_path(backend, target_path))
            record_routed_url(dest_url, request=request, api_key_hash=api_key_hash,
                              owner_id=owner_id, model=model)
            try:
                if is_stream:
                    headers["content-type"] = "application/json"
                    forward_bytes = serialize_json_body(forward_body)
                    headers["content-length"] = str(len(forward_bytes))
                    req_obj = client.build_request("POST", dest_url, content=forward_bytes, headers=headers)
                    raw_resp = await client.send(req_obj, stream=True)
                    if raw_resp.status_code >= 400:
                        err_text = await raw_resp.aread()
                        await raw_resp.aclose()
                        err_str = err_text.decode("utf-8", errors="ignore")
                        if multimodal_recovery.note_rejection(raw_resp.status_code, err_str, forward_body,
                                                              backend.name, model):
                            # Text-only model refused images: replay once without them.
                            forward_body, _image_headers = await multimodal_recovery._replace_images(
                                forward_body, model, _image_ctx)
                            forward_bytes = serialize_json_body(forward_body)
                            headers["content-length"] = str(len(forward_bytes))
                            req_obj = client.build_request("POST", dest_url, content=forward_bytes, headers=headers)
                            raw_resp = await client.send(req_obj, stream=True)
                            if raw_resp.status_code >= 400:
                                err_text = await raw_resp.aread()
                                await raw_resp.aclose()
                                raise upstream_http_exception(raw_resp.status_code, err_text)
                        else:
                            from ..services.context_recovery_dispatch import upstream_context_reject
                            _ctx_reject = await upstream_context_reject(
                                backend=backend, model=model, body=body, status=raw_resp.status_code,
                                text=err_str, anthropic=True)
                            if _ctx_reject is not None:
                                record_context_reject(backend, model, "/v1/messages", owner_id)
                                track_done(tracker, success=False, status_code=400, error_type="bad_request")
                                span.end()
                                await release_rate_limit_concurrency(request)
                                return _ctx_reject
                            raise upstream_http_exception(raw_resp.status_code, err_text)

                    translation_mode = "none" if is_native_anthropic else "anthropic_to_openai"
                    async def _finish_anthropic(trk, req):
                        if trk is not None:
                            finish_open_tracker(trk)
                        await release_rate_limit_concurrency(req)

                    from ..proxy_helpers import output_guardrail_kwargs, output_pii_kwargs
                    return StreamingResponse(
                        stream_with_telemetry(
                            raw_resp,
                            start_time,
                            dest_url,
                            model or "unknown",
                            "/v1/messages",
                            owner_id,
                            span,
                            client=None,
                            translation_mode=translation_mode,
                            normalize_thinking=_norm_thinking,
                            strip_thinking=_strip_thinking,
                            on_complete=on_stream_complete,
                            server_name=backend.name,
                            server_type=backend_type_name(backend),
                            tracker=tracker,
                            **{**(await output_guardrail_kwargs(session, model=model or "unknown")),
                               **(await output_pii_kwargs(session, model=model or "unknown", owner_id=owner_id))},
                        ),
                        status_code=raw_resp.status_code,
                        headers={**passthrough_response_headers(raw_resp.headers), **_ctx_report},
                        media_type="text/event-stream",
                        background=BackgroundTask(_finish_anthropic, tracker, request),
                    )
                else:
                    resp = await client.post(
                        dest_url,
                        content=serialize_json_body(forward_body),
                        headers=headers,
                    )
                    if resp.status_code >= 400 and multimodal_recovery.note_rejection(
                            resp.status_code, resp.text, forward_body, backend.name, model):
                        # Text-only model refused images: replay once without them.
                        forward_body, _image_headers = await multimodal_recovery._replace_images(
                            forward_body, model, _image_ctx)
                        resp = await client.post(
                            dest_url,
                            content=serialize_json_body(forward_body),
                            headers=headers,
                        )
                    if resp.status_code >= 400:
                        from ..services.context_recovery_dispatch import upstream_context_reject
                        _ctx_reject = await upstream_context_reject(
                            backend=backend, model=model, body=body, status=resp.status_code,
                            text=resp.text, anthropic=True)
                        if _ctx_reject is not None:
                            record_context_reject(backend, model, "/v1/messages", owner_id)
                            track_done(tracker, success=False, status_code=400, error_type="bad_request")
                            span.end()
                            await release_rate_limit_concurrency(request)
                            return _ctx_reject
                        raise upstream_http_exception(resp.status_code, resp.text)

                    resp_json = None
                    try:
                        resp_json = resp.json()
                    except Exception:
                        pass

                    if not is_native_anthropic:
                        from ..translation.anthropic_to_openai import translate_response
                        translated = translate_response(resp_json or {})
                        response_content = translated
                        status_code = 200
                    else:
                        response_content = resp_json if resp_json is not None else {}
                        status_code = resp.status_code

                    # Output guardrails: replace the body before metrics/traces capture it.
                    from ..proxy_helpers import check_response_guardrail, redacted_anthropic_body
                    from ..services.guardrails_service import GUARDRAIL_NOTICE
                    if await check_response_guardrail(session, response_content,
                                                      model=model or "unknown",
                                                      where="messages_output"):
                        response_content = redacted_anthropic_body(response_content, GUARDRAIL_NOTICE,
                                                                   model or "unknown")
                        if span.is_recording():
                            span.set_attribute("llm.guardrail_output_block", True)
                    else:
                        # Response PII masking (non-stream Anthropic path).
                        from ..proxy_helpers import mask_response_pii
                        _masked = await mask_response_pii(session, response_content,
                                                          model=model or "unknown",
                                                          owner_id=owner_id, anthropic=True)
                        if _masked is not response_content:
                            response_content = _masked

                    usage = (usage_from_event(resp_json) if resp_json else None) or usage_from_body(resp.content) or Usage()
                    usage.finalize_total()
                    if isinstance(resp_json, dict) and isinstance(resp_json.get("usage"), dict):
                        try:
                            from ..context.manager import record_upstream_cache_usage
                            record_upstream_cache_usage(resp_json["usage"])
                        except Exception:
                            pass

                    duration = time.time() - start_time
                    record_request_metrics(
                        backend_url=backend.base_url,
                        model=model or "unknown",
                        endpoint_uri="/v1/messages",
                        user_name=owner_id,
                        success=True,
                        request_duration=duration,
                        prompt_tokens=usage.prompt_tokens,
                        completion_tokens=usage.completion_tokens,
                        total_tokens=usage.total_tokens,
                        server=backend.name,
                        server_type=backend_type_name(backend),
                    )

                    track_done(
                        tracker,
                        success=True,
                        output_tokens=usage.completion_tokens,
                        prompt_tokens=usage.prompt_tokens,
                        total_tokens=usage.total_tokens,
                        estimated=usage.estimated,
                        decode_seconds=usage.eval_duration_s,
                        duration_s=duration,
                        response_data=resp_json if isinstance(resp_json, dict) else None,
                    )

                    set_llm_attributes(
                        span,
                        model=model or "unknown",
                        response_model=model or "unknown",
                        server_name=backend.name,
                        server_type=backend_type_name(backend),
                        input_tokens=usage.prompt_tokens,
                        output_tokens=usage.completion_tokens,
                        total_tokens=usage.total_tokens,
                    )

                    if isinstance(response_content, dict):
                        content_blocks = response_content.get("content", [])
                        if isinstance(content_blocks, list):
                            out_text = "".join(b.get("text", "") for b in content_blocks if isinstance(b, dict) and b.get("type") == "text")
                            if out_text:
                                span.set_attribute("output.value", out_text[:10000])
                                span.set_attribute("llm.output_messages", json.dumps([{"role": "assistant", "content": out_text[:10000]}]))

                    span.set_status(trace.Status(trace.StatusCode.OK))
                    span.end()

                    await on_stream_complete(usage.prompt_tokens, usage.completion_tokens, chunks=[resp.content], cancelled=False)
                    await release_rate_limit_concurrency(request)

                    return JSONResponse(content=response_content, status_code=status_code,
                                        headers=_ctx_report or None)

            except HTTPException:
                raise
            except Exception as e:
                last_err = e
                continue

        raise HTTPException(status_code=502, detail=f"Backend request failed: {last_err}")

    except HTTPException as exc:
        await release_rate_limit_concurrency(request)
        duration = time.time() - start_time if 'start_time' in locals() else 0.0
        if tracker is not None and not tracker.finished:
            _up_msg = getattr(exc, "upstream_message", None)
            log_upstream_error(backend.name, model, exc.status_code, _up_msg)
            track_done(tracker, success=False, status_code=exc.status_code,
                       error_type=format_step_error("upstream_failure" if exc.status_code >= 500 else "bad_request", _up_msg))
            record_request_metrics(
                backend_url=backend.base_url,
                model=model or "unknown",
                endpoint_uri="/v1/messages",
                user_name=owner_id,
                success=False,
                request_duration=duration,
                server=backend.name,
                server_type=backend_type_name(backend),
            )
        if span is not None and span.is_recording():
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(exc.detail)))
            span.record_exception(exc)
            span.end()
        raise
    except Exception as e:
        await release_rate_limit_concurrency(request)
        duration = time.time() - start_time if 'start_time' in locals() else 0.0
        if tracker is not None and not tracker.finished:
            track_done(tracker, success=False, status_code=500, error_type="upstream_failure")
            record_request_metrics(
                backend_url=backend.base_url,
                model=model or "unknown",
                endpoint_uri="/v1/messages",
                user_name=owner_id,
                success=False,
                request_duration=duration,
                server=backend.name,
                server_type=backend_type_name(backend),
            )
        if span is not None and span.is_recording():
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
            span.record_exception(e)
            span.end()
        raise


@router.post("/v1/audio/speech")
@router.post("/audio/speech")
async def audio_speech_endpoint(
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session)
):
    """OpenAI-compatible Text-to-Speech (TTS) endpoint."""
    await apply_rate_limit(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
        
    model = body.get("model", "tts-1")
    text_input = body.get("input", "")
    if not text_input:
        raise HTTPException(status_code=400, detail="Input text is required")
        
    owner_id, is_admin_ui = get_owner_id_from_request(request)
    query_prov = request.query_params.get("provider")
    from ..proxy_helpers import resolve_provider_and_model, _get_client, build_backend_auth_headers
    prov_hint, clean_model = resolve_provider_and_model(model, query_prov)
    provider = prov_hint or query_prov
    model = clean_model

    backend = await get_target_backend(
        model,
        config_service,
        session,
        provider=provider,
        owner_id=owner_id if not is_admin_ui else None,
        messages=body.get("messages", []) if isinstance(body, dict) else None,
    )
    client = _get_client(backend.base_url, backend)
    headers = await build_backend_auth_headers(request, backend, session, owner_id, backend.name)
    headers["Content-Type"] = "application/json"

    dest_url = f"{backend.base_url.rstrip('/')}/v1/audio/speech"
    record_routed_url(dest_url, request=request, owner_id=owner_id, model=model)
    try:
        headers["content-type"] = "application/json"
        body_bytes = serialize_json_body(body)
        headers["content-length"] = str(len(body_bytes))
        req_obj = client.build_request("POST", dest_url, content=body_bytes, headers=headers)
        resp = await client.send(req_obj, stream=True)
        if resp.status_code >= 400:
            err = await resp.aread()
            await resp.aclose()
            raise HTTPException(status_code=resp.status_code, detail=err.decode("utf-8", errors="ignore"))
        
        fmt = body.get("response_format", "mp3")
        media_type = f"audio/{fmt}" if fmt in ("mp3", "wav", "ogg") else "audio/mpeg"
        async def stream_audio():
            async for chunk in resp.aiter_raw():
                yield chunk
        return StreamingResponse(
            stream_audio(),
            media_type=media_type,
            background=BackgroundTask(release_rate_limit_concurrency, request),
        )
    except HTTPException:
        await release_rate_limit_concurrency(request)
        raise
    except Exception as e:
        await release_rate_limit_concurrency(request)
        raise HTTPException(status_code=502, detail=f"TTS backend unreachable: {e}")


async def _proxy_request_core(
    path: str,
    request: Request,
    config_service: ConfigService,
    session: AsyncSession,
) -> StreamingResponse:
    # Extract model and provider from body only for methods that support it
    model = "unknown"
    provider = None
    body = None

    if request.method in ["POST", "PUT", "PATCH"]:
        try:
            body = await request.json()
            if isinstance(body, dict):
                model = body.get("model", "unknown")
                provider = body.get("provider")
        except (json.JSONDecodeError, ValueError):
            pass  # Body might not be JSON or empty

    # For chat completions, model is conventionally required
    if "chat/completions" in path and model == "unknown" and request.method == "POST":
        if not body or not body.get("model"):
            raise HTTPException(status_code=400, detail="Model field is required")

    # 0. Alias resolution
    fallback_chain_id = None
    if model and model != "unknown":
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

    # Provider resolution & prefix stripping (e.g. 'vllm-node1/llama-3.1-8b' or ?provider=vllm-node1)
    query_prov = request.query_params.get("provider")
    if query_prov and not provider:
        provider = query_prov

    from ..proxy_helpers import resolve_provider_and_model
    prov_hint, clean_model = resolve_provider_and_model(model, provider)
    if prov_hint and not provider:
        provider = prov_hint
    if clean_model != model:
        model = clean_model
        if isinstance(body, dict):
            body["model"] = clean_model

    from ..tracking import record_model
    record_model(request.client.host if request.client else "unknown", model)

    owner_id, is_admin_ui = get_owner_id_from_request(request)

    # 0a. Budget enforcement
    enable_budget = await config_service.get_setting(session, "ENABLE_BUDGET_ENFORCEMENT", "true")
    if str(enable_budget).lower() == "true":
        from ..services.spend_authority import authorize_request
        api_key_hash = getattr(request.state.user, "key_hash", None) if hasattr(request.state, "user") else None
        await authorize_request(request, session, owner_id, api_key_hash,
                                model or "unknown", provider, body)

    # 0. Backpressure & Multimodal inlining
    from ..services.backpressure_service import backpressure_guard
    from ..services.image_inliner import inline_remote_images
    if isinstance(body, dict) and "messages" in body:
        try:
            body["messages"] = await inline_remote_images(body["messages"])
        except Exception as e:
            logger.debug("Image inlining skipped: %s", e)

    # Modality filter (strip image content if model is text-only when VISION_ENABLED)
    if isinstance(body, dict) and "messages" in body:
        vision_enabled = await config_service.get_setting(session, "VISION_ENABLED", "true")
        if str(vision_enabled).lower() == "true":
            from ..services.model_metadata_service import strip_images_if_unsupported
            body["messages"], _ = strip_images_if_unsupported(body["messages"], model, vision_enabled=True)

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
                body.get("messages", []),
                sensitivity=sensitivity,
                enabled_packs=packs,
            )
            if not decision.is_allowed:
                logger.warning("Prompt injection blocked: %s", decision.matches)
                raise HTTPException(status_code=400, detail=f"Guardrail violation: {decision.reason}")
            from ..services.guardrail_external import evaluate_external_guardrail, is_external_guardrail_enabled
            if is_external_guardrail_enabled():
                from ..services.guardrails_service import _extract_messages_text
                ext_dec = await evaluate_external_guardrail(
                    GuardrailPhase.PRE_CALL,
                    _extract_messages_text(body.get("messages", [])),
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

    # 0b2. Semantic prompt validation (exemplar similarity gate)
    if isinstance(body, dict) and "messages" in body:
        from ..services.prompt_validation_service import validate_prompt
        verdict = await validate_prompt(session, body.get("messages", []),
                                        owner_id=owner_id, model=model or "")
        if not verdict.get("ok", True) and verdict.get("action") == "block":
            raise HTTPException(status_code=400,
                                detail=f"Semantic prompt validation: {verdict.get('reason', 'blocked')}")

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

    # Resolve backend
    from ..routing import decision as route_decision
    from ..routing.prefix_aware import AffinityRequest, session_from_headers
    route_decision.begin()
    backend = await get_target_backend(
        model,
        config_service,
        session,
        provider,
        owner_id=owner_id if not is_admin_ui else None,
        messages=body.get("messages", []) if isinstance(body, dict) else None,
        body=body if isinstance(body, dict) else None,
        affinity=AffinityRequest(
            salt=(body.get("cache_salt") if isinstance(body, dict) else None) or _vllm_salt,
            session_id=session_from_headers(request.headers),
            tenant=str(owner_id or "")),
    )

    if not is_admin_ui:
        await check_owner_permissions(session, owner_id, backend, path, model)

    # Danger block filter
    from ..services.owner_service import get_owner_block_endpoints
    normalized_path = "/" + path.lstrip("/")
    if owner_id != "anonymous" and await get_owner_block_endpoints(session, owner_id):
        dangerous = ["/api/pull", "/api/delete", "/api/push", "/api/create"]
        if any(normalized_path.startswith(d) for d in dangerous):
            raise HTTPException(status_code=403, detail=f"Dangerous endpoint '{normalized_path}' is blocked for Owner '{owner_id}'")

    # Cache lookup (exact + semantic). Only after the caller is allowed this
    # model and endpoint, and scoped to the caller's project, so one project
    # never reads another's answers.
    cache_lookup = await cache_service.lookup(
        body, model, owner_id, session, config_service,
        key_hash=_key_hash, namespace=cache_service.namespace_from(request.headers))
    # vLLM prefix-cache isolation: blocks are reused only within one cache partition.
    if _vllm_salt and isinstance(body, dict) and backend_type_name(backend) == "vllm":
        body = {**body, "cache_salt": _vllm_salt}
    if cache_lookup.hit is not None:
        await release_rate_limit_concurrency(request)
        return JSONResponse(content=cache_lookup.hit, headers=cache_lookup.headers)

    provider_id = provider if provider else backend.backend_type.value

    headers = await build_backend_auth_headers(request, backend, session, owner_id, provider_id)

    # 1d. Oversized-request handling. Beyond MAX_REQUEST_BYTES the request must
    # either be compressed with a helper model or answered with an explanation;
    # an HTML "413 Request Entity Too Large" from nginx is what agents cannot
    # parse (services/context_recovery_dispatch).
    recovery_headers: dict = {}
    body_compressed = False
    if isinstance(body, dict) and "messages" in body:
        from ..services.context_recovery_dispatch import compress_oversized_body
        new_body, too_large, recovery_headers = await compress_oversized_body(
            request=request, body=body, path=path, model=model, backend=backend,
            headers=headers, session=session, owner_id=owner_id,
            config_service=config_service,
        )
        if too_large is not None:
            await release_rate_limit_concurrency(request)
            return too_large
        if new_body is not body and isinstance(new_body, dict):
            body = new_body
            # A compressed context must not poison the caches: the stored answer
            # corresponds to the digest notes, not to the prompt the key was
            # computed from.
            body_compressed = True

    # 1e. Context window (services/context_window): when the prompt cannot fit the
    # model's window, fall back to a larger model, trim, digest, or reject clearly.
    if isinstance(body, dict) and "messages" in body:
        from ..context import prepare_context
        _rcm = await prepare_context(
            request=request, body=body, model=model, backend=backend,
            headers=headers, session=session, owner_id=owner_id,
            config_service=config_service,
        )
        body = _rcm.body
        if _rcm.mutated:
            body_compressed = True
        recovery_headers.update(_rcm.headers)

        from ..services.context_recovery_dispatch import preflight_context, record_context_reject
        ctx = await preflight_context(
            request=request, body=body, path=path, model=model, backend=backend,
            headers=headers, session=session, owner_id=owner_id,
            config_service=config_service, provider_id=provider_id,
        )
        if ctx.reject is not None:
            record_context_reject(backend, model, path, owner_id)
            await release_rate_limit_concurrency(request)
            return ctx.reject
        if ctx.action != "none":
            backend, model, headers, body = ctx.backend, ctx.model, ctx.headers, ctx.body
            body_compressed = True  # the answer no longer matches the cache key
            recovery_headers.update(ctx.report)

    # 1f. Tool-call loop circuit breaker (services/loop_guard): an agent repeating one
    # tool call gets a warning note, then a final answer instead of another round trip.
    if isinstance(body, dict) and "chat/completions" in path:
        from ..services import loop_guard
        body, _loop, _loop_stop = await loop_guard.guard(
            body, request=request, session=session, config_service=config_service,
            model=model or "unknown", owner_id=owner_id)
        if _loop_stop is not None:
            await release_rate_limit_concurrency(request)
            return _loop_stop
        if _loop.tripped:
            body_compressed = True  # the warned prompt must not fill the cache
            recovery_headers.update(_loop.headers)

    # Text-only model already seen rejecting images: drop them before sending.
    from ..services import multimodal_recovery
    _image_ctx = {"request": request, "session": session, "config_service": config_service,
                  "owner_id": owner_id}
    body, _image_headers = await multimodal_recovery.prepare(body, server=backend.name, model=model,
                                                            ctx=_image_ctx)
    recovery_headers.update(_image_headers)
    from ..services import audio_bridge
    _tts_plan = None
    if isinstance(body, dict) and audio_bridge.wants_audio(body):
        _acfg = await audio_bridge.load_config(session, config_service)
        if audio_bridge.should_synthesize(_acfg, body, target_model=model, path=path):
            body, _tts_plan = audio_bridge.plan_tts(body, _acfg)

    is_native_anthropic = (
        str(getattr(backend.backend_type, "value", backend.backend_type)).lower() == "anthropic"
    )
    if "anthropic" in backend.name.lower() or "claude" in (model or "").lower() or is_native_anthropic:
        existing_beta = headers.get("anthropic-beta")
        if not existing_beta:
            headers["anthropic-beta"] = "prompt-caching-2024-07-31"
        elif "prompt-caching" not in existing_beta:
            headers["anthropic-beta"] = f"{existing_beta},prompt-caching-2024-07-31"

    # ---------------------------------------------------------
    # Manual Span Management for Streaming & Detailed Telemetry
    # ---------------------------------------------------------
    
    # Get tenant-specific tracer (by owner and provider)
    tenant_tracer = PhoenixTraceManager.get_tracer(owner_id, provider_id)

    # Manual Span Management - model-named root span
    tracker = None  # live-stats handle, set once the request is dispatched
    span_name = f"chat {model}" if model else "llm_request"
    span = PhoenixTraceManager.start_root_span(owner_id, provider_id, span_name)
    
    try:
        # OpenInference attributes
        span.set_attribute("openinference.span.kind", "LLM")
        span.set_attribute("llm.model_name", model)
        
        # Standard attributes
        span.set_attribute("http.method", request.method)
        from ..services.agent_detector import detect_client
        agent_name, agent_version = detect_client(request.headers)
        span.set_attribute("agent.client", agent_name)
        span.set_attribute("agent.version", agent_version)
        span.set_attribute("http.url", str(request.url))
        span.set_attribute("owner.id", owner_id)
        span.set_attribute("provider", provider_id)
        span.set_attribute("model", model or "unknown")
        span.set_attribute("backend.name", backend.name)
        span.set_attribute("backend.url", backend.base_url)
        span.set_attribute("backend.fallback_urls", json.dumps(getattr(backend, "fallback_urls", []) or []))
        span.set_attribute("backend.type", str(backend.backend_type.value) if hasattr(backend.backend_type, 'value') else str(backend.backend_type))
        if body_compressed:
            span.set_attribute("context.recovery", "split")
            for _hk, _hv in recovery_headers.items():
                _hn = _hk.rsplit("Gateway-", 1)[-1].lower().replace("-", "_")
                span.set_attribute("context.recovery_" + _hn, _hv)
        
        # Extract and set input messages, prompts, and parameters
        input_val = None
        input_mime = "text/plain"
        if isinstance(body, dict):
            messages = body.get("messages", [])
            prompt = body.get("prompt")
            if messages:
                input_val = json.dumps(messages) if isinstance(messages, (list, dict)) else str(messages)
                input_mime = "application/json"
                span.set_attribute("input.value", input_val)
                span.set_attribute("input.mime_type", input_mime)
                span.set_attribute("llm.input_messages", input_val)
                flat_attrs = flatten_attributes(messages, prefix="llm.input_messages")
                for k, v in flat_attrs.items():
                    span.set_attribute(k, v)
            elif prompt:
                input_val = str(prompt)
                input_mime = "text/plain"
                span.set_attribute("input.value", input_val)
                span.set_attribute("input.mime_type", input_mime)
                    
            params = {k: v for k, v in body.items() if k not in ("messages", "model", "prompt")}
            if params:
                 span.set_attribute("llm.invocation_parameters", json.dumps(params))

        start_time = time.time()
        raw_body = await request.body() if not body else None
        
        is_retry = await config_service.get_setting(session, "ENABLE_RETRY_BACKOFF", "false")
        enable_retry = str(is_retry).lower() == "true"

        body = inject_stream_usage(body, backend_type_name(backend))
        # Per-client-agent output profile (Settings > Routing, project override).
        from ..services import client_profiles
        client_profile = await client_profiles.resolve(session, config_service, agent_name, owner_id)
        body, _profile_applied = client_profiles.apply_request(
            body, client_profile, style="anthropic" if is_native_anthropic else "openai")
        if _profile_applied:
            span.set_attribute("client.profile", ",".join(_profile_applied))
        _norm_thinking, _strip_thinking = client_profiles.stream_flags(client_profile, False)
        set_llm_attributes(
            span, model=model or "unknown", provider=provider_id, operation="chat",
            server_name=backend.name, server_type=backend_type_name(backend), user_id=owner_id,
            input_value=input_val, input_mime_type=input_mime,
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
        recovery_headers.update(_tgate.response_headers)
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
            # Upstream answered "too big"? Compress and replay once, here, before
            # the rejection reaches the client. The hook only ever buffers the
            # small error envelope of a 400/413/422 and hands back a streamable
            # response, so the normal error path is byte-identical.
            if r.status_code >= 400 and isinstance(body, dict) and "messages" in body:
                # A text-only model refused image parts: replay once without them.
                img_retry = await multimodal_recovery.retry_without_images(
                    client=client, r=r, used_url=used_url, body=body, path=path, model=model,
                    backend=backend, headers=headers, ctx=_image_ctx,
                )
                if img_retry is not None:
                    r, used_url, client = img_retry.response, img_retry.used_url, img_retry.client
                    recovery_headers.update(img_retry.headers)
                    if img_retry.recovered:
                        _replayed = True
                        span.set_attribute("request.images_removed", True)
            if r.status_code >= 400 and isinstance(body, dict) and "messages" in body:
                # Upstream said "prompt too long": fallback -> trim -> digest, once; else a
                # clear context_length_exceeded 400 (services/context_recovery_dispatch).
                from ..services.context_recovery_dispatch import (
                    postflight_context, record_context_reject)
                ctx = await postflight_context(
                    client=client, r=r, used_url=used_url, body=body, path=path, model=model,
                    backend=backend, headers=headers, session=session, owner_id=owner_id,
                    request=request, config_service=config_service, provider_id=provider_id,
                )
                r, used_url, client = ctx.response, ctx.used_url, ctx.client
                if ctx.reject is not None:
                    span.set_attribute("context.recovery", "rejected")
                    record_context_reject(backend, model, path, owner_id)
                    track_done(tracker, success=False, status_code=400, error_type="bad_request")
                    span.set_status(trace.Status(trace.StatusCode.ERROR, "context_length_exceeded"))
                    span.end()
                    await release_throttle_ticket(_throttle_ticket)
                    await release_rate_limit_concurrency(request)
                    return ctx.reject
                if ctx.action != "none":
                    backend, model, headers, body = ctx.backend, ctx.model, ctx.headers, ctx.body
                    recovery_headers.update(ctx.report)
                    body_compressed = True
                    span.set_attribute("context.recovery", ctx.action)
            if r.status_code == 200 and not _replayed and not body_compressed and _tts_plan is None:
                # 200 with no text and no tool calls: replay once (services/empty_reply_recovery).
                from ..services import empty_reply_recovery
                empty_retry = await empty_reply_recovery.retry_if_empty(
                    client=client, r=r, used_url=used_url, body=body, path=path, model=model,
                    backend=backend, headers=headers,
                )
                if empty_retry is not None:
                    _empty_replayed = True
                    r, used_url, client = empty_retry.response, empty_retry.used_url, empty_retry.client
                    recovery_headers.update(empty_retry.headers)
                    if empty_retry.recovered:
                        span.set_attribute("response.empty_retry", empty_retry.headers.get(
                            empty_reply_recovery.RESPONSE_HEADER, "1"))
            is_streaming = isinstance(body, dict) and bool(body.get("stream", False))
            if r.status_code == 200 and not is_streaming and isinstance(body, dict) and body.get("tools"):
                from ..services import tool_name_guard
                r, _tg_report = await tool_name_guard.guard_response(
                    r=r, body=body, model=model or "unknown",
                )
                recovery_headers.update(_tg_report.headers())
            # prefix_aware: remember which backend (fallback-aware) now holds this prefix.
            if r.status_code < 400 and not (_replayed or body_compressed or _empty_replayed):
                route_decision.learn(backend.name)
            served_model = served_model_of(r, model or "unknown")
            tracker.retarget(backend.name, backend_type_name(backend), served_model)
            target_url = clean_target_url(used_url, path)
            span.set_attribute("http.url", target_url)
            span.set_attribute("backend.used_url", used_url)
            # One ledger row per routed request, keyed on the URL actually used so
            # fallback targets are attributed correctly.
            record_routed_url(target_url, request=request, owner_id=owner_id, model=model)

            api_key_hash = getattr(request.state.user, "key_hash", None) if hasattr(request.state, "user") else None
            enable_spend = await config_service.get_setting(session, "ENABLE_SPEND_TRACKING", "true")

            async def on_stream_complete(in_tokens: int, out_tokens: int, chunks: list[bytes], cancelled: bool = False):
                await release_throttle_ticket(_throttle_ticket)
                record_throttle_completion(
                    backend.name,
                    served_model,
                    success=(not cancelled and r.status_code < 400),
                )
                await release_rate_limit_concurrency(request)
                total_tokens = in_tokens + out_tokens
                await record_request_tokens(request, total_tokens)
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
                                provider=provider_id or "unknown",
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
                                    provider=provider_id or "unknown",
                                    input_tokens=in_tokens,
                                    output_tokens=out_tokens,
                                )
                                await db_sess.commit()
                    except Exception as e:
                        logger.warning("Failed to record spend: %s", e)

                if (not cancelled and not is_streaming and not body_compressed and _tts_plan is None
                        and cache_lookup.active):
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

            async def _finish_proxy(trk, req, tkt):
                if trk is not None:
                    finish_open_tracker(trk)
                await release_throttle_ticket(tkt)
                await release_rate_limit_concurrency(req)

            # 3. Pass span to streaming generator which handles ending it
            from ..proxy_helpers import output_guardrail_kwargs, output_pii_kwargs
            response_headers = passthrough_response_headers(r.headers)
            response_headers.update(recovery_headers)
            _route_reason = route_decision.header_value(admin_ui=is_admin_ui)
            if _route_reason:
                response_headers[route_decision.ROUTE_REASON_HEADER] = _route_reason
            _gen = stream_with_telemetry(
                r, start_time, used_url, served_model, path, owner_id, span, client,
                normalize_thinking=_norm_thinking, strip_thinking=_strip_thinking,
                on_complete=on_stream_complete,
                server_name=backend.name, server_type=backend_type_name(backend), tracker=tracker,
                **{**(await output_guardrail_kwargs(session, model=served_model)),
                   **(await output_pii_kwargs(session, model=served_model, owner_id=owner_id))},
            )
            if (
                r.status_code == 200
                and is_streaming
                and isinstance(body, dict)
                and body.get("tools")
                and _tts_plan is None
                and "text/event-stream" in (r.headers.get("content-type") or "").lower()
            ):
                from ..services import tool_name_guard
                _gen = tool_name_guard.guard_sse_stream(_gen, body=body, model=served_model)
            if _tts_plan is not None:
                _gen = audio_bridge.wrap_response(_gen, _tts_plan, status_code=r.status_code, **_image_ctx)
                response_headers[audio_bridge.TTS_HEADER] = _tts_plan["model"]
            _throttle_handed_off = True
            return StreamingResponse(
                _gen,
                status_code=r.status_code,
                headers=response_headers,
                background=BackgroundTask(_finish_proxy, tracker, request, _throttle_ticket),
            )

        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RequestError) as exc:
            # All URLs failed
            await release_throttle_ticket(_throttle_ticket)
            record_throttle_completion(backend.name, model or "unknown", success=False)
            await release_rate_limit_concurrency(request)
            span.set_status(trace.Status(trace.StatusCode.ERROR, str(exc)))
            span.record_exception(exc)
            
            duration = time.time() - start_time
            track_done(tracker, success=False, status_code=502, error_type="upstream_failure")
            record_request_metrics(
                 backend_url=backend.base_url, model=model or "unknown", endpoint_uri=path, user_name=owner_id,
                 success=False, request_duration=duration,
                 server=backend.name, server_type=backend_type_name(backend),
            )
            span.end()
            all_urls = _get_all_urls(backend)
            logger.error("All backend URLs failed: %s. Last error: %s", all_urls, exc)
            from ..services.error_sanitizer import sanitize_error_message
            safe_err = sanitize_error_message(str(exc), status_code=502)
            raise HTTPException(
                status_code=502,
                detail=safe_err
            )
                
    except Exception as e:
        if "_throttle_handed_off" in locals() and not _throttle_handed_off:
            await release_throttle_ticket(_throttle_ticket)
        await release_rate_limit_concurrency(request)
        # Dispatched but failed without reaching the stream (e.g. fallback chain exhausted):
        # record it, otherwise the failure is invisible to metrics.
        if tracker is not None and not tracker.finished:
            track_done(tracker, success=False, status_code=500, error_type="upstream_failure")
            record_request_metrics(
                backend_url=backend.base_url, model=model or "unknown", endpoint_uri=path,
                user_name=owner_id, success=False, request_duration=time.time() - start_time,
                server=backend.name, server_type=backend_type_name(backend),
            )
        # Catch-all for other errors (e.g. during span setup)
        if span.is_recording():
             span.set_status(trace.Status(trace.StatusCode.ERROR, str(e)))
             span.record_exception(e)
             span.end()
        raise e


@router.api_route("/{path:path}", methods=["GET"])
@router.api_route("/{path:path}", methods=["POST"])
@router.api_route("/{path:path}", methods=["PUT"])
@router.api_route("/{path:path}", methods=["DELETE"])
@router.api_route("/{path:path}", methods=["OPTIONS"])
@router.api_route("/{path:path}", methods=["HEAD"])
@router.api_route("/{path:path}", methods=["PATCH"])
async def proxy_request(
    path: str,
    request: Request,
    config_service: ConfigService = Depends(get_config_service),
    session: AsyncSession = Depends(get_session)
) -> StreamingResponse:
    """Proxy request to the selected LLM backend with dynamic routing + fallback."""
    await apply_rate_limit(request)
    try:
        return await _proxy_request_core(path, request, config_service, session)
    except Exception:
        await release_rate_limit_concurrency(request)
        raise



