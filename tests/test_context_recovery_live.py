"""Socket-level tests for 413 context recovery.

``tests/test_context_recovery_dispatch.py`` stubs the transport, which is the
right call for logic -- but it means nothing in the suite ever opens a real
connection to a real HTTP server. These two tests do: recovery runs over
loopback HTTP through the gateway's own dispatcher (``try_backend_with_fallback``
with its real client pool, serialisation and stream handling), against a stub
model server that behaves like vLLM:
it digests prompts and rejects an over-long request the way the real engine does.

That distinction matters because the dispatcher returns a *streaming* response.
A fake that hands back an already-parsed dict cannot catch a bug like reading a
stream twice; only a real response can.
"""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from llm_gateway.config import MAX_REQUEST_BYTES
from llm_gateway.services import context_recovery as cr
from llm_gateway.services import context_recovery_dispatch as cwd
from llm_gateway.services.body_budget import body_size

# ---------------------------------------------------------------------------
# stub model server
# ---------------------------------------------------------------------------

NOTES = "notes: gateway limits are nginx >= hard >= soft, recovery is opt-in and lossy."

# The gateway budget and the engine budget are deliberately the same number: a
# payload that the gateway considers oversized must also be one the stub engine
# refuses, and a recovered payload must fit both.
BUDGET = 60_000
PIECE_BYTES = 35_000


class _Handler(BaseHTTPRequestHandler):
    """Answers digest calls, and refuses an oversized request like vLLM does."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # pragma: no cover - silence the test output
        pass

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        raw = self.rfile.read(int(self.headers.get("content-length", 0)))
        self.server.received.append((self.path, len(raw), raw))
        try:
            payload = json.loads(raw)
        except ValueError:
            return self._json(400, {"error": {"message": "body is not JSON"}})

        content = " ".join(str(m.get("content", "")) for m in payload.get("messages", []))
        if cr.DIGEST_SYSTEM in content:                      # a digest call
            self.server.digests.append(len(raw))
            if payload.get("temperature") != 0.1:            # proof we ask politely
                return self._json(400, {"error": {"message": "digest temperature not 0.1"}})
            return self._json(200, {"choices": [{"message": {"role": "assistant",
                                                             "content": NOTES}}]})

        if len(raw) > self.server.max_bytes:                 # the engine's own limit
            return self._json(400, {"error": {
                "message": ("This model's maximum context length is 4096 tokens. "
                            "Please reduce the length of the input messages.")}})

        self.server.served.append(len(raw))
        answer = "FINAL " + " ".join(str(m.get("content", ""))[-20:]
                                     for m in payload.get("messages", [])[-1:])
        return self._json(200, {"id": "cmpl-1", "choices": [{"message": {
            "role": "assistant", "content": answer}}]})


@pytest.fixture
def stub_server(monkeypatch):
    """Real HTTP server on a free loopback port with a generous raw-byte budget."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.received, srv.digests, srv.served = [], [], []
    srv.max_bytes = BUDGET
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    # Make the gateway itself consider ~100 KB oversized so recovery triggers.
    monkeypatch.setattr(cwd.config, "MAX_REQUEST_BYTES", BUDGET, raising=False)
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


class _Backend:
    """Just enough of LLMBackend for ``try_backend_with_fallback``."""

    def __init__(self, base_url: str):
        self.name = "stub-vllm"
        self.base_url = base_url
        self.fallback_urls = []
        self.backend_type = "vllm"
        self.api_key = None
        self.translation_mode = "none"
        self.normalize_thinking = False


def _service(*, enabled="true", helper=""):
    values = {"CONTEXT_RECOVERY_ENABLED": enabled,
              "CONTEXT_RECOVERY_MODEL": helper,
              "CONTEXT_RECOVERY_MAX_CHUNKS": "12",
              "CONTEXT_RECOVERY_SUMMARY_TOKENS": "128"}

    async def get_setting(session, key, default=""):
        return values.get(key, default)

    return type("Svc", (), {"get_setting": staticmethod(get_setting)})()


