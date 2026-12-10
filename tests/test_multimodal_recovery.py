"""Text-only model recovery: image parts are dropped when the upstream refuses them."""
import json
from types import SimpleNamespace

import httpx
import pytest

from llm_gateway.services import multimodal_recovery as mm

VLLM_ERR = '{"error":{"message":"qwen3-coder-next is not a multimodal model","type":"BadRequestError","param":null,"code":400}}'


def _openai_body():
    return {
        "model": "qwen3-coder-next",
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": [
                {"type": "text", "text": "what is in this screenshot?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ]},
        ],
    }


@pytest.fixture(autouse=True)
def _clean_cache():
    mm._text_only.clear()
    yield
    mm._text_only.clear()


@pytest.mark.parametrize("text", [
    VLLM_ERR,
    "Model does not support image input",
    "image input is not supported for this model",
    "Multimodal input is not supported",
    "This model does not support images",
])
def test_detects_text_only_rejections(text):
    assert mm.upstream_says_text_only(400, text)


def test_ignores_other_errors():
    assert not mm.upstream_says_text_only(400, "maximum context length is 32768 tokens")
    assert not mm.upstream_says_text_only(500, VLLM_ERR)


def test_strip_openai_and_anthropic_shapes():
    body = _openai_body()
    out, n = mm.strip_images(body, "qwen3-coder-next")
    assert n == 1 and mm.count_images(out) == 0
    assert out["messages"][1]["content"][1]["type"] == "text"
    assert "text only" in out["messages"][1]["content"][1]["text"]
    assert mm.count_images(body) == 1  # original untouched

    anth = {"messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "data": "AA"}},
        {"type": "tool_result", "tool_use_id": "t", "content": [
            {"type": "image", "source": {"type": "base64", "data": "BB"}}]},
    ]}]}
    out, n = mm.strip_images(anth)
    assert n == 2 and mm.count_images(out) == 0


def test_note_rejection_marks_model_and_preflight_strips():
    body = _openai_body()
    assert mm.preflight(body, "160", "qwen3-coder-next")[1] == 0
    assert mm.note_rejection(400, VLLM_ERR, body, "160", "qwen3-coder-next") is True
    stripped, n = mm.preflight(body, "160", "qwen3-coder-next")
    assert n == 1 and mm.count_images(stripped) == 0
    # Other servers/models are unaffected.
    assert mm.preflight(body, "159", "qwen3-coder-next")[1] == 0


def test_no_images_no_action():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    assert mm.note_rejection(400, VLLM_ERR, body, "s", "m") is False
    assert not mm.is_text_only("s", "m")


def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("STRIP_IMAGES_FOR_TEXT_MODELS", "false")
    assert mm.note_rejection(400, VLLM_ERR, _openai_body(), "s", "m") is False


async def test_retry_without_images_replays(monkeypatch):
    sent = []

    async def fake_try(backend, path, method, headers, body, raw, **kw):
        sent.append(json.loads(raw))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}), "http://u/v1", None

    import llm_gateway.proxy_helpers as ph
    monkeypatch.setattr(ph, "try_backend_with_fallback", fake_try)
    r = httpx.Response(400, content=VLLM_ERR.encode(), request=httpx.Request("POST", "http://u/v1"))
    res = await mm.retry_without_images(client=None, r=r, used_url="http://u", body=_openai_body(),
                                        path="v1/chat/completions", model="qwen3-coder-next",
                                        backend=SimpleNamespace(name="160"), headers={})
    assert res is not None and res.recovered
    assert res.response.status_code == 200
    assert res.headers[mm.RESPONSE_HEADER] == "1"
    assert mm.count_images(sent[0]) == 0
    assert mm.is_text_only("160", "qwen3-coder-next")


async def test_retry_leaves_other_400s_alone(monkeypatch):
    r = httpx.Response(400, content=b'{"error":{"message":"bad temperature"}}',
                       request=httpx.Request("POST", "http://u/v1"))
    res = await mm.retry_without_images(client=None, r=r, used_url="u", body=_openai_body(),
                                        path="v1/chat/completions", model="m",
                                        backend=SimpleNamespace(name="s"), headers={})
    assert res is not None and not res.recovered
    assert res.response.status_code == 400
    assert (await res.response.aread()) == b'{"error":{"message":"bad temperature"}}'
