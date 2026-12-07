"""End-to-end proof that client disconnects cancel upstream work and release resources.

This is the 1.0.0 roadmap's "disconnect-cancellation e2e proof", which was
deferred because no test tied the whole chain together against real ASGI
semantics:

    client hangs up -> uvicorn's ``listen_for_disconnect`` sees http.disconnect
      -> the response task is cancelled (Starlette's spec-2.3 task group)
      -> ``stream_with_telemetry``'s generator is cancelled *inside* its
         ``async for`` and runs its cancellation branch:
             metrics recorded once (success=False, cancelled=True)
             on_complete(cancelled=True) fires EXACTLY ONCE
      -> on_complete's first act releases the spend-authority hold AND the
         rate-limiter concurrency slot
      -> the wrapper's cleanup closes the upstream response, driving
         GeneratorExit into the upstream body generator so upstream bytes
         stop being read.

The ASGI semantics here are subtle and were verified empirically against the
pinned Starlette/uvicorn rather than assumed:

* uvicorn 0.55 negotiates HTTP/1.1 spec version **2.3** and drives
  ``StreamingResponse.__call__`` through the task-group branch, where
  ``listen_for_disconnect`` cancelling the response task is the real path;
* spec **2.4**'s "``send`` raises after disconnect" is a dead end for tests:
  Starlette *abandons* the generator instead of cancelling it, so nothing
  observable about cancellation would hold;
* sends before the disconnect need a full ``http.request`` receive first or
  Starlette waits forever;
* under anyio cancellation the abandoned generator's ``finally`` does not
  resume -- cancellation accounting happens in the ``except`` branch (which is
  exactly what the gateway does) and upstream teardown flows through
  ``aclose()``.

Tests go from the transport (a) down to plain generator teardown (b, c) and
finally through the real proxy handler with a real spend store and real
rate limiter (d).
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import StreamingResponse

import llm_gateway.services.spend_authority as sa
from llm_gateway.telemetry.streaming import stream_with_telemetry


def _sse(text: str) -> bytes:
    chunk = {"choices": [{"delta": {"content": text}}]}
    return f"data: {json.dumps(chunk)}\n\n".encode()


FINAL_CHUNK = _sse("[DONE]")


class _BlockingUpstream:
    """Fake upstream whose body generator *blocks*: one chunk, then park on an
    Event nobody sets. Cancellation (test a) or GeneratorExit (test b/d) is
    the only way out -- a faithful stand-in for "upstream still producing
    while the client has already gone away"."""

    def __init__(self) -> None:
        self._release = asyncio.Event()
        self.cancelled = 0      # CancelledError observed inside the generator
        self.closed = 0         # GeneratorExit observed inside the generator
        self.aclose_calls = 0   # explicit aclose() calls on the response obj
        self._gen = None

    # httpxResponse surface the telemetry wrapper uses
    status_code = 200

    @property
    def headers(self) -> dict:
        return {"content-type": "text/event-stream"}

    def aiter_raw(self):
        # Deliberately NOT an async generator function: aclose() must reach
        # the live generator. An async-gen function hands out a NEW unstarted
        # generator on every call, which silently defeats teardown.
        self._gen = self._iter()
        return self._gen

    async def _iter(self):
        try:
            yield _sse("head")
            await self._release.wait()
            yield FINAL_CHUNK
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        except GeneratorExit:
            self.closed += 1
            raise

    async def aclose(self) -> None:
        self.aclose_calls += 1
        if self._gen is not None:
            # Drives GeneratorExit into the parked generator: this is the
            # "stop reading upstream bytes" teardown.
            await self._gen.aclose()


class _FakeHTTPClient:
    """Stands in for httpx.AsyncClient so the wrapper's cleanup is a no-op."""

    def __init__(self) -> None:
        self.aclose_calls = 0

    async def aclose(self) -> None:
        self.aclose_calls += 1


def _span() -> MagicMock:
    span = MagicMock()
    span.is_recording.return_value = False
    return span


# ---------------------------------------------------------------------------
# (a) Full transport chain: raw ASGI, real StreamingResponse, real task-group
# cancellation, exactly like uvicorn drives it.
# ---------------------------------------------------------------------------
def _scope() -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


class _Recorder:
    """ASGI ``send`` sink. Sends keep succeeding after the disconnect, like
    uvicorn's h11 implementation -- cancellation comes from
    ``listen_for_disconnect``, not from a raising send."""

    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)
        if message["type"] == "http.response.body":
            await asyncio.sleep(0)


