"""Upstream error detail: the provider's message reaches the log and the step error."""
import gzip
import logging
from unittest.mock import MagicMock, patch

import pytest

from llm_gateway.observability.insights import classify_error
from llm_gateway.services.error_sanitizer import (
    STEP_ERROR_MAX,
    UPSTREAM_MESSAGE_MAX,
    extract_upstream_message,
    format_step_error,
    log_upstream_error,
    sanitize_upstream_message,
    upstream_http_exception,
)
from llm_gateway.telemetry.streaming import stream_with_telemetry

CONTEXT_MSG = ("This model's maximum context length is 32768 tokens. However, you requested "
               "40000 tokens (39000 in the messages, 1000 in the completion).")


class _ChunkedResponse:
    def __init__(self, chunks, content_type, status_code=400):
        self._chunks = chunks
        self.headers = {"content-type": content_type}
        self.status_code = status_code

    async def aiter_raw(self):
        for c in self._chunks:
            yield c


# --------------------------------------------------------------------------- #
# extraction
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("body, expected", [
    # vLLM / OpenAI-compatible
    ('{"object":"error","message":"%s","type":"BadRequestError","code":400}' % CONTEXT_MSG, CONTEXT_MSG),
    # OpenAI error object
    ('{"error":{"message":"%s","type":"invalid_request_error"}}' % CONTEXT_MSG, CONTEXT_MSG),
    # Anthropic error object
    ('{"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long"}}',
     "prompt is too long"),
    # FastAPI detail string
    ('{"detail":"Model not found"}', "Model not found"),
    # FastAPI validation list
    ('{"detail":[{"msg":"field required","loc":["body","model"]}]}', "field required"),
    # Ollama style
    ('{"error":"model requires more system memory"}', "model requires more system memory"),
    # plain text
    ("upstream is overloaded, try later", "upstream is overloaded, try later"),
    # HTML error page: visible text only
    ("<html><body><h1>502 Bad Gateway</h1></body></html>", "502 Bad Gateway"),
])
def test_extracts_message_from_body_shapes(body, expected):
    assert extract_upstream_message(body) == expected


def test_accepts_bytes_and_parsed_dict():
    raw = ('{"error":{"message":"bad input"}}').encode()
    assert extract_upstream_message(raw) == "bad input"
    assert extract_upstream_message({"error": {"message": "bad input"}}) == "bad input"


def test_no_message_when_body_unreadable():
    assert extract_upstream_message(b"") is None
    assert extract_upstream_message(None) is None
    # truncated JSON must not leak a half-parsed body into the step
    assert extract_upstream_message(b'{"error":{"message":"maximum cont') is None
    # gzip is not decoded here: keep the class-only behaviour
    assert extract_upstream_message(gzip.compress(b'{"error":{"message":"x"}}')) is None
    assert extract_upstream_message('{"error":{"code":400}}') is None


# --------------------------------------------------------------------------- #
# sanitisation
# --------------------------------------------------------------------------- #
def test_strips_credentials_keys_emails_and_internal_hosts():
    msg = ("Auth failed for https://svc-user:hunter2@api.internal.example/v1 "
           "key sk-proj-ABCDEFGHIJKLMNOP1234 bearer abcdefghijklmnop "
           "contact ops@example.com at 10.0.4.7 via http://192.168.1.5:8000/x\n\n  done")
    out = sanitize_upstream_message(msg)
    assert "hunter2" not in out and "svc-user" not in out
    assert "sk-proj-ABCDEFGHIJKLMNOP1234" not in out
    assert "ops@example.com" not in out
    assert "10.0.4.7" not in out and "192.168.1.5" not in out
    assert "[REDACTED_EMAIL]" in out
    assert "\n" not in out and "  " not in out
    assert out.endswith("done")


def test_message_is_capped_at_512_chars():
    out = sanitize_upstream_message("x" * 2000)
    assert len(out) == UPSTREAM_MESSAGE_MAX == 512


def test_whitespace_only_message_is_no_message():
    assert sanitize_upstream_message("   \n\t ") is None
    assert extract_upstream_message('{"error":{"message":"   "}}') is None


