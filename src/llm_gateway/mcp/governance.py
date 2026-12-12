"""Who may use which MCP tool.

Modelled on ``proxy_helpers.check_owner_permissions``. Rules attach to an API
key (by key hash) or to an owner/project, optionally to one server, and name a
tool exactly, by prefix (``read_*``) or all (``*``).

Decision for (key, owner, server, tool):

1. A matching **deny** at the key or the owner level denies. Deny wins, so a
   key-level allow cannot reopen what the project closed.
2. Otherwise a matching **allow** at the key level, then the owner level, allows.
3. Otherwise the server's ``default_effect`` decides (``deny`` by default).

A denied tool is indistinguishable from an unknown one: it is left out of
``tools/list`` and a ``tools/call`` gets the same "Unknown tool" error.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

from sqlalchemy import or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import cache_bus
from ..cache import TTLCache
from .models import McpToolPermission

SUBJECT_KEY = "key"
SUBJECT_OWNER = "owner"
EFFECTS = ("allow", "deny")

_rules_cache = TTLCache(ttl_seconds=15.0, max_size=2048)
cache_bus.register("mcp.permissions", _rules_cache)


def invalidate_rules_cache() -> None:
    _rules_cache.clear()
    cache_bus.publish_invalidation("mcp.permissions")


def tool_matches(pattern: str, tool: str) -> bool:
    if pattern == "*" or pattern == tool:
        return True
    if pattern.endswith("*"):
        return tool.startswith(pattern[:-1])
    return False


@dataclass(frozen=True)
class Rule:
    server_id: Optional[int]
    tool: str
    effect: str

    def applies(self, server_id: int, tool: str) -> bool:
        return (self.server_id is None or self.server_id == server_id) and tool_matches(self.tool, tool)


@dataclass
class RuleSet:
    key_rules: list[Rule] = field(default_factory=list)
    owner_rules: list[Rule] = field(default_factory=list)

    def decide(self, server_id: int, server_default: str, tool: str) -> bool:
        key = [r for r in self.key_rules if r.applies(server_id, tool)]
        owner = [r for r in self.owner_rules if r.applies(server_id, tool)]
        if any(r.effect == "deny" for r in key) or any(r.effect == "deny" for r in owner):
            return False
        if any(r.effect == "allow" for r in key) or any(r.effect == "allow" for r in owner):
            return True
        return (server_default or "deny") == "allow"


def _rules(rows: Iterable[McpToolPermission], subject_type: str) -> list[Rule]:
    return [
        Rule(server_id=r.server_id, tool=r.tool or "*", effect=r.effect if r.effect in EFFECTS else "deny")
        for r in rows
        if r.subject_type == subject_type
    ]


async def load_rules(session: AsyncSession, *, key_hash: Optional[str], owner_id: Optional[str]) -> RuleSet:
    """Every rule for this key and its owner, cached briefly (invalidated on change)."""
    cache_key = f"{key_hash or '-'}|{owner_id or '-'}"
    hit, cached = _rules_cache.get(cache_key)
    if hit:
        return cached
    conds = []
    if key_hash:
        conds.append((McpToolPermission.subject_type == SUBJECT_KEY) & (McpToolPermission.subject_id == key_hash))
    if owner_id:
        conds.append((McpToolPermission.subject_type == SUBJECT_OWNER) & (McpToolPermission.subject_id == owner_id))
    rows: list[McpToolPermission] = []
    if conds:
        rows = list((await session.execute(select(McpToolPermission).where(or_(*conds)))).scalars().all())
    rs = RuleSet(key_rules=_rules(rows, SUBJECT_KEY), owner_rules=_rules(rows, SUBJECT_OWNER))
    _rules_cache.set(cache_key, rs)
    return rs


async def check_mcp_tool_permission(session: AsyncSession, *, key_hash: Optional[str], owner_id: Optional[str],
                                    server, tool_name: str, rules: Optional[RuleSet] = None) -> bool:
    """True when the caller may see and call ``tool_name`` on ``server``."""
    rs = rules or await load_rules(session, key_hash=key_hash, owner_id=owner_id)
    return rs.decide(server.id, getattr(server, "default_effect", "deny"), tool_name)


async def copy_key_rules(session: AsyncSession, old_key_hash: str, new_key_hash: str) -> int:
    """Duplicate per-key rules onto a rotated key (same transaction as the rotation)."""
    rows = (
        await session.execute(
            select(McpToolPermission).where(
                McpToolPermission.subject_type == SUBJECT_KEY, McpToolPermission.subject_id == old_key_hash
            )
        )
    ).scalars().all()
    for r in rows:
        session.add(
            McpToolPermission(
                subject_type=SUBJECT_KEY, subject_id=new_key_hash, server_id=r.server_id,
                tool=r.tool, effect=r.effect, created_by=r.created_by,
            )
        )
    if rows:
        invalidate_rules_cache()
    return len(rows)
