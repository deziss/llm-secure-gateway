"""MCP protocol helpers (2.6.0 M1): era detection, header/body checks, encoding, legacy sessions."""

from __future__ import annotations

import pytest

from llm_gateway.mcp import protocol as p


def _modern(method="tools/call", name="search", version=p.LATEST_MODERN):
    params = {"name": name, "_meta": {p.META_PROTOCOL_VERSION: version}} if name else {"_meta": {p.META_PROTOCOL_VERSION: version}}
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def test_verified_error_codes():
    assert p.HEADER_MISMATCH == -32020
    assert p.UNSUPPORTED_PROTOCOL_VERSION == -32022
    assert p.METHOD_NOT_FOUND == -32601


@pytest.mark.parametrize(
    "headers,msg,era",
    [
        ({}, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}, "legacy"),
        ({p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN}, _modern(), "modern"),
        ({p.HDR_PROTOCOL_VERSION: "2025-06-18", p.HDR_SESSION_ID: "x"}, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "legacy"),
        ({}, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "legacy"),
        ({p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN}, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "modern"),
    ],
)
def test_detect_era(headers, msg, era):
    assert p.detect_era(headers, msg).era == era


def test_headerless_request_is_oldest_legacy_version():
    e = p.detect_era({}, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert e.version == p.DEFAULT_HEADERLESS_VERSION == "2025-03-26"


def test_modern_request_validates():
    h = {p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN, p.HDR_METHOD: "tools/call", p.HDR_NAME: "search"}
    assert p.validate_modern_request(h, _modern()) == p.LATEST_MODERN


@pytest.mark.parametrize(
    "headers,code,status",
    [
        ({p.HDR_METHOD: "tools/call", p.HDR_NAME: "search"}, p.HEADER_MISMATCH, 400),  # no version header
        ({p.HDR_PROTOCOL_VERSION: "2025-06-18", p.HDR_METHOD: "tools/call", p.HDR_NAME: "search"}, p.HEADER_MISMATCH, 400),
        ({p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN, p.HDR_NAME: "search"}, p.HEADER_MISMATCH, 400),  # no Mcp-Method
        ({p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN, p.HDR_METHOD: "tools/list", p.HDR_NAME: "search"}, p.HEADER_MISMATCH, 400),
        ({p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN, p.HDR_METHOD: "tools/call"}, p.HEADER_MISMATCH, 400),  # no Mcp-Name
        ({p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN, p.HDR_METHOD: "tools/call", p.HDR_NAME: "other"}, p.HEADER_MISMATCH, 400),
    ],
)
def test_modern_header_mismatches(headers, code, status):
    with pytest.raises(p.McpError) as ei:
        p.validate_modern_request(headers, _modern())
    assert ei.value.code == code and ei.value.status == status


def test_unsupported_version_lists_supported():
    msg = _modern(version="1900-01-01")
    with pytest.raises(p.McpError) as ei:
        p.validate_modern_request({p.HDR_PROTOCOL_VERSION: "1900-01-01", p.HDR_METHOD: "tools/call", p.HDR_NAME: "search"}, msg)
    assert ei.value.code == -32022 and ei.value.status == 400
    assert ei.value.data["requested"] == "1900-01-01"
    assert p.LATEST_MODERN in ei.value.data["supported"]


def test_base64_name_header_is_decoded_before_comparison():
    name = "héllo wörld"
    enc = p.encode_header_value(name)
    assert enc.startswith("=?base64?") and enc.endswith("?=")
    h = {p.HDR_PROTOCOL_VERSION: p.LATEST_MODERN, p.HDR_METHOD: "tools/call", p.HDR_NAME: enc}
    assert p.validate_modern_request(h, _modern(name=name))


@pytest.mark.parametrize("value", ["us-west1", " padded ", "line1\nline2", "=?base64?literal?=", "日本"])
def test_header_value_roundtrip(value):
    assert p.decode_header_value(p.encode_header_value(value)) == value


def test_param_headers_validated_and_built():
    schema = {"type": "object", "properties": {"region": {"type": "string", "x-mcp-header": "Region"},
                                                "n": {"type": "integer", "x-mcp-header": "N"}}}
    args = {"region": "us-west1", "n": 42}
    built = p.param_headers_for(schema, args)
    assert built == {"Mcp-Param-Region": "us-west1", "Mcp-Param-N": "42"}
    p.validate_param_headers({"Mcp-Param-Region": "us-west1", "Mcp-Param-N": "42.0"}, schema, args)
    with pytest.raises(p.McpError):
        p.validate_param_headers({"Mcp-Param-Region": "eu"}, schema, args)
    with pytest.raises(p.McpError):
        p.validate_param_headers({}, schema, {"region": "us"})  # value present, header missing
    p.validate_param_headers({}, schema, {})  # absent value: header not expected


@pytest.mark.parametrize("msg", [[], [{"jsonrpc": "2.0", "id": 1, "method": "ping"}], {"id": 1, "method": "x"},
                                 {"jsonrpc": "2.0", "id": True, "method": "x"}, {"jsonrpc": "2.0", "id": None, "method": "x"},
                                 {"jsonrpc": "2.0", "id": 1, "method": "x", "params": [1]}])
def test_envelope_rejections(msg):
    with pytest.raises(p.McpError):
        p.validate_envelope(msg)


def test_discover_and_initialize_results():
    d = p.discover_result(gateway_version="2.6.0")
    assert d["resultType"] == "complete"
    assert p.LATEST_MODERN in d["supportedVersions"]
    assert d["_meta"][p.META_SERVER_INFO]["name"] == "llm-secure-gateway"
    assert p.initialize_result("2025-06-18", gateway_version="x")["protocolVersion"] == "2025-06-18"
    assert p.initialize_result("1999-01-01", gateway_version="x")["protocolVersion"] == p.LATEST_LEGACY


def test_signed_session_is_bound_to_principal_and_expires():
    tok = p.sign_session("key-hash-a", "2025-06-18", now=1_000_000)
    assert p.verify_session(tok, "key-hash-a", now=1_000_010) == "2025-06-18"
    assert p.verify_session(tok, "key-hash-b", now=1_000_010) is None  # another key cannot reuse it
    assert p.verify_session(tok, "key-hash-a", now=1_000_000 + p.SESSION_TTL_S + 1) is None
    raw, sig = tok.split(".")
    assert p.verify_session(raw + "." + sig[:-2] + "AA", "key-hash-a", now=1_000_010) is None
    assert p.verify_session("garbage", "key-hash-a") is None
    assert p.verify_session(None, "key-hash-a") is None
