"""MCP server registry: slugs, quota-aware activity, discovery, tool cache, pinning.

Tool-definition pinning (rug-pull defence): each tool's definition is hashed
(name, title, description, input/output schema, annotations). The first
definition seen is approved automatically (trust on first use). When an
upstream later serves a different definition, the tool is hidden from every
client until an operator approves the new one in the admin UI; the approved
snapshot is kept so the UI can show the diff.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote, unquote

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import cache_bus
from ..cache import TTLCache
from .models import McpServer, McpTool
from .quota import mcp_server_limit

logger = logging.getLogger(__name__)

# Lowercase letters/digits with single inner hyphens, 1-32 chars. No "_" at all,
# so "<slug>__<tool>" always splits unambiguously at the first "__".
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,31}$")
TOOL_SEP = "__"
RESOURCE_URI_SCHEME = "gw+mcp://"
# Tool names: printable ASCII without whitespace, at most 128 chars (SEP-986 style).
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_\-./]{1,128}$")
RESERVED_SLUGS = frozenset({"admin", "oauth", "well-known", "servers", "health", "quota"})

_tools_cache = TTLCache(ttl_seconds=30.0, max_size=512)
cache_bus.register("mcp.tools", _tools_cache)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def invalidate_tools_cache() -> None:
    _tools_cache.clear()
    cache_bus.publish_invalidation("mcp.tools")


def valid_slug(slug: str) -> bool:
    return bool(slug) and bool(SLUG_RE.match(slug)) and slug not in RESERVED_SLUGS


def aggregated_name(slug: str, tool: str) -> str:
    return f"{slug}{TOOL_SEP}{tool}"


def split_aggregated_name(name: Any) -> Optional[tuple[str, str]]:
    if not isinstance(name, str) or TOOL_SEP not in name:
        return None
    slug, tool = name.split(TOOL_SEP, 1)
    if not valid_slug(slug) or not tool:
        return None
    return slug, tool


def encode_resource_uri(slug: str, uri: str) -> str:
    """Wrap an upstream resource URI for the aggregated `/mcp` endpoint."""
    return f"{RESOURCE_URI_SCHEME}{slug}/{quote(str(uri), safe='')}"


def decode_resource_uri(uri: Any) -> Optional[tuple[str, str]]:
    """Decode ``gw+mcp://<slug>/<percent-encoded-uri>`` into ``(slug, orig_uri)``."""
    if not isinstance(uri, str) or not uri.startswith(RESOURCE_URI_SCHEME):
        return None
    rest = uri[len(RESOURCE_URI_SCHEME) :]
    if "/" not in rest:
        return None
    slug, encoded = rest.split("/", 1)
    if not valid_slug(slug) or not encoded:
        return None
    orig = unquote(encoded)
    if not orig:
        return None
    return slug, orig


def tool_definition(tool: dict) -> dict:
    """The fields that define what a tool does; anything else is ignored for pinning."""
    keys = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")
    return {k: tool[k] for k in keys if k in tool and tool[k] is not None}


