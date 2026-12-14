"""Context-window handling: limits, error parsing, middle trim, and the strategy chain.

The upstream transport, the served-model probe, the alias lookup and the backend
resolver are stubbed; the chain itself is the real code.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from llm_gateway.services import context_window as cw
from llm_gateway.services import context_recovery_dispatch as cwd


class FakeConfig:
    """Async get_setting over a dict; missing keys return the default."""

    def __init__(self, **settings):
        self.settings = {k.upper(): v for k, v in settings.items()}

    async def get_setting(self, session, key, default=""):
        return self.settings.get(key, default)


class Headers(dict):
    """Case-insensitive header lookup, like starlette's."""

    def get(self, key, default=None):
        return super().get(key.lower(), default)


def _req(**hdrs):
    return SimpleNamespace(headers=Headers({k.lower(): v for k, v in hdrs.items()}))


def _backend(name="vllm-a", options=None, base="http://a:8000"):
    return SimpleNamespace(name=name, base_url=base, api_key=None,
                           backend_type=SimpleNamespace(value="vllm"),
                           fallback_urls=[], model_options=options or {})


def _msgs(n_pairs=20, chars=400, question="Apply the fix now"):
    out = [{"role": "system", "content": "You are an agent."},
           {"role": "user", "content": "TASK: " + "t" * 20}]
    for i in range(n_pairs):
        out.append({"role": "assistant" if i % 2 == 0 else "user",
                    "content": f"turn {i} " + "x" * chars})
    out.append({"role": "user", "content": question})
    return out


@pytest.fixture(autouse=True)
def _clear_caches():
    cw._models_cache.clear()
    cw._learned_cache.clear()
    yield
    cw._models_cache.clear()
    cw._learned_cache.clear()


@pytest.fixture(autouse=True)
def _no_probe():
    with patch("llm_gateway.services.model_metadata_service.fetch_served_context_lengths",
               new=AsyncMock(return_value={})):
        yield


# --- error parsing -------------------------------------------------------

VLLM_MAX = ("This model's maximum context length is 32768 tokens. However, you requested 40000 "
            "tokens (30000 in the messages, 10000 in the completion). Please reduce the length "
            "of the messages or completion.")
VLLM_MODEL_LEN = ("The decoder prompt (length 50000) is longer than the maximum model length of 32768. "
                  "Make sure that `max_model_len` is no smaller than the number of text tokens.")
OPENAI_MAX = ("This model's maximum context length is 128000 tokens. However, your messages resulted "
              "in 130000 tokens. Please reduce the length of the messages.")
LLAMACPP = ('{"error": {"code": 400, "message": "the request exceeds the available context size: '
            '4096 tokens, try increasing it", "type": "exceed_context_size_error", '
            '"n_prompt_tokens": 5000, "n_ctx": 4096}}')
ANTHROPIC = "prompt is too long: 250000 tokens > 200000 maximum"
MAX_TOKENS = ("'max_tokens' or 'max_completion_tokens' is too large: 8000. This model's maximum "
              "context length is 4096 tokens and your request has 100 input tokens")


@pytest.mark.parametrize("text,limit,requested", [
    (VLLM_MAX, 32768, 40000),
    (VLLM_MODEL_LEN, 32768, None),
    (OPENAI_MAX, 128000, 130000),
    (LLAMACPP, 4096, 5000),
    (ANTHROPIC, 200000, 250000),
    (MAX_TOKENS, 4096, None),
])
def test_context_error_regex_and_limit_parse(text, limit, requested):
    err = cw.is_context_length_error(400, text)
    assert err is not None
    assert err.limit == limit
    assert err.requested == requested


def test_context_error_rejects_unrelated_errors():
    assert cw.is_context_length_error(400, "Invalid value for temperature") is None
    assert cw.is_context_length_error(500, VLLM_MAX) is None
    assert cw.is_context_length_error(401, VLLM_MAX) is None
    assert cw.is_context_length_error(400, "") is None


def test_context_error_without_number_has_no_limit():
    err = cw.is_context_length_error(400, "input is too long, shorten the prompt")
    assert err is not None and err.limit is None


