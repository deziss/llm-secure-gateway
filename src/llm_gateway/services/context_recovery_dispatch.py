"""Glue between the proxy router and 413 context recovery.

``context_recovery`` holds the policy (split / digest / reduce) and
``proxy_helpers`` holds the transport. This module is the only place that knows
both, so the router stays a few lines of intent instead of a stack of closures.

Two entry points, one core:

``compress_oversized_body``
    pre-flight: the gateway's own ``MAX_REQUEST_BYTES`` was exceeded.
``retry_with_compressed_body``
    post-response: the upstream answered 413 / context-length and the request
    is worth re-sending once with a compressed history.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from .. import config
from ..observability.internal_llm import record_internal_llm_call
from .body_budget import body_size, messages_from
from .context_recovery import (
    ContextRecoverer,
    RecoveryConfig,
    RecoveryOutcome,
    build_messages_too_large_error,
    load_recovery_config,
    upstream_says_oversized,
)

logger = logging.getLogger(__name__)

# A digest call must never be the thing that stalls a request for minutes.
DIGEST_TIMEOUT = 60.0
# Enough of an upstream error envelope to recognise "too big". Error bodies are
# small, and nothing larger than this is ever buffered here.
ERR_PROBE_BYTES = 8192
# Statuses that can mean "your request/context is too big". Anything else is
# never buffered, so the normal error paths are untouched.
OVERSIZED_STATUSES = frozenset({400, 413, 422})

_DROP_REQUEST_HEADERS = ("content-length", "content-type", "transfer-encoding",
                         "accept-encoding")


def _serialize(data: dict) -> bytes:
    """Match the router's escaping so the digest probe sees the real byte size."""
    return json.dumps(data).encode("utf-8")


def _forward_headers(headers: dict, content: bytes) -> dict:
    fwd = {k: v for k, v in headers.items() if k.lower() not in _DROP_REQUEST_HEADERS}
    fwd["content-type"] = "application/json"
    fwd["content-length"] = str(len(content))
    return fwd


def _digest_path(path: str) -> str:
    """Digest calls are always OpenAI-style chat completions."""
    return path if "chat/completions" in path else "v1/chat/completions"


def error_response(limit_bytes: int, actual_bytes: int, cfg: RecoveryConfig,
                   reason: str = "") -> JSONResponse:
    """Explanatory 413.

    Not an ``HTTPException`` on purpose: FastAPI would wrap the body in
    ``{"detail": ...}`` while clients parse ``error.message``.
    """
    return JSONResponse(
        status_code=413,
        content=build_messages_too_large_error(limit_bytes, actual_bytes, cfg, reason=reason),
        headers={"X-Gateway-Request-Limit-Bytes": str(limit_bytes)},
    )


async def _resolve_helper(cfg: RecoveryConfig, *, request, backend, headers, session,
                          owner_id, model, messages, config_service):
    """Backend + headers for digest calls; raises HTTPException when unusable."""
    if not cfg.helper_model or cfg.helper_model == model:
        return backend, headers, (cfg.helper_model or model)

    from ..proxy_helpers import build_backend_auth_headers, get_target_backend

    helper_backend = await get_target_backend(
        cfg.helper_model, config_service, session, None,
        owner_id=None if owner_id == "anonymous" else owner_id,
        messages=messages,
    )
    helper_headers = await build_backend_auth_headers(
        request, helper_backend, session, owner_id,
        getattr(helper_backend.backend_type, "value", helper_backend.backend_type),
    )
    return helper_backend, helper_headers, helper_backend.name


