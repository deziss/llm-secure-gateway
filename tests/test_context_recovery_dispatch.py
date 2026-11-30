"""Integration tests for the proxy-facing 413 recovery glue.

The transport (``try_backend_with_fallback``) and the settings loader are the
only things stubbed; the split/digest/reduce logic is the real one, so these
tests prove the whole pipeline end to end.
"""
import asyncio
import json

import httpx
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from llm_gateway.services import context_recovery_dispatch as cwd
from llm_gateway.services.body_budget import body_size
from llm_gateway.services.context_recovery import RECOVERY_HEADER, RecoveryConfig


async def _collect(response):
    return b"".join([c async for c in response.aiter_raw()])


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _body(n=12, size=1500):
    messages = [{"role": "system", "content": "You are an agent."}]
    for i in range(n):
        messages.append({"role": "user" if i % 2 == 0 else "assistant",
                         "content": f"step {i}: " + ("payload " * (size // 8))})
    messages.append({"role": "user", "content": "Apply the fix to nginx.conf"})
    return {"model": "big", "messages": messages}


def _cfg(**kw):
    defaults = dict(enabled=True, helper_model="", max_chunks=12, summary_tokens=128,
                    piece_bytes=6000)
    defaults.update(kw)
    return RecoveryConfig(**defaults)


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {
            "choices": [{"message": {"content": "NOTES: raise client_max_body_size to 20m"}}]}
        self._text = text if text is not None else json.dumps(self._payload)
        self.closed = False
        self.request_body = None
        self.headers = {"content-type": "application/json"}
        self.request = None

    async def json(self):
        return self._payload

    async def text(self):
        return self._text

    async def aread(self):
        return self._text.encode()

    async def aclose(self):
        self.closed = True


class _FakeClient:
    def __init__(self):
        self.closed = False

    async def aclose(self):
        self.closed = True


def _backend(name="vllm-main"):
    bt = SimpleNamespace(value="openai")
    return SimpleNamespace(name=name, base_url="http://x:8000", backend_type=bt,
                           fallback_urls=[])


def _kwargs(body=None, **over):
    base = dict(request=MagicMock(), body=body, path="v1/chat/completions", model="big",
                backend=_backend(), headers={"authorization": "Bearer k"},
                session=MagicMock(), owner_id="owner-1", config_service=MagicMock())
    base.update(over)
    return base


class _Transport:
    """Stands in for proxy_helpers.try_backend_with_fallback."""

    def __init__(self, responses=(), retry_response=None):
        # ``responses`` answer digest calls in order; ``retry_response`` answers
        # the one call that is not a digest call (the compressed retry).
        self.responses = list(responses)
        self.retry_response = retry_response
        self.calls = []

    async def __call__(self, backend, path, method, headers, body, raw_body, **kw):
        self.calls.append({"path": path, "method": method, "headers": dict(headers),
                           "raw": raw_body, "dict_body": body})
        is_digest = "max_tokens" in json.loads(raw_body)
        if is_digest:
            nxt = self.responses.pop(0) if self.responses else _FakeResponse()
        else:
            nxt = self.retry_response or _FakeResponse()
        client = _FakeClient()
        self.last_client = client
        if isinstance(nxt, Exception):
            raise nxt
        return nxt, "http://x:8000/" + path, client


class TestCompressOversizedBody:
    def test_small_body_passes_through_untouched(self):
        body = _body(n=1, size=10)
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 1_000_000), \
             patch.object(cwd, "load_recovery_config", AsyncMock(return_value=_cfg())):
            out, resp, headers = _run(cwd.compress_oversized_body(**_kwargs(body=body)))
        assert out is body and resp is None and headers == {}

    def test_rejected_with_json_when_recovery_disabled(self):
        body = _body()
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 4096), \
             patch.object(cwd, "load_recovery_config",
                          AsyncMock(return_value=_cfg(enabled=False))):
            out, resp, headers = _run(cwd.compress_oversized_body(**_kwargs(body=body)))
        assert out is None and resp.status_code == 413
        payload = json.loads(bytes(b"".join(resp.body)).decode() if isinstance(resp.body, list)
                             else resp.body)
        assert payload["error"]["type"] == "request_too_large"
        assert payload["error"]["recovery_enabled"] is False

    def test_body_without_messages_is_forwarded(self):
        body = {"prompt": "x" * 200_000}
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 4096), \
             patch.object(cwd, "load_recovery_config", AsyncMock(return_value=_cfg())):
            out, resp, _h = _run(cwd.compress_oversized_body(**_kwargs(body=body)))
        assert out is body and resp is None

    def test_reduced_body_is_dispatched_through_gateway_transport(self):
        body = _body()
        transport = _Transport([_FakeResponse()])
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 8192), \
             patch.object(cwd, "load_recovery_config", AsyncMock(return_value=_cfg())), \
             patch("llm_gateway.proxy_helpers.try_backend_with_fallback", transport):
            out, resp, headers = _run(cwd.compress_oversized_body(**_kwargs(body=body)))

        assert resp is None and out is not None
        assert body_size(out) <= 8192
        assert headers[RECOVERY_HEADER] == "split"
        assert int(headers["X-Gateway-Context-Digests"]) >= 1
        # digest calls really went out, as chat completions, with auth intact
        assert len(transport.calls) >= 1
        for call in transport.calls:
            assert "chat/completions" in call["path"]
            assert call["raw"] is not None and call["dict_body"] is None
            assert call["headers"]["authorization"] == "Bearer k"
            assert call["headers"]["content-length"] == str(len(call["raw"]))
        # the live question still verbatim
        assert out["messages"][-1]["content"] == "Apply the fix to nginx.conf"

    def test_non_chat_path_is_retargeted_for_digest_calls(self):
        transport = _Transport([_FakeResponse()])
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 8192), \
             patch.object(cwd, "load_recovery_config", AsyncMock(return_value=_cfg())), \
             patch("llm_gateway.proxy_helpers.try_backend_with_fallback", transport):
            _run(cwd.compress_oversized_body(**_kwargs(body=_body(), path="api/chat")))
        assert all(c["path"] == "v1/chat/completions" for c in transport.calls)

    def test_helper_model_resolves_its_own_backend_and_key(self):
        body = _body()
        helper_backend = _backend("ollama-helper")
        transport = _Transport([_FakeResponse()])
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 8192), \
             patch.object(cwd, "load_recovery_config",
                          AsyncMock(return_value=_cfg(helper_model="tiny"))), \
             patch("llm_gateway.proxy_helpers.get_target_backend",
                   AsyncMock(return_value=helper_backend)) as get_bt, \
             patch("llm_gateway.proxy_helpers.build_backend_auth_headers",
                   AsyncMock(return_value={"authorization": "Bearer helper"})) as build_h, \
             patch("llm_gateway.proxy_helpers.try_backend_with_fallback", transport):
            out, resp, headers = _run(cwd.compress_oversized_body(**_kwargs(body=body)))

        assert resp is None and headers[RECOVERY_HEADER] == "split"
        get_bt.assert_awaited()
        build_h.assert_awaited()
        assert transport.calls[0]["headers"]["authorization"] == "Bearer helper"

    def test_unusable_helper_yields_explanatory_413(self):
        from fastapi import HTTPException
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 8192), \
             patch.object(cwd, "load_recovery_config",
                          AsyncMock(return_value=_cfg(helper_model="ghost"))), \
             patch("llm_gateway.proxy_helpers.get_target_backend",
                   AsyncMock(side_effect=HTTPException(status_code=503,
                                                       detail="No LLM backend configured"))):
            out, resp, _h = _run(cwd.compress_oversized_body(**_kwargs(body=_body())))
        assert out is None and resp.status_code == 413
        text = json.dumps(json.loads(bytes(resp.body).decode() if isinstance(resp.body, (bytes, bytearray))
                                     else b"".join(resp.body)))
        assert "ghost" in text and "No LLM backend configured" in text

    def test_digest_failure_yields_explanatory_413(self):
        transport = _Transport([_FakeResponse(status_code=429,
                                             payload={"error": {"message": "helper busy"}})])
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 8192), \
             patch.object(cwd, "load_recovery_config", AsyncMock(return_value=_cfg())), \
             patch("llm_gateway.proxy_helpers.try_backend_with_fallback", transport):
            out, resp, headers = _run(cwd.compress_oversized_body(**_kwargs(body=_body())))
        assert out is None and resp.status_code == 413
        assert headers[RECOVERY_HEADER] == "skipped"
        text = json.dumps(json.loads(bytes(resp.body).decode() if isinstance(resp.body, (bytes, bytearray))
                                     else b"".join(resp.body)))
        assert "429" in text
        assert transport.last_client.closed

    def test_non_dict_digest_response_is_tolerated(self):
        transport = _Transport([_FakeResponse(payload={"not": "openai"})])
        with patch.object(cwd.config, "MAX_REQUEST_BYTES", 8192), \
             patch.object(cwd, "load_recovery_config", AsyncMock(return_value=_cfg())), \
             patch("llm_gateway.proxy_helpers.try_backend_with_fallback", transport):
            out, resp, _h = _run(cwd.compress_oversized_body(**_kwargs(body=_body())))
        # no usable notes -> honest failure rather than a garbage summary
        assert out is None and resp.status_code == 413


