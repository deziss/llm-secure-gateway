"""Speech bridges: STT in front of a text model, TTS behind it.

**STT (ASR) bridge.** A client sends voice as an ``input_audio`` content part
to a model that only reads text. With the bridge on, the gateway sends each
clip to a speech-to-text model (``/v1/audio/transcriptions``, e.g. Whisper,
``gpt-4o-transcribe``, faster-whisper, Speaches) and replaces the part with the
transcript. The text model answers as usual.

**TTS bridge.** A client asks for spoken output (``"modalities": ["text",
"audio"]`` and/or an ``"audio": {"voice", "format"}`` block) from a model that
only writes text. The gateway removes those fields, lets the text model
answer, sends the answer to a text-to-speech model (``/v1/audio/speech``) and
returns it in the OpenAI shape: ``choices[0].message.audio = {id, data
(base64), transcript, expires_at}``. For ``stream: true`` the text streams as
usual and one extra chunk with ``delta.audio`` comes before ``[DONE]``.

Settings (Settings > Routing, ``SystemSetting`` keys):

``STT_BRIDGE_ENABLED``  ``true`` | ``false`` (default ``false``)
``STT_BRIDGE_MODEL``    speech-to-text model the gateway routes to
``STT_BRIDGE_MODE``     ``text_only`` (default): only for models known not to
                        take audio; ``always``: every audio part is transcribed
``STT_BRIDGE_LANGUAGE`` optional ISO-639-1 hint (``en``, ``hi``, ...)
``TTS_BRIDGE_ENABLED``  ``true`` | ``false`` (default ``false``)
``TTS_BRIDGE_MODEL``    text-to-speech model the gateway routes to
``TTS_BRIDGE_MODE``     ``text_only`` (default): skip models documented to
                        speak (``gpt-4o-audio-preview``); ``always``
``TTS_BRIDGE_VOICE``    default voice when the request names none (``alloy``)

A failed transcription becomes a short "audio omitted" note; a failed
synthesis returns the text answer without audio. The request never fails
because of a bridge.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Optional

import httpx

from ..cache import TTLCache
from ..observability.internal_llm import record_internal_llm_call, parse_json_dict

logger = logging.getLogger(__name__)

MODES = ("text_only", "always")
MAX_CLIPS = 4
MAX_CLIP_BYTES = 25 * 1024 * 1024  # OpenAI's transcription upload limit
MAX_TTS_CHARS = 4096  # /v1/audio/speech input limit
TIMEOUT_S = 120.0
TRANSCRIPT_TTL_S = 3600.0
AUDIO_EXPIRES_S = 3600
STT_HEADER = "X-Gateway-Audio-Transcribed"
TTS_HEADER = "X-Gateway-Audio-Synthesized"
AUDIO_OMITTED_HEADER = "X-Gateway-Audio-Removed"

_AUDIO_PART_TYPES = frozenset({"input_audio"})
_TTS_FORMATS = ("wav", "mp3", "flac", "opus", "aac", "pcm")
_MIME = {"wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac", "ogg": "audio/ogg",
         "opus": "audio/ogg", "webm": "audio/webm", "m4a": "audio/mp4", "aac": "audio/aac",
         "pcm16": "audio/L16", "pcm": "audio/L16"}

_transcripts = TTLCache(ttl_seconds=TRANSCRIPT_TTL_S, max_size=256)


# ── settings ──────────────────────────────────────────────────────────────

async def load_config(session, config_service) -> dict:
    async def _get(key: str, default: str) -> str:
        try:
            return str(await config_service.get_setting(session, key, default) or default)
        except Exception:  # pragma: no cover - settings must never break a request
            return default

    async def _mode(key: str) -> str:
        m = (await _get(key, "text_only")).strip().lower()
        return m if m in MODES else "text_only"

    return {
        "stt": {
            "enabled": (await _get("STT_BRIDGE_ENABLED", "false")).strip().lower() == "true",
            "model": (await _get("STT_BRIDGE_MODEL", "")).strip(),
            "mode": await _mode("STT_BRIDGE_MODE"),
            "language": (await _get("STT_BRIDGE_LANGUAGE", "")).strip(),
        },
        "tts": {
            "enabled": (await _get("TTS_BRIDGE_ENABLED", "false")).strip().lower() == "true",
            "model": (await _get("TTS_BRIDGE_MODEL", "")).strip(),
            "mode": await _mode("TTS_BRIDGE_MODE"),
            "voice": (await _get("TTS_BRIDGE_VOICE", "alloy")).strip() or "alloy",
        },
    }


def _modalities(model: Optional[str]) -> Optional[dict]:
    if not model:
        return None
    try:
        from .model_metadata_service import get_model_modalities

        return get_model_modalities(model)
    except Exception:  # pragma: no cover
        return None


def _same(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a and b and a.lower() == b.lower())


# ── STT ───────────────────────────────────────────────────────────────────

def is_audio_part(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") in _AUDIO_PART_TYPES


def count_audio(body: Any) -> int:
    if not isinstance(body, dict):
        return 0
    from .multimodal_recovery import _parts_lists

    return sum(1 for parts in _parts_lists(body) for p in parts if is_audio_part(p))


def model_takes_audio(model: Optional[str]) -> Optional[bool]:
    """True/False when the metadata knows; None when the model is unknown."""
    mods = _modalities(model)
    if isinstance(mods, dict) and isinstance(mods.get("input"), list):
        return "audio" in mods["input"]
    return None


def should_transcribe(cfg: dict, *, target_model: Optional[str], known_text_only: bool) -> bool:
    stt = cfg.get("stt") or {}
    if not stt.get("enabled") or not stt.get("model") or _same(target_model, stt["model"]):
        return False
    if stt.get("mode") == "always":
        return True
    return known_text_only or model_takes_audio(target_model) is False


def _clip(part: dict) -> tuple[bytes, str]:
    """(audio bytes, format) of an ``input_audio`` part; raises on bad data."""
    ia = part.get("input_audio") or {}
    data = ia.get("data") or ""
    fmt = str(ia.get("format") or "wav").lower()
    if isinstance(data, str) and data.startswith("data:") and "," in data:
        head, data = data.split(",", 1)
        if "/" in head:
            fmt = head.split("/", 1)[1].split(";", 1)[0] or fmt
    try:
        raw = base64.b64decode(data, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"input_audio is not valid base64: {exc}") from exc
    if not raw:
        raise ValueError("input_audio is empty")
    if len(raw) > MAX_CLIP_BYTES:
        raise ValueError(f"input_audio is {len(raw)} bytes (limit {MAX_CLIP_BYTES})")
    return raw, ("mp3" if fmt == "mpeg" else fmt)


class _Upstream:
    """Resolves a helper model's backend once and calls it."""

    def __init__(self, model: str, *, request, session, config_service, owner_id):
        self.model = model
        self.request = request
        self.session = session
        self.config_service = config_service
        self.owner_id = owner_id
        self._backend = None
        self._headers: dict = {}
        self._lock = asyncio.Lock()

    async def _resolve(self):
        async with self._lock:
            if self._backend is not None:
                return
            from ..proxy_helpers import build_backend_auth_headers, get_target_backend

            self._backend = await get_target_backend(self.model, self.config_service, self.session, None)
            self._headers = await build_backend_auth_headers(
                self.request, self._backend, self.session, self.owner_id,
                getattr(self._backend.backend_type, "value", self._backend.backend_type),
            )

    async def post(self, path: str, content: bytes, content_type: str) -> tuple[int, bytes, str]:
        await self._resolve()
        from ..proxy_helpers import try_backend_with_fallback
        from .context_recovery_dispatch import _forward_headers

        headers = _forward_headers(self._headers, content)
        headers["content-type"] = content_type
        t0, status, err, raw = time.perf_counter(), 0, None, b""
        try:
            r, _used, client = await try_backend_with_fallback(
                self._backend, path, "POST", headers, None, content, timeout=TIMEOUT_S, enable_retry=False,
            )
            try:
                raw = await r.aread()
            finally:
                await r.aclose()
                if client is not None:
                    await client.aclose()
            status = r.status_code
            return status, raw, r.headers.get("content-type", "")
        except Exception as exc:  # noqa: BLE001 - trace, then let the caller report the failure
            err = type(exc).__name__
            raise
        finally:
            record_internal_llm_call(
                component="audio_bridge", model=self.model, server=getattr(self._backend, "name", None),
                status_code=status, duration_ms=(time.perf_counter() - t0) * 1000.0,
                response=parse_json_dict(raw) if status < 400 else None,
                error_type=err, owner_id=self.owner_id)