def _make_sender(helper_backend, helper_headers: dict, path: str):
    """Build ``send(payload) -> (status, dict)`` on the gateway's own transport."""
    from ..proxy_helpers import try_backend_with_fallback

    async def _send(payload: dict):
        content = _serialize(payload)
        t0, status, err, data = time.perf_counter(), 0, None, None
        r = client = None
        try:
            r, _used, client = await try_backend_with_fallback(
                helper_backend, _digest_path(path), "POST",
                _forward_headers(helper_headers, content), None, content,
                timeout=DIGEST_TIMEOUT, enable_retry=False,
            )
            # `try_backend_with_fallback` always hands back an open stream, and
            # httpx refuses `.json()`/`.text` until the body is buffered. Reading
            # here is also what lets a non-JSON error page become a probe string.
            raw = await r.aread()
            status = r.status_code
            try:
                data = json.loads(raw)
            except Exception:
                data = {"error": {"message": raw[:ERR_PROBE_BYTES].decode("utf-8", "replace")}}
        except Exception as exc:  # noqa: BLE001 - trace the digest call, then let recovery decide
            err = type(exc).__name__
            raise
        finally:
            if r is not None:
                await r.aclose()
            if client is not None:
                await client.aclose()
            record_internal_llm_call(
                component="context_recovery", model=str(payload.get("model") or "unknown"),
                server=helper_backend.name, status_code=status,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                response=data if isinstance(data, dict) else None, error_type=err)
        if not isinstance(data, dict):
            data = {"choices": [{"message": {"content": str(data)}}]}
        return r.status_code, data

    return _send


async def _compress(cfg: RecoveryConfig, *, request, body: dict, path: str,
                    model: str, backend, headers: dict, session, owner_id,
                    config_service, actual: int):
    """Run one recovery attempt. Returns ``(reduced | None, outcome)``."""
    outcome = RecoveryOutcome(attempted=True, original_bytes=actual)
    try:
        helper_backend, helper_headers, helper_name = await _resolve_helper(
            cfg, request=request, backend=backend, headers=headers, session=session,
            owner_id=owner_id, model=model, messages=messages_from(body),
            config_service=config_service,
        )
    except HTTPException as exc:
        outcome.reason = f"helper model '{cfg.helper_model}' is not usable ({exc.detail})"
        return None, outcome
    except Exception as exc:  # noqa: BLE001
        outcome.reason = f"helper model '{cfg.helper_model}' could not be resolved ({exc})"
        return None, outcome

    outcome.helper_model = helper_name
    sender = _make_sender(helper_backend, helper_headers, path)
    try:
        reduced = await ContextRecoverer(cfg, sender).recover(body, model, outcome)
    except Exception as exc:  # noqa: BLE001 - recovery must never mask the original error
        logger.warning("Context recovery errored: %s", exc, exc_info=True)
        reduced, outcome.reason = None, f"recovery raised {type(exc).__name__}"
    if reduced is not None:
        outcome.final_bytes = body_size(reduced, raw=None)
        outcome.succeeded = True
    return reduced, outcome


async def compress_oversized_body(*, request, body, path, model, backend,
                                  headers: dict, session, owner_id, config_service):
    """Compress a chat payload the gateway itself considers too large.

    Returns ``(body, None, report)`` when the caller may proceed unchanged, or
    ``(None, response, report)`` when it must answer with ``response``.
    ``report`` holds the ``X-Gateway-Context-*`` response headers; they are never
    added to ``headers``, which is forwarded to the upstream.
    """
    if not isinstance(body, dict) or not messages_from(body):
        return body, None, {}

    actual = body_size(body, raw=None)
    limit = config.MAX_REQUEST_BYTES
    cfg = await load_recovery_config(config_service, session, actual, limit)

    if not cfg.enabled or actual <= limit:
        if actual > limit:
            return None, error_response(limit, actual, cfg), {}
        return body, None, {}

    reduced, outcome = await _compress(cfg, request=request, body=body, path=path,
                                       model=model, backend=backend, headers=headers,
                                       session=session, owner_id=owner_id,
                                       config_service=config_service, actual=actual)

    if reduced is None:
        return None, error_response(limit, actual, cfg, reason=outcome.reason), \
            outcome.headers()
    if outcome.final_bytes > limit:
        outcome.succeeded = False
        return None, error_response(limit, outcome.final_bytes, cfg,
                                    reason="compressed context still exceeds the limit"), \
            outcome.headers()

    logger.info("Context recovery applied for model '%s': %d -> %d bytes in %d digest(s)%s",
                model, actual, outcome.final_bytes, outcome.digests,
                " (lossy)" if outcome.lossy else "")
    return reduced, None, outcome.headers()


