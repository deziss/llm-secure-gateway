"""Text-only model recovery: drop image parts the upstream cannot take.

Coding agents (VS Code Copilot agent mode, Cline, Claude Code, ...) attach
screenshots and pasted images as content parts. A text-only model on vLLM,
SGLang or llama.cpp rejects the whole request, e.g.::

    400 {"error": {"message": "qwen3-coder-next is not a multimodal model"}}

The client then retries the identical request until it gives up ("Agent
completed but produced no response"). The gateway instead:

1. recognises that rejection, replaces each image part with a short text note
   and replays the request once (``retry_without_images``), and
2. remembers the (server, model) pair as text-only for ``TEXT_ONLY_TTL_S`` so
   later requests are stripped before they are sent (``preflight``), saving the
   failed round trip.

With the vision bridge on (``services/vision_bridge``, Settings > Routing),
images are described by a vision model instead of being dropped.

Text parts, tool calls and everything else are left untouched. Set
``STRIP_IMAGES_FOR_TEXT_MODELS=false`` to turn this off.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import time
from typing import Any, Optional

from ..cache import TTLCache
from ..observability.internal_llm import record_internal_llm_call

logger = logging.getLogger(__name__)

TEXT_ONLY_TTL_S = 6 * 3600.0
ERR_PROBE_BYTES = 8192
REJECT_STATUSES = frozenset({400, 422})
RESPONSE_HEADER = "X-Gateway-Images-Removed"

# Upstream wording for "this model does not take images" (vLLM, SGLang,
# llama.cpp, TGI, Ollama, OpenAI-compatible proxies).
_TEXT_ONLY_RE = re.compile(
    r"not a multimodal model"
    r"|does not support (?:image|vision|multimodal|audio)"
    r"|audio input is not supported|(?:audio|input_audio)(?: input)?s? (?:is|are) not supported"
    r"|(?:image|vision|multimodal)(?: input)?s? (?:is|are) not supported"
    r"|image input is not supported"
    r"|model does not support images?"
    r"|images? (?:are|is) not supported"
    r"|no (?:vision|image) (?:support|encoder)"
    r"|multimodal (?:input|data) is not supported",
    re.I,
)

_IMAGE_PART_TYPES = frozenset({"image_url", "image", "input_image"})

# L1: in-process memory. L2 (optional): Redis, so replicas share what one of them
# learned and a restart does not pay the failed round trip again. Redis errors
# and timeouts fall back to L1 and never fail a request.
TEXT_ONLY_REDIS_PREFIX = "gw:textonly:"
REDIS_TIMEOUT_S = 0.05

_text_only = TTLCache(ttl_seconds=TEXT_ONLY_TTL_S, max_size=2048)
_redis: Any = None
_redis_ready = False
_write_tasks: set = set()


def enabled() -> bool:
    return os.getenv("STRIP_IMAGES_FOR_TEXT_MODELS", "true").strip().lower() not in ("0", "false", "no", "off")


def _key(server: Optional[str], model: Optional[str]) -> str:
    return f"{server or '?'}|{(model or '?').lower()}"


def is_text_only(server: Optional[str], model: Optional[str]) -> bool:
    hit, _ = _text_only.get(_key(server, model))
    return hit


def _make_redis():
    url = os.getenv("REDIS_URL")
    if not url:
        return None
    try:
        from redis.asyncio import from_url  # type: ignore[import-untyped]

        return from_url(url, decode_responses=True, socket_timeout=1.0, socket_connect_timeout=1.0)
    except Exception as exc:
        logger.warning("Text-only model memory: Redis unavailable (%s), per-replica only", exc)
        return None


def _shared_client():
    global _redis, _redis_ready
    if not _redis_ready:
        _redis, _redis_ready = _make_redis(), True
    return _redis


def set_shared_client(client: Any) -> None:
    """Swap the Redis client (tests). ``None`` keeps the memory per process."""
    global _redis, _redis_ready
    _redis, _redis_ready = client, True


def _redis_key(server: Optional[str], model: Optional[str]) -> str:
    return f"{TEXT_ONLY_REDIS_PREFIX}{server or '?'}:{(model or '?').lower()}"


async def _redis_set(client: Any, key: str) -> None:
    try:
        await asyncio.wait_for(client.set(key, "1", ex=int(TEXT_ONLY_TTL_S)), timeout=1.0)
    except Exception as exc:  # noqa: BLE001 - shared memory is best effort
        logger.debug("Text-only memory Redis write failed: %s", exc)


def mark_text_only(server: Optional[str], model: Optional[str]) -> None:
    _text_only.set(_key(server, model), True)
    client = _shared_client()
    if client is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_redis_set(client, _redis_key(server, model)))
    _write_tasks.add(task)
    task.add_done_callback(_write_tasks.discard)


async def is_text_only_shared(server: Optional[str], model: Optional[str]) -> bool:
    """Known text-only in this process, or in Redis when configured."""
    if is_text_only(server, model):
        return True
    client = _shared_client()
    if client is None:
        return False
    try:
        value = await asyncio.wait_for(client.get(_redis_key(server, model)), timeout=REDIS_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - timeout or Redis error: use the local answer
        logger.debug("Text-only memory Redis read failed: %s", exc)
        return False
    if not value:
        return False
    _text_only.set(_key(server, model), True)
    return True


async def configured_text_only(ctx: Optional[dict], server: Optional[str], model: Optional[str]) -> bool:
    """``model_options[model].text_only`` set by the operator on this backend."""
    session = (ctx or {}).get("session")
    cs = (ctx or {}).get("config_service")
    if session is None or cs is None or not server or not model:
        return False
    try:
        backend = await cs.get_backend(session, server)
    except Exception as exc:  # noqa: BLE001 - settings lookup must never break a request
        logger.debug("model_options lookup failed for '%s': %s", server, exc)
        return False
    options = getattr(backend, "model_options", None)
    if not isinstance(options, dict):
        return False
    entry = options.get(model)
    if entry is None:
        entry = next((v for k, v in options.items()
                      if isinstance(k, str) and k.lower() == model.lower()), None)
    return isinstance(entry, dict) and entry.get("text_only") in (True, "true")


def upstream_says_text_only(status: int, text: str) -> bool:
    return status in REJECT_STATUSES and bool(_TEXT_ONLY_RE.search(text or ""))


def _is_image_part(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") in _IMAGE_PART_TYPES


def _parts_lists(body: dict):
    """Every content-part list in a chat payload (OpenAI or Anthropic shape)."""
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            yield content
            # Anthropic tool_result blocks nest their own content lists.
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("content"), list):
                    yield block["content"]


def count_images(body: Any) -> int:
    if not isinstance(body, dict):
        return 0
    return sum(1 for parts in _parts_lists(body) for p in parts if _is_image_part(p))


def count_media(body: Any) -> int:
    """Image plus audio parts: anything a text-only model rejects."""
    from .audio_bridge import count_audio

    return count_images(body) + count_audio(body)


def strip_images(body: dict, model: Optional[str] = None) -> tuple[dict, int]:
    """Copy of ``body`` with every image part replaced by a text note."""
    out = copy.deepcopy(body)
    note = f"[image omitted: {model or 'this model'} accepts text only]"
    removed = 0
    for parts in _parts_lists(out):
        for i, part in enumerate(parts):
            if _is_image_part(part):
                parts[i] = {"type": "text", "text": note}
                removed += 1
    return out, removed


def preflight(body: Any, server: Optional[str], model: Optional[str]) -> tuple[Any, int]:
    """Strip images before sending when this (server, model) is known text-only."""
    if not enabled() or not isinstance(body, dict) or not is_text_only(server, model):
        return body, 0
    if not count_images(body):
        return body, 0
    stripped, removed = strip_images(body, model)
    logger.info("Removed %d image part(s) for text-only model '%s' on '%s' (pre-flight)",
                removed, model, server)
    return stripped, removed


def note_rejection(status: int, text: str, body: Any, server: Optional[str],
                   model: Optional[str]) -> bool:
    """True when the upstream refused images and the body has some to remove.

    Also remembers the model as text-only, so the client's own retry (or the
    next request) is stripped up front.
    """
    if not enabled() or not count_media(body) or not upstream_says_text_only(status, text):
        return False
    mark_text_only(server, model)
    return True


async def _bridge_media(body: dict, model: Optional[str], ctx: Optional[dict], *,
                        known_text_only: bool) -> tuple[dict, dict]:
    """Images: vision bridge, else drop when text-only. Audio: STT bridge, else drop.

    Returns ``(new_body, response_headers)``.
    """
    from . import audio_bridge

    headers: dict = {}
    session = (ctx or {}).get("session")
    cs = (ctx or {}).get("config_service")
    kw = dict(request=(ctx or {}).get("request"), session=session, config_service=cs,
              owner_id=(ctx or {}).get("owner_id"))

    if count_images(body):
        bridged = False
        if ctx:
            from . import vision_bridge

            cfg = await vision_bridge.load_config(session, cs)
            if vision_bridge.should_bridge(cfg, target_model=model, known_text_only=known_text_only):
                body, described, omitted = await vision_bridge.describe_images(
                    body, cfg, target_model=model, **kw)
                headers[vision_bridge.RESPONSE_HEADER] = str(described)
                if omitted:
                    headers[RESPONSE_HEADER] = str(omitted)
                bridged = True
        if not bridged and known_text_only and enabled():
            body, removed = strip_images(body, model)
            if removed:
                headers[RESPONSE_HEADER] = str(removed)

    if audio_bridge.count_audio(body):
        bridged = False
        if ctx:
            acfg = await audio_bridge.load_config(session, cs)
            if audio_bridge.should_transcribe(acfg, target_model=model, known_text_only=known_text_only):
                body, done, omitted = await audio_bridge.transcribe_audio(
                    body, acfg, target_model=model, **kw)
                headers[audio_bridge.STT_HEADER] = str(done)
                if omitted:
                    headers[audio_bridge.AUDIO_OMITTED_HEADER] = str(omitted)
                bridged = True
        if not bridged and known_text_only and enabled():
            body, removed = audio_bridge.strip_audio(body, model)
            if removed:
                headers[audio_bridge.AUDIO_OMITTED_HEADER] = str(removed)
    return body, headers


async def _replace_images(body: dict, model: Optional[str], ctx: Optional[dict]) -> tuple[dict, dict]:
    """After a text-only rejection: bridge or drop every image and audio part."""
    return await _bridge_media(body, model, ctx, known_text_only=True)


async def prepare(body: Any, *, server: Optional[str], model: Optional[str],
                  ctx: Optional[dict] = None) -> tuple[Any, dict]:
    """Before sending: bridge or strip media the target model cannot take.

    Images go to the vision bridge, audio to the STT bridge, when on and
    (mode ``always`` or the model is known text-only). Without a bridge,
    media is stripped only for models known to be text-only. Returns
    ``(body, response_headers)``.
    """
    if not isinstance(body, dict) or not count_media(body):
        return body, {}
    known = await is_text_only_shared(server, model)
    if not known:
        known = await configured_text_only(ctx, server, model)
    new, headers = await _bridge_media(body, model, ctx, known_text_only=known)
    if headers:
        logger.info("Media pre-flight for '%s' on '%s': %s", model, server, headers)
    return new, headers


def _serialize(data: dict) -> bytes:
    return json.dumps(data).encode("utf-8")


async def retry_without_images(*, client, r, used_url: str = "", body=None, path: str,
                               model: Optional[str], backend, headers: dict,
                               ctx: Optional[dict] = None):
    """Replay once without images when the upstream rejected them.

    Same contract as ``context_recovery_dispatch.retry_with_compressed_body``:
    ``None`` = untouched, stream ``r``; otherwise a ``RetryResult`` with the
    response to stream (the replay, or a buffered copy of the original error).
    """
    from .context_recovery_dispatch import RetryResult, _forward_headers, _probe_error

    if not enabled() or r.status_code not in REJECT_STATUSES or not count_media(body):
        return None
    try:
        probe, r = await _probe_error(r)
    except Exception:  # pragma: no cover - defensive
        return None
    server = getattr(backend, "name", None)
    if not note_rejection(r.status_code, probe, body, server, model):
        return RetryResult(response=r, used_url=used_url, client=client)

    stripped, out_headers = await _replace_images(body, model, ctx)
    content = _serialize(stripped)
    from ..proxy_helpers import try_backend_with_fallback

    t0, status, err = time.perf_counter(), 0, None
    try:
        r2, used2, client2 = await try_backend_with_fallback(
            backend, path, "POST", _forward_headers(headers, content), None, content,
            enable_retry=False,
        )
        status = r2.status_code
    except Exception as exc:  # noqa: BLE001 - keep serving the original error
        err = type(exc).__name__
        logger.warning("Image-free retry failed for model '%s': %s", model, exc)
        return RetryResult(response=r, used_url=used_url, client=client)
    finally:
        record_internal_llm_call(
            component="multimodal_recovery", model=model or "unknown",
            server=server, status_code=status,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            error_type=err, owner_id=(ctx or {}).get("owner_id") if isinstance(ctx, dict) else None)
    try:
        await r.aclose()
    except Exception:  # pragma: no cover
        pass
    logger.info("Upstream '%s' rejected images for text-only model '%s'; replayed without "
                "images (%s, HTTP %s)", server, model, out_headers, r2.status_code)
    return RetryResult(response=r2, used_url=used2, client=client2,
                       headers=out_headers, recovered=True)