def definition_hash(defn: dict) -> str:
    canonical = json.dumps(defn, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def tool_state(tool: McpTool) -> str:
    """active | changed (awaiting approval) | disabled | removed."""
    if tool.removed_at is not None:
        return "removed"
    if not tool.enabled:
        return "disabled"
    if tool.approved_hash != tool.def_hash:
        return "changed"
    return "active"


# --------------------------------------------------------------------------- #
# Servers
# --------------------------------------------------------------------------- #
async def count_servers(session: AsyncSession) -> int:
    return int((await session.execute(select(func.count()).select_from(McpServer))).scalar() or 0)


async def list_servers(session: AsyncSession) -> list[McpServer]:
    res = await session.execute(select(McpServer).order_by(McpServer.created_at, McpServer.id))
    return list(res.scalars().all())


async def get_server(session: AsyncSession, slug: str) -> Optional[McpServer]:
    res = await session.execute(select(McpServer).where(McpServer.slug == slug))
    return res.scalars().first()


async def active_server_ids(session: AsyncSession, servers: Optional[list[McpServer]] = None) -> set[int]:
    """Enabled servers within the license quota: the oldest N after a downgrade."""
    servers = servers if servers is not None else await list_servers(session)
    enabled = [s for s in servers if s.enabled]
    limit = mcp_server_limit()
    if limit is not None:
        enabled = enabled[:limit]
    return {s.id for s in enabled if s.id is not None}


async def is_active(session: AsyncSession, server: McpServer) -> bool:
    return server.id in await active_server_ids(session)


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
async def list_tools(session: AsyncSession, server_id: int) -> list[McpTool]:
    res = await session.execute(select(McpTool).where(McpTool.server_id == server_id).order_by(McpTool.name))
    return list(res.scalars().all())


async def visible_tools(session: AsyncSession, server_id: int) -> dict[str, dict]:
    """Approved definitions clients may see, by upstream tool name (cached 30 s).

    Only tools that are present, enabled and whose current definition is the
    approved one. Plain dicts, so cached values never touch a DB session.
    """
    key = str(server_id)
    hit, cached = _tools_cache.get(key)
    if hit:
        return cached
    tools = {
        t.name: dict(t.approved_definition or t.definition)
        for t in await list_tools(session, server_id)
        if tool_state(t) == "active"
    }
    _tools_cache.set(key, tools)
    return tools


async def sync_tools(session: AsyncSession, server: McpServer, upstream_tools: list[dict]) -> dict:
    """Upsert the upstream's tool list. Returns counts {added, changed, removed, unchanged}."""
    now = _utcnow()
    existing = {t.name: t for t in await list_tools(session, server.id)}
    seen: set[str] = set()
    counts = {"added": 0, "changed": 0, "removed": 0, "unchanged": 0, "skipped": 0}
    for raw in upstream_tools:
        name = raw.get("name")
        if not isinstance(name, str) or not TOOL_NAME_RE.match(name) or name in seen:
            counts["skipped"] += 1
            continue
        seen.add(name)
        defn = tool_definition(raw)
        h = definition_hash(defn)
        row = existing.get(name)
        if row is None:
            row = McpTool(
                server_id=server.id, name=name, title=_s(raw.get("title"), 256), description=_s(raw.get("description")),
                definition=defn, approved_definition=defn, def_hash=h, approved_hash=h,
                approved_by="trust-on-first-use", approved_at=now, first_seen=now, last_seen=now,
            )
            session.add(row)
            counts["added"] += 1
            continue
        row.last_seen = now
        row.removed_at = None
        if row.def_hash != h:
            row.definition = defn
            row.def_hash = h
            row.title = _s(raw.get("title"), 256)
            row.description = _s(raw.get("description"))
            if row.approved_hash != h:
                counts["changed"] += 1
                logger.warning("mcp: tool %s__%s changed definition; hidden until approved", server.slug, name)
            else:
                counts["unchanged"] += 1
        else:
            counts["unchanged"] += 1
        session.add(row)
    for name, row in existing.items():
        if name not in seen and row.removed_at is None:
            row.removed_at = now
            session.add(row)
            counts["removed"] += 1
    server.tools_refreshed_at = now
    session.add(server)
    await session.commit()
    invalidate_tools_cache()
    return counts


def _s(value: Any, limit: Optional[int] = None) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return value[:limit] if limit else value


async def approve_tool(session: AsyncSession, tool: McpTool, by: str) -> McpTool:
    tool.approved_hash = tool.def_hash
    tool.approved_definition = tool.definition
    tool.approved_by = by
    tool.approved_at = _utcnow()
    session.add(tool)
    await session.commit()
    invalidate_tools_cache()
    return tool


async def refresh_server(session: AsyncSession, server: McpServer, *, client=None, principal: Any = None) -> dict:
    """Discover the upstream and sync its tools. Records status on the server row.

    ``principal`` matters for per-user upstreams (oauth_user, token_exchange):
    the tools are listed with that user's credential (the admin's own account).
    """
    from .client import UpstreamError, get_upstream_client

    client = client or get_upstream_client()
    now = _utcnow()
    try:
        info = await client.discover(server, principal=principal)
        tools = await client.list_tools(server, principal=principal)
    except UpstreamError as exc:
        server.status = "error"
        server.last_error = str(exc)[:512]
        server.last_checked_at = now
        session.add(server)
        await session.commit()
        raise
    server.status = "ok"
    server.last_error = None
    server.last_checked_at = now
    server.protocol_era = info.get("era")
    server.protocol_version = info.get("version")
    server.server_info = info.get("server_info") or {}
    server.capabilities = info.get("capabilities") or {}
    instr = info.get("instructions")
    server.instructions = instr[:4096] if isinstance(instr, str) else None
    session.add(server)
    counts = await sync_tools(session, server, tools)
    return {"discover": info, "tools": counts}
