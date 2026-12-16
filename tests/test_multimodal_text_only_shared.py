"""Text-only memory shared through Redis, and the operator's model_options flag."""
import asyncio
from types import SimpleNamespace

import pytest

from llm_gateway.services import multimodal_recovery as mm


class _FakeRedis:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value
        return True


class _BrokenRedis:
    async def get(self, key):
        raise ConnectionError("redis down")

    async def set(self, key, value, ex=None):
        raise ConnectionError("redis down")


class _HangingRedis:
    async def get(self, key):
        await asyncio.sleep(10)
        return "1"

    async def set(self, key, value, ex=None):
        await asyncio.sleep(10)


class _Session:
    pass


class _ConfigService:
    def __init__(self, options=None, fail=False):
        self.options = options
        self.fail = fail
        self.calls = 0

    async def get_setting(self, session, key, default):
        return default

    async def get_backend(self, session, name):
        self.calls += 1
        if self.fail:
            raise RuntimeError("db down")
        if self.options is None:
            return None
        return SimpleNamespace(name=name, model_options=self.options)


def _image_body(model="qwen3-coder-next"):
    return {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]}],
    }


def _ctx(cs):
    return {"session": _Session(), "config_service": cs, "owner_id": "anshu", "request": None}


async def _drain_tasks():
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("VISION_BRIDGE_ENABLED", "false")
    mm._text_only.clear()
    mm.set_shared_client(None)
    yield
    mm._text_only.clear()
    mm.set_shared_client(None)


def _set_shared(client):
    mm.set_shared_client(client)


# --------------------------------------------------------------------------- #
# Redis-backed sharing
# --------------------------------------------------------------------------- #
async def test_marking_writes_shared_key_with_ttl_shape():
    r = _FakeRedis()
    _set_shared(r)
    mm.mark_text_only("160", "Qwen3-Coder-Next")
    await _drain_tasks()
    assert r.data == {"gw:textonly:160:qwen3-coder-next": "1"}


async def test_second_replica_learns_from_redis_without_a_400():
    r = _FakeRedis()
    _set_shared(r)
    mm.mark_text_only("160", "qwen3-coder-next")   # replica 1 hit the 400
    await _drain_tasks()
    mm._text_only.clear()                          # replica 2: empty local memory
    assert mm.is_text_only("160", "qwen3-coder-next") is False
    assert await mm.is_text_only_shared("160", "qwen3-coder-next") is True
    # the answer is cached locally after the Redis hit
    assert mm.is_text_only("160", "qwen3-coder-next") is True


async def test_prepare_strips_images_for_model_learned_from_redis():
    r = _FakeRedis()
    r.data["gw:textonly:160:qwen3-coder-next"] = "1"
    _set_shared(r)
    cs = _ConfigService(options={})
    out, headers = await mm.prepare(_image_body(), server="160", model="qwen3-coder-next", ctx=_ctx(cs))
    assert mm.count_images(out) == 0
    assert headers[mm.RESPONSE_HEADER] == "1"


async def test_redis_error_falls_back_to_local_memory():
    _set_shared(_BrokenRedis())
    mm.mark_text_only("160", "qwen3-coder-next")   # write error must not raise
    await _drain_tasks()
    assert await mm.is_text_only_shared("160", "qwen3-coder-next") is True   # L1 still knows
    assert await mm.is_text_only_shared("160", "other-model") is False       # read error -> False
    out, headers = await mm.prepare(_image_body("other-model"), server="160", model="other-model",
                                    ctx=_ctx(_ConfigService(options={})))
    assert mm.count_images(out) == 1 and headers == {}                        # never fails


async def test_redis_timeout_degrades_quickly():
    _set_shared(_HangingRedis())
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    assert await mm.is_text_only_shared("160", "qwen3-coder-next") is False
    assert loop.time() - t0 < 1.0


async def test_no_redis_is_per_process_only():
    mm.mark_text_only("160", "qwen3-coder-next")
    assert mm._shared_client() is None
    assert await mm.is_text_only_shared("160", "qwen3-coder-next") is True
    assert await mm.is_text_only_shared("160", "other") is False


def test_redis_url_absent_means_no_client(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert mm._make_redis() is None


# --------------------------------------------------------------------------- #
# model_options.text_only pre-flight
# --------------------------------------------------------------------------- #
async def test_model_options_text_only_strips_before_first_call():
    cs = _ConfigService(options={"qwen3-coder-next": {"text_only": True}})
    out, headers = await mm.prepare(_image_body(), server="160", model="qwen3-coder-next", ctx=_ctx(cs))
    assert mm.count_images(out) == 0
    assert headers[mm.RESPONSE_HEADER] == "1"
    assert cs.calls == 1


async def test_model_options_match_is_case_insensitive():
    cs = _ConfigService(options={"Qwen3-Coder-Next": {"text_only": True}})
    out, headers = await mm.prepare(_image_body(), server="160", model="qwen3-coder-next", ctx=_ctx(cs))
    assert mm.count_images(out) == 0


async def test_model_options_without_text_only_keeps_images():
    cs = _ConfigService(options={"qwen3-coder-next": {"max_context": 32768, "text_only": False}})
    out, headers = await mm.prepare(_image_body(), server="160", model="qwen3-coder-next", ctx=_ctx(cs))
    assert mm.count_images(out) == 1
    assert headers == {}


async def test_model_options_lookup_failure_is_ignored():
    cs = _ConfigService(fail=True)
    out, headers = await mm.prepare(_image_body(), server="160", model="qwen3-coder-next", ctx=_ctx(cs))
    assert mm.count_images(out) == 1 and headers == {}


async def test_no_media_means_no_settings_lookup():
    cs = _ConfigService(options={"qwen3-coder-next": {"text_only": True}})
    body = {"model": "qwen3-coder-next", "messages": [{"role": "user", "content": "hi"}]}
    out, headers = await mm.prepare(body, server="160", model="qwen3-coder-next", ctx=_ctx(cs))
    assert out is body and headers == {} and cs.calls == 0


async def test_vision_bridge_still_described_for_configured_text_only(monkeypatch):
    from llm_gateway.services import vision_bridge

    seen = {}

    async def fake_describe(body, cfg, *, target_model, **kw):
        seen["known"] = True
        return body, 1, 0

    class _CS(_ConfigService):
        async def get_setting(self, session, key, default):
            vals = {"VISION_BRIDGE_ENABLED": "true", "VISION_BRIDGE_MODEL": "llava",
                    "VISION_BRIDGE_MODE": "text_only"}
            return vals.get(key, default)

    monkeypatch.setattr(vision_bridge, "describe_images", fake_describe)
    cs = _CS(options={"qwen3-coder-next": {"text_only": True}})
    _, headers = await mm.prepare(_image_body(), server="160", model="qwen3-coder-next", ctx=_ctx(cs))
    assert seen == {"known": True}
    assert headers[vision_bridge.RESPONSE_HEADER] == "1"
