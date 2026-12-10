"""Vision, STT and TTS bridges around text-only models."""
import base64
import json
from types import SimpleNamespace

import pytest

from llm_gateway.services import audio_bridge as ab
from llm_gateway.services import multimodal_recovery as mm
from llm_gateway.services import vision_bridge as vb


class _Cfg:
    def __init__(self, values):
        self.values = values

    async def get_setting(self, _session, key, default=None):
        return self.values.get(key, default)


def _ctx(values):
    return {"request": None, "session": None, "config_service": _Cfg(values), "owner_id": "o1"}


@pytest.fixture(autouse=True)
def _clean():
    mm._text_only.clear()
    vb._captions.clear()
    ab._transcripts.clear()
    yield
    mm._text_only.clear()


def _img_body():
    return {"model": "coder", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "fix this error"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]}


def _audio_body(data=None):
    clip = data if data is not None else base64.b64encode(b"RIFFfakewav").decode()
    return {"model": "coder", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "answer the question"},
        {"type": "input_audio", "input_audio": {"data": clip, "format": "wav"}},
    ]}]}


# ── vision ────────────────────────────────────────────────────────────────

VISION_ON = {"VISION_BRIDGE_ENABLED": "true", "VISION_BRIDGE_MODEL": "qwen3-vl", "VISION_BRIDGE_MODE": "always"}


async def test_vision_bridge_replaces_image_with_description(monkeypatch):
    seen = {}

    async def fake_describe(self, url, context):
        seen["url"], seen["context"] = url, context
        return "TypeError: x is undefined at app.js:12"

    monkeypatch.setattr(vb._Describer, "describe", fake_describe)
    body, headers = await mm.prepare(_img_body(), server="s", model="coder", ctx=_ctx(VISION_ON))
    parts = body["messages"][0]["content"]
    assert parts[1]["type"] == "text"
    assert "described by qwen3-vl" in parts[1]["text"] and "app.js:12" in parts[1]["text"]
    assert headers == {vb.RESPONSE_HEADER: "1"}
    assert seen["url"].startswith("data:image/png") and seen["context"] == "fix this error"


async def test_vision_text_only_mode_waits_for_known_text_only(monkeypatch):
    async def fake_describe(self, url, context):
        return "desc"

    monkeypatch.setattr(vb._Describer, "describe", fake_describe)
    cfg = {**VISION_ON, "VISION_BRIDGE_MODE": "text_only"}
    body, headers = await mm.prepare(_img_body(), server="s", model="coder", ctx=_ctx(cfg))
    assert body["messages"][0]["content"][1]["type"] == "image_url" and headers == {}
    mm.mark_text_only("s", "coder")
    body, headers = await mm.prepare(_img_body(), server="s", model="coder", ctx=_ctx(cfg))
    assert "desc" in body["messages"][0]["content"][1]["text"]


async def test_vision_failure_falls_back_to_omitted_note(monkeypatch):
    async def boom(self, url, context):
        raise RuntimeError("vision down")

    monkeypatch.setattr(vb._Describer, "describe", boom)
    body, headers = await mm.prepare(_img_body(), server="s", model="coder", ctx=_ctx(VISION_ON))
    assert "image omitted" in body["messages"][0]["content"][1]["text"]
    assert headers[mm.RESPONSE_HEADER] == "1"


def test_vision_skips_when_target_is_the_vision_model():
    cfg = {"enabled": True, "model": "qwen3-vl", "mode": "always"}
    assert not vb.should_bridge(cfg, target_model="QWEN3-VL", known_text_only=True)
    assert not vb.should_bridge({**cfg, "enabled": False}, target_model="coder", known_text_only=True)


def test_anthropic_image_source_becomes_data_uri():
    part = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}}
    assert vb._image_url(part) == "data:image/jpeg;base64,QUJD"


# ── STT ───────────────────────────────────────────────────────────────────

STT_ON = {"STT_BRIDGE_ENABLED": "true", "STT_BRIDGE_MODEL": "whisper-1", "STT_BRIDGE_MODE": "always",
          "STT_BRIDGE_LANGUAGE": "en"}


async def test_stt_bridge_transcribes_input_audio(monkeypatch):
    calls = []

    async def fake_post(self, path, content, ctype):
        calls.append((self.model, path, ctype, content))
        return 200, b'{"text": "what is the capital of France"}', "application/json"

    monkeypatch.setattr(ab._Upstream, "post", fake_post)
    body, headers = await mm.prepare(_audio_body(), server="s", model="coder", ctx=_ctx(STT_ON))
    part = body["messages"][0]["content"][1]
    assert part["type"] == "text" and "capital of France" in part["text"]
    assert "transcribed by whisper-1" in part["text"]
    assert headers == {ab.STT_HEADER: "1"}
    model, path, ctype, content = calls[0]
    assert (model, path) == ("whisper-1", "v1/audio/transcriptions")
    assert ctype.startswith("multipart/form-data") and b"RIFFfakewav" in content and b'name="language"' in content


