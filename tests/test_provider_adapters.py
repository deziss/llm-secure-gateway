"""Native provider adapters (2.7.0): SigV4, eventstream, Converse mapping, Azure, Vertex.

All credentials here are fake: the AWS ones are the published example keys of
the AWS SigV4 test suite, the RSA key is generated per test run.
"""
import asyncio
import datetime as dt
import json
import zlib
from types import SimpleNamespace

import httpx
import pytest

from llm_gateway.providers import converse as cv
from llm_gateway.providers.adapters import (
    AzureOpenAITransport,
    BedrockTransport,
    VertexTransport,
    adapter_kind,
    bedrock_sse,
)
from llm_gateway.providers.eventstream import EventStreamDecoder, EventStreamError, encode_message
from llm_gateway.providers.sigv4 import AwsCredentials, canonical_uri, sign
from llm_gateway.providers.tokens import TokenCache

# ---------------------------------------------------------------------------- SigV4
# AWS Signature Version 4 test suite: example credentials, region us-east-1,
# service "service", X-Amz-Date 20150830T123600Z. Signatures (and canonical request /
# string to sign, checked once by hand) verified against the official files in
# https://github.com/awslabs/aws-c-auth/tree/main/tests/aws-signing-test-suite/v4/<case>/
# (header-signature.txt). That suite has no plain "get-space": the case is
# get-space-normalized / get-space-unnormalized (identical signature).
AWS_EXAMPLE = AwsCredentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
SIGV4_VECTORS = [
    # (name, method, url, expected signature)
    ("get-vanilla", "GET", "https://example.amazonaws.com/",
     "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"),
    ("post-vanilla", "POST", "https://example.amazonaws.com/",
     "5da7c1a2acd57cee7505fc6676e4e544621c30862966e37dddb68e92efbe5d6b"),
    ("get-vanilla-query-order-key-case", "GET", "https://example.amazonaws.com/?Param2=value2&Param1=value1",
     "b97d918cfa904a5beff61c982a1b6f458b799221646efd99d3219ec94cdf2500"),
    ("get-space-normalized", "GET", "https://example.amazonaws.com/example space/",
     "652487583200325589f1fba4c7e578f72c47cb61beeca81406b39ddec1366741"),
    ("get-utf8", "GET", "https://example.amazonaws.com/ሴ",
     "8318018e0b0f223aa2bbf98705b62bb787dc9c0e678f255a891fd03141be5d85"),
]


@pytest.mark.parametrize("name,method,url,expected", SIGV4_VECTORS, ids=[v[0] for v in SIGV4_VECTORS])
def test_sigv4_published_vectors(name, method, url, expected):
    out = sign(method, url, {"Host": "example.amazonaws.com", "X-Amz-Date": "20150830T123600Z"}, b"",
               AWS_EXAMPLE, "us-east-1", "service")
    assert out["Authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request, "
        f"SignedHeaders=host;x-amz-date, Signature={expected}")


def test_sigv4_double_encodes_model_id_path_and_adds_session_token():
    assert canonical_uri("/model/anthropic.claude-v1%3A0/converse") == "/model/anthropic.claude-v1%253A0/converse"
    assert canonical_uri("/model/a%3A0/converse", double_encode=False) == "/model/a%3A0/converse"
    out = sign("POST", "https://bedrock-runtime.us-east-1.amazonaws.com/model/a%3A0/converse",
               {"content-type": "application/json"}, b"{}",
               AwsCredentials("AKIDEXAMPLE", "secret", "session-tok"), "us-east-1", "bedrock",
               now=dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc))
    assert out["x-amz-date"] == "20260102T030405Z"
    assert out["x-amz-security-token"] == "session-tok"
    assert "SignedHeaders=content-type;host;x-amz-date;x-amz-security-token" in out["Authorization"]