def _messages(turns=26, words=900):
    msgs = [{"role": "system", "content": "You are a coding agent. Use the tools."}]
    for i in range(turns):
        filler = " ".join(f"file{i}_{j}.py" for j in range(words // 3))
        msgs.append({"role": "user" if i % 2 == 0 else "assistant",
                     "content": f"turn {i} {filler}"})
    msgs.append({"role": "user", "content": "Apply the fix to nginx.conf and report."})
    return msgs


async def _real_load(config_service, session, request_bytes, piece_bytes):
    """Same reading order as the production loader, with a test piece budget."""
    async def _str(key, default=""):
        return (await config_service.get_setting(session, key, default) or default).strip()

    cfg = cr.RecoveryConfig()
    cfg.enabled = (await _str("CONTEXT_RECOVERY_ENABLED", "false")).lower() == "true"
    cfg.helper_model = await _str("CONTEXT_RECOVERY_MODEL", "")
    cfg.max_chunks = int(await _str("CONTEXT_RECOVERY_MAX_CHUNKS", "12"))
    cfg.summary_tokens = int(await _str("CONTEXT_RECOVERY_SUMMARY_TOKENS", "128"))
    cfg.piece_bytes = piece_bytes
    return cfg


# ---------------------------------------------------------------------------


async def test_pre_flight_recovery_travels_over_a_real_socket(stub_server, monkeypatch):
    """Compression is decided and executed against a live HTTP upstream.

    Guards the pieces a fake transport cannot: real serialisation and byte size,
    real streamed digest responses, and a reduced payload that a real server
    actually accepts.
    """
    assert MAX_REQUEST_BYTES >= 32 * 1024
    body = {"model": "stub-model", "messages": _messages(), "stream": True}
    original = body_size(body, raw=None)
    backend = _Backend(f"http://127.0.0.1:{stub_server.server_address[1]}/v1")

    _patch_loader(monkeypatch, PIECE_BYTES)

    reduced, response, headers = await cwd.compress_oversized_body(
        request=None, body=body, path="v1/chat/completions", model="stub-model",
        backend=backend, headers={"authorization": "Bearer upstream-key"},
        session=None, owner_id="owner-1", config_service=_service())

    assert response is None, f"recovery should have produced a body, got {response}"
    assert headers["X-Gateway-Context-Recovery"] == "split"
    assert int(headers["X-Gateway-Context-Digests"]) >= 2, "expected map-reduce, not one shot"
    assert body_size(reduced, raw=None) <= stub_server.max_bytes
    assert reduced["stream"] is True, "the client's stream flag must survive"
    assert reduced["messages"][-1]["content"] == body["messages"][-1]["content"], \
        "the live question must be forwarded verbatim"

    # Each digest really crossed the socket, aimed at the chat endpoint, and no
    # digest call leaked the live question (only the final piece keeps it).
    assert len(stub_server.digests) == int(headers["X-Gateway-Context-Digests"])
    assert all(p.endswith("v1/chat/completions") for p, _n, _r in stub_server.received)
    assert all(b"Apply the fix to nginx.conf" not in raw
               for _p, _n, raw in stub_server.received)

    # And the reduced payload is one the *stub engine* accepts: forward it
    # through the same real path and get a real 200 back.
    r, used_url, client = await _post(backend, reduced)
    try:
        assert r.status_code == 200, (await r.text)[:300]
        data = json.loads(await r.aread())
        assert data["choices"][0]["message"]["content"].startswith("FINAL")
    finally:
        await r.aclose()
        if client is not None:
            await client.aclose()
    assert used_url == backend.base_url
    assert original > stub_server.max_bytes


async def test_upstream_rejection_then_real_compressed_retry(stub_server, monkeypatch):
    """The post-dispatch hook: real 400 from the engine, real retry, real answer.

    This is the user's actual failure mode -- the gateway is fine but the engine
    refuses the context -- exercised over a socket end to end.
    """
    body = {"model": "stub-model", "messages": _messages(), "stream": True}
    original = body_size(body, raw=None)
    assert original > stub_server.max_bytes, "test setup: payload must be over the engine limit"

    backend = _Backend(f"http://127.0.0.1:{stub_server.server_address[1]}/v1")
    content = cwd._serialize(body)
    headers = {"authorization": "Bearer upstream-key", "content-type": "application/json"}

    first, used_url, client = await _post(backend, body, content)
    try:
        assert first.status_code == 400
        probe = (await first.aread()).decode()
        assert "maximum context length" in probe
    finally:
        await first.aclose()
        if client is not None:
            await client.aclose()

    # A different engine limit would be normal; prove the hook only acts on the
    # statuses that can mean "too big" by using the real detector on that body.
    assert cr.upstream_says_oversized(400, probe)

    _patch_loader(monkeypatch, PIECE_BYTES)

    # Re-send with a streaming error response, exactly as the dispatcher hands
    # it to the router.
    stream_err, used_url, client = await _post(backend, body, content, stream=True)
    try:
        retry = await cwd.retry_with_compressed_body(
            client=client, r=stream_err, used_url=used_url, body=body,
            path="v1/chat/completions", model="stub-model", backend=backend,
            headers=headers, session=None, owner_id="owner-1", request=None,
            config_service=_service())
    except BaseException:
        await stream_err.aclose()
        raise

    assert retry is not None and retry.recovered is True
    assert retry.headers["X-Gateway-Context-Recovery"] == "split"
    assert retry.headers["X-Gateway-Context-Lossy"] in ("true", "false")
    assert stub_server.digests, "recovery must have digested over the wire"

    # The retry response arrived as a stream but not yet read -- that's what the
    # router needs to hand the client.
    assert not retry.response.is_stream_consumed
    payload = json.loads(await _read(retry.response))
    assert payload["choices"][0]["message"]["content"].startswith("FINAL")
    assert retry.response.status_code == 200
    # The transport pools its clients, so it hands back None and the router
    # only ever closes the response.
    assert retry.client is None
    await retry.response.aclose()

    # What the engine accepted fits its limit and is far smaller than the
    # request it refused: that is the whole point of recovery.
    assert stub_server.served, "the compressed retry must reach the engine"
    assert max(stub_server.served) <= stub_server.max_bytes
    assert min(stub_server.served) < original


def _patch_loader(monkeypatch, piece_bytes: int):
    """Use the production loader, but with a budget small enough that one
    request needs several digest pieces (and fits the stub engine's limit)."""
    async def load(config_service, session, request_bytes, limit_bytes):
        return await _real_load(config_service, session, request_bytes, piece_bytes)
    # cwd imported the name, so patch the module the caller actually uses.
    monkeypatch.setattr(cwd, "load_recovery_config", load)


# ---------------------------------------------------------------------------
# small helpers so each test cleans up its own stream/client
# ---------------------------------------------------------------------------

async def _post(backend, body, content=None, stream=True):
    from llm_gateway.proxy_helpers import try_backend_with_fallback

    content = cwd._serialize(body) if content is None else content
    return await try_backend_with_fallback(
        backend, "v1/chat/completions", "POST",
        cwd._forward_headers({"authorization": "Bearer upstream-key"}, content),
        None, content, timeout=30.0, enable_retry=False)


async def _read(response):
    return b"".join([c async for c in response.aiter_raw()])