async def test_stt_transcripts_are_cached(monkeypatch):
    n = {"calls": 0}

    async def fake_post(self, path, content, ctype):
        n["calls"] += 1
        return 200, b"plain transcript", "text/plain"

    monkeypatch.setattr(ab._Upstream, "post", fake_post)
    for _ in range(2):
        body, _ = await mm.prepare(_audio_body(), server="s", model="coder", ctx=_ctx(STT_ON))
        assert "plain transcript" in body["messages"][0]["content"][1]["text"]
    assert n["calls"] == 1


async def test_stt_failure_and_bad_audio_become_notes(monkeypatch):
    async def fail(self, path, content, ctype):
        return 500, b"boom", "text/plain"

    monkeypatch.setattr(ab._Upstream, "post", fail)
    body, headers = await mm.prepare(_audio_body(), server="s", model="coder", ctx=_ctx(STT_ON))
    assert "audio omitted" in body["messages"][0]["content"][1]["text"]
    assert headers[ab.AUDIO_OMITTED_HEADER] == "1"
    body, _ = await mm.prepare(_audio_body(data=""), server="s", model="coder", ctx=_ctx(STT_ON))
    assert "audio omitted" in body["messages"][0]["content"][1]["text"]


async def test_audio_untouched_without_bridge_unless_known_text_only():
    body, headers = await mm.prepare(_audio_body(), server="s", model="coder", ctx=_ctx({}))
    assert body["messages"][0]["content"][1]["type"] == "input_audio" and headers == {}
    mm.mark_text_only("s", "coder")
    body, headers = await mm.prepare(_audio_body(), server="s", model="coder", ctx=_ctx({}))
    assert "audio omitted" in body["messages"][0]["content"][1]["text"]
    assert headers == {ab.AUDIO_OMITTED_HEADER: "1"}


def test_audio_rejection_wording_is_recognised():
    assert mm.upstream_says_text_only(400, "This model does not support audio input")
    assert mm.note_rejection(400, "audio input is not supported", _audio_body(), "s", "m")
    assert mm.is_text_only("s", "m")


def test_clip_reads_data_uri_format():
    raw, fmt = ab._clip({"input_audio": {"data": "data:audio/mpeg;base64," + base64.b64encode(b"x").decode()}})
    assert raw == b"x" and fmt == "mp3"


# ── TTS ───────────────────────────────────────────────────────────────────

TTS_CFG = {"tts": {"enabled": True, "model": "kokoro", "mode": "text_only", "voice": "af_bella"}}


def _tts_body(stream=False):
    return {"model": "coder", "stream": stream, "modalities": ["text", "audio"],
            "audio": {"voice": "alloy", "format": "wav"},
            "messages": [{"role": "user", "content": "say hi"}]}


def test_should_synthesize_rules():
    assert ab.should_synthesize(TTS_CFG, _tts_body(), target_model="coder", path="v1/chat/completions")
    assert not ab.should_synthesize(TTS_CFG, _tts_body(), target_model="coder", path="v1/embeddings")
    assert not ab.should_synthesize(TTS_CFG, {"messages": []}, target_model="coder")
    assert not ab.should_synthesize(TTS_CFG, _tts_body(), target_model="kokoro")
    off = {"tts": {**TTS_CFG["tts"], "enabled": False}}
    assert not ab.should_synthesize(off, _tts_body(), target_model="coder")


def test_plan_tts_strips_audio_request():
    body, plan = ab.plan_tts(_tts_body(), TTS_CFG)
    assert "audio" not in body and body["modalities"] == ["text"]
    assert plan == {"model": "kokoro", "voice": "alloy", "format": "wav", "stream": False}
    body, plan = ab.plan_tts({"modalities": ["audio"], "messages": []}, TTS_CFG)
    assert "modalities" not in body and plan["voice"] == "af_bella" and plan["format"] == "mp3"


async def _collect(gen):
    return b"".join([c async for c in gen])


async def _agen(chunks):
    for c in chunks:
        yield c