class _BufferedStream(httpx.AsyncByteStream):
    """Minimal async byte stream so a buffered body stays iterable."""

    def __init__(self, content: bytes):
        self._content = content

    async def __aiter__(self):
        if self._content:
            yield self._content


@dataclass
class RetryResult:
    """What the router should stream after an upstream oversized rejection.

    ``recovered`` distinguishes "we replayed a compressed request" from "we only
    buffered the error to read it", so tracing and cache policy stay honest.
    """

    response: httpx.Response
    used_url: str
    client: Any
    headers: dict = field(default_factory=dict)
    recovered: bool = False


async def _probe_error(r: httpx.Response) -> tuple[str, httpx.Response]:
    """Read the (small) error envelope and hand back a *still streamable* response.

    ``aread()`` marks a response consumed, and the router's streaming wrapper
    raises ``StreamConsumed`` on the next iterator, so whenever the caller keeps
    the response we rebuild it from the buffered bytes.
    """
    content = await r.aread()
    # ``Response.request`` raises RuntimeError (not AttributeError) when unset,
    # so ``getattr(..., None)`` cannot be used as a safe accessor.
    try:
        original_request = r.request
    except RuntimeError:
        original_request = None
    # ``content=`` would mark the new response consumed as well, and the router
    # streams with ``aiter_raw``; a fresh byte stream keeps it iterable.
    rebuilt = httpx.Response(status_code=r.status_code, headers=dict(r.headers),
                             stream=_BufferedStream(content), request=original_request)
    return content[:ERR_PROBE_BYTES].decode("utf-8", errors="ignore"), rebuilt


async def retry_with_compressed_body(*, client, r: httpx.Response, used_url: str = "",
                                    body=None, path, model, backend, headers: dict,
                                    session, owner_id, request, config_service,
                                    force_digest: bool = False):
    """Re-send once with a compressed context when the upstream said "too big".

    Returns ``None`` when nothing was touched (stream ``r`` as-is), or a
    ``RetryResult`` describing the response to stream instead -- either the
    compressed retry, or a byte-identical buffered copy of the original error
    (recovery attempted but impossible). ``used_url`` is echoed back so the
    caller's tracing is unaffected either way. ``force_digest`` is set by the
    strategy chain once it has already decided digest is allowed for this request
    (``X-Gateway-Context-Strategy: digest`` or the setting).
    """
    if not isinstance(body, dict) or not messages_from(body):
        return None
    # Never read a body we would not act on: buffering is reserved for the three
    # statuses that can mean "too big", and only once recovery is switched on.
    if r.status_code not in OVERSIZED_STATUSES:
        return None

    actual = body_size(body, raw=None)
    cfg = await load_recovery_config(config_service, session, actual, config.MAX_REQUEST_BYTES)
    if force_digest:
        cfg.enabled = True
    if not cfg.enabled:
        logger.info("Upstream %s looks like an oversized-request rejection for model "
                    "'%s'; enable CONTEXT_RECOVERY_ENABLED to retry compressed",
                    r.status_code, model)
        return None

    # Upstream error envelopes are small, and reading one is the only way to tell
    # "too big" from any other 400.
    try:
        probe, r = await _probe_error(r)
    except Exception:  # pragma: no cover - defensive
        return None
    if not upstream_says_oversized(r.status_code, probe):
        # We already buffered the body, so hand back the rebuilt copy: the
        # original object can no longer be iterated.
        return RetryResult(response=r, used_url=used_url, client=client)

    reduced, outcome = await _compress(cfg, request=request, body=body, path=path,
                                      model=model, backend=backend, headers=headers,
                                      session=session, owner_id=owner_id,
                                      config_service=config_service, actual=actual)
    if reduced is None:
        logger.info("Upstream oversized rejection (HTTP %s) for model '%s' not recoverable: %s",
                    r.status_code, model, outcome.reason)
        return RetryResult(response=r, used_url=used_url, client=client)

    content = _serialize(reduced)
    from ..proxy_helpers import try_backend_with_fallback

    t0, status, err = time.perf_counter(), 0, None
    try:
        r2, used_url, client2 = await try_backend_with_fallback(
            backend, path, "POST", _forward_headers(headers, content), None, content,
            enable_retry=False,
        )
        status = r2.status_code
    except Exception as exc:  # noqa: BLE001 - keep serving the original error
        err = type(exc).__name__
        logger.warning("Context recovery retry failed for model '%s': %s", model, exc)
        return None
    finally:
        record_internal_llm_call(
            component="context_recovery", model=model or "unknown",
            server=getattr(backend, "name", None), status_code=status,
            duration_ms=(time.perf_counter() - t0) * 1000.0, error_type=err)

    # The rejected response is only discarded once the retry is in hand, so a
    # failed recovery leaves the client's error untouched. The pooled client
    # stays open and is closed by the router when the retry finishes streaming.
    try:
        await r.aclose()
    except Exception:  # pragma: no cover
        pass

    logger.info("Context recovery retry succeeded for model '%s': %d -> %d bytes in "
                "%d digest(s)", model, actual, outcome.final_bytes, outcome.digests)
    return RetryResult(response=r2, used_url=used_url, client=client2,
                       headers=outcome.headers(), recovered=True)