class TestRetryWithCompressedBody:
    def _retry(self, r, transport, cfg=None, body=None, max_bytes=None):
        body = body if body is not None else _body()
        ctx = [patch.object(cwd, "load_recovery_config",
                            AsyncMock(return_value=cfg if cfg is not None else _cfg())),
               patch("llm_gateway.proxy_helpers.try_backend_with_fallback", transport)]
        for c in ctx:
            c.start()
        try:
            return _run(cwd.retry_with_compressed_body(
                client=_FakeClient(), r=r, body=body, path="v1/chat/completions",
                model="big", backend=_backend(), headers={"authorization": "Bearer k"},
                session=MagicMock(), owner_id="owner-1", request=MagicMock(),
                config_service=MagicMock()))
        finally:
            for c in ctx:
                c.stop()

    def test_unrelated_status_is_never_touched(self):
        for status in (401, 404, 429, 500):
            r = _FakeResponse(status_code=status,
                              text='{"error":{"message":"context length exceeded"}}')
            assert self._retry(r, _Transport([])) is None, status

    def test_unrelated_400_body_is_streamed_unchanged(self):
        text = '{"error":{"message":"bad temperature"}}'
        r = _FakeResponse(status_code=400, text=text)
        transport = _Transport([])
        out = self._retry(r, transport)
        # the envelope had to be read to classify it, and what goes back to the
        # client must be byte-identical -- and still iterable
        assert out is not None and out.recovered is False
        assert out.response.status_code == 400
        streamed = _run(_collect(out.response))
        assert streamed == text.encode()
        assert transport.calls == []

    def test_non_dict_body_is_left_alone(self):
        r = _FakeResponse(status_code=413, text="413")
        out = self._retry(r, _Transport([]), body={"prompt": "x"})
        assert out is None

    def test_oversized_upstream_error_retries_once_compressed(self):
        rejected = _FakeResponse(
            status_code=400,
            text='{"error":{"message":"This model\'s maximum context length is 8192 tokens; '
                 'please reduce the length of the messages"}}')
        retry_resp = _FakeResponse(status_code=200)
        transport = _Transport(retry_response=retry_resp)
        out = self._retry(rejected, transport)

        assert out is not None and out.recovered is True
        assert out.response is retry_resp and out.headers[RECOVERY_HEADER] == "split"
        assert not retry_resp.closed
        assert transport.calls and all("chat/completions" in c["path"] for c in transport.calls)
        # last outbound call is the retry of the ORIGINAL path, in budget
        retry_call = transport.calls[-1]
        assert body_size(json.loads(retry_call["raw"])) <= 8192
        assert retry_call["path"] == "v1/chat/completions"
        assert json.loads(retry_call["raw"])["messages"][-1]["content"] == \
            "Apply the fix to nginx.conf"
        # the client's params survive compression untouched
        assert json.loads(retry_call["raw"])["model"] == "big"

    def test_recovery_disabled_does_not_retry(self):
        rejected = _FakeResponse(status_code=413, text="413 Request Entity Too Large")
        out = self._retry(rejected, _Transport([]), cfg=_cfg(enabled=False))
        assert out is None and not rejected.closed

    def test_retry_transport_failure_keeps_original_error(self):
        rejected = _FakeResponse(status_code=413, text="413 Request Entity Too Large")
        transport = _Transport(retry_response=ConnectionError("upstream gone"))
        out = self._retry(rejected, transport)
        assert out is None  # router streams the response it already had


