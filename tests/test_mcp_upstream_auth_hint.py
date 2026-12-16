"""A 401/403 without JSON-RPC says the upstream needs auth and how to set it."""
from types import SimpleNamespace

import httpx

from llm_gateway.mcp.client import _no_rpc_error, _Reply


def _reply(status, text="", headers=None):
    return _Reply(status, httpx.Headers(headers or {}), [], text)


def test_401_with_no_auth_points_at_upstream_auth():
    err = _no_rpc_error(_reply(401, "Missing or invalid Authorization (Bearer Token or SPIFFE ID)"),
                        SimpleNamespace(auth_mode="none"))
    msg = str(err)
    assert "requires authentication (HTTP 401)" in msg
    assert "Missing or invalid Authorization" in msg
    assert "Authorization: Bearer <token>" in msg
    assert err.status == 401


def test_401_with_configured_auth_says_it_was_rejected():
    msg = str(_no_rpc_error(_reply(403), SimpleNamespace(auth_mode="static")))
    assert "static" in msg and "rejected" in msg


def test_www_authenticate_used_when_body_empty():
    msg = str(_no_rpc_error(_reply(401, headers={"www-authenticate": 'Bearer realm="mcp"'}),
                            SimpleNamespace(auth_mode="none")))
    assert 'Bearer realm="mcp"' in msg


def test_other_status_keeps_generic_message_with_detail():
    msg = str(_no_rpc_error(_reply(502, "Bad Gateway"), SimpleNamespace(auth_mode="none")))
    assert msg == "Upstream returned no JSON-RPC response (HTTP 502): Bad Gateway"