# --- limit resolution ----------------------------------------------------

@pytest.mark.asyncio
async def test_limit_explicit_option_wins_over_probe():
    b = _backend(options={"m": {"max_context": 1000}})
    with patch("llm_gateway.services.model_metadata_service.fetch_served_context_lengths",
               new=AsyncMock(return_value={"m": 5000})):
        assert await cw.context_limit(b, "m") == 1000


@pytest.mark.asyncio
async def test_limit_from_served_models_probe():
    b = _backend(name="probe-srv")
    with patch("llm_gateway.services.model_metadata_service.fetch_served_context_lengths",
               new=AsyncMock(return_value={"m": 5000})):
        assert await cw.context_limit(b, "m") == 5000


@pytest.mark.asyncio
async def test_limit_learned_from_error_then_unknown():
    b = _backend(name="learn-srv")
    assert await cw.context_limit(b, "m") is None
    cw.remember_limit(b, "m", 3000)
    assert await cw.context_limit(b, "m") == 3000


@pytest.mark.asyncio
async def test_limit_probe_failure_is_not_fatal():
    b = _backend(name="boom-srv")
    with patch("llm_gateway.services.model_metadata_service.fetch_served_context_lengths",
               new=AsyncMock(side_effect=RuntimeError("down"))):
        assert await cw.context_limit(b, "m") is None


# --- estimate ------------------------------------------------------------

def test_estimate_includes_requested_output():
    body = {"messages": [{"role": "user", "content": "x" * 400}], "max_tokens": 100}
    assert cw.input_tokens(body) == cw.input_tokens({"messages": body["messages"]})
    assert cw.estimate_prompt_tokens(body) == cw.input_tokens(body) + 100
    assert cw.estimate_prompt_tokens({"messages": [], "max_completion_tokens": 7}) == \
        cw.input_tokens({"messages": []}) + 7


# --- middle trim ---------------------------------------------------------

def _tool_pair(i):
    return [
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": f"c{i}", "type": "function",
                         "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": "y" * 800},
    ]


def _openai_body():
    msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "FIRST TASK"}]
    for i in range(6):
        msgs.append({"role": "user", "content": f"old {i} " + "z" * 800})
        msgs.extend(_tool_pair(i))
    msgs.append({"role": "user", "content": "NEWEST QUESTION"})
    return {"model": "m", "messages": msgs, "max_tokens": 200}


def _assert_pairs_intact(messages):
    for i, m in enumerate(messages):
        if m.get("role") == "tool":
            assert i > 0 and (messages[i - 1].get("tool_calls") or messages[i - 1].get("role") == "tool")
            j = i
            while messages[j].get("role") == "tool":
                j -= 1
            assert messages[j].get("tool_calls"), "tool result without its tool call"


def test_middle_trim_keeps_head_tail_and_tool_units():
    body = _openai_body()
    limit = 900
    tr = cw.middle_trim(body, limit)
    msgs = tr.body["messages"]
    assert tr.dropped > 0
    assert tr.fits
    assert msgs[0] == {"role": "system", "content": "SYS"}
    assert msgs[1] == {"role": "user", "content": "FIRST TASK"}
    assert msgs[-1]["content"] == "NEWEST QUESTION"
    assert any("earlier messages omitted" in str(m.get("content")) for m in msgs)
    _assert_pairs_intact(msgs)
    assert cw.estimate_prompt_tokens(tr.body) <= int(limit * (1 - cw.SAFETY_MARGIN))


def test_middle_trim_is_noop_when_it_fits():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    tr = cw.middle_trim(body, 10_000)
    assert tr.dropped == 0 and tr.body is body and tr.fits


