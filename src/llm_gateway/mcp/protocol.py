"""MCP wire protocol helpers: JSON-RPC, era detection, header checks, legacy sessions.

Two protocol eras are served on the same endpoint (a "dual-era" server):

* **Modern** (revision 2026-07-28 and later): stateless. Every request carries
  ``params._meta["io.modelcontextprotocol/protocolVersion"]`` and the HTTP
  headers ``MCP-Protocol-Version``, ``Mcp-Method`` and, for ``tools/call`` /
  ``resources/read`` / ``prompts/get``, ``Mcp-Name``. Header and body must
  agree (``HeaderMismatch`` -32020, HTTP 400). There is no ``initialize``;
  ``server/discover`` is mandatory. GET and DELETE on the endpoint get 405.
* **Legacy** (2025-03-26 ... 2025-11-25): an ``initialize`` handshake, then an
  ``Mcp-Session-Id`` header on every request. The gateway keeps no session
  state: the id it mints is an HMAC-signed token bound to the caller's API key,
  so any replica can verify it.

Spec facts verified against modelcontextprotocol.io (2026-07-28 revision,
basic/transports/streamable-http, basic/versioning, server/discover):
header names, the Base64 sentinel ``=?base64?...?=``, HeaderMismatch -32020,
UnsupportedProtocolVersionError -32022 with ``data.supported``/``requested``,
``resultType: "complete"``, 404 + -32601 for unknown methods on modern requests,
202 for accepted notifications. Values that could not be confirmed are named
constants below with a comment saying so.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional

# --------------------------------------------------------------------------- #
# Versions
# --------------------------------------------------------------------------- #
MODERN_VERSIONS: tuple[str, ...] = ("2026-07-28",)
LEGACY_VERSIONS: tuple[str, ...] = ("2025-11-25", "2025-06-18", "2025-03-26")
SUPPORTED_VERSIONS: tuple[str, ...] = MODERN_VERSIONS + LEGACY_VERSIONS
LATEST_MODERN = MODERN_VERSIONS[0]
LATEST_LEGACY = LEGACY_VERSIONS[0]
# Streamable HTTP: a request without MCP-Protocol-Version MAY be treated as this.
DEFAULT_HEADERLESS_VERSION = "2025-03-26"

ERA_MODERN = "modern"
ERA_LEGACY = "legacy"

# --------------------------------------------------------------------------- #
# Headers and _meta keys
# --------------------------------------------------------------------------- #
HDR_PROTOCOL_VERSION = "MCP-Protocol-Version"
HDR_METHOD = "Mcp-Method"
HDR_NAME = "Mcp-Name"
HDR_PARAM_PREFIX = "Mcp-Param-"
HDR_SESSION_ID = "Mcp-Session-Id"  # legacy era only

META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
# W3C trace context in params._meta (SEP-414). Not confirmed in the 2026-07-28
# text the gateway was built against; kept as a named key so it can change in one place.
META_TRACEPARENT = "traceparent"
META_TRACESTATE = "tracestate"

# Methods whose request must carry Mcp-Name (params.name or params.uri).
NAME_METHODS: dict[str, str] = {
    "tools/call": "name",
    "resources/read": "uri",
    "prompts/get": "name",
}

_B64_PREFIX = "=?base64?"
_B64_SUFFIX = "?="

# --------------------------------------------------------------------------- #
# Error codes
# --------------------------------------------------------------------------- #
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
# MCP reserved sub-range (2026-07-28):
HEADER_MISMATCH = -32020  # verified (streamable-http "Server Validation")
# MissingRequiredClientCapabilityError: named by the spec; the numeric code is
# taken from the project roadmap (-32020/-32021/-32022) and was NOT confirmed in
# the published text. The gateway never emits it in M1/M2.
MISSING_REQUIRED_CLIENT_CAPABILITY = -32021
UNSUPPORTED_PROTOCOL_VERSION = -32022  # verified (basic/versioning)
# URLElicitationRequiredError: LEGACY era only. Defined by 2025-11-25
# (https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation.md,
# "URL Elicitation Required Error": ``data.elicitations[]`` entries carry
# ``mode: "url"``, ``elicitationId``, ``url``, ``message``) and RETIRED by
# 2026-07-28, whose basic/index page lists -32042 among the codes
# "Implementations of this protocol version MUST NOT emit"
# (https://modelcontextprotocol.io/specification/2026-07-28/basic/index.md#error-codes).
# The gateway therefore emits it only to a legacy-era client on
# ``URL_ELICITATION_LEGACY_VERSION`` that declared ``capabilities.elicitation.url``
# at initialize. Modern-era clients get an InputRequiredResult instead, see
# ``url_elicitation_input_required``.
URL_ELICITATION_REQUIRED = -32042
# The only legacy protocol version that defines URL-mode elicitation.
URL_ELICITATION_LEGACY_VERSION = "2025-11-25"

RECOGNIZED_MODERN_ERRORS = frozenset(
    {HEADER_MISMATCH, MISSING_REQUIRED_CLIENT_CAPABILITY, UNSUPPORTED_PROTOCOL_VERSION, METHOD_NOT_FOUND}
)


class McpError(Exception):
    """A JSON-RPC error to send back, with the HTTP status that carries it."""

    def __init__(self, code: int, message: str, *, status: int = 200, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.data = data


# --------------------------------------------------------------------------- #
# JSON-RPC envelopes
# --------------------------------------------------------------------------- #
def result(msg_id: Any, payload: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": payload}


def error(msg_id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    out: dict[str, Any] = {"jsonrpc": "2.0", "error": err}
    if msg_id is not None:
        out["id"] = msg_id
    return out


def url_elicitation_input_required(key: str, url: str, message: str) -> dict:
    """Modern-era (2026-07-28) URL-mode elicitation as an ``InputRequiredResult`` payload.

    Shape per https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/mrtr.md
    (``InputRequiredResult``: ``resultType: "input_required"`` plus ``inputRequests``, a map of
    server-assigned key -> ``elicitation/create`` request) and
    https://modelcontextprotocol.io/specification/2026-07-28/client/elicitation.md
    (URL mode needs ``mode: "url"``, ``url`` and ``message``). There is no
    ``elicitationId`` any more (removed in 2026-07-28), and no ``requestState``: the
    stored upstream token is the state, so a plain retry after the user connected works.
    Only valid as the result of ``tools/call``, ``prompts/get`` or ``resources/read``.
    """
    return {
        "resultType": "input_required",
        "inputRequests": {
            key: {"method": "elicitation/create", "params": {"mode": "url", "url": url, "message": message}},
        },
    }


def is_request(msg: Any) -> bool:
    return isinstance(msg, dict) and isinstance(msg.get("method"), str) and "id" in msg


def is_notification(msg: Any) -> bool:
    return isinstance(msg, dict) and isinstance(msg.get("method"), str) and "id" not in msg


def validate_envelope(msg: Any) -> None:
    """Raise McpError(-32600) unless ``msg`` is one JSON-RPC request or notification."""
    if isinstance(msg, list):
        raise McpError(INVALID_REQUEST, "Batched JSON-RPC messages are not supported", status=400)
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        raise McpError(INVALID_REQUEST, "Invalid JSON-RPC request", status=400)
    if "id" in msg:
        mid = msg["id"]
        if isinstance(mid, bool) or not isinstance(mid, (str, int)):
            raise McpError(INVALID_REQUEST, "JSON-RPC id must be a string or an integer", status=400)
    params = msg.get("params")
    if params is not None and not isinstance(params, dict):
        raise McpError(INVALID_PARAMS, "params must be an object", status=400)


# --------------------------------------------------------------------------- #
# Header value encoding (Mcp-Name / Mcp-Param-*)
# --------------------------------------------------------------------------- #
def _header_safe(value: str) -> bool:
    if value != value.strip():
        return False
    return all(0x20 <= ord(c) <= 0x7E or c == "\t" for c in value)


def encode_header_value(value: Any) -> str:
    """String form for a mirrored header; Base64 sentinel when not plain ASCII-safe."""
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    if _header_safe(text) and not (text.startswith(_B64_PREFIX) and text.endswith(_B64_SUFFIX)):
        return text
    return _B64_PREFIX + base64.b64encode(text.encode("utf-8")).decode("ascii") + _B64_SUFFIX


def decode_header_value(value: str) -> str:
    """Inverse of encode_header_value. Raises McpError(HeaderMismatch) on bad input."""
    if value.startswith(_B64_PREFIX) and value.endswith(_B64_SUFFIX) and len(value) >= len(_B64_PREFIX + _B64_SUFFIX):
        inner = value[len(_B64_PREFIX) : len(value) - len(_B64_SUFFIX)]
        try:
            return base64.b64decode(inner, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise McpError(HEADER_MISMATCH, "Header mismatch: invalid Base64 header value", status=400) from exc
    if not _header_safe(value):
        raise McpError(HEADER_MISMATCH, "Header mismatch: header value contains invalid characters", status=400)
    return value


# --------------------------------------------------------------------------- #
# Era detection and modern header validation
# --------------------------------------------------------------------------- #
@dataclass
class Era:
    era: str
    version: str


def _meta(msg: Mapping[str, Any]) -> dict:
    params = msg.get("params")
    if isinstance(params, dict) and isinstance(params.get("_meta"), dict):
        return params["_meta"]
    return {}


def _get_header(headers: Mapping[str, str], name: str) -> Optional[str]:
    # Starlette Headers and httpx Headers are case-insensitive; plain dicts are not.
    v = headers.get(name)
    if v is None:
        lname = name.lower()
        for k, val in headers.items():
            if k.lower() == lname:
                return val
    return v


def detect_era(headers: Mapping[str, str], msg: Mapping[str, Any]) -> Era:
    """Decide which era an inbound request speaks.

    ``initialize`` or a session header selects legacy; per-request ``_meta``
    with a protocol version selects modern. A header-only version picks the
    era of that version; no version at all is the oldest legacy revision.
    """
    method = msg.get("method")
    body_version = _meta(msg).get(META_PROTOCOL_VERSION)
    header_version = _get_header(headers, HDR_PROTOCOL_VERSION)
    if method == "initialize":
        requested = (msg.get("params") or {}).get("protocolVersion")
        return Era(ERA_LEGACY, requested if isinstance(requested, str) else LATEST_LEGACY)
    if isinstance(body_version, str) and body_version:
        return Era(ERA_MODERN, body_version)
    if header_version:
        if header_version in LEGACY_VERSIONS or _get_header(headers, HDR_SESSION_ID):
            return Era(ERA_LEGACY, header_version)
        # A modern-looking header with no _meta: validated (and rejected) as modern.
        return Era(ERA_MODERN, header_version)
    return Era(ERA_LEGACY, DEFAULT_HEADERLESS_VERSION)


def unsupported_version_error(requested: str) -> McpError:
    return McpError(
        UNSUPPORTED_PROTOCOL_VERSION,
        "Unsupported protocol version",
        status=400,
        data={"supported": list(SUPPORTED_VERSIONS), "requested": requested},
    )


def validate_modern_request(headers: Mapping[str, str], msg: Mapping[str, Any]) -> str:
    """Check a modern request's mirrored headers against its body. Returns the version.

    Raises McpError: -32022 for an unsupported version, -32020 for a missing
    or mismatched standard header.
    """
    body_version = _meta(msg).get(META_PROTOCOL_VERSION)
    header_version = _get_header(headers, HDR_PROTOCOL_VERSION)
    if not header_version:
        raise McpError(HEADER_MISMATCH, f"Header mismatch: missing {HDR_PROTOCOL_VERSION} header", status=400)
    if not isinstance(body_version, str) or not body_version:
        raise McpError(
            HEADER_MISMATCH, f"Header mismatch: request _meta lacks {META_PROTOCOL_VERSION}", status=400
        )
    if header_version != body_version:
        raise McpError(
            HEADER_MISMATCH,
            f"Header mismatch: {HDR_PROTOCOL_VERSION} header value '{header_version}' "
            f"does not match body value '{body_version}'",
            status=400,
        )
    if body_version not in MODERN_VERSIONS:
        raise unsupported_version_error(body_version)

    method = msg.get("method")
    hdr_method = _get_header(headers, HDR_METHOD)
    if hdr_method is None:
        raise McpError(HEADER_MISMATCH, f"Header mismatch: missing {HDR_METHOD} header", status=400)
    if hdr_method != method:
        raise McpError(
            HEADER_MISMATCH,
            f"Header mismatch: {HDR_METHOD} header value '{hdr_method}' does not match body value '{method}'",
            status=400,
        )
    field = NAME_METHODS.get(str(method))
    if field:
        body_name = (msg.get("params") or {}).get(field)
        raw = _get_header(headers, HDR_NAME)
        if raw is None:
            raise McpError(HEADER_MISMATCH, f"Header mismatch: missing {HDR_NAME} header", status=400)
        hdr_name = decode_header_value(raw)
        if hdr_name != body_name:
            raise McpError(
                HEADER_MISMATCH,
                f"Header mismatch: {HDR_NAME} header value '{hdr_name}' does not match body value '{body_name}'",
                status=400,
            )
    return body_version


def _header_params(schema: Any, path: tuple[str, ...] = ()) -> list[tuple[str, tuple[str, ...]]]:
    """(header name, property path) for every ``x-mcp-header`` statically reachable via ``properties``."""
    out: list[tuple[str, tuple[str, ...]]] = []
    if not isinstance(schema, dict):
        return out
    props = schema.get("properties")
    if not isinstance(props, dict):
        return out
    for key, sub in props.items():
        if not isinstance(sub, dict):
            continue
        name = sub.get("x-mcp-header")
        if isinstance(name, str) and name:
            out.append((name, path + (key,)))
        out.extend(_header_params(sub, path + (key,)))
    return out


_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def param_headers_for(input_schema: Any, arguments: Any) -> dict[str, str]:
    """Mcp-Param-* headers a client must send for this call (used toward upstreams)."""
    headers: dict[str, str] = {}
    for name, path in _header_params(input_schema):
        if not _TOKEN_RE.match(name):
            continue
        value: Any = arguments
        for step in path:
            value = value.get(step) if isinstance(value, dict) else None
        if value is None or isinstance(value, (dict, list, float)):
            continue
        headers[HDR_PARAM_PREFIX + name] = encode_header_value(value)
    return headers


def validate_param_headers(headers: Mapping[str, str], input_schema: Any, arguments: Any) -> None:
    """Server validation of Mcp-Param-* against the call arguments (modern requests)."""
    for name, path in _header_params(input_schema):
        value: Any = arguments
        for step in path:
            value = value.get(step) if isinstance(value, dict) else None
        raw = _get_header(headers, HDR_PARAM_PREFIX + name)
        if value is None:
            continue
        if raw is None:
            raise McpError(HEADER_MISMATCH, f"Header mismatch: missing {HDR_PARAM_PREFIX}{name} header", status=400)
        decoded = decode_header_value(raw)
        if isinstance(value, bool):
            expected = "true" if value else "false"
            ok = decoded == expected
        elif isinstance(value, int):
            try:
                ok = float(decoded) == float(value)
            except ValueError:
                ok = False
        else:
            ok = decoded == str(value)
        if not ok:
            raise McpError(
                HEADER_MISMATCH,
                f"Header mismatch: {HDR_PARAM_PREFIX}{name} does not match the request body",
                status=400,
            )


# --------------------------------------------------------------------------- #
# Results the gateway answers itself
# --------------------------------------------------------------------------- #
def server_info(version: str) -> dict:
    return {"name": "llm-secure-gateway", "title": "LLM Secure Gateway (MCP)", "version": version}


def discover_result(*, gateway_version: str, instructions: Optional[str] = None) -> dict:
    out: dict[str, Any] = {
        "resultType": "complete",
        "supportedVersions": list(SUPPORTED_VERSIONS),
        "capabilities": {"tools": {"listChanged": False}},
        "_meta": {META_SERVER_INFO: server_info(gateway_version)},
    }
    if instructions:
        out["instructions"] = instructions
    return out


def initialize_result(requested: Any, *, gateway_version: str, instructions: Optional[str] = None) -> dict:
    negotiated = requested if isinstance(requested, str) and requested in LEGACY_VERSIONS else LATEST_LEGACY
    out: dict[str, Any] = {
        "protocolVersion": negotiated,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": server_info(gateway_version),
    }
    if instructions:
        out["instructions"] = instructions
    return out


def modern_meta(client_name: str = "llm-secure-gateway", client_version: str = "0") -> dict:
    """_meta the gateway sends on its own modern requests to an upstream."""
    return {
        META_PROTOCOL_VERSION: LATEST_MODERN,
        META_CLIENT_INFO: {"name": client_name, "version": client_version},
        META_CLIENT_CAPABILITIES: {},
    }


# --------------------------------------------------------------------------- #
# Stateless signed legacy sessions
# --------------------------------------------------------------------------- #
SESSION_TTL_S = int(os.getenv("MCP_LEGACY_SESSION_TTL_S", str(24 * 3600)))


def _session_secret() -> bytes:
    secret = (
        os.getenv("MCP_SESSION_SECRET")
        or os.getenv("AUTH_SECRET")
        or os.getenv("ENCRYPTION_KEY")
        or os.getenv("GATEWAY_SECRET_KEY")
        or ""
    )
    if not secret:
        # Per-process fallback: sessions then do not survive restarts or span replicas.
        secret = _EPHEMERAL_SECRET
    return hashlib.sha256(("mcp-session|" + secret).encode()).digest()


_EPHEMERAL_SECRET = base64.urlsafe_b64encode(os.urandom(32)).decode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _principal_tag(principal: str) -> str:
    return hashlib.sha256(principal.encode()).hexdigest()[:16]


def supports_url_elicitation(capabilities: Any) -> bool:
    """True when client capabilities declare URL-mode elicitation (``elicitation.url``)."""
    if not isinstance(capabilities, dict):
        return False
    eli = capabilities.get("elicitation")
    return isinstance(eli, dict) and isinstance(eli.get("url"), dict)


def sign_session(principal: str, version: str, *, now: Optional[float] = None, url_elicitation: bool = False) -> str:
    """Mint a legacy Mcp-Session-Id bound to ``principal`` (the caller's key hash).

    ``url_elicitation`` records the client's initialize capability, because
    legacy clients declare capabilities only once.
    """
    body = {"v": version, "p": _principal_tag(principal), "iat": int(now if now is not None else time.time()),
            "n": _b64(os.urandom(8))}
    if url_elicitation:
        body["u"] = 1
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(_session_secret(), raw, hashlib.sha256).digest()
    return f"{_b64(raw)}.{_b64(sig)}"


def verify_session(token: Optional[str], principal: str, *, now: Optional[float] = None) -> Optional[str]:
    """Return the negotiated version when ``token`` is valid for ``principal``, else None."""
    body = session_claims(token, principal, now=now)
    return body["v"] if body is not None else None


def session_claims(token: Optional[str], principal: str, *, now: Optional[float] = None) -> Optional[dict]:
    """The signed session body (``v`` version, ``u`` URL elicitation) when valid for ``principal``."""
    if not token or "." not in token or len(token) > 512:
        return None
    raw_b64, sig_b64 = token.split(".", 1)
    try:
        raw = _unb64(raw_b64)
        sig = _unb64(sig_b64)
    except (binascii.Error, ValueError):
        return None
    expected = hmac.new(_session_secret(), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("p") != _principal_tag(principal):
        return None
    iat = body.get("iat")
    t = now if now is not None else time.time()
    if not isinstance(iat, int) or t - iat > SESSION_TTL_S or iat - t > 300:
        return None
    version = body.get("v")
    return body if isinstance(version, str) else None