def describe(outcome: Any) -> dict:
    """Span/telemetry-friendly view of a RecoveryOutcome."""
    if outcome is None:
        return {}
    return {
        "context.recovery_attempted": bool(getattr(outcome, "attempted", False)),
        "context.recovery_succeeded": bool(getattr(outcome, "succeeded", False)),
        "context.recovery_digests": int(getattr(outcome, "digests", 0) or 0),
        "context.recovery_lossy": bool(getattr(outcome, "lossy", False)),
        "context.recovery_original_bytes": int(getattr(outcome, "original_bytes", 0) or 0),
        "context.recovery_final_bytes": int(getattr(outcome, "final_bytes", 0) or 0),
    }


# ---------------------------------------------------------------------------
# Context-window strategy chain (services/context_window)
#
# Order when the prompt does not fit the model's window:
#   a. fallback  -- model_options[model].context_fallback, once, if it is bigger
#   b. trim      -- middle trim, only when CONTEXT_TRIM_ENABLED or the header says so
#   c. digest    -- the map-reduce above, only when CONTEXT_RECOVERY_ENABLED or the header
#   d. reject    -- a clear context_length_exceeded 400 (no upstream wait)
# ``X-Gateway-Context-Strategy: none`` skips a-c; d always applies.
# ---------------------------------------------------------------------------

from dataclasses import field as _field  # noqa: E402

from .context_window import (  # noqa: E402
    CONTEXT_HEADER,
    STRATEGY_HEADER,
    TRIM_ENV,
    clear_error_body,
    configured_fallback,
    context_limit,
    estimate_prompt_tokens,
    input_tokens,
    is_context_length_error,
    middle_trim,
    over_limit,
    remember_limit,
)


@dataclass
class Strategy:
    none: bool = False
    trim: bool = False
    digest: bool = False


@dataclass
class ContextOutcome:
    """What the strategy chain decided, for the router to apply.

    ``action`` is ``none`` (nothing changed), ``fallback``, ``trim``, ``digest`` or
    ``reject``. ``response`` is the response to stream (post-response only; always
    a streamable copy). ``reject`` is a ready JSONResponse for the 400.
    """

    action: str = "none"
    backend: Any = None
    model: str = ""
    body: Any = None
    headers: Optional[dict] = None
    response: Any = None
    used_url: str = ""
    client: Any = None
    reject: Optional[JSONResponse] = None
    report: dict = _field(default_factory=dict)
    limit: Optional[int] = None
    prompt_tokens: int = 0


def _bool_str(value: Any, default: bool) -> bool:
    if isinstance(value, str) and value.strip():
        return value.strip().lower() == "true"
    return default