# ---------------------------------------------------------------------------- eventstream
def _events(*pairs):
    return b"".join(encode_message({":event-type": et, ":content-type": "application/json",
                                    ":message-type": "event"}, json.dumps(p).encode()) for et, p in pairs)


STREAM = _events(
    ("messageStart", {"role": "assistant"}),
    ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "think"}}}),
    ("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"text": "Hel"}}),
    ("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"text": "lo"}}),
    ("contentBlockStart", {"contentBlockIndex": 2, "start": {"toolUse": {"toolUseId": "tu1", "name": "get_w"}}}),
    ("contentBlockDelta", {"contentBlockIndex": 2, "delta": {"toolUse": {"input": "{\"city\":"}}}),
    ("contentBlockDelta", {"contentBlockIndex": 2, "delta": {"toolUse": {"input": "\"Pune\"}"}}}),
    ("messageStop", {"stopReason": "tool_use"}),
    ("metadata", {"usage": {"inputTokens": 7, "outputTokens": 5, "totalTokens": 12}, "metrics": {"latencyMs": 9}}),
)


def test_eventstream_decodes_when_split_at_every_byte():
    for split in range(1, len(STREAM)):
        dec = EventStreamDecoder()
        msgs = dec.feed(STREAM[:split]) + dec.feed(STREAM[split:])
        assert [m.event_type for m in msgs][0] == "messageStart"
        assert len(msgs) == 9 and dec.pending == 0, split


def test_eventstream_byte_by_byte():
    dec = EventStreamDecoder()
    msgs = []
    for i in range(len(STREAM)):
        msgs += dec.feed(STREAM[i:i + 1])
    assert len(msgs) == 9
    assert json.loads(msgs[2].payload)["delta"]["text"] == "Hel"


def test_eventstream_bad_message_crc_and_bad_prelude():
    frame = bytearray(encode_message({":event-type": "x"}, b"{}"))
    frame[-1] ^= 0xFF
    with pytest.raises(EventStreamError, match="message CRC"):
        EventStreamDecoder().feed(bytes(frame))
    frame = bytearray(encode_message({":event-type": "x"}, b"{}"))
    frame[9] ^= 0xFF
    with pytest.raises(EventStreamError, match="prelude CRC"):
        EventStreamDecoder().feed(bytes(frame))


async def _agen(chunks):
    for c in chunks:
        yield c


async def _collect(raw_chunks, model="m"):
    out = []
    async for b in bedrock_sse(_agen(raw_chunks), cv.ConverseStreamMapper(model)):
        out.append(b)
    return b"".join(out).decode()


def _sse_objects(text):
    return [json.loads(line[6:]) for line in text.split("\n\n") if line.startswith("data: {")]


@pytest.mark.asyncio
async def test_stream_maps_text_reasoning_tool_and_usage():
    text = await _collect([STREAM[i:i + 7] for i in range(0, len(STREAM), 7)])
    objs = _sse_objects(text)
    deltas = [o["choices"][0]["delta"] for o in objs if o["choices"]]
    assert deltas[0] == {"role": "assistant", "content": ""}
    assert {"reasoning_content": "think"} in deltas
    assert "".join(d.get("content", "") for d in deltas) == "Hello"
    tool_start = next(d for d in deltas if "tool_calls" in d and d["tool_calls"][0].get("id"))
    assert tool_start["tool_calls"][0] == {"index": 0, "id": "tu1", "type": "function",
                                           "function": {"name": "get_w", "arguments": ""}}
    args = "".join(d["tool_calls"][0]["function"]["arguments"] for d in deltas if "tool_calls" in d)
    assert json.loads(args) == {"city": "Pune"}
    assert [o["choices"][0]["finish_reason"] for o in objs if o["choices"]][-1] == "tool_calls"
    assert objs[-1]["usage"] == {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12}
    assert text.endswith("data: [DONE]\n\n")


@pytest.mark.asyncio
async def test_stream_exception_event_becomes_error_and_done():
    exc = encode_message({":message-type": "exception", ":exception-type": "throttlingException",
                          ":content-type": "application/json"}, b'{"message":"slow down"}')
    text = await _collect([_events(("messageStart", {"role": "assistant"})) + exc])
    objs = _sse_objects(text)
    assert objs[-1] == {"error": {"message": "slow down", "type": "throttlingException"}}
    assert text.endswith("data: [DONE]\n\n")


@pytest.mark.asyncio
async def test_stream_bad_crc_becomes_error_and_done():
    bad = bytearray(STREAM)
    bad[40] ^= 0x01
    text = await _collect([bytes(bad)])
    assert _sse_objects(text)[-1]["error"]["type"] == "stream_decode_error"
    assert text.endswith("data: [DONE]\n\n")


# ---------------------------------------------------------------------------- Converse golden
OPENAI_REQ = {
    "model": "anthropic.claude-3-5-haiku-20241022-v1:0",
    "max_tokens": 256, "temperature": 0.2, "top_p": 0.9, "stop": "END",
    "reasoning_effort": "low",
    "messages": [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": [{"type": "text", "text": "weather?"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0="}}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "tu1", "type": "function", "function": {"name": "get_w", "arguments": "{\"city\":\"Pune\"}"}}]},
        {"role": "tool", "tool_call_id": "tu1", "content": "{\"temp\":31}"},
        {"role": "tool", "tool_call_id": "tu2", "content": "sunny"},
    ],
    "tools": [{"type": "function", "function": {"name": "get_w", "description": "Weather",
                                                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}],
    "tool_choice": "required",
}