def _multipart(fields: dict, file_bytes: bytes, filename: str, mime: str) -> tuple[bytes, str]:
    req = httpx.Request("POST", "http://bridge.invalid/", data=fields,
                        files={"file": (filename, file_bytes, mime)})
    return req.read(), req.headers["content-type"]


async def _transcribe(up: _Upstream, raw: bytes, fmt: str, language: str) -> str:
    key = hashlib.sha256(up.model.encode() + b"|" + raw).hexdigest()
    hit, cached = _transcripts.get(key)
    if hit:
        return cached
    fields = {"model": up.model, "response_format": "json"}
    if language:
        fields["language"] = language
    content, ctype = _multipart(fields, raw, f"audio.{fmt}", _MIME.get(fmt, "application/octet-stream"))
    status, body, rtype = await up.post("v1/audio/transcriptions", content, ctype)
    if status >= 400:
        raise RuntimeError(f"STT model HTTP {status}: {body[:200]!r}")
    text = ""
    if "json" in rtype or body[:1] == b"{":
        try:
            text = str(json.loads(body).get("text") or "")
        except (ValueError, AttributeError):
            text = ""
    else:
        text = body.decode("utf-8", errors="ignore")
    text = text.strip()
    if not text:
        raise RuntimeError("STT model returned no text")
    _transcripts.set(key, text)
    return text