# --------------------------------------------------------------------------- #
# step error format
# --------------------------------------------------------------------------- #
def test_step_error_keeps_class_prefix():
    assert format_step_error("bad_request", CONTEXT_MSG) == f"bad_request: {CONTEXT_MSG}"[:STEP_ERROR_MAX]
    assert format_step_error("bad_request", None) == "bad_request"
    assert format_step_error(None, "x") is None


def test_step_error_fits_agent_step_column():
    out = format_step_error("upstream_failure", "y" * 900)
    assert len(out) == STEP_ERROR_MAX
    assert out.startswith("upstream_failure: y") and out.endswith("…")


def test_insights_bucket_uses_class_prefix_not_message_digits():
    # "1500" would hit the 5xx needle if the message were searched first
    assert classify_error("bad_request: maximum context length is 1500 tokens") == "bad_request"
    assert classify_error("upstream_rate_limit: slow down") == "rate_limit"
    assert classify_error("upstream_failure") == "upstream_5xx"
    assert classify_error("timeout while reading") == "timeout"


# --------------------------------------------------------------------------- #
# HTTPException carrier and logging
# --------------------------------------------------------------------------- #
def test_upstream_http_exception_keeps_raw_detail_and_message():
    body = ('{"error":{"message":"%s"}}' % CONTEXT_MSG).encode()
    exc = upstream_http_exception(400, body)
    assert exc.status_code == 400
    assert exc.detail == body.decode()  # client-facing detail unchanged
    assert exc.upstream_message == CONTEXT_MSG


def test_log_upstream_error_warns_once_with_server_model_status(caplog):
    with caplog.at_level(logging.WARNING, logger="llm_gateway.services.error_sanitizer"):
        log_upstream_error("160", "qwen3.8-flash-next", 400, CONTEXT_MSG)
        log_upstream_error("160", "qwen3.8-flash-next", 400, None)
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert msgs == [f"Upstream '160' answered 400 for 'qwen3.8-flash-next': {CONTEXT_MSG}"]


# --------------------------------------------------------------------------- #
# streaming telemetry integration
# --------------------------------------------------------------------------- #
async def _run_stream(chunks, content_type="application/json", status=400, **kw):
    span = MagicMock()
    span.is_recording.return_value = True
    resp = _ChunkedResponse(chunks, content_type, status_code=status)
    with patch("llm_gateway.telemetry.streaming.track_done") as track:
        async for _ in stream_with_telemetry(
            resp, 0, "http://vllm", "qwen3.8-flash-next", "/v1/chat/completions",
            "anshu", span, tracker=MagicMock(), server_name="160", **kw
        ):
            pass
    return track.call_args.kwargs


async def test_streaming_error_step_carries_class_and_message(caplog):
    body = ('{"object":"error","message":"%s","code":400}' % CONTEXT_MSG).encode()
    with caplog.at_level(logging.WARNING):
        kwargs = await _run_stream([body[:40], body[40:]])
    assert kwargs["status_code"] == 400
    assert kwargs["error_type"] == f"bad_request: {CONTEXT_MSG}"[:STEP_ERROR_MAX]
    warnings = [r.getMessage() for r in caplog.records if "answered 400" in r.getMessage()]
    assert warnings == [f"Upstream '160' answered 400 for 'qwen3.8-flash-next': {CONTEXT_MSG}"]


async def test_streaming_error_without_readable_body_keeps_old_class():
    kwargs = await _run_stream([b'{"error": {"message": "max'])
    assert kwargs["error_type"] == "bad_request"


async def test_streaming_5xx_keeps_upstream_failure_prefix():
    kwargs = await _run_stream([b'{"error":{"message":"engine died"}}'], status=500)
    assert kwargs["error_type"] == "upstream_failure: engine died"


async def test_streaming_success_has_no_error_type():
    kwargs = await _run_stream([b'{"id":"x","choices":[]}'], status=200)
    assert kwargs["success"] is True
    assert kwargs["error_type"] is None