CONVERSE_REQ = {
    "messages": [
        {"role": "user", "content": [{"text": "weather?"},
                                     {"image": {"format": "png", "source": {"bytes": "iVBORw0="}}}]},
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "tu1", "name": "get_w", "input": {"city": "Pune"}}}]},
        {"role": "user", "content": [
            {"toolResult": {"toolUseId": "tu1", "content": [{"json": {"temp": 31}}], "status": "success"}},
            {"toolResult": {"toolUseId": "tu2", "content": [{"text": "sunny"}], "status": "success"}}]},
    ],
    "system": [{"text": "be brief"}],
    "inferenceConfig": {"maxTokens": 256, "temperature": 0.2, "topP": 0.9, "stopSequences": ["END"]},
    "additionalModelRequestFields": {"thinking": {"type": "enabled", "budget_tokens": 1024}},
    "toolConfig": {"tools": [{"toolSpec": {"name": "get_w", "description": "Weather",
                                           "inputSchema": {"json": {"type": "object", "properties": {"city": {"type": "string"}}}}}}],
                   "toolChoice": {"any": {}}},
}

CONVERSE_RESP = {
    "output": {"message": {"role": "assistant", "content": [
        {"reasoningContent": {"reasoningText": {"text": "hmm", "signature": "sig1"}}},
        {"text": "Calling."},
        {"toolUse": {"toolUseId": "tu9", "name": "get_w", "input": {"city": "Goa"}}}]}},
    "stopReason": "tool_use",
    "usage": {"inputTokens": 20, "outputTokens": 8, "totalTokens": 28, "cacheReadInputTokens": 4},
}


def test_golden_openai_to_converse():
    model, body = cv.openai_to_converse(json.loads(json.dumps(OPENAI_REQ)))
    assert model == OPENAI_REQ["model"]
    assert body == CONVERSE_REQ


def test_golden_converse_to_openai():
    out = cv.converse_to_openai(CONVERSE_RESP, "m", created=1)
    assert out["object"] == "chat.completion" and out["created"] == 1 and out["model"] == "m"
    assert out["choices"][0]["finish_reason"] == "tool_calls"
    assert out["choices"][0]["message"] == {
        "role": "assistant", "content": "Calling.", "reasoning_content": "hmm", "reasoning_signature": "sig1",
        "tool_calls": [{"id": "tu9", "type": "function", "function": {"name": "get_w", "arguments": "{\"city\":\"Goa\"}"}}]}
    assert out["usage"] == {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28,
                            "prompt_tokens_details": {"cached_tokens": 4}}