async def resolve_strategy(request, config_service, session) -> Strategy:
    """Per-request strategy: header overrides, then SystemSettings, then env."""
    raw = ""
    hdrs = getattr(request, "headers", None)
    if hdrs is not None:
        try:
            value = hdrs.get(STRATEGY_HEADER)
        except Exception:  # noqa: BLE001
            value = None
        raw = value.strip().lower() if isinstance(value, str) else ""
    if raw == "none":
        return Strategy(none=True)
    try:
        trim_setting = await config_service.get_setting(
            session, TRIM_ENV, "true" if config.CONTEXT_TRIM_ENABLED else "false")
    except Exception:  # noqa: BLE001 - settings unavailable: use the env default
        trim_setting = None
    trim = raw == "trim" or _bool_str(trim_setting, config.CONTEXT_TRIM_ENABLED)
    digest = raw == "digest"
    if not digest:
        cfg = await load_recovery_config(config_service, session, 0, 0)
        digest = bool(cfg.enabled)
    return Strategy(trim=trim, digest=digest)


async def _auth_headers(request, backend, session, owner_id, provider_id: str) -> dict:
    from ..proxy_helpers import build_backend_auth_headers
    pid = provider_id or str(getattr(getattr(backend, "backend_type", None), "value",
                                     getattr(backend, "backend_type", "")) or "")
    return await build_backend_auth_headers(request, backend, session, owner_id, pid)


async def _fallback_target(*, backend, model, body, limit, estimate, session,
                           config_service, owner_id, path: str = ""):
    """(backend, real_model) of the configured context fallback, if it is bigger."""
    raw = configured_fallback(backend, model)
    if not raw or raw == model:
        return None
    from ..proxy_helpers import get_target_backend
    from .fallback_service import resolve_alias
    try:
        _, real_model, _ = await resolve_alias(session, raw)
    except Exception:  # noqa: BLE001
        real_model = raw
    try:
        fb_backend = await get_target_backend(
            raw, config_service, session, None,
            owner_id=None if owner_id in (None, "anonymous") else owner_id,
            messages=messages_from(body) or None)
    except Exception as exc:  # noqa: BLE001 - an unusable fallback just means no fallback
        logger.info("Context fallback '%s' for '%s' is not routable: %s", raw, model, exc)
        return None
    if owner_id not in (None, "anonymous"):
        # The caller must be allowed to use the fallback exactly as if it had asked for it;
        # a denied fallback just means no fallback (the request then gets the clear 400).
        from ..proxy_helpers import check_owner_permissions
        try:
            await check_owner_permissions(session, owner_id, fb_backend, path, real_model)
        except Exception as exc:  # noqa: BLE001
            logger.info("Context fallback '%s' for '%s' not permitted for this owner: %s",
                        raw, model, exc)
            return None
    fb_limit = await context_limit(fb_backend, real_model)
    if fb_limit is not None and (fb_limit <= (limit or 0) or over_limit(estimate, fb_limit)):
        logger.info("Context fallback '%s' (window %s) is not larger for a %s-token prompt",
                    real_model, fb_limit, estimate)
        return None
    return fb_backend, real_model


def _reject(*, limit, prompt_tokens, model, anthropic, upstream_text=None) -> JSONResponse:
    upstream = None
    if upstream_text:
        from .error_sanitizer import extract_upstream_message, sanitize_upstream_message
        try:
            raw = upstream_text.encode() if isinstance(upstream_text, str) else upstream_text
            msg = extract_upstream_message(raw)
            upstream = sanitize_upstream_message(msg) if msg else None
        except Exception:  # noqa: BLE001 - the clear error must not fail
            upstream = None
    return JSONResponse(
        status_code=400,
        content=clear_error_body(limit=limit, prompt_tokens=prompt_tokens, model=model,
                                 anthropic=anthropic, upstream=upstream),
        headers={CONTEXT_HEADER: "rejected:context_length_exceeded"},
    )


