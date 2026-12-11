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
                                    session, owner_id, request, config_service):
    """Re-send once with a compressed context when the upstream said "too big".

    Returns ``None`` when nothing was touched (stream ``r`` as-is), or a
    ``RetryResult`` describing the response to stream instead -- either the
    compressed retry, or a byte-identical buffered copy of the original error
    (recovery attempted but impossible). ``used_url`` is echoed back so the
    caller's tracing is unaffected either way.
    """
    if not isinstance(body, dict) or not messages_from(body):
        return None
    # Never read a body we would not act on: buffering is reserved for the three
    # statuses that can mean "too big", and only once recovery is switched on.
    if r.status_code not in OVERSIZED_STATUSES:
        return None

    actual = body_size(body, raw=None)
    cfg = await load_recovery_config(config_service, session, actual, config.MAX_REQUEST_BYTES)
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