async def test_wrap_non_stream_attaches_message_audio(monkeypatch):
    sent = {}

    async def fake_post(self, path, content, ctype):
        sent["path"], sent["payload"] = path, json.loads(content)
        return 200, b"WAVBYTES", "audio/wav"

    monkeypatch.setattr(ab._Upstream, "post", fake_post)
    _, plan = ab.plan_tts(_tts_body(), TTS_CFG)
    upstream = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi there"}}]})
    out = json.loads(await _collect(ab.wrap_response(
        _agen([upstream[:10].encode(), upstream[10:].encode()]), plan, status_code=200,
        request=None, session=None, config_service=None, owner_id=None)))
    audio = out["choices"][0]["message"]["audio"]
    assert base64.b64decode(audio["data"]) == b"WAVBYTES"
    assert audio["transcript"] == "Hi there" and audio["id"].startswith("audio_")
    assert out["choices"][0]["message"]["content"] == "Hi there"
    assert sent == {"path": "v1/audio/speech",
                    "payload": {"model": "kokoro", "input": "Hi there", "voice": "alloy", "response_format": "wav"}}


async def test_wrap_stream_adds_audio_chunk_before_done(monkeypatch):
    async def fake_post(self, path, content, ctype):
        assert json.loads(content)["input"] == "Hello world"
        return 200, b"MP3", "audio/mpeg"

    monkeypatch.setattr(ab._Upstream, "post", fake_post)
    _, plan = ab.plan_tts(_tts_body(stream=True), TTS_CFG)

    def ev(text):
        return ("data: " + json.dumps({"id": "c1", "model": "coder", "created": 1,
                                       "choices": [{"index": 0, "delta": {"content": text}}]}) + "\n\n").encode()

    chunks = [ev("Hello"), ev(" world")[:20], ev(" world")[20:], b"data: [DONE]\n\n"]
    out = (await _collect(ab.wrap_response(_agen(chunks), plan, status_code=200, request=None,
                                           session=None, config_service=None, owner_id=None))).decode()
    events = [line[6:] for line in out.split("\n") if line.startswith("data: ")]
    assert events[-1] == "[DONE]"
    audio = json.loads(events[-2])["choices"][0]["delta"]["audio"]
    assert base64.b64decode(audio["data"]) == b"MP3" and audio["transcript"] == "Hello world"
    assert json.loads(events[-2])["id"] == "c1"


async def test_wrap_passes_through_on_tts_failure_and_errors(monkeypatch):
    async def fail(self, path, content, ctype):
        raise RuntimeError("tts down")

    monkeypatch.setattr(ab._Upstream, "post", fail)
    _, plan = ab.plan_tts(_tts_body(), TTS_CFG)
    upstream = json.dumps({"choices": [{"message": {"content": "Hi"}}]}).encode()
    out = await _collect(ab.wrap_response(_agen([upstream]), plan, status_code=200, request=None,
                                          session=None, config_service=None, owner_id=None))
    assert out == upstream
    err = b'{"error": "bad"}'
    out = await _collect(ab.wrap_response(_agen([err]), plan, status_code=400, request=None,
                                          session=None, config_service=None, owner_id=None))
    assert out == err


async def test_load_config_defaults():
    cfg = await ab.load_config(None, _Cfg({"TTS_BRIDGE_MODE": "weird"}))
    assert cfg["stt"] == {"enabled": False, "model": "", "mode": "text_only", "language": ""}
    assert cfg["tts"]["mode"] == "text_only" and cfg["tts"]["voice"] == "alloy"
    vcfg = await vb.load_config(None, _Cfg({}))
    assert vcfg == {"enabled": False, "model": "", "mode": "text_only", "prompt": ""}


async def test_retry_replays_with_transcript(monkeypatch):
    """Upstream rejects audio → STT bridge runs on the replay."""
    import httpx

    async def fake_post(self, path, content, ctype):
        return 200, b'{"text": "hello"}', "application/json"

    monkeypatch.setattr(ab._Upstream, "post", fake_post)
    sent = {}

    async def fake_try(backend, path, method, headers, body, content, **kw):
        sent["body"] = json.loads(content)
        return httpx.Response(200, json={"ok": True}), "http://u/v1/chat/completions", None

    import llm_gateway.proxy_helpers as ph
    monkeypatch.setattr(ph, "try_backend_with_fallback", fake_try)
    r = httpx.Response(400, text='{"error":{"message":"coder is not a multimodal model"}}')
    res = await mm.retry_without_images(client=None, r=r, body=_audio_body(), path="v1/chat/completions",
                                        model="coder", backend=SimpleNamespace(name="s"), headers={},
                                        ctx=_ctx(STT_ON))
    assert res.recovered and res.headers == {ab.STT_HEADER: "1"}
    assert "hello" in sent["body"]["messages"][0]["content"][1]["text"]