def record_context_reject(backend, model: str, path: str, owner_id: str) -> None:
    """One metrics row for a request the gateway answered itself (no upstream call)."""
    try:
        from ..telemetry import record_request_metrics
        from ..proxy_helpers import backend_type_name
        record_request_metrics(
            backend_url=getattr(backend, "base_url", "") or "", model=model or "unknown",
            endpoint_uri=path, user_name=owner_id, success=False, request_duration=0.0,
            server=getattr(backend, "name", None), server_type=backend_type_name(backend),
        )
    except Exception as exc:  # noqa: BLE001 - metrics must not break the 400
        logger.debug("Could not record context reject metrics: %s", exc)


async def _digest_to_fit(*, request, body, path, model, backend, headers, session,
                         owner_id, config_service, limit):
    """Run the digest map-reduce sized to the context window instead of MAX_REQUEST_BYTES."""
    approx_limit_bytes = int((limit or 0) * 4) or config.MAX_REQUEST_BYTES
    actual = body_size(body, raw=None)
    cfg = await load_recovery_config(config_service, session, actual, approx_limit_bytes)
    cfg.enabled = True
    return await _compress(cfg, request=request, body=body, path=path, model=model,
                           backend=backend, headers=headers, session=session,
                           owner_id=owner_id, config_service=config_service, actual=actual)


async def preflight_context(*, request, body, path, model, backend, headers, session,
                            owner_id, config_service, provider_id: str = "",
                            anthropic: bool = False, allow_digest: bool = True) -> ContextOutcome:
    """Before dispatch: if the prompt cannot fit the window, pick a strategy now.

    Only acts when the window is known (``model_options``, the upstream's
    ``max_model_len``, or a learned 400). The caller applies ``action``: swap
    ``backend``/``model``/``headers``/``body`` and merge ``report`` into the
    response headers, or return ``reject`` as-is.
    """
    out = ContextOutcome(backend=backend, model=model, body=body, headers=headers)
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return out
    limit = await context_limit(backend, model)
    estimate = estimate_prompt_tokens(body)
    out.limit, out.prompt_tokens = limit, input_tokens(body)
    if not over_limit(estimate, limit):
        return out

    strat = await resolve_strategy(request, config_service, session)
    if not strat.none:
        fb = await _fallback_target(backend=backend, model=model, body=body, limit=limit,
                                    estimate=estimate, session=session,
                                    config_service=config_service, owner_id=owner_id,
                                    path=path)
        if fb is not None:
            fb_backend, real_model = fb
            out.action, out.backend, out.model = "fallback", fb_backend, real_model
            out.body = {**body, "model": real_model}
            out.headers = await _auth_headers(request, fb_backend, session, owner_id, "")
            out.limit = await context_limit(fb_backend, real_model)
            out.report = {CONTEXT_HEADER: f"fallback:{real_model}"}
            return out
        if strat.trim and limit:
            tr = middle_trim(body, limit)
            if tr.dropped and tr.fits:
                out.action, out.body = "trim", tr.body
                out.report = {CONTEXT_HEADER: f"trimmed:{tr.dropped}"}
                return out
        if strat.digest and allow_digest:
            reduced, oc = await _digest_to_fit(
                request=request, body=body, path=path, model=model, backend=backend,
                headers=headers, session=session, owner_id=owner_id,
                config_service=config_service, limit=limit)
            if reduced is not None and not over_limit(estimate_prompt_tokens(reduced), limit):
                out.action, out.body = "digest", reduced
                out.report = oc.headers()
                return out

    out.action = "reject"
    out.reject = _reject(limit=limit, prompt_tokens=out.prompt_tokens, model=model,
                         anthropic=anthropic)
    return out


async def _resend(backend, path: str, headers: dict, body: dict):
    from ..proxy_helpers import try_backend_with_fallback
    content = _serialize(body)
    return await try_backend_with_fallback(
        backend, path, "POST", _forward_headers(headers, content), None, content,
        enable_retry=False)


async def _close(resp) -> None:
    try:
        await resp.aclose()
    except Exception:  # pragma: no cover
        pass