async def transcribe_audio(body: dict, cfg: dict, *, target_model: Optional[str], request,
                           session, config_service, owner_id) -> tuple[dict, int, int]:
    """Copy of ``body`` with ``input_audio`` parts replaced by transcripts.

    Returns ``(body, transcribed, omitted)``.
    """
    from .multimodal_recovery import _parts_lists

    out = json.loads(json.dumps(body))
    slots = [(parts, i) for parts in _parts_lists(out) for i, p in enumerate(parts) if is_audio_part(p)]
    if not slots:
        return body, 0, 0
    stt = cfg["stt"]
    up = _Upstream(stt["model"], request=request, session=session,
                   config_service=config_service, owner_id=owner_id)

    async def _one(part: dict):
        try:
            raw, fmt = _clip(part)
            return await _transcribe(up, raw, fmt, stt.get("language", ""))
        except Exception as exc:  # noqa: BLE001 - fall back to the omitted note
            logger.warning("STT bridge: transcribing with '%s' failed: %s", stt["model"], exc)
            return None

    results = await asyncio.gather(*(_one(parts[i]) for parts, i in slots[:MAX_CLIPS]))
    note = f"[audio omitted: {target_model or 'this model'} accepts text only]"
    done = omitted = 0
    for n, (parts, i) in enumerate(slots, start=1):
        text = results[n - 1] if n <= len(results) else None
        if text:
            parts[i] = {"type": "text",
                        "text": f"[Audio {n}, transcribed by {stt['model']}]\n{text}\n[/Audio {n}]"}
            done += 1
        else:
            parts[i] = {"type": "text", "text": note}
            omitted += 1
    logger.info("STT bridge: %d clip(s) transcribed by '%s' for '%s' (%d omitted)",
                done, stt["model"], target_model, omitted)
    return out, done, omitted


def strip_audio(body: dict, model: Optional[str] = None) -> tuple[dict, int]:
    from .multimodal_recovery import _parts_lists

    out = json.loads(json.dumps(body))
    note = f"[audio omitted: {model or 'this model'} accepts text only]"
    removed = 0
    for parts in _parts_lists(out):
        for i, part in enumerate(parts):
            if is_audio_part(part):
                parts[i] = {"type": "text", "text": note}
                removed += 1
    return out, removed


# ── TTS ───────────────────────────────────────────────────────────────────

def wants_audio(body: Any) -> bool:
    if not isinstance(body, dict):
        return False
    mods = body.get("modalities")
    return (isinstance(mods, list) and "audio" in mods) or isinstance(body.get("audio"), dict)


def model_speaks(model: Optional[str]) -> Optional[bool]:
    mods = _modalities(model)
    if isinstance(mods, dict) and isinstance(mods.get("output"), list):
        return "audio" in mods["output"]
    return None


def should_synthesize(cfg: dict, body: Any, *, target_model: Optional[str], path: str = "") -> bool:
    tts = cfg.get("tts") or {}
    if not tts.get("enabled") or not tts.get("model") or not wants_audio(body):
        return False
    if path and "chat/completions" not in path:
        return False
    if _same(target_model, tts["model"]):
        return False
    return tts.get("mode") == "always" or model_speaks(target_model) is not True