def test_reasoning_history_round_trips_only_with_signature():
    _, body = cv.openai_to_converse({"model": "anthropic.x", "messages": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a", "reasoning_content": "r", "reasoning_signature": "s"},
        {"role": "assistant", "content": "b", "reasoning_content": "unsigned"}]})
    blocks = body["messages"][1]["content"]
    assert blocks[0] == {"reasoningContent": {"reasoningText": {"text": "r", "signature": "s"}}}
    assert {"text": "b"} in blocks and len(blocks) == 3


def test_tool_choice_none_drops_tools_and_effort_only_for_claude():
    _, body = cv.openai_to_converse({"model": "amazon.nova-pro-v1:0", "reasoning_effort": "high",
                                     "tools": OPENAI_REQ["tools"], "tool_choice": "none",
                                     "messages": [{"role": "user", "content": "x"}]})
    assert "toolConfig" not in body and "additionalModelRequestFields" not in body


# ---------------------------------------------------------------------------- Bedrock transport
def _backend(**kw):
    base = dict(name="bed", base_url="https://bedrock-runtime.us-west-2.amazonaws.com", backend_type="bedrock",
                provider_id="bedrock", api_key=None, models=[], provider_config={"aws_access_key_id": "AKIDEXAMPLE"},
                provider_secrets=json.dumps({"aws_secret_access_key": "fake-secret"}))
    base.update(kw)
    return SimpleNamespace(**base)


def _client(transport):
    return httpx.AsyncClient(transport=transport)