async def test_client_disconnect_cancels_upstream_and_fires_on_complete_once():
    upstream = _BlockingUpstream()
    client = _FakeHTTPClient()
    completes: list[dict] = []
    metrics = {"n": 0}

    def on_complete(in_tok, out_tok, chunks, cancelled=False):
        completes.append({"cancelled": cancelled, "out": out_tok})

    def record_metrics(**kwargs):
        metrics["n"] += 1

    recv = {"n": 0}

    async def receive() -> dict:
        recv["n"] += 1
        if recv["n"] == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        # Let the response task get underway and flush the first chunk (the
        # generator is now parked on its Event), ...
        await asyncio.sleep(0.05)
        # ... then the client hangs up.
        return {"type": "http.disconnect"}

    body = stream_with_telemetry(
        upstream, 0.0, "http://upstream.test", "gpt-test",
        "/v1/chat/completions", "disconnect-tester", _span(),
        client=client,
        on_complete=on_complete,
    )
    resp = StreamingResponse(body, media_type="text/event-stream")

    sender = _Recorder()
    with patch("llm_gateway.telemetry.streaming.record_request_metrics",
               side_effect=record_metrics):
        # Under spec 2.3 the CancelledError unwinds through Starlette's
        # collapsing task group into anyio's cancel-scope handling, so the
        # await completes normally once teardown is done.
        await resp(_scope(), receive, sender)

    # 1. The client got a 200 and the pre-disconnect chunk.
    types = [m["type"] for m in sender.messages]
    assert types[0] == "http.response.start"
    assert "http.response.body" in types

    # 2. The generator parked on upstream bytes was actually cancelled.
    assert upstream.cancelled == 1, (
        "disconnect must cancel the upstream body generator while it awaits "
        "more upstream bytes"
    )

    # 3. Upstream response and pooled client were closed.
    assert upstream.aclose_calls == 1
    assert client.aclose_calls == 1

    # 4. on_complete fired EXACTLY once, flagged cancelled. Double-firing
    #    would double-release holds and concurrency slots.
    assert len(completes) == 1, f"expected one cancelled completion, got {completes}"
    assert completes[0]["cancelled"] is True

    # 5. The cancelled stream recorded exactly one metrics sample.
    assert metrics["n"] == 1


# ---------------------------------------------------------------------------
# (b) Generator-level teardown (StreamingResponse's own aclose path). Proves
# the wrapper's GeneratorExit handling independent of transport details.
# ---------------------------------------------------------------------------
async def test_generator_aclose_cancels_upstream_and_fires_on_complete_once():
    upstream = _BlockingUpstream()
    completes: list[dict] = []
    metrics_calls = {"n": 0}

    it = stream_with_telemetry(
        upstream, 0.0, "http://upstream.test", "gpt-test",
        "/v1/chat/completions", "disconnect-tester", _span(),
        on_complete=lambda i, o, c, cancelled=False: completes.append(
            {"cancelled": cancelled}),
    ).__aiter__()

    with patch("llm_gateway.telemetry.streaming.record_request_metrics",
               side_effect=lambda **kw: metrics_calls.__setitem__(
                   "n", metrics_calls["n"] + 1)):
        await it.__anext__()   # first chunk flows downstream ...
        await it.aclose()      # ... then the client hangs up

    assert upstream.closed + upstream.cancelled >= 1, (
        "generator teardown must propagate into the upstream body iterator"
    )
    assert upstream.aclose_calls == 1, "upstream response must be closed once"
    assert completes == [{"cancelled": True}]
    assert metrics_calls["n"] == 1


# ---------------------------------------------------------------------------
# (c) Control: a stream that finishes normally also calls on_complete exactly
# once (cancelled=False) -- so (a)'s "exactly once" isn't cancellation skipping.
# ---------------------------------------------------------------------------
async def test_normal_completion_calls_on_complete_once_not_cancelled():
    upstream = _BlockingUpstream()
    upstream._release.set()  # nobody parks: the stream completes
    completes: list[dict] = []

    with patch("llm_gateway.telemetry.streaming.record_request_metrics"):
        async for _ in stream_with_telemetry(
            upstream, 0.0, "http://upstream.test", "gpt-test",
            "/v1/chat/completions", "disconnect-tester", _span(),
            on_complete=lambda i, o, c, cancelled=False: completes.append(
                {"cancelled": cancelled}),
        ):
            pass

    assert completes == [{"cancelled": False}]
    assert upstream.cancelled == 0
    assert upstream.aclose_calls == 1


