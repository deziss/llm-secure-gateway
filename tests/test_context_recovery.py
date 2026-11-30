"""Tests for the 413 context-recovery pipeline.

The transport is always stubbed with a fake ``send`` / fake settings so these
run without a database or an upstream.
"""
import asyncio
import json

import pytest

from llm_gateway.services import context_recovery as cr
from llm_gateway.services.body_budget import body_size
from llm_gateway.services.context_recovery import (
    ContextRecoverer,
    RecoveryConfig,
    RecoveryOutcome,
    build_messages_too_large_error,
    upstream_says_oversized,
)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _cfg(**kw):
    defaults = dict(enabled=True, helper_model="", max_chunks=12, summary_tokens=256,
                    piece_bytes=8192)
    defaults.update(kw)
    return RecoveryConfig(**defaults)


def _big_body(n=20, size=2000):
    messages = [{"role": "system", "content": "You are an agent. Output JSON only."}]
    for i in range(n):
        messages.append({"role": "user" if i % 2 == 0 else "assistant",
                         "content": f"step {i}: " + ("detail " * (size // 7))})
    messages.append({"role": "user", "content": "Now fix the nginx limit."})
    return {"model": "big-model", "messages": messages, "temperature": 0.2}


class _FakeSend:
    """Records digest payloads; returns canned notes."""

    def __init__(self, note="NOTES: keep /etc/nginx/nginx.conf at 20m", status=200):
        self.note = note
        self.status = status
        self.payloads = []

    async def __call__(self, payload):
        self.payloads.append(payload)
        if self.status >= 400:
            return self.status, {"error": {"message": "helper overloaded"}}
        return 200, {"choices": [{"message": {"content": self.note}}]}

    @property
    def digest_count(self):
        return len(self.payloads)


class TestUpstreamSaysOversized:
    @pytest.mark.parametrize("status,text", [
        (413, "anything at all"),
        (400, "This model's maximum context length is 8192 tokens. "
              "Please reduce the length of the messages. (vLLM)"),
        (400, "This model's maximum context length is 32768 tokens. However, your "
              "request has 45000 tokens"),
        (400, "prompt is too long: 210000 tokens > 200000 maximum"),
        (400, "input token count exceeds the context window"),
        (422, "Request Entity Too Large"),
    ])
    def test_recognises_real_oversize_errors(self, status, text):
        assert upstream_says_oversized(status, text) is True

    @pytest.mark.parametrize("status,text", [
        (400, "Model field is required"),
        (400, "temperature must be between 0 and 2"),
        (401, "maximum context length is 8192"),   # auth error is not a size error
        (404, "model 'llama3' not found"),
        (429, "Too Many Requests"),
        (500, "server crashed"),
        (400, ""),
    ])
    def test_does_not_misread_other_errors(self, status, text):
        assert upstream_says_oversized(status, text) is False


class TestTextExtraction:
    @pytest.mark.parametrize("data,expected", [
        ({"choices": [{"message": {"content": "hi"}}]}, "hi"),
        ({"choices": [{"message": {"content": [{"type": "text", "text": "part"}]}}]}, "part"),
        ({"choices": [{"text": "legacy"}]}, "legacy"),
        ({"response": "ollama answer"}, "ollama answer"),
        ({"content": [{"type": "text", "text": "anthropic answer"}]}, "anthropic answer"),
        ({"choices": [{"message": {"content": ""}}]}, ""),
        ({}, ""),
        (None, ""),
        ("not a dict", ""),
    ])
    def test_text_of(self, data, expected):
        assert cr._text_of(data) == expected


class TestRecoverer:
    def test_map_reduce_produces_in_budget_payload_with_live_question(self):
        body = _big_body()
        original = body_size(body)
        send = _FakeSend()
        outcome = RecoveryOutcome(attempted=True, original_bytes=original)

        reduced = _run(ContextRecoverer(_cfg(), send).recover(body, "big-model", outcome))

        assert reduced is not None and outcome.succeeded
        assert outcome.digests >= 2
        assert body_size(reduced) < original
        # the live ask is untouched, not summarised
        assert reduced["messages"][-1]["content"] == "Now fix the nginx limit."
        # the notes are in, above the live turn
        assert "keep /etc/nginx/nginx.conf at 20m" in reduced["messages"][-2]["content"]
        # client parameters survive compression
        assert reduced["temperature"] == 0.2 and reduced["model"] == "big-model"

    def test_digest_calls_carry_client_instructions_and_no_tools(self):
        body = _big_body()
        body["tools"] = [{"type": "function", "function": {"name": "shell"}}]
        body["stream"] = True
        send = _FakeSend()
        _run(ContextRecoverer(_cfg(), send).recover(body, "m", RecoveryOutcome(attempted=True)))

        assert send.digest_count >= 1
        for payload in send.payloads:
            assert payload["messages"][0]["role"] == "system"
            assert "Output JSON only" in payload["messages"][0]["content"]
            assert "tools" not in payload          # schema is noise for a summariser
            assert payload["stream"] is False
            assert payload["temperature"] == 0.1
            assert payload["max_tokens"] == 256
        # digest prompt is the last message, asking for notes not an answer
        assert "context compressor" in send.payloads[-1]["messages"][-1]["content"]

    def test_helper_model_is_used_when_configured(self):
        send = _FakeSend()
        outcome = RecoveryOutcome(attempted=True)
        _run(ContextRecoverer(_cfg(helper_model="small-fast"), send)
             .recover(_big_body(), "big-model", outcome))
        assert all(p["model"] == "small-fast" for p in send.payloads)
        assert outcome.helper_model == "small-fast"

    def test_reduced_payload_respects_client_stream_flag(self):
        body = _big_body()
        body["stream"] = True
        send = _FakeSend()
        reduced = _run(ContextRecoverer(_cfg(), send)
                       .recover(body, "m", RecoveryOutcome(attempted=True)))
        assert reduced["stream"] is True

    def test_notes_are_bounded_so_result_stays_in_budget(self):
        send = _FakeSend(note="verbose note " * 40000)
        outcome = RecoveryOutcome(attempted=True)
        body = _big_body()
        reduced = _run(ContextRecoverer(_cfg(piece_bytes=8192), send)
                       .recover(body, "m", outcome))
        assert reduced is not None
        # one oversized note must not re-inflate the payload past the piece budget
        assert body_size({"messages": reduced["messages"]}) <= 8192 + 4096

    @pytest.mark.parametrize("status,bad", [(200, True), (429, False), (500, False)])
    def test_digest_failure_returns_none_and_explains(self, status, bad):
        send = _FakeSend(status=status if not bad else 200)
        outcome = RecoveryOutcome(attempted=True)
        if bad:
            # digest answers with empty content
            async def empty(payload):
                send.payloads.append(payload)
                return 200, {"choices": [{"message": {"content": ""}}]}
            send = empty
        reduced = _run(ContextRecoverer(_cfg(), send)
                       .recover(_big_body(), "m", outcome))
        assert reduced is None
        assert outcome.succeeded is False
        assert outcome.reason

    def test_transport_exception_is_reported_not_raised(self):
        async def boom(payload):
            raise ConnectionError("upstream down")
        outcome = RecoveryOutcome(attempted=True)
        reduced = _run(ContextRecoverer(_cfg(), boom).recover(_big_body(), "m", outcome))
        assert reduced is None
        assert "ConnectionError" in outcome.reason

    def test_body_without_messages_is_not_recoverable(self):
        outcome = RecoveryOutcome(attempted=True)
        reduced = _run(ContextRecoverer(_cfg(), _FakeSend())
                       .recover({"prompt": "x" * 100_000}, "m", outcome))
        assert reduced is None
        assert "no messages" in outcome.reason

    def test_max_chunks_trimming_is_reported_as_lossy(self):
        send = _FakeSend()
        outcome = RecoveryOutcome(attempted=True)
        reduced = _run(ContextRecoverer(_cfg(max_chunks=2), send)
                       .recover(_big_body(n=60), "m", outcome))
        assert reduced is not None
        assert outcome.lossy is True
        assert send.digest_count == 2
        assert outcome.headers()["X-Gateway-Context-Lossy"] == "true"
        assert outcome.headers()["X-Gateway-Context-Recovery"] == "split"


class TestErrorMessage:
    def test_error_body_explains_limit_and_fix(self):
        body = build_messages_too_large_error(8 * 1024 * 1024, 12 * 1024 * 1024,
                                             RecoveryConfig(enabled=False), reason="")
        err = body["error"]
        assert err["type"] == "request_too_large"
        assert err["code"] == "request_too_large"
        assert "8.00 MB" in err["message"] and "12.00 MB" in err["message"]
        assert "CONTEXT_RECOVERY_ENABLED" in err["message"]
        assert err["recovery_enabled"] is False
        assert err["limit_bytes"] == 8 * 1024 * 1024
        assert err["actual_bytes"] == 12 * 1024 * 1024
        # must be serialisable as-is into a JSONResponse
        json.dumps(body)

    def test_error_body_points_at_helper_when_recovery_armed(self):
        cfg = RecoveryConfig(enabled=True, helper_model="small-fast")
        body = build_messages_too_large_error(1024, 2048, cfg,
                                             reason="digest upstream status 429")
        err = body["error"]
        assert err["code"] == "context_recovery_available"
        assert err["recovery_model"] == "small-fast"
        assert "digest upstream status 429" in err["message"]


class TestOutcomeHeaders:
    def test_headers_absent_when_not_attempted(self):
        assert RecoveryOutcome().headers() == {}

    def test_headers_present_when_attempted(self):
        out = RecoveryOutcome(attempted=True, succeeded=True, digests=3)
        assert out.headers()[cr.RECOVERY_HEADER] == "split"
        assert out.headers()["X-Gateway-Context-Digests"] == "3"