@pytest.mark.asyncio
async def test_bedrock_non_stream_signed_with_encoded_model_path():
    seen = {}

    def handler(req: httpx.Request):
        seen["url"] = str(req.url)
        seen["raw_path"] = req.url.raw_path
        seen["auth"] = req.headers.get("authorization")
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=CONVERSE_RESP)

    t = BedrockTransport(_backend(), inner=httpx.MockTransport(handler))
    async with _client(t) as c:
        r = await c.post("https://bedrock-runtime.us-west-2.amazonaws.com/v1/chat/completions",
                         json={"model": "anthropic.claude-v1:0", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Calling."
    assert seen["raw_path"] == b"/model/anthropic.claude-v1%3A0/converse"
    assert seen["auth"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-west-2/bedrock/aws4_request" in seen["auth"]
    assert seen["body"]["messages"] == [{"role": "user", "content": [{"text": "hi"}]}]


@pytest.mark.asyncio
async def test_bedrock_bearer_api_key_and_error_mapping():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(429, json={"message": "Too many requests"},
                              headers={"x-amzn-ErrorType": "ThrottlingException:http://internal"})

    b = _backend(provider_config={"auth_style": "bearer"}, provider_secrets=None, api_key="bedrock-api-key-fake")
    t = BedrockTransport(b, inner=httpx.MockTransport(handler))
    async with _client(t) as c:
        r = await c.post("https://x/v1/chat/completions", json={"model": "m", "messages": []})
    assert seen["auth"] == "Bearer bedrock-api-key-fake"
    assert r.status_code == 429
    assert r.json()["error"] == {"message": "Too many requests", "type": "ThrottlingException", "code": 429}


@pytest.mark.asyncio
async def test_bedrock_embeddings_titan_and_cohere_and_models():
    def handler(req):
        if req.url.host.startswith("bedrock."):
            return httpx.Response(200, json={"modelSummaries": [{"modelId": "amazon.nova-pro-v1:0"}]})
        body = json.loads(req.content)
        if "texts" in body:
            return httpx.Response(200, json={"embeddings": [[0.1], [0.2]]})
        return httpx.Response(200, json={"embedding": [len(body["inputText"])], "inputTextTokenCount": 2})

    t = BedrockTransport(_backend(), inner=httpx.MockTransport(handler))
    async with _client(t) as c:
        titan = (await c.post("https://x/v1/embeddings", json={"model": "amazon.titan-embed-text-v2:0",
                                                               "input": ["ab", "abc"]})).json()
        cohere = (await c.post("https://x/v1/embeddings", json={"model": "cohere.embed-english-v3",
                                                                "input": ["a", "b"]})).json()
        models = await t.list_models()
    assert models == ["amazon.nova-pro-v1:0"]
    assert [d["embedding"] for d in titan["data"]] == [[2], [3]] and titan["usage"]["prompt_tokens"] == 4
    assert [d["embedding"] for d in cohere["data"]] == [[0.1], [0.2]]


@pytest.mark.asyncio
async def test_bedrock_missing_credentials_is_401_not_crash(monkeypatch):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    t = BedrockTransport(_backend(provider_config={}, provider_secrets=None),
                         inner=httpx.MockTransport(lambda r: httpx.Response(500)))
    async with _client(t) as c:
        r = await c.post("https://x/v1/chat/completions", json={"model": "m", "messages": []})
    assert r.status_code == 401 and r.json()["error"]["type"] == "provider_auth_error"


# ---------------------------------------------------------------------------- Azure
def _azure(**cfg):
    return SimpleNamespace(name="az", base_url="https://acme.openai.azure.com", backend_type="azure-openai",
                           provider_id="azure-openai", api_key="az-key-fake", models=[],
                           provider_config=cfg, provider_secrets=json.dumps({"client_secret": "fake"}))


def test_azure_url_building():
    v1 = AzureOpenAITransport(_azure())
    assert v1.build_url("chat/completions", "gpt-4o") == "https://acme.openai.azure.com/openai/v1/chat/completions"
    dep = AzureOpenAITransport(_azure(api_mode="deployment", api_version="2024-10-21",
                                      deployments={"gpt-4o": "prod-4o"}))
    assert dep.build_url("chat/completions", "gpt-4o") == (
        "https://acme.openai.azure.com/openai/deployments/prod-4o/chat/completions?api-version=2024-10-21")
    assert dep.build_url("embeddings", "text-embedding-3-small").startswith(
        "https://acme.openai.azure.com/openai/deployments/text-embedding-3-small/embeddings?")
    with pytest.raises(ValueError):
        dep.build_url("chat/completions", None)
    # a base URL that already carries /openai/v1 still maps to the resource origin
    t = AzureOpenAITransport(SimpleNamespace(**{**vars(_azure()), "base_url": "https://acme.openai.azure.com/openai/v1"}))
    assert t.build_url("models", None) == "https://acme.openai.azure.com/openai/v1/models"


@pytest.mark.asyncio
async def test_azure_api_key_and_entra_token():
    seen = []

    def handler(req):
        if req.url.host == "login.microsoftonline.com":
            assert b"client_credentials" in req.content
            return httpx.Response(200, json={"access_token": "entra-tok", "expires_in": 3600})
        seen.append((str(req.url), req.headers.get("api-key"), req.headers.get("authorization")))
        return httpx.Response(200, json={"ok": True})

    key = AzureOpenAITransport(_azure(), inner=httpx.MockTransport(handler))
    async with _client(key) as c:
        await c.post("https://acme.openai.azure.com/v1/chat/completions", json={"model": "gpt-4o"})
    assert seen[-1] == ("https://acme.openai.azure.com/openai/v1/chat/completions", "az-key-fake", None)

    entra = AzureOpenAITransport(_azure(auth_style="azure-entra", tenant_id="t1", client_id="c1"),
                                 inner=httpx.MockTransport(handler))
    async with _client(entra) as c:
        await c.post("https://acme.openai.azure.com/v1/chat/completions", json={"model": "gpt-4o"},
                     headers={"api-key": "leaked"})
        await c.post("https://acme.openai.azure.com/v1/chat/completions", json={"model": "gpt-4o"})
    assert seen[-1][1:] == (None, "Bearer entra-tok") and seen[-2][1:] == (None, "Bearer entra-tok")
    assert entra._token.refreshes == 1


# ---------------------------------------------------------------------------- Vertex
@pytest.mark.asyncio
async def test_token_cache_single_flight_refresh():
    calls = 0
    gate = asyncio.Event()
    now = [1000.0]

    async def fetch():
        nonlocal calls
        calls += 1
        await gate.wait()
        return f"tok{calls}", 3600

    cache = TokenCache(fetch, clock=lambda: now[0])
    tasks = [asyncio.create_task(cache.get()) for _ in range(20)]
    await asyncio.sleep(0)
    gate.set()
    assert set(await asyncio.gather(*tasks)) == {"tok1"} and calls == 1
    now[0] += 3600 - 30  # inside the refresh skew -> one more refresh
    assert await asyncio.gather(cache.get(), cache.get()) == ["tok2", "tok2"] and calls == 2


def _service_account():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return key, json.dumps({"type": "service_account", "client_email": "svc@test-project.iam.gserviceaccount.com",
                            "private_key": pem, "private_key_id": "kid1",
                            "token_uri": "https://oauth2.googleapis.com/token"})


@pytest.mark.asyncio
async def test_vertex_service_account_flow_single_refresh():
    import jwt

    key, sa = _service_account()
    token_calls, seen = [], []

    def handler(req):
        if req.url.host == "oauth2.googleapis.com":
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            claims = jwt.decode(form["assertion"], key.public_key(), algorithms=["RS256"],
                                audience="https://oauth2.googleapis.com/token")
            token_calls.append(claims)
            return httpx.Response(200, json={"access_token": "ya29.fake", "expires_in": 3599})
        seen.append((str(req.url), req.headers.get("authorization")))
        return httpx.Response(200, json={"choices": []})

    b = SimpleNamespace(name="vx", base_url="https://aiplatform.googleapis.com", backend_type="vertex",
                        provider_id="vertex", api_key=None, models=[],
                        provider_config={"project": "test-project", "location": "us-central1"},
                        provider_secrets=json.dumps({"service_account_json": sa}))
    t = VertexTransport(b, inner=httpx.MockTransport(handler))
    async with _client(t) as c:
        await asyncio.gather(*[c.post("https://aiplatform.googleapis.com/v1/chat/completions",
                                      json={"model": "google/gemini-2.5-flash"}) for _ in range(5)])
    assert len(token_calls) == 1
    assert token_calls[0]["iss"] == "svc@test-project.iam.gserviceaccount.com"
    assert token_calls[0]["scope"] == "https://www.googleapis.com/auth/cloud-platform"
    assert seen[0] == ("https://us-central1-aiplatform.googleapis.com/v1/projects/test-project/locations/"
                       "us-central1/endpoints/openapi/chat/completions", "Bearer ya29.fake")
    assert len(seen) == 5


@pytest.mark.asyncio
async def test_vertex_metadata_mode_and_global_host():
    def handler(req):
        if req.url.host == "metadata.google.internal":
            assert req.headers["metadata-flavor"] == "Google"
            return httpx.Response(200, json={"access_token": "meta-tok", "expires_in": 100})
        return httpx.Response(200, json={"url": str(req.url), "auth": req.headers["authorization"]})

    b = SimpleNamespace(name="vx", base_url="https://aiplatform.googleapis.com", backend_type="vertex",
                        provider_id="vertex", api_key=None, models=["google/gemini-2.5-pro"],
                        provider_config={"project": "p1", "auth_style": "gcp-metadata"}, provider_secrets=None)
    t = VertexTransport(b, inner=httpx.MockTransport(handler))
    async with _client(t) as c:
        r = (await c.post("https://aiplatform.googleapis.com/v1/chat/completions", json={})).json()
        models = (await c.get("https://aiplatform.googleapis.com/v1/models")).json()
        health = await t.health()
    assert r == {"url": "https://aiplatform.googleapis.com/v1/projects/p1/locations/global/endpoints/openapi/chat/completions",
                 "auth": "Bearer meta-tok"}
    assert [m["id"] for m in models["data"]] == ["google/gemini-2.5-pro"]
    assert health["status"] == "healthy"


def test_adapter_kind_by_type_without_preset():
    assert adapter_kind(SimpleNamespace(provider_id=None, backend_type="bedrock", provider_config={})) == "bedrock"
    assert adapter_kind(SimpleNamespace(provider_id="mistral", backend_type="custom", provider_config={})) is None
    assert adapter_kind(SimpleNamespace(provider_id=None, backend_type="vllm", provider_config={})) is None


def test_crc_helper_matches_zlib():
    frame = encode_message({"a": "b"}, b"x")
    assert int.from_bytes(frame[-4:], "big") == zlib.crc32(frame[:-4]) & 0xFFFFFFFF


# ---------------------------------------------------------------------------- client pool
def _pool_backend(secret):
    return SimpleNamespace(name="br-pool", base_url="https://bedrock-runtime.us-east-1.amazonaws.com",
                           backend_type="bedrock", provider_id=None, api_key=None, models=[],
                           provider_config={"aws_access_key_id": "AKIDEXAMPLE"},
                           provider_secrets=json.dumps({"aws_secret_access_key": secret}))


@pytest.fixture
def clean_pool():
    from llm_gateway import proxy_helpers as ph

    ph._backend_clients.clear()
    ph._retired_clients.clear()
    yield ph
    ph._backend_clients.clear()
    ph._retired_clients.clear()


@pytest.mark.asyncio
async def test_stale_adapter_client_is_closed_only_after_grace(clean_pool, monkeypatch):
    ph = clean_pool
    monkeypatch.setattr(ph, "_ADAPTER_RETIRE_GRACE", 1000.0)
    b1, b2 = _pool_backend("fake-secret-1"), _pool_backend("fake-secret-2")
    old = ph._get_client(b1.base_url, b1)
    assert ph._get_client(b1.base_url, b1) is old  # same settings -> same pooled client

    new = ph._get_client(b2.base_url, b2)  # settings changed -> old client leaves the pool
    assert new is not old and list(ph._backend_clients.values()) == [new]
    assert [c for _, c in ph._retired_clients] == [old]

    ph._get_client(b2.base_url, b2)  # still inside the grace period: an in-flight stream may use it
    await asyncio.sleep(0)
    assert not old.is_closed and len(ph._retired_clients) == 1

    ph._retired_clients[:] = [(0.0, c) for _, c in ph._retired_clients]  # grace over
    ph._get_client(b2.base_url, b2)
    await asyncio.gather(*list(ph._close_tasks))
    assert old.is_closed and not new.is_closed and ph._retired_clients == []
    await new.aclose()


@pytest.mark.asyncio
async def test_close_all_clients_also_closes_retired_adapter_clients(clean_pool):
    ph = clean_pool
    b1, b2 = _pool_backend("fake-secret-1"), _pool_backend("fake-secret-2")
    old = ph._get_client(b1.base_url, b1)
    new = ph._get_client(b2.base_url, b2)
    assert not old.is_closed
    await ph.close_all_clients()
    assert old.is_closed and new.is_closed
    assert ph._backend_clients == {} and ph._retired_clients == []


def test_retired_clients_survive_until_a_loop_is_running(clean_pool):
    ph = clean_pool
    ph._retired_clients.append((0.0, httpx.AsyncClient()))
    ph._reap_retired_clients()  # no running loop here: nothing is lost or raised
    assert len(ph._retired_clients) == 1
