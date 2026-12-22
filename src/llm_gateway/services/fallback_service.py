"""Cross-provider fallback chain and model alias resolution.

Resolves virtual model aliases to real backend+model pairs, and provides
cross-provider failover when a target returns 429/5xx.
"""

import logging
from typing import Optional, Tuple, List, Dict

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .. import cache_bus
from ..cache import TTLCache
from ..models import ModelAlias, FallbackChain

logger = logging.getLogger(__name__)

# Model aliases change infrequently; cache both hits and misses (negative
# caching) so every warm proxy request skips the alias lookup query.
_alias_cache = TTLCache(ttl_seconds=30.0, max_size=512)
cache_bus.register("config.aliases", _alias_cache)


def invalidate_alias(alias_name: Optional[str] = None) -> None:
    """Drop one cached model alias (or all aliases when ``alias_name`` is None)."""
    if alias_name is None:
        _alias_cache.clear()
    else:
        _alias_cache.invalidate(alias_name)
    cache_bus.publish_invalidation("config.aliases", alias_name)


async def resolve_alias(
    session: AsyncSession, model_name: str
) -> Tuple[Optional[str], str, Optional[int]]:
    """Resolve a model alias to (backend_name, real_model, fallback_chain_id).

    Returns (None, model_name, None) if no alias is found (pass-through).
    """
    hit, cached = _alias_cache.get(model_name)
    if hit:
        return cached

    result = await session.execute(
        select(ModelAlias).where(ModelAlias.alias == model_name)
    )
    alias = result.scalars().first()
    if alias and hasattr(alias, 'backend_name') and isinstance(alias.backend_name, str):
        logger.info(
            "Alias '%s' resolved -> backend='%s' model='%s' chain_id=%s",
            model_name,
            alias.backend_name,
            alias.model_name,
            alias.fallback_chain_id,
        )
        resolved = (alias.backend_name, alias.model_name, alias.fallback_chain_id)
        _alias_cache.set(model_name, resolved)
        return resolved
    # Negative cache so unknown/non-alias models don't re-query on every request.
    if not isinstance(alias, ModelAlias):
        resolved = (None, model_name, None)
        _alias_cache.set(model_name, resolved)
        return resolved
    return None, model_name, None


async def get_fallback_chain(
    session: AsyncSession, chain_id: int
) -> Optional[FallbackChain]:
    """Load a fallback chain by ID."""
    result = await session.execute(
        select(FallbackChain).where(FallbackChain.id == chain_id)
    )
    return result.scalars().first()


async def get_chain_targets(
    session: AsyncSession, chain_id: int
) -> List[Dict]:
    """Return the ordered list of targets for a fallback chain."""
    chain = await get_fallback_chain(session, chain_id)
    if chain and chain.targets:
        return chain.targets
    return []


def rank_fallback_targets(targets: list[dict]) -> list[dict]:
    """Sort fallback targets by priority ascending (1 = highest priority)."""
    return sorted(targets, key=lambda t: t.get("priority", 100))



async def list_aliases(session: AsyncSession) -> List[ModelAlias]:
    """Return all model aliases."""
    result = await session.execute(select(ModelAlias))
    return list(result.scalars().all())


async def list_chains(session: AsyncSession) -> List[FallbackChain]:
    """Return all fallback chains."""
    result = await session.execute(select(FallbackChain))
    return list(result.scalars().all())