# ---------------------------------------------------------------------------
# (d) The money path: through the REAL proxy handler with a REAL spend hold in
# the REAL store and a REAL concurrency slot in the REAL limiter. A client
# that hangs up mid-stream must release BOTH.
# ---------------------------------------------------------------------------
async def test_core_disconnected_stream_releases_hold_and_slot():
    from llm_gateway.rate_limit import get_rate_limiter
    from llm_gateway.routers.proxy import _proxy_request_core

    owner = "disconnect-owner"
    concurrency_key = "concurrency:disconnect-test-hash"
    sa.reset_store_for_tests()
    try:
        # A real hold, reserved through the real store, as authorize_request
        # would place it.
        ok, hold = await sa.get_store().reserve(
            {f"owner:{owner}": 0.50}, {f"owner:{owner}": 1.0})
        assert ok and hold is not None
        assert hold.settled is False

        limiter = get_rate_limiter()
        assert await limiter.acquire_concurrency_async(concurrency_key, 5)

        body = {"model": "gpt-test", "stream": True,
                "messages": [{"role": "user", "content": "hi"}]}

        request = MagicMock()
        request.method = "POST"
        request.json = AsyncMock(return_value=body)
        request.body = AsyncMock(return_value=b"")
        request.query_params = {}
        request.headers = {}
        request.client = MagicMock()
        request.client.host = "203.0.113.9"
        request.url = MagicMock(path="/v1/chat/completions")
        request.state = MagicMock(spec=[
            "user", "spend_hold", "concurrency_acquired", "concurrency_key"])
        request.state.user = MagicMock()
        request.state.user.owner_id = owner
        request.state.user.key_hash = "disconnect-test-hash"
        request.state.user.max_concurrency = None
        request.state.spend_hold = hold
        request.state.concurrency_acquired = True
        request.state.concurrency_key = concurrency_key

        # A mock session whose row-lookups come back empty (danger filter...).
        session = AsyncMock()
        row_result = MagicMock()
        row_result.scalars.return_value.first.return_value = None
        row_result.scalar_one_or_none.return_value = None
        session.execute = AsyncMock(return_value=row_result)

        config = AsyncMock()

        async def get_setting(session_, key, default="false"):
            # The hold above was placed manually (what authorize_request
            # would do); keep the money paths out of the handler itself.
            if key in ("ENABLE_BUDGET_ENFORCEMENT", "ENABLE_SPEND_TRACKING"):
                return "false"
            return default

        config.get_setting = AsyncMock(side_effect=get_setting)

        backend = MagicMock()
        backend.name = "test-backend"
        backend.base_url = "http://backend.test"
        backend.backend_type = MagicMock()
        backend.backend_type.value = "openai"
        backend.fallback_urls = []

        upstream = _BlockingUpstream()
        fake_client = _FakeHTTPClient()

        async def fake_fallback(*args, **kwargs):
            return (upstream, "http://backend.test/v1/chat/completions",
                    backend, fake_client)

        with patch("llm_gateway.routers.proxy.apply_rate_limit", AsyncMock()), \
             patch("llm_gateway.routers.proxy.get_target_backend",
                   AsyncMock(return_value=backend)), \
             patch("llm_gateway.routers.proxy.check_owner_permissions",
                   AsyncMock()), \
             patch("llm_gateway.routers.proxy.build_backend_auth_headers",
                   AsyncMock(return_value={})), \
             patch("llm_gateway.routers.proxy.try_with_cross_provider_fallback",
                   AsyncMock(side_effect=fake_fallback)), \
             patch("llm_gateway.routers.proxy.record_routed_url", MagicMock()), \
             patch("llm_gateway.services.prompt_validation_service"
                   ".validate_prompt", AsyncMock(return_value={"ok": True})), \
             patch("llm_gateway.services.context_recovery_dispatch"
                   ".compress_oversized_body",
                   AsyncMock(side_effect=lambda **kw: (kw["body"], None, {}))), \
             patch("llm_gateway.proxy_helpers.output_guardrail_kwargs",
                   AsyncMock(return_value={})), \
             patch("llm_gateway.proxy_helpers.output_pii_kwargs",
                   AsyncMock(return_value={})):

            resp = await _proxy_request_core(
                "chat/completions", request, config, session)

        assert isinstance(resp, StreamingResponse)

        # Consumer receives one chunk, then hangs up -> aclose of the body
        # iterator, which is how Starlette tears down a live stream.
        it = resp.body_iterator.__aiter__()
        await it.__anext__()
        await it.aclose()

        # The spend-authority hold was released in full, exactly once.
        assert request.state.spend_hold is None
        assert hold.settled is True
        assert not sa.get_store()._holds, "hold must be gone from the store"
        assert await sa.get_store().current_held(f"owner:{owner}") == 0.0

        # The concurrency slot was released, exactly once.
        assert request.state.concurrency_acquired is False
        assert limiter._concurrency.get(concurrency_key, 0) == 0

        # Upstream work actually stopped and was closed.
        assert upstream.closed + upstream.cancelled >= 1
        assert upstream.aclose_calls == 1
        assert fake_client.aclose_calls == 1
    finally:
        sa.reset_store_for_tests()