def test_middle_trim_anthropic_shape_keeps_tool_use_with_result():
    msgs = [{"role": "user", "content": "first"}]
    for i in range(8):
        msgs.append({"role": "assistant", "content": [
            {"type": "text", "text": f"step {i} " + "a" * 600},
            {"type": "tool_use", "id": f"t{i}", "name": "bash", "input": {"cmd": "ls"}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": "b" * 600}]})
    msgs.append({"role": "user", "content": "latest ask"})
    body = {"model": "claude", "system": "be brief", "messages": msgs, "max_tokens": 100}
    tr = cw.middle_trim(body, 1200)
    kept = tr.body["messages"]
    assert tr.dropped > 0 and tr.fits
    assert kept[-1]["content"] == "latest ask"
    # every tool_result is preceded by the assistant turn that holds its tool_use
    for i, m in enumerate(kept):
        if isinstance(m["content"], list) and any(p.get("type") == "tool_result" for p in m["content"]):
            prev = kept[i - 1]
            assert any(p.get("type") == "tool_use" for p in prev["content"])
    assert tr.body["system"] == "be brief"


# --- strategy chain: pre-flight -----------------------------------------

@pytest.fixture(autouse=True)
def _allow_fallback_permission():
    """Owner permission checks pass unless a test overrides them."""
    with patch("llm_gateway.proxy_helpers.check_owner_permissions", new=AsyncMock(return_value=None)):
        yield


@pytest.mark.asyncio
async def test_preflight_fallback_denied_by_owner_permissions_is_skipped():
    from fastapi import HTTPException
    a = _backend("small", {"big": {"max_context": 1000, "context_fallback": "big-ctx"}})
    b = _backend("large", {"big-ctx": {"max_context": 8000}})
    with patch("llm_gateway.proxy_helpers.get_target_backend", new=AsyncMock(return_value=b)), \
         patch("llm_gateway.services.fallback_service.resolve_alias",
               new=AsyncMock(return_value=(None, "big-ctx", None))), \
         patch("llm_gateway.proxy_helpers.check_owner_permissions",
               new=AsyncMock(side_effect=HTTPException(status_code=403, detail="denied"))):
        out = await cwd.preflight_context(request=_req(), body=_big_body(), path="v1/chat/completions",
                                          model="big", backend=a, headers={}, session=None,
                                          owner_id="o1", config_service=FakeConfig())
    assert out.action == "reject"
    assert out.backend is not b


def test_clear_error_body_carries_upstream_message():
    body = cw.clear_error_body(limit=1000, prompt_tokens=5000, model="m",
                               upstream="This model's maximum context length is 1000 tokens.")
    assert "Upstream said: This model's maximum context length" in body["error"]["message"]
    assert body["error"]["code"] == "context_length_exceeded"

def _big_body(model="big", content_chars=4000):
    return {"model": model, "max_tokens": 50,
            "messages": [{"role": "system", "content": "sys"},
                         {"role": "user", "content": "q " + "w" * content_chars}]}


@pytest.mark.asyncio
async def test_preflight_fallback_reroutes_once_to_bigger_model():
    a = _backend("small", {"big": {"max_context": 1000, "context_fallback": "big-ctx"}})
    b = _backend("large", {"big-ctx": {"max_context": 8000}})
    body = _big_body()
    with patch("llm_gateway.proxy_helpers.get_target_backend", new=AsyncMock(return_value=b)), \
         patch("llm_gateway.services.fallback_service.resolve_alias",
               new=AsyncMock(return_value=(None, "big-ctx", None))), \
         patch("llm_gateway.proxy_helpers.build_backend_auth_headers", new=AsyncMock(return_value={"k": "v"})):
        out = await cwd.preflight_context(request=_req(), body=body, path="v1/chat/completions",
                                          model="big", backend=a, headers={}, session=None,
                                          owner_id="o1", config_service=FakeConfig())
    assert out.action == "fallback"
    assert out.backend is b and out.model == "big-ctx"
    assert out.body["model"] == "big-ctx"
    assert out.report == {"X-Gateway-Context": "fallback:big-ctx"}
    assert out.reject is None


@pytest.mark.asyncio
async def test_preflight_skips_fallback_that_is_not_bigger():
    a = _backend("small", {"big": {"max_context": 1000, "context_fallback": "same-size"}})
    b = _backend("tiny", {"same-size": {"max_context": 900}})
    with patch("llm_gateway.proxy_helpers.get_target_backend", new=AsyncMock(return_value=b)), \
         patch("llm_gateway.services.fallback_service.resolve_alias",
               new=AsyncMock(return_value=(None, "same-size", None))):
        out = await cwd.preflight_context(request=_req(), body=_big_body(), path="v1/chat/completions",
                                          model="big", backend=a, headers={}, session=None,
                                          owner_id="o1", config_service=FakeConfig())
    assert out.action == "reject"


@pytest.mark.asyncio
async def test_preflight_rejects_clearly_openai_shape_by_default():
    a = _backend("small", {"big": {"max_context": 1000}})
    out = await cwd.preflight_context(request=_req(), body=_big_body(), path="v1/chat/completions",
                                      model="big", backend=a, headers={}, session=None,
                                      owner_id="o1", config_service=FakeConfig())
    assert out.action == "reject"
    assert out.reject.status_code == 400
    err = json.loads(out.reject.body)["error"]
    assert err["code"] == "context_length_exceeded"
    assert err["type"] == "invalid_request_error"
    assert err["param"] == "messages"
    assert "exceeds the context window of 1000" in err["message"]


@pytest.mark.asyncio
async def test_preflight_rejects_anthropic_shape():
    a = _backend("small", {"big": {"max_context": 1000}})
    out = await cwd.preflight_context(request=_req(), body=_big_body(), path="v1/messages",
                                      model="big", backend=a, headers={}, session=None,
                                      owner_id="o1", config_service=FakeConfig(), anthropic=True)
    body = json.loads(out.reject.body)
    assert body["type"] == "error"
    assert body["error"]["type"] == "invalid_request_error"
    assert "context window of 1000" in body["error"]["message"]


@pytest.mark.asyncio
async def test_preflight_trim_via_header_and_via_setting():
    a = _backend("small", {"chat": {"max_context": 1000}})
    body = {"model": "chat", "max_tokens": 50, "messages": _msgs(n_pairs=12, chars=400)}
    for req, cfg in [(_req(**{"X-Gateway-Context-Strategy": "trim"}), FakeConfig()),
                     (_req(), FakeConfig(CONTEXT_TRIM_ENABLED="true"))]:
        out = await cwd.preflight_context(request=req, body=body, path="v1/chat/completions",
                                          model="chat", backend=a, headers={}, session=None,
                                          owner_id="o1", config_service=cfg)
        assert out.action == "trim", out
        n = int(out.report["X-Gateway-Context"].split(":")[1])
        assert n > 0
        assert len(out.body["messages"]) == len(body["messages"]) - n + 1
        assert cw.estimate_prompt_tokens(out.body) <= int(1000 * (1 - cw.SAFETY_MARGIN))


@pytest.mark.asyncio
async def test_strategy_none_disables_fallback_and_trim_but_still_rejects():
    a = _backend("small", {"big": {"max_context": 1000, "context_fallback": "big-ctx"}})
    with patch("llm_gateway.proxy_helpers.get_target_backend", new=AsyncMock()) as gtb:
        out = await cwd.preflight_context(
            request=_req(**{"X-Gateway-Context-Strategy": "none"}), body=_big_body(),
            path="v1/chat/completions", model="big", backend=a, headers={}, session=None,
            owner_id="o1", config_service=FakeConfig(CONTEXT_TRIM_ENABLED="true"))
    gtb.assert_not_called()
    assert out.action == "reject"


@pytest.mark.asyncio
async def test_preflight_no_limit_known_passes_through():
    a = _backend("unknown")
    body = _big_body(content_chars=40_000)
    out = await cwd.preflight_context(request=_req(), body=body, path="v1/chat/completions",
                                      model="big", backend=a, headers={}, session=None,
                                      owner_id="o1", config_service=FakeConfig())
    assert out.action == "none" and out.body is body


# --- strategy chain: post-response --------------------------------------

def _upstream_400(text):
    return httpx.Response(400, headers={"content-type": "application/json"},
                          content=json.dumps({"error": {"message": text}}).encode())


def _ok(payload=None):
    return httpx.Response(200, headers={"content-type": "application/json"},
                          content=json.dumps(payload or {"choices": [{"message": {"content": "ok"}}]}).encode())


@pytest.mark.asyncio
async def test_postflight_non_context_error_is_untouched():
    a = _backend("x")
    r = _upstream_400("Invalid value for temperature")
    out = await cwd.postflight_context(client=None, r=r, body=_big_body(), path="v1/chat/completions",
                                       model="big", backend=a, headers={}, session=None,
                                       owner_id="o1", request=_req(), config_service=FakeConfig())
    assert out.action == "none"
    assert out.response.status_code == 400
    assert b"temperature" in await out.response.aread()


@pytest.mark.asyncio
async def test_postflight_fallback_retries_exactly_once():
    a = _backend("small", {"big": {"max_context": 1000, "context_fallback": "big-ctx"}})
    b = _backend("large", {"big-ctx": {"max_context": 8000}})
    send = AsyncMock(return_value=(_ok(), "http://b:8000/v1/chat/completions", None))
    with patch("llm_gateway.proxy_helpers.get_target_backend", new=AsyncMock(return_value=b)), \
         patch("llm_gateway.services.fallback_service.resolve_alias",
               new=AsyncMock(return_value=(None, "big-ctx", None))), \
         patch("llm_gateway.proxy_helpers.build_backend_auth_headers", new=AsyncMock(return_value={})), \
         patch("llm_gateway.proxy_helpers.try_backend_with_fallback", new=send):
        out = await cwd.postflight_context(
            client=None, r=_upstream_400(VLLM_MAX), body=_big_body(), path="v1/chat/completions",
            model="big", backend=a, headers={}, session=None, owner_id="o1",
            request=_req(), config_service=FakeConfig())
    assert out.action == "fallback"
    assert out.response.status_code == 200
    assert out.report == {"X-Gateway-Context": "fallback:big-ctx"}
    assert send.await_count == 1
    assert json.loads(send.await_args.args[5])["model"] == "big-ctx"


@pytest.mark.asyncio
async def test_postflight_learns_limit_and_trims_when_opted_in():
    a = _backend("trim-srv")
    body = {"model": "chat", "messages": _msgs(n_pairs=12, chars=400)}
    send = AsyncMock(return_value=(_ok(), "http://a:8000/v1/chat/completions", None))
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", new=send):
        out = await cwd.postflight_context(
            client=None, r=_upstream_400("This model's maximum context length is 1000 tokens. "
                                         "However, you requested 1400 tokens."),
            body=body, path="v1/chat/completions", model="chat", backend=a, headers={},
            session=None, owner_id="o1", request=_req(**{"X-Gateway-Context-Strategy": "trim"}),
            config_service=FakeConfig())
    assert out.action == "trim"
    assert out.response.status_code == 200
    assert send.await_count == 1
    assert await cw.context_limit(a, "chat") == 1000


@pytest.mark.asyncio
async def test_postflight_without_strategy_returns_clear_error_and_no_resend():
    a = _backend("plain")
    cw.remember_limit(a, "big", 1000)
    send = AsyncMock()
    with patch("llm_gateway.proxy_helpers.try_backend_with_fallback", new=send):
        out = await cwd.postflight_context(
            client=None, r=_upstream_400(VLLM_MAX), body=_big_body(), path="v1/chat/completions",
            model="big", backend=a, headers={}, session=None, owner_id="o1",
            request=_req(), config_service=FakeConfig(), anthropic=True)
    send.assert_not_called()
    assert out.action == "reject"
    body = json.loads(out.reject.body)
    assert body["type"] == "error" and body["error"]["type"] == "invalid_request_error"
    assert out.reject.status_code == 400


@pytest.mark.asyncio
async def test_upstream_context_reject_helper():
    a = _backend("helper")
    assert await cwd.upstream_context_reject(backend=a, model="m", body=_big_body(), status=500,
                                             text=VLLM_MAX, anthropic=True) is None
    resp = await cwd.upstream_context_reject(backend=a, model="m", body=_big_body(), status=400,
                                             text=VLLM_MAX, anthropic=False)
    assert resp.status_code == 400
    assert json.loads(resp.body)["error"]["code"] == "context_length_exceeded"
    assert await cw.context_limit(a, "m") == 32768
