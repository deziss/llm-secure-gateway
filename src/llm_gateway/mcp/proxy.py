"""The MCP endpoints clients connect to.

``POST /mcp``          every active upstream, tools named ``<slug>__<tool>``
``POST /mcp/{slug}``   one upstream, original tool names; other methods
                       (resources/*, prompts/*, completion) are forwarded
``GET``                SSE stream when ``Accept`` includes ``text/event-stream``
                       (else 405 with ``Allow: POST, GET, DELETE``)
``DELETE``             204 (legacy session end; sessions are stateless)

The gateway terminates MCP on both endpoints: it answers ``server/discover``,
``initialize``, ``ping`` and ``subscriptions/listen`` itself, filters
``tools/list`` by permission and pinning, and calls upstreams with its own
credentials. POST responses are single JSON objects; GET serves server-to-client
SSE notifications (``notifications/tools/list_changed``) and keep-alives.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_session
from . import protocol as p
from . import registry
from . import subscriptions as subs
from .client import UpstreamAuthRequired, UpstreamError, get_upstream_client
from .governance import RuleSet, load_rules

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp"])

MAX_REQUEST_BYTES = int(os.getenv("MCP_MAX_REQUEST_BYTES", str(1024 * 1024)))
PASSTHROUGH_METHODS = frozenset(
    m.strip()
    for m in os.getenv(
        "MCP_PASSTHROUGH_METHODS",
        "resources/list,resources/read,resources/templates/list,prompts/list,prompts/get,completion/complete",
    ).split(",")
    if m.strip()
)
_ALLOW = "POST, GET, DELETE"
# tools/list result _meta key naming oauth_user servers the caller has not connected.
META_UNCONNECTED = "io.llm-secure-gateway/unconnectedServers"


def _gateway_version() -> str:
    try:
        from ..observability import VERSION

        return VERSION
    except Exception:  # pragma: no cover
        return "0"


def _cors_origins() -> set[str]:
    return {o.strip().rstrip("/") for o in os.getenv("MCP_CORS_ORIGINS", "").split(",") if o.strip()}


def _origin_ok(request: Request) -> bool:
    """Streamable HTTP: an invalid Origin MUST get 403 (DNS-rebinding defence)."""
    origin = request.headers.get("origin")
    if not origin:
        return True  # non-browser clients send none
    origin = origin.rstrip("/")
    own = f"{request.url.scheme}://{request.url.netloc}"
    return origin == own or origin in _cors_origins()


class _Ctx:
    """Per-request state threaded through the dispatcher."""

    def __init__(self, request: Request, session: AsyncSession, user: Any, slug: Optional[str], era: p.Era):
        self.request = request
        self.session = session
        self.user = user
        self.slug = slug
        self.era = era
        self.key_hash: Optional[str] = getattr(user, "key_hash", None)
        self.owner_id: Optional[str] = getattr(user, "owner_id", None)
        self._rules: Optional[RuleSet] = None
        # The client declared URL-mode elicitation (modern: request _meta; legacy: at initialize).
        self.url_elicitation = False

    @property
    def modern(self) -> bool:
        return self.era.era == p.ERA_MODERN

    async def rules(self) -> RuleSet:
        if self._rules is None:
            self._rules = await load_rules(self.session, key_hash=self.key_hash, owner_id=self.owner_id)
        return self._rules


def _json(payload: dict, status: int = 200, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(content=payload, status_code=status, headers=headers)


def _err(msg_id: Any, exc: p.McpError) -> JSONResponse:
    return _json(p.error(msg_id, exc.code, exc.message, exc.data), status=exc.status)


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
        raise p.McpError(p.INVALID_REQUEST, f"Request body exceeds {MAX_REQUEST_BYTES} bytes", status=413)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            raise p.McpError(p.INVALID_REQUEST, f"Request body exceeds {MAX_REQUEST_BYTES} bytes", status=413)
        chunks.append(chunk)
    return b"".join(chunks)


def _audit(ctx: _Ctx, event: str, resource: str, decision: str, **meta: Any) -> None:
    try:
        from ..audit import get_audit_logger

        get_audit_logger().log(
            event_type=event,
            user=ctx.user,
            resource=resource,
            decision=decision,
            metadata={"era": ctx.era.era, "version": ctx.era.version, **meta},
            ip_address=ctx.request.client.host if ctx.request.client else None,
        )
    except Exception:  # pragma: no cover - audit must never break a call
        logger.debug("mcp audit failed", exc_info=True)


def _finish(ctx: _Ctx, msg_id: Any, payload: dict) -> JSONResponse:
    if ctx.modern and "resultType" not in payload:
        payload = {**payload, "resultType": "complete"}
    if not ctx.modern:
        payload = {k: v for k, v in payload.items() if k != "resultType"}
    return _json(p.result(msg_id, payload))


def _unknown_tool(msg_id: Any, name: Any) -> JSONResponse:
    # Denied, unapproved, disabled and absent tools all answer exactly this.
    return _json(p.error(msg_id, p.INVALID_PARAMS, f"Unknown tool: {name}"))


def _method_not_found(ctx: _Ctx, msg_id: Any, method: str) -> JSONResponse:
    return _json(p.error(msg_id, p.METHOD_NOT_FOUND, f"Method not found: {method}"), status=404 if ctx.modern else 200)


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
async def _servers_in_scope(ctx: _Ctx) -> list:
    servers = await registry.list_servers(ctx.session)
    active = await registry.active_server_ids(ctx.session, servers)
    if ctx.slug is not None:
        servers = [s for s in servers if s.slug == ctx.slug]
    return [s for s in servers if s.id in active]


async def _tools_list(ctx: _Ctx) -> tuple[list[dict], list[dict]]:
    """(tools, unconnected oauth_user servers). Servers the caller has not connected list no tools."""
    rules = await ctx.rules()
    out: list[dict] = []
    unconnected: list[dict] = []
    servers = await _servers_in_scope(ctx)
    connected: Optional[set[int]] = None
    for server in servers:
        if (server.auth_mode or "").lower() == "oauth_user":
            from . import upstream_oauth as uo

            if connected is None:
                connected = await uo.connected_server_ids(ctx.session, await uo.principal_user_id(ctx.user))
            if server.id not in connected:
                unconnected.append({"server": server.slug, "name": server.name,
                                    "connectUrl": uo.connect_url(server.slug)})
                continue
        visible = await registry.visible_tools(ctx.session, server.id)
        for name, defn in visible.items():
            if not rules.decide(server.id, server.default_effect, name):
                continue
            tool = dict(defn)
            tool["name"] = registry.aggregated_name(server.slug, name) if ctx.slug is None else name
            out.append(tool)
    if ctx.slug is None and await _context_tool_enabled(ctx):
        out.append(_CONTEXT_RETRIEVE_TOOL)
    return out, unconnected


_CONTEXT_RETRIEVE_TOOL: dict[str, Any] = {
    "name": "gateway_context_retrieve",
    "description": (
        "Retrieve an archived tool output or historical turn by ref_id, or run "
        "hybrid keyword/path search over your session's archived context memories."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "ref_id": {"type": "string", "description": "Exact archived reference id (e.g. ctx_abcd1234)."},
            "session_id": {"type": "string", "description": "Session id to search when ref_id is omitted."},
            "query": {"type": "string", "description": "Search query (paths, symbols, git URLs, keywords)."},
            "top_k": {"type": "integer", "description": "Max search results (default 5)."},
        },
    },
}


async def _context_tool_enabled(ctx: _Ctx) -> bool:
    try:
        from ..context.settings import load_context_config
        from ..services.config_service import get_config_service

        cfg = await load_context_config(get_config_service(), ctx.session, owner_id=ctx.owner_id)
        return cfg.enabled
    except Exception:
        return False


async def _handle_context_retrieve(ctx: _Ctx, msg_id: Any, arguments: Any) -> JSONResponse:
    from ..context import ContextStore, format_retrieved_block, rank_memories

    args = arguments if isinstance(arguments, dict) else {}
    owner_id = ctx.owner_id or ""
    if not owner_id:
        return _finish(ctx, msg_id, {
            "content": [{"type": "text", "text": "Tenant owner_id required for context retrieval."}],
            "isError": True,
        })
    store = ContextStore()
    ref_id = args.get("ref_id")
    if isinstance(ref_id, str) and ref_id.strip():
        blob = await store.get_blob(owner_id, ref_id.strip(), db=ctx.session)
        if blob is None:
            return _finish(ctx, msg_id, {
                "content": [{"type": "text", "text": f"Archived reference {ref_id!r} not found."}],
                "isError": True,
            })
        return _finish(ctx, msg_id, {
            "content": [{"type": "text", "text": blob.get("content") or ""}],
        })
    session_id = str(args.get("session_id") or "").strip()
    query = str(args.get("query") or "").strip()
    if not session_id or not query:
        return _finish(ctx, msg_id, {
            "content": [{"type": "text", "text": "Provide either ref_id, or both session_id and query."}],
            "isError": True,
        })
    top_k = max(1, min(10, int(args.get("top_k") or 5)))
    candidates = await store.list_blobs(owner_id, session_id, limit=100, db=ctx.session)
    ranked = rank_memories(query, candidates, top_k=top_k, token_budget=4000)
    text = format_retrieved_block(ranked) if ranked else "No matching archived memories found."
    return _finish(ctx, msg_id, {"content": [{"type": "text", "text": text}]})


def _connect_required(ctx: _Ctx, msg_id: Any, exc: UpstreamAuthRequired) -> JSONResponse:
    """The caller must connect their upstream account in the gateway UI (never via this request).

    Era-aware URL-mode elicitation, only for clients that declared
    ``capabilities.elicitation.url``:

    * modern (2026-07-28): an ``InputRequiredResult`` carrying an ``elicitation/create``
      URL request in ``inputRequests`` (client/elicitation.md, basic/patterns/mrtr.md).
      -32042 is NEVER sent to a modern-era client: 2026-07-28 basic/index.md bars
      implementations of that version from emitting it.
    * legacy 2025-11-25: JSON-RPC error -32042 URLElicitationRequiredError with
      ``data.elicitations[]`` including an ``elicitationId``
      (2025-11-25 client/elicitation.md).

    Everything else (no URL capability, or an older legacy version that has no URL mode)
    gets a tool result with ``isError`` and the link, so the model can tell the user what to do.
    """
    text = (f"MCP server '{exc.slug}' needs your own account. Open {exc.connect_url} , choose Connect, "
            "then try again.")
    if ctx.url_elicitation:
        if ctx.modern:
            return _finish(ctx, msg_id, p.url_elicitation_input_required(
                f"connect_{exc.slug}", exc.connect_url, f"Connect your account for MCP server '{exc.slug}'."))
        if ctx.era.version == p.URL_ELICITATION_LEGACY_VERSION:
            import secrets as _secrets

            return _json(p.error(msg_id, p.URL_ELICITATION_REQUIRED, text, {
                "elicitations": [{"mode": "url", "elicitationId": _secrets.token_urlsafe(12),
                                  "url": exc.connect_url, "message": f"Connect your account for {exc.slug}"}],
            }))
    return _finish(ctx, msg_id, {"content": [{"type": "text", "text": text}], "isError": True})


def _start_span(owner_id: Optional[str], slug: str, tool: str):
    try:
        from ..telemetry.tracing import PhoenixTraceManager

        span = PhoenixTraceManager.start_root_span(owner_id or "anonymous", "mcp", f"mcp tools/call {slug}__{tool}")
        span.set_attribute("openinference.span.kind", "TOOL")
        span.set_attribute("tool.name", f"{slug}__{tool}")
        span.set_attribute("mcp.server", slug)
        sc = span.get_span_context()
        traceparent = None
        if sc is not None and sc.is_valid:
            traceparent = f"00-{sc.trace_id:032x}-{sc.span_id:016x}-{int(sc.trace_flags):02x}"
        return span, traceparent
    except Exception:  # pragma: no cover - tracing must never break a call
        logger.debug("mcp: span start failed", exc_info=True)
        return None, None


def _record_step(ctx: _Ctx, slug: str, tool: str, ok: bool, dur_ms: float, error: Optional[str]) -> None:
    try:
        from ..observability.agents import extract_run_context, record_mcp_step
        from ..services.agent_detector import detect_client

        agent_name, _ = detect_client(ctx.request.headers)
        run_ctx = extract_run_context(ctx.request.headers, None, agent_name=agent_name, owner_id=ctx.owner_id)
        if run_ctx:
            record_mcp_step(run_ctx=run_ctx, server=slug, tool=tool, ok=ok, dur_ms=dur_ms,
                            owner_id=ctx.owner_id, error=error)
    except Exception:  # pragma: no cover
        logger.debug("mcp: agent step failed", exc_info=True)


async def _tools_call(ctx: _Ctx, msg_id: Any, params: dict) -> JSONResponse:
    name = params.get("name")
    if ctx.slug is None and name == "gateway_context_retrieve" and await _context_tool_enabled(ctx):
        return await _handle_context_retrieve(ctx, msg_id, params.get("arguments"))
    if ctx.slug is None:
        parts = registry.split_aggregated_name(name)
        if parts is None:
            return _unknown_tool(msg_id, name)
        slug, tool = parts
    else:
        slug, tool = ctx.slug, name
    if not isinstance(tool, str) or not tool:
        return _unknown_tool(msg_id, name)

    server = next((s for s in await _servers_in_scope(ctx) if s.slug == slug), None)
    defn = (await registry.visible_tools(ctx.session, server.id)).get(tool) if server else None
    if server is None or defn is None:
        _audit(ctx, "mcp.tools.call", f"mcp:{slug}/{tool}", "deny", reason="unknown")
        return _unknown_tool(msg_id, name)
    rules = await ctx.rules()
    if not rules.decide(server.id, server.default_effect, tool):
        _audit(ctx, "mcp.tools.call", f"mcp:{slug}/{tool}", "deny", reason="permission")
        return _unknown_tool(msg_id, name)

    arguments = params.get("arguments")
    if arguments is not None and not isinstance(arguments, dict):
        return _json(p.error(msg_id, p.INVALID_PARAMS, "arguments must be an object"))
    if ctx.modern:
        try:
            p.validate_param_headers(ctx.request.headers, defn.get("inputSchema"), arguments or {})
        except p.McpError as exc:
            return _err(msg_id, exc)

    span, traceparent = _start_span(ctx.owner_id, slug, tool)
    extra_meta = {p.META_TRACEPARENT: traceparent} if traceparent else None
    started = time.perf_counter()
    error_text: Optional[str] = None
    ok = False
    try:
        resp = await get_upstream_client().call_tool(
            server, tool, arguments, principal=ctx.user, extra_meta=extra_meta, input_schema=defn.get("inputSchema")
        )
    except UpstreamAuthRequired as exc:
        dur = (time.perf_counter() - started) * 1000
        _record_step(ctx, slug, tool, False, dur, "upstream account not connected")
        _audit(ctx, "mcp.tools.call", f"mcp:{slug}/{tool}", "deny", reason="upstream_not_connected")
        _end_span(span, ok=False, error="upstream account not connected")
        return _connect_required(ctx, msg_id, exc)
    except UpstreamError as exc:
        error_text = str(exc)[:256]
        dur = (time.perf_counter() - started) * 1000
        logger.warning("mcp: %s__%s upstream error: %s", slug, tool, exc)
        _record_step(ctx, slug, tool, False, dur, error_text)
        _audit(ctx, "mcp.tools.call", f"mcp:{slug}/{tool}", "error", dur_ms=round(dur, 1), error=error_text)
        _end_span(span, ok=False, error=error_text)
        return _json(p.error(msg_id, p.INTERNAL_ERROR, f"MCP server '{slug}' is unavailable"))

    dur = (time.perf_counter() - started) * 1000
    if "error" in resp:
        err = resp.get("error") or {}
        error_text = str(err.get("message", "error"))[:256]
        payload = p.error(msg_id, int(err.get("code", p.INTERNAL_ERROR)), str(err.get("message", "Upstream error")),
                          err.get("data"))
        response = _json(payload)
    else:
        res = resp.get("result") or {}
        ok = not bool(res.get("isError"))
        if not ok:
            error_text = "tool returned isError"
        response = _finish(ctx, msg_id, res)
    _record_step(ctx, slug, tool, ok, dur, error_text)
    _audit(ctx, "mcp.tools.call", f"mcp:{slug}/{tool}", "allow" if ok else "error", dur_ms=round(dur, 1),
           **({"error": error_text} if error_text else {}))
    _end_span(span, ok=ok, error=error_text)
    return response


def _end_span(span, *, ok: bool, error: Optional[str]) -> None:
    if span is None:
        return
    try:
        from opentelemetry.trace import Status, StatusCode

        span.set_status(Status(StatusCode.OK) if ok else Status(StatusCode.ERROR, error or "error"))
        span.end()
    except Exception:  # pragma: no cover
        pass


async def _forward_to_server(
    ctx: _Ctx,
    msg_id: Any,
    server: Any,
    method: str,
    clean_params: dict[str, Any],
    *,
    audit_event: str,
) -> JSONResponse:
    """Forward a single non-tool JSON-RPC request to ``server`` and translate errors."""
    try:
        resp = await get_upstream_client().request(server, method, clean_params, principal=ctx.user)
    except UpstreamAuthRequired as exc:
        _audit(ctx, audit_event, f"mcp:{server.slug}/{method}", "deny", reason="upstream_not_connected")
        return _connect_required(ctx, msg_id, exc)
    except UpstreamError as exc:
        logger.warning("mcp: %s %s upstream error: %s", server.slug, method, exc)
        _audit(ctx, audit_event, f"mcp:{server.slug}/{method}", "error", error=str(exc)[:256])
        return _json(p.error(msg_id, p.INTERNAL_ERROR, f"MCP server '{server.slug}' is unavailable"))
    _audit(ctx, audit_event, f"mcp:{server.slug}/{method}", "allow" if "result" in resp else "error")
    if "error" in resp:
        err = resp.get("error") or {}
        return _json(p.error(msg_id, int(err.get("code", p.INTERNAL_ERROR)), str(err.get("message", "error")),
                             err.get("data")))
    return _finish(ctx, msg_id, resp.get("result") or {})


async def _passthrough(ctx: _Ctx, msg_id: Any, method: str, params: dict) -> JSONResponse:
    server = next(iter(await _servers_in_scope(ctx)), None)
    if server is None:
        return _method_not_found(ctx, msg_id, method)
    # Non-tool methods are governed by rules naming the method itself
    # (e.g. "resources/*", "prompts/get"); "*" covers tools and these alike.
    rules = await ctx.rules()
    if not rules.decide(server.id, server.default_effect, method):
        _audit(ctx, "mcp.passthrough", f"mcp:{server.slug}/{method}", "deny", reason="permission")
        return _method_not_found(ctx, msg_id, method)
    clean = {k: v for k, v in params.items() if k != "_meta"}
    return await _forward_to_server(ctx, msg_id, server, method, clean, audit_event="mcp.passthrough")


# --------------------------------------------------------------------------- #
# Aggregated prompts/* and resources/* on /mcp
# --------------------------------------------------------------------------- #
async def _eligible_fanout_servers(ctx: _Ctx, method: str) -> list:
    """Active servers allowed by governance rules and connected for oauth_user."""
    rules = await ctx.rules()
    servers = await _servers_in_scope(ctx)
    connected: Optional[set[int]] = None
    eligible: list = []
    for server in servers:
        if not rules.decide(server.id, server.default_effect, method):
            continue
        if (server.auth_mode or "").lower() == "oauth_user":
            from . import upstream_oauth as uo

            if connected is None:
                connected = await uo.connected_server_ids(ctx.session, await uo.principal_user_id(ctx.user))
            if server.id not in connected:
                continue
        eligible.append(server)
    return eligible


async def _fanout_list(ctx: _Ctx, method: str, result_key: str) -> list[tuple[Any, dict]]:
    """Best-effort fan-out for list methods; skips servers that fail or lack the method."""
    servers = await _eligible_fanout_servers(ctx, method)
    if not servers:
        return []
    client = get_upstream_client()

    async def _fetch(server: Any) -> list[tuple[Any, dict]]:
        try:
            resp = await client.request(server, method, {}, principal=ctx.user)
        except (UpstreamAuthRequired, UpstreamError) as exc:
            logger.debug("mcp: fan-out %s skipped %s: %s", method, server.slug, exc)
            return []
        if "error" in resp:
            err = resp.get("error") or {}
            logger.debug("mcp: fan-out %s skipped %s (rpc %s)", method, server.slug, err.get("code"))
            return []
        items = (resp.get("result") or {}).get(result_key)
        if not isinstance(items, list):
            return []
        return [(server, item) for item in items if isinstance(item, dict)]

    batches = await asyncio.gather(*(_fetch(s) for s in servers))
    return [pair for batch in batches for pair in batch]


async def _prompts_list(ctx: _Ctx, msg_id: Any) -> JSONResponse:
    out: list[dict] = []
    for server, item in await _fanout_list(ctx, "prompts/list", "prompts"):
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        prompt = dict(item)
        prompt["name"] = registry.aggregated_name(server.slug, name)
        out.append(prompt)
    return _finish(ctx, msg_id, {"prompts": out})


async def _prompts_get(ctx: _Ctx, msg_id: Any, params: dict) -> JSONResponse:
    name = params.get("name")
    parts = registry.split_aggregated_name(name)
    if parts is None:
        return _json(p.error(msg_id, p.INVALID_PARAMS, f"Unknown prompt: {name}"))
    slug, prompt_name = parts
    server = next((s for s in await _servers_in_scope(ctx) if s.slug == slug), None)
    if server is None:
        _audit(ctx, "mcp.prompts.get", f"mcp:{slug}/{prompt_name}", "deny", reason="unknown")
        return _json(p.error(msg_id, p.INVALID_PARAMS, f"Unknown prompt: {name}"))
    rules = await ctx.rules()
    if not rules.decide(server.id, server.default_effect, "prompts/get"):
        _audit(ctx, "mcp.prompts.get", f"mcp:{slug}/{prompt_name}", "deny", reason="permission")
        return _method_not_found(ctx, msg_id, "prompts/get")
    clean = {k: v for k, v in params.items() if k != "_meta"}
    clean["name"] = prompt_name
    return await _forward_to_server(ctx, msg_id, server, "prompts/get", clean, audit_event="mcp.prompts.get")


async def _resources_list(ctx: _Ctx, msg_id: Any) -> JSONResponse:
    out: list[dict] = []
    for server, item in await _fanout_list(ctx, "resources/list", "resources"):
        uri = item.get("uri")
        if not isinstance(uri, str) or not uri:
            continue
        res = dict(item)
        res["uri"] = registry.encode_resource_uri(server.slug, uri)
        out.append(res)
    return _finish(ctx, msg_id, {"resources": out})


async def _resources_templates_list(ctx: _Ctx, msg_id: Any) -> JSONResponse:
    out: list[dict] = []
    for server, item in await _fanout_list(ctx, "resources/templates/list", "resourceTemplates"):
        tmpl = item.get("uriTemplate")
        if not isinstance(tmpl, str) or not tmpl:
            continue
        res = dict(item)
        res["uriTemplate"] = registry.encode_resource_uri(server.slug, tmpl)
        out.append(res)
    return _finish(ctx, msg_id, {"resourceTemplates": out})


async def _resources_read(ctx: _Ctx, msg_id: Any, params: dict) -> JSONResponse:
    raw_uri = params.get("uri")
    parts = registry.decode_resource_uri(raw_uri)
    if parts is None:
        return _json(p.error(msg_id, p.INVALID_PARAMS, f"Invalid or unwrapped resource URI: {raw_uri}"))
    slug, orig_uri = parts
    server = next((s for s in await _servers_in_scope(ctx) if s.slug == slug), None)
    if server is None:
        _audit(ctx, "mcp.resources.read", f"mcp:{slug}/resources/read", "deny", reason="unknown")
        return _json(p.error(msg_id, p.INVALID_PARAMS, f"Unknown resource URI: {raw_uri}"))
    rules = await ctx.rules()
    if not rules.decide(server.id, server.default_effect, "resources/read"):
        _audit(ctx, "mcp.resources.read", f"mcp:{slug}/resources/read", "deny", reason="permission")
        return _method_not_found(ctx, msg_id, "resources/read")
    clean = {k: v for k, v in params.items() if k != "_meta"}
    clean["uri"] = orig_uri
    return await _forward_to_server(ctx, msg_id, server, "resources/read", clean, audit_event="mcp.resources.read")


# --------------------------------------------------------------------------- #
# Dispatcher
# --------------------------------------------------------------------------- #
async def _handle(request: Request, session: AsyncSession, slug: Optional[str]) -> Response:
    user = getattr(request.state, "user", None)
    if user is None or not (hasattr(user, "key_hash") or hasattr(user, "mcp_principal")):
        from .auth import www_authenticate

        return JSONResponse(
            status_code=401,
            content=p.error(None, -32001, "Authentication required"),
            headers={"WWW-Authenticate": www_authenticate(path=request.url.path)},
        )
    if not _origin_ok(request):
        return _json(p.error(None, p.INVALID_REQUEST, "Origin not allowed"), status=403)
    limited = await _rate_limited(user)
    if limited is not None:
        return limited

    try:
        raw = await _read_body(request)
    except p.McpError as exc:
        return _err(None, exc)
    try:
        msg = json.loads(raw)
    except ValueError:
        return _json(p.error(None, p.PARSE_ERROR, "Parse error"), status=400)
    try:
        p.validate_envelope(msg)
    except p.McpError as exc:
        return _err(msg.get("id") if isinstance(msg, dict) else None, exc)

    msg_id = msg.get("id")
    method: str = msg["method"]
    params: dict = msg.get("params") or {}
    era = p.detect_era(request.headers, msg)
    ctx = _Ctx(request, session, user, slug, era)

    if slug is not None:
        server = await registry.get_server(session, slug)
        if server is None or server.id not in await registry.active_server_ids(session):
            return _json(p.error(msg_id, p.INVALID_REQUEST, f"Unknown MCP server: {slug}"), status=404)

    principal_id = ctx.key_hash or str(getattr(user, "mcp_principal", ""))

    if ctx.modern:
        try:
            era.version = p.validate_modern_request(request.headers, msg)
        except p.McpError as exc:
            return _err(msg_id, exc)
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        ctx.url_elicitation = p.supports_url_elicitation(meta.get(p.META_CLIENT_CAPABILITIES))
    elif method == "initialize":
        result = p.initialize_result(
            params.get("protocolVersion"), gateway_version=_gateway_version(), instructions=_instructions(slug)
        )
        session_id = p.sign_session(principal_id, result["protocolVersion"],
                                    url_elicitation=p.supports_url_elicitation(params.get("capabilities")))
        _audit(ctx, "mcp.session.initialize", f"mcp:{slug or '*'}", "allow")
        return _json(p.result(msg_id, result), headers={p.HDR_SESSION_ID: session_id})
    else:
        header_version = request.headers.get(p.HDR_PROTOCOL_VERSION)
        if header_version and header_version not in p.LEGACY_VERSIONS:
            return _err(msg_id, p.unsupported_version_error(header_version))
        sid = request.headers.get(p.HDR_SESSION_ID)
        if not sid:
            if p.is_notification(msg):
                return Response(status_code=202)
            return _json(
                p.error(msg_id, p.INVALID_REQUEST,
                        f"Bad Request: send initialize first (missing {p.HDR_SESSION_ID}); "
                        f"modern clients send {p.HDR_PROTOCOL_VERSION}: {p.LATEST_MODERN} with _meta"),
                status=400,
            )
        claims = p.session_claims(sid, principal_id)
        if claims is None:
            return _json(p.error(msg_id, p.INVALID_REQUEST, "Session not found or expired; initialize again"),
                         status=404)
        era.version = claims["v"]
        ctx.url_elicitation = bool(claims.get("u"))

    if p.is_notification(msg):
        return Response(status_code=202)

    if method == "server/discover":
        return _finish(ctx, msg_id, p.discover_result(gateway_version=_gateway_version(),
                                                      instructions=_instructions(slug)))
    if method == "ping":
        return _finish(ctx, msg_id, {})
    if method == "subscriptions/listen":
        raw_channels = params.get("channels") or params.get("events")
        if isinstance(raw_channels, list):
            channels = [str(c).strip() for c in raw_channels if isinstance(c, str) and c.strip()]
        else:
            channels = []
        if not channels:
            channels = [subs.TOOLS_LIST_CHANGED]
        return _finish(
            ctx,
            msg_id,
            {
                "subscribed": True,
                "channels": channels,
                "transport": "sse",
                "endpoint": request.url.path,
                "retryMs": subs.sse_retry_ms(),
                "activeStreams": subs.get_subscription_hub().active_count,
            },
        )
    if method == "initialize":
        # Modern request naming initialize: legacy-only method. Name the versions we serve.
        return _json(p.error(msg_id, p.METHOD_NOT_FOUND,
                             f"initialize is not part of {era.version}; supported versions: "
                             + ", ".join(p.SUPPORTED_VERSIONS)), status=404)
    if method == "tools/list":
        tools, unconnected = await _tools_list(ctx)
        payload: dict[str, Any] = {"tools": tools}
        if unconnected:
            payload["_meta"] = {META_UNCONNECTED: unconnected}
        return _finish(ctx, msg_id, payload)
    if method == "tools/call":
        return await _tools_call(ctx, msg_id, params)
    if slug is None:
        if method == "prompts/list":
            return await _prompts_list(ctx, msg_id)
        if method == "prompts/get":
            return await _prompts_get(ctx, msg_id, params)
        if method == "resources/list":
            return await _resources_list(ctx, msg_id)
        if method == "resources/templates/list":
            return await _resources_templates_list(ctx, msg_id)
        if method == "resources/read":
            return await _resources_read(ctx, msg_id, params)
    if slug is not None and method in PASSTHROUGH_METHODS:
        return await _passthrough(ctx, msg_id, method, params)
    return _method_not_found(ctx, msg_id, method)


def _oauth_rpm() -> int:
    try:
        return int(os.getenv("MCP_OAUTH_RATE_LIMIT_RPM", "120"))
    except ValueError:
        return 120


async def _rate_limited(user: Any) -> Optional[Response]:
    """Per-grant RPM for OAuth principals (``mcp-grant:{gid}``); per-key RPM for keys that set one."""
    if getattr(user, "mcp_auth_method", None) == "oauth":
        key = user.rate_limit_key
        rpm = user.rate_limit_rpm if isinstance(user.rate_limit_rpm, int) else _oauth_rpm()
    else:
        rpm = getattr(user, "rate_limit_rpm", None)
        key = f"mcp-key:{getattr(user, 'key_hash', '')}"
        if not isinstance(rpm, int):
            return None
    if rpm <= 0:
        return None
    from ..rate_limit import get_rate_limiter

    allowed, retry_after = await get_rate_limiter().check_rate_limit_async(key, rpm)
    if allowed:
        return None
    return _json(p.error(None, -32029, "Rate limit exceeded"), status=429,
                 headers={"Retry-After": str(int(retry_after) or 1)})


def _instructions(slug: Optional[str]) -> Optional[str]:
    if slug is None:
        return ("Tools from every MCP server this key may use, named <server>__<tool>. "
                "Connect to /mcp/<server> for one server with its original tool names.")
    return None


def _prefers_sse_only(request: Request) -> bool:
    """True when a POST caller explicitly asks for SSE without accepting JSON."""
    accept = (request.headers.get("accept") or "").lower()
    return "text/event-stream" in accept and "application/json" not in accept


def _maybe_streamable_sse(request: Request, resp: Response) -> Response:
    """Wrap a single JSON-RPC response as a Streamable HTTP SSE message when requested."""
    if not _prefers_sse_only(request) or resp.status_code == 204 or not isinstance(resp, JSONResponse):
        return resp
    raw = resp.body.decode("utf-8", "replace")
    headers = {
        k: v for k, v in resp.headers.items()
        if k.lower() not in ("content-type", "content-length")
    }
    headers["Cache-Control"] = "no-cache"
    headers["X-Accel-Buffering"] = "no"

    async def _gen():
        yield f"event: message\ndata: {raw}\n\n".encode("utf-8")

    return StreamingResponse(
        _gen(),
        status_code=resp.status_code,
        media_type="text/event-stream",
        headers=headers,
    )


@router.post("/mcp", include_in_schema=False)
async def mcp_aggregated(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    return _maybe_streamable_sse(request, await _handle(request, session, None))


@router.post("/mcp/{slug}", include_in_schema=False)
async def mcp_single(slug: str, request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    if not registry.valid_slug(slug):
        return _maybe_streamable_sse(
            request, _json(p.error(None, p.INVALID_REQUEST, f"Unknown MCP server: {slug}"), status=404)
        )
    return _maybe_streamable_sse(request, await _handle(request, session, slug))


def _wants_sse(request: Request) -> bool:
    return "text/event-stream" in (request.headers.get("accept") or "").lower()


def _audit_sse(request: Request, user: Any, slug: Optional[str], decision: str, **meta: Any) -> None:
    try:
        from ..audit import get_audit_logger

        get_audit_logger().log(
            event_type="mcp.sse.open",
            user=user,
            resource=f"mcp:{slug or '*'}",
            decision=decision,
            metadata=meta,
            ip_address=request.client.host if request.client else None,
        )
    except Exception:  # pragma: no cover - audit must never break a stream
        logger.debug("mcp sse audit failed", exc_info=True)


@router.get("/mcp", include_in_schema=False)
@router.get("/mcp/{slug}", include_in_schema=False)
async def mcp_get(
    request: Request,
    slug: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
) -> Response:
    if not _wants_sse(request):
        return Response(status_code=405, headers={"Allow": _ALLOW})

    user = getattr(request.state, "user", None)
    if user is None or not (hasattr(user, "key_hash") or hasattr(user, "mcp_principal")):
        from .auth import www_authenticate

        return JSONResponse(
            status_code=401,
            content=p.error(None, -32001, "Authentication required"),
            headers={"WWW-Authenticate": www_authenticate(path=request.url.path)},
        )
    if not _origin_ok(request):
        return _json(p.error(None, p.INVALID_REQUEST, "Origin not allowed"), status=403)
    limited = await _rate_limited(user)
    if limited is not None:
        return limited

    if slug is not None:
        if not registry.valid_slug(slug):
            return _json(p.error(None, p.INVALID_REQUEST, f"Unknown MCP server: {slug}"), status=404)
        server = await registry.get_server(session, slug)
        if server is None or server.id not in await registry.active_server_ids(session):
            return _json(p.error(None, p.INVALID_REQUEST, f"Unknown MCP server: {slug}"), status=404)

    last_event_id = request.headers.get("last-event-id")
    owner_id = getattr(user, "owner_id", None)
    hub = subs.get_subscription_hub()
    try:
        sub = hub.subscribe(
            owner_id=owner_id,
            slug=slug,
            last_event_id=last_event_id,
        )
    except subs.SubscriptionLimitError:
        _audit_sse(request, user, slug, "deny", reason="max_streams")
        return _json(
            p.error(None, -32029, "Too many concurrent SSE streams"),
            status=429,
            headers={"Retry-After": "5"},
        )

    _audit_sse(
        request,
        user,
        slug,
        "allow",
        subscriber_id=sub.id,
        **({"last_event_id": last_event_id} if last_event_id else {}),
    )
    stream = subs.iter_sse_events(
        sub,
        hub=hub,
        is_disconnected=request.is_disconnected,
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.delete("/mcp", include_in_schema=False)
@router.delete("/mcp/{slug}", include_in_schema=False)
async def mcp_delete(slug: Optional[str] = None) -> Response:
    # Legacy clients end their session with DELETE. Sessions are signed and
    # stateless, so there is nothing to drop; they simply expire.
    return Response(status_code=204)
