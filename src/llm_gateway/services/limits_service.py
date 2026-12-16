"""Rate-limit resolution: API key → project → gateway default.

A limit reads as ``None`` when it is inherited, ``0`` when it is explicitly
unlimited, and any positive integer when it applies. The tiers are resolved in
that order, so a key can be tightened below its project, and a project holds
every key in it to a shared ceiling:

    key value  →  project (Owner) value  →  gateway default (SystemSetting)

Gateway defaults live in the ``SystemSetting`` table (admin-editable, 30 s
cached) with env fallbacks: ``DEFAULT_RATE_LIMIT_RPM`` (60),
``DEFAULT_RATE_LIMIT_TPM`` (0 = unlimited) and ``DEFAULT_MAX_CONCURRENCY``
(0 = unlimited).

Project limits are read through a short TTL cache because the proxy hot path
only knows the ``owner_id`` string; without ``REDIS_URL`` the cache is per
replica (like the limiter buckets themselves), and an admin edit busts it on
every replica through ``cache_bus``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.ext.asyncio import AsyncSession

from .. import cache_bus
from ..cache import TTLCache

logger = logging.getLogger(__name__)

#: Admin-editable global defaults, with their env fallback and allowed range.
GLOBAL_DEFAULTS: dict[str, tuple[str, int, int]] = {
    "DEFAULT_RATE_LIMIT_RPM": ("60", 0, 10_000_000),
    "DEFAULT_RATE_LIMIT_TPM": ("0", 0, 1_000_000_000),
    "DEFAULT_MAX_CONCURRENCY": ("0", 0, 100_000),
}

_owner_cache = TTLCache(ttl_seconds=60.0, max_size=512)
cache_bus.register("limits.owner", _owner_cache)


@dataclass(frozen=True)
class EffectiveLimits:
    """The limits a request is actually held to, after resolving all three tiers."""

    rpm: int = 0
    tpm: int = 0
    concurrency: int = 0


def _positive(value: object) -> Optional[int]:
    """Normalise a stored limit: only a positive int is a limit; anything else inherits."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _resolve(stored: object, fallback: int) -> int:
    """A stored positive int wins; 0 asked for unlimited; anything else takes the fallback."""
    if isinstance(stored, bool) or not isinstance(stored, int):
        return fallback
    return stored if stored >= 0 else fallback


async def global_defaults(session: Optional["AsyncSession"] = None) -> EffectiveLimits:
    """Gateway-wide default limits from SystemSetting, falling back to the environment."""
    import os
    from contextlib import nullcontext

    from .config_service import get_config_service

    ctx = nullcontext(session) if session is not None else _session()
    out: dict[str, int] = {}
    try:
        async with ctx as sess:
            config = get_config_service()
            for key, (env_default, _lo, _hi) in GLOBAL_DEFAULTS.items():
                raw = await config.get_setting(sess, key, os.getenv(key, env_default))
                out[key] = _clamp(key, raw, env_default)
    except Exception as exc:  # noqa: BLE001 - a broken settings read must not break requests
        logger.warning("Failed to read default rate limits (%s); using env defaults", exc)
        for key, (env_default, _lo, _hi) in GLOBAL_DEFAULTS.items():
            out[key] = _clamp(key, os.getenv(key, env_default), env_default)
    return EffectiveLimits(
        rpm=out["DEFAULT_RATE_LIMIT_RPM"],
        tpm=out["DEFAULT_RATE_LIMIT_TPM"],
        concurrency=out["DEFAULT_MAX_CONCURRENCY"],
    )


def _clamp(key: str, raw: object, env_default: str) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = int(env_default)
    _fallback, lo, hi = GLOBAL_DEFAULTS[key]
    if value < 0:
        value = 0
    return min(value, hi) if hi else value


def _session():
    from ..database import _async_session

    return _async_session()


async def owner_limits(
    owner_id: str, session: Optional["AsyncSession"] = None
) -> Optional[tuple[Optional[int], Optional[int], Optional[int]]]:
    """(rate_limit_rpm, rate_limit_tpm, max_concurrency) for a project, or None if unknown.

    Missing projects are cached too, so an owner id that has no Owner row (a UI
    session id, a Spiffe id) costs one query rather than one per request.
    """
    hit, cached = _owner_cache.get(owner_id)
    if hit:
        return cached

    from contextlib import nullcontext

    try:
        async with (_session() if session is None else nullcontext(session)) as sess:
            row = await _owner_row(sess, owner_id)
    except Exception as exc:  # noqa: BLE001 - limits stay inherited if the lookup fails
        logger.warning("Failed to read project limits for %s (%s)", owner_id, exc)
        return None
    value = tuple(row) if row else None
    _owner_cache.set(owner_id, value)
    return value


async def _owner_row(session: "AsyncSession", owner_id: str):
    from sqlalchemy import select

    from ..models import Owner

    return (
        await session.execute(
            select(Owner.rate_limit_rpm, Owner.rate_limit_tpm, Owner.max_concurrency).where(
                Owner.id == owner_id
            )
        )
    ).first()


def invalidate_owner(owner_id: str) -> None:
    """Drop this project's cached limits here and on every other replica."""
    _owner_cache.invalidate(owner_id)
    cache_bus.publish_invalidation("limits.owner", owner_id)


async def resolve_key_limits(
    request_owner_id: Optional[str], key: object, session: Optional["AsyncSession"] = None
) -> EffectiveLimits:
    """Resolve the limits for one request from its API key row and its project.

    ``key`` is whatever auth parked on ``request.state.user`` (an ``APIKey`` row
    or an MCP principal); missing attributes simply inherit.
    """
    defaults = await global_defaults(session)
    proj = await owner_limits(request_owner_id, session) if request_owner_id else None
    proj_rpm, proj_tpm, proj_conc = (proj if proj else (None, None, None))

    # A key-level limit of its own wins; otherwise the project's; otherwise the default.
    rpm = _resolve(getattr(key, "rate_limit_rpm", None), _resolve(proj_rpm, defaults.rpm))
    tpm = _resolve(getattr(key, "rate_limit_tpm", None), _resolve(proj_tpm, defaults.tpm))
    concurrency = _resolve(
        getattr(key, "max_concurrency", None), _resolve(proj_conc, defaults.concurrency)
    )
    return EffectiveLimits(rpm=rpm, tpm=tpm, concurrency=concurrency)


async def project_only_limits(
    owner_id: Optional[str], session: Optional["AsyncSession"] = None
) -> Optional[EffectiveLimits]:
    """The project tier alone — its own ceiling, or None when the project sets none.

    Used by the proxy to count a whole project against its shared buckets while
    the key tiers keep their own (already resolved) limits.
    """
    proj = await owner_limits(owner_id, session) if owner_id else None
    if not proj or not any(_positive(v) for v in proj):
        return None
    rpm, tpm, conc = proj
    return EffectiveLimits(rpm=_positive(rpm) or 0, tpm=_positive(tpm) or 0, concurrency=_positive(conc) or 0)
