"""Vision bridge: let a vision model read the images, send the text to the text model.

A coding agent attaches a screenshot and asks a text-only model (e.g.
``qwen3-coder-next``) about it. With the bridge on, the gateway sends each
image to a configured vision model (e.g. ``qwen3-vl-8b``) with a describe/OCR
prompt, replaces the image part with that description, and forwards the
now text-only request to the model the client asked for. The client sees one
normal answer from its own model.

Settings (Settings > Routing, all ``SystemSetting`` keys):

``VISION_BRIDGE_ENABLED``  ``true`` | ``false`` (default ``false``)
``VISION_BRIDGE_MODEL``    vision model name the gateway routes to (required)
``VISION_BRIDGE_MODE``     ``text_only`` (default): only when the target model is
                           known text-only (it rejected images before);
                           ``always``: every request with images is bridged, so
                           images never reach the text model.
``VISION_BRIDGE_PROMPT``   optional extra instruction for the vision model.

Descriptions are cached by image hash (agents resend the same screenshot every
turn). A failed description falls back to the plain "image omitted" note, so
the request still goes through.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any, Optional

from ..cache import TTLCache
from ..observability.internal_llm import record_internal_llm_call

logger = logging.getLogger(__name__)

MODES = ("text_only", "always")
MAX_IMAGES = 8
CONCURRENCY = 4
TIMEOUT_S = 90.0
MAX_DESCRIPTION_CHARS = 6000
CAPTION_TTL_S = 3600.0
RESPONSE_HEADER = "X-Gateway-Images-Described"

BASE_PROMPT = (
    "You are the eyes of an assistant that cannot see images. Describe this image so the "
    "assistant can answer the user's request without seeing it. Transcribe all visible text "
    "exactly (code, error messages, logs, labels, numbers). Describe UI layout, charts, "
    "diagrams and anything relevant to the request. No preamble."
)

_captions = TTLCache(ttl_seconds=CAPTION_TTL_S, max_size=512)


async def load_config(session, config_service) -> dict:
    async def _get(key: str, default: str) -> str:
        try:
            return str(await config_service.get_setting(session, key, default) or default)
        except Exception:  # pragma: no cover - settings must never break a request
            return default

    mode = (await _get("VISION_BRIDGE_MODE", "text_only")).strip().lower()
    return {
        "enabled": (await _get("VISION_BRIDGE_ENABLED", "false")).strip().lower() == "true",
        "model": (await _get("VISION_BRIDGE_MODEL", "")).strip(),
        "mode": mode if mode in MODES else "text_only",
        "prompt": (await _get("VISION_BRIDGE_PROMPT", "")).strip(),
    }


def _image_url(part: dict) -> Optional[str]:
    """OpenAI-style image URL (or data URI) for any supported image part."""
    t = part.get("type")
    if t == "image_url":
        iu = part.get("image_url")
        return iu.get("url") if isinstance(iu, dict) else (iu if isinstance(iu, str) else None)
    if t == "input_image":
        iu = part.get("image_url")
        return iu if isinstance(iu, str) else (iu.get("url") if isinstance(iu, dict) else None)
    if t == "image":
        src = part.get("source") or {}
        if src.get("type") == "base64" and src.get("data"):
            return f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}"
        if src.get("type") == "url" and src.get("url"):
            return src["url"]
    return None


def _user_request_text(body: dict, limit: int = 1500) -> str:
    """The latest user text, given to the vision model as context."""
    for msg in reversed(body.get("messages") or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content[:limit]
        if isinstance(content, list):
            text = " ".join(p.get("text", "") for p in content
                            if isinstance(p, dict) and p.get("type") in ("text", "input_text"))
            if text.strip():
                return text[:limit]
    return ""


def _description_text(data: dict) -> str:
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return ""
    if isinstance(content, list):
        content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content or "").strip()[:MAX_DESCRIPTION_CHARS]


class _Describer:
    """Resolves the vision backend once and describes images through it."""

    def __init__(self, cfg: dict, *, request, session, config_service, owner_id):
        self.cfg = cfg
        self.request = request
        self.session = session
        self.config_service = config_service
        self.owner_id = owner_id
        self._backend = None
        self._headers: dict = {}
        self._sem = asyncio.Semaphore(CONCURRENCY)

    async def _resolve(self):
        if self._backend is not None:
            return
        from ..proxy_helpers import build_backend_auth_headers, get_target_backend

        self._backend = await get_target_backend(self.cfg["model"], self.config_service, self.session, None)
        self._headers = await build_backend_auth_headers(
            self.request, self._backend, self.session, self.owner_id,
            getattr(self._backend.backend_type, "value", self._backend.backend_type),
        )

    async def describe(self, url: str, context: str) -> str:
        key = hashlib.sha256(f"{self.cfg['model']}|{url}".encode()).hexdigest()
        hit, cached = _captions.get(key)
        if hit:
            return cached
        async with self._sem:
            await self._resolve()
            from ..proxy_helpers import try_backend_with_fallback
            from .context_recovery_dispatch import _forward_headers

            prompt = BASE_PROMPT
            if self.cfg.get("prompt"):
                prompt += "\n" + self.cfg["prompt"]
            if context:
                prompt += f"\n\nThe user's request: {context}"
            payload = {
                "model": self.cfg["model"],
                "stream": False,
                "max_tokens": 1500,
                "temperature": 0,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": url}},
                ]}],
            }
            content = json.dumps(payload).encode("utf-8")
            t0, status, parsed, err = time.perf_counter(), 0, None, None
            try:
                r, _used, client = await try_backend_with_fallback(
                    self._backend, "v1/chat/completions", "POST",
                    _forward_headers(self._headers, content), None, content,
                    timeout=TIMEOUT_S, enable_retry=False,
                )
                try:
                    raw = await r.aread()
                finally:
                    await r.aclose()
                    if client is not None:
                        await client.aclose()
                status = r.status_code
                if r.status_code >= 400:
                    raise RuntimeError(f"vision model HTTP {r.status_code}: {raw[:200]!r}")
                parsed = json.loads(raw)
                text = _description_text(parsed)
                if not text:
                    raise RuntimeError("vision model returned no text")
            except Exception as exc:  # noqa: BLE001 - trace it, then let the caller degrade
                err = type(exc).__name__
                raise
            finally:
                bt = getattr(self._backend.backend_type, "value", self._backend.backend_type)
                record_internal_llm_call(
                    component="vision", model=self.cfg["model"], provider=str(bt or "internal"),
                    server=getattr(self._backend, "name", None), status_code=status,
                    duration_ms=(time.perf_counter() - t0) * 1000.0, response=parsed,
                    error_type=err, owner_id=self.owner_id)
            _captions.set(key, text)
            return text


async def describe_images(body: dict, cfg: dict, *, target_model: Optional[str], request,
                          session, config_service, owner_id) -> tuple[dict, int, int]:
    """Copy of ``body`` with image parts replaced by vision-model descriptions.

    Returns ``(body, described, omitted)``. Images past ``MAX_IMAGES`` or whose
    description failed become the plain "image omitted" note.
    """
    from . import multimodal_recovery as mm

    out = json.loads(json.dumps(body))
    slots: list[tuple[list, int, str]] = []
    for parts in mm._parts_lists(out):
        for i, part in enumerate(parts):
            if mm._is_image_part(part):
                slots.append((parts, i, _image_url(part) or ""))
    if not slots:
        return body, 0, 0

    describer = _Describer(cfg, request=request, session=session,
                           config_service=config_service, owner_id=owner_id)
    context = _user_request_text(out)
    todo = slots[:MAX_IMAGES]

    async def _one(url: str):
        if not url:
            return None
        try:
            return await describer.describe(url, context)
        except Exception as exc:  # noqa: BLE001 - fall back to the omitted note
            logger.warning("Vision bridge: describing an image with '%s' failed: %s", cfg["model"], exc)
            return None

    results = await asyncio.gather(*(_one(u) for _, _, u in todo))
    omitted_note = f"[image omitted: {target_model or 'this model'} accepts text only]"
    described = omitted = 0
    for n, (parts, i, _url) in enumerate(slots, start=1):
        desc = results[n - 1] if n <= len(results) else None
        if desc:
            parts[i] = {"type": "text",
                        "text": f"[Image {n}, described by {cfg['model']}]\n{desc}\n[/Image {n}]"}
            described += 1
        else:
            parts[i] = {"type": "text", "text": omitted_note}
            omitted += 1
    logger.info("Vision bridge: %d image(s) described by '%s' for '%s' (%d omitted)",
                described, cfg["model"], target_model, omitted)
    return out, described, omitted


def should_bridge(cfg: dict, *, target_model: Optional[str], known_text_only: bool) -> bool:
    if not cfg.get("enabled") or not cfg.get("model"):
        return False
    if target_model and target_model.lower() == cfg["model"].lower():
        return False  # the target is the vision model itself
    return cfg["mode"] == "always" or known_text_only