async def postflight_context(*, client, r: httpx.Response, used_url: str = "", body,
                             path, model, backend, headers: dict, session, owner_id,
                             request, config_service, provider_id: str = "",
                             anthropic: bool = False, allow_digest: bool = True) -> ContextOutcome:
    """After the upstream answered: if it says the prompt is too long, act once.

    Always returns an outcome whose ``response`` is streamable. ``action`` is
    ``none`` for anything that is not a context-length error, so the caller's
    normal path is unchanged. Never loops: each strategy is tried at most once.
    """
    out = ContextOutcome(action="none", response=r, used_url=used_url, client=client,
                         backend=backend, model=model, body=body, headers=headers)
    if r.status_code not in OVERSIZED_STATUSES or not isinstance(body, dict) \
            or not isinstance(body.get("messages"), list):
        return out
    probe, rebuilt = await _probe_error(r)
    out.response = rebuilt
    err = is_context_length_error(rebuilt.status_code, probe)
    if err is None:
        return out

    remember_limit(backend, model, err.limit)
    limit = await context_limit(backend, model)
    estimate = estimate_prompt_tokens(body)
    out.limit, out.prompt_tokens = limit, input_tokens(body)
    strat = await resolve_strategy(request, config_service, session)

    if not strat.none:
        fb = await _fallback_target(backend=backend, model=model, body=body, limit=limit,
                                    estimate=estimate, session=session,
                                    config_service=config_service, owner_id=owner_id,
                                    path=path)
        if fb is not None:
            fb_backend, real_model = fb
            new_body = {**body, "model": real_model}
            new_headers = await _auth_headers(request, fb_backend, session, owner_id, "")
            try:
                r2, used2, client2 = await _resend(fb_backend, path, new_headers, new_body)
            except Exception as exc:  # noqa: BLE001 - keep the original error
                logger.warning("Context fallback to '%s' failed: %s", real_model, exc)
            else:
                await _close(rebuilt)
                out.action, out.response, out.used_url, out.client = "fallback", r2, used2, client2
                out.backend, out.model, out.body, out.headers = fb_backend, real_model, new_body, new_headers
                out.report = {CONTEXT_HEADER: f"fallback:{real_model}"}
                return out

        if strat.trim and limit:
            tr = middle_trim(body, limit)
            if tr.dropped and tr.fits:
                try:
                    r2, used2, client2 = await _resend(backend, path, headers, tr.body)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Context trim retry failed for '%s': %s", model, exc)
                else:
                    await _close(rebuilt)
                    out.action, out.response, out.used_url, out.client = "trim", r2, used2, client2
                    out.body = tr.body
                    out.report = {CONTEXT_HEADER: f"trimmed:{tr.dropped}"}
                    return out

        if strat.digest and allow_digest:
            res = await retry_with_compressed_body(
                client=client, r=rebuilt, used_url=used_url, body=body, path=path, model=model,
                backend=backend, headers=headers, session=session, owner_id=owner_id,
                request=request, config_service=config_service, force_digest=True)
            if res is not None and res.recovered:
                out.action, out.response = "digest", res.response
                out.used_url, out.client, out.report = res.used_url, res.client, res.headers
                return out

    await _close(rebuilt)
    out.action = "reject"
    out.response = None
    out.reject = _reject(limit=limit, prompt_tokens=out.prompt_tokens, model=model,
                         anthropic=anthropic, upstream_text=probe)
    return out


async def upstream_context_reject(*, backend, model: str, body, status: int, text: str,
                                  anthropic: bool) -> Optional[JSONResponse]:
    """Clear 400 for an upstream context-length error that no strategy applies to.

    Used where a route answers an upstream error itself (the Anthropic route).
    Returns ``None`` when ``status``/``text`` are not a context-length error.
    """
    err = is_context_length_error(status, text)
    if err is None:
        return None
    remember_limit(backend, model, err.limit)
    limit = await context_limit(backend, model)
    prompt = input_tokens(body) if isinstance(body, dict) else 0
    return _reject(limit=limit, prompt_tokens=prompt, model=model, anthropic=anthropic,
                   upstream_text=text)