def plan_tts(body: dict, cfg: dict) -> tuple[dict, dict]:
    """Strip the audio-output request from ``body``; return ``(body, plan)``."""
    out = dict(body)
    audio = out.pop("audio", None) or {}
    mods = out.get("modalities")
    if isinstance(mods, list):
        rest = [m for m in mods if m != "audio"]
        if rest:
            out["modalities"] = rest
        else:
            out.pop("modalities", None)
    fmt = str(audio.get("format") or "mp3").lower()
    if fmt == "pcm16":
        fmt = "pcm"
    return out, {
        "model": cfg["tts"]["model"],
        "voice": audio.get("voice") or cfg["tts"].get("voice") or "alloy",
        "format": fmt if fmt in _TTS_FORMATS else "mp3",
        "stream": bool(body.get("stream")),
    }


async def synthesize(text: str, plan: dict, *, request, session, config_service, owner_id) -> Optional[dict]:
    """OpenAI ``message.audio`` object for ``text``, or None on failure."""
    text = (text or "").strip()
    if not text:
        return None
    up = _Upstream(plan["model"], request=request, session=session,
                   config_service=config_service, owner_id=owner_id)
    payload = {"model": plan["model"], "input": text[:MAX_TTS_CHARS], "voice": plan["voice"],
               "response_format": plan["format"]}
    try:
        status, raw, _ctype = await up.post("v1/audio/speech", json.dumps(payload).encode("utf-8"),
                                            "application/json")
    except Exception as exc:  # noqa: BLE001
        logger.warning("TTS bridge: '%s' unreachable: %s", plan["model"], exc)
        return None
    if status >= 400 or not raw:
        logger.warning("TTS bridge: '%s' returned HTTP %s: %r", plan["model"], status, raw[:200])
        return None
    return {
        "id": f"audio_{uuid.uuid4().hex[:24]}",
        "data": base64.b64encode(raw).decode("ascii"),
        "transcript": text,
        "expires_at": int(time.time()) + AUDIO_EXPIRES_S,
    }


def _message_text(data: dict) -> str:
    try:
        content = data["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content or "")


async def wrap_response(gen: AsyncIterator[bytes], plan: dict, *, status_code: int,
                        request, session, config_service, owner_id) -> AsyncIterator[bytes]:
    """Add synthesized speech to a chat-completions response stream.

    Non-streaming: buffer the JSON body, attach ``message.audio``. Streaming:
    pass chunks through, collect ``delta.content``, emit one ``delta.audio``
    chunk before ``[DONE]``. Errors pass through untouched.
    """
    kw = dict(request=request, session=session, config_service=config_service, owner_id=owner_id)
    if status_code >= 400:
        async for chunk in gen:
            yield chunk
        return

    if not plan.get("stream"):
        buf = bytearray()
        async for chunk in gen:
            buf.extend(chunk)
        try:
            data = json.loads(bytes(buf))
        except ValueError:
            yield bytes(buf)
            return
        audio = await synthesize(_message_text(data), plan, **kw) if isinstance(data, dict) else None
        if audio:
            data["choices"][0]["message"]["audio"] = audio
            yield json.dumps(data).encode("utf-8")
        else:
            yield bytes(buf)
        return

    text: list[str] = []
    meta: dict = {}
    pending = b""
    async for chunk in gen:
        pending += chunk
        *lines, pending = pending.split(b"\n")
        out = bytearray()
        for line in lines:
            stripped = line.strip()
            if stripped == b"data: [DONE]":
                extra = await _audio_chunk("".join(text), meta, plan, **kw)
                if extra:
                    out.extend(extra)
            elif stripped.startswith(b"data:"):
                _collect_delta(stripped[5:].strip(), text, meta)
            out.extend(line + b"\n")
        if out:
            yield bytes(out)
    if pending:
        yield pending


def _collect_delta(payload: bytes, text: list, meta: dict) -> None:
    try:
        ev = json.loads(payload)
    except ValueError:
        return
    if not isinstance(ev, dict):
        return
    for k in ("id", "model", "created"):
        if k in ev and k not in meta:
            meta[k] = ev[k]
    for ch in ev.get("choices") or []:
        delta = ch.get("delta") if isinstance(ch, dict) else None
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            text.append(delta["content"])


async def _audio_chunk(text: str, meta: dict, plan: dict, **kw) -> Optional[bytes]:
    audio = await synthesize(text, plan, **kw)
    if not audio:
        return None
    ev = {"id": meta.get("id", f"chatcmpl-{uuid.uuid4().hex[:12]}"), "object": "chat.completion.chunk",
          "created": meta.get("created", int(time.time())), "model": meta.get("model", ""),
          "choices": [{"index": 0, "delta": {"audio": audio}, "finish_reason": None}]}
    return b"data: " + json.dumps(ev).encode("utf-8") + b"\n\n"