class TestErrorEnvelope:
    def test_error_response_is_json_and_not_wrapped_in_detail(self):
        from llm_gateway.services.context_recovery import RecoveryConfig
        resp = cwd.error_response(1024, 2048, RecoveryConfig(), reason="just because")
        assert resp.status_code == 413
        payload = json.loads(bytes(resp.body).decode())
        assert "detail" not in payload
        assert payload["error"]["message"].endswith("just because") or \
            "just because" in payload["error"]["message"]
        assert resp.headers["x-gateway-request-limit-bytes"] == "1024"

    def test_describe_is_safe_on_none(self):
        assert cwd.describe(None) == {}


class TestProbeErrorRealHttpx:
    """``_probe_error`` runs on real upstream responses; a fake cannot prove the
    one property that matters: the caller must still be able to stream the body."""

    def _client(self, status, body):
        async def handler(request):
            return httpx.Response(status, headers={"content-type": "application/json",
                                                   "x-upstream": "vllm"},
                                  content=body)
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def test_rebuilt_response_is_still_iterable(self):
        body = b'{"error":{"message":"maximum context length exceeded"}}'

        async def scenario():
            async with self._client(400, body) as client:
                req = client.build_request("POST", "http://up/v1/chat/completions")
                r = await client.send(req, stream=True)
                probe, rebuilt = await cwd._probe_error(r)
                assert probe == body.decode()
                assert r.is_stream_consumed  # the original is spent...
                chunks = [c async for c in rebuilt.aiter_raw()]
                await rebuilt.aclose()
                return b"".join(chunks), rebuilt

        content, rebuilt = _run(scenario())
        assert content == body                      # byte-identical
        assert rebuilt.status_code == 400
        assert rebuilt.headers["x-upstream"] == "vllm"
        assert rebuilt.headers["content-type"] == "application/json"

    def test_empty_error_body_still_streams(self):
        async def scenario():
            async with self._client(413, b"") as client:
                req = client.build_request("POST", "http://up/v1/chat/completions")
                r = await client.send(req, stream=True)
                probe, rebuilt = await cwd._probe_error(r)
                chunks = [c async for c in rebuilt.aiter_raw()]
                await rebuilt.aclose()
                return probe, b"".join(chunks)

        assert _run(scenario()) == ("", b"")

    def test_response_without_request_does_not_raise(self):
        """``Response.request`` raises RuntimeError when unset, so probing a
        response that never went through a transport must not crash."""
        payload = b'{"error":{"message":"too large"}}'

        async def scenario():
            r = httpx.Response(413, headers={"content-type": "application/json"},
                               stream=cwd._BufferedStream(payload))
            probe, rebuilt = await cwd._probe_error(r)
            body = b"".join([c async for c in rebuilt.aiter_raw()])
            await rebuilt.aclose()
            return probe, body, rebuilt.status_code

        assert _run(scenario()) == (payload.decode(), payload, 413)
