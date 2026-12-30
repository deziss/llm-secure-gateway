import secrets
import hashlib
import logging
from typing import Any, Awaitable, Callable, Optional
from datetime import datetime, timezone, timedelta
from sqlmodel import select
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from ..background import spawn
from ..models import APIKey, APIKeyCreate
from ..cache import TTLCache
from .. import cache_bus

logger = logging.getLogger(__name__)

# Cache validated API keys for 60s to avoid hashing + DB query per request.
# Trade-off: a revoked key stays valid for up to 60s.  Acceptable for most
# deployments; set TTL lower if instant revocation matters.
_key_cache = TTLCache(ttl_seconds=60.0, max_size=2048)
cache_bus.register("auth.key", _key_cache)

# Expiry webhooks: at most one per key and kind per day. Validation misses the
# cache about once a minute for a busy key, and must not notify each time.
_NOTICE_TTL_S = 86400
_notice_cache = TTLCache(ttl_seconds=_NOTICE_TTL_S, max_size=8192)


def _is_expired(key: APIKey) -> bool:
    return bool(key.expires_at) and datetime.now(timezone.utc).replace(tzinfo=None) > key.expires_at


def _notify_once(kind: str, key_hash: str, send: Callable[[], Awaitable[Any]]) -> None:
    """Send an expiry webhook in the background unless it already went out today."""
    notice = f"{kind}:{key_hash}"
    if _notice_cache.get(notice)[0]:
        return
    _notice_cache.set(notice, True)
    spawn(_send_notice(notice, send), name=f"webhook:key_{kind}")


async def _send_notice(notice: str, send: Callable[[], Awaitable[Any]]) -> None:
    """Claim the notice cluster-wide when Redis is configured, then send it."""
    try:
        from .dataplane_sync import get_redis_client

        client = await get_redis_client()
        if client is not None and not await client.set(
            f"gw:key-notice:{notice}", "1", nx=True, ex=_NOTICE_TTL_S
        ):
            return  # another replica already sent it
    except Exception as exc:
        logger.debug("key notice claim skipped, sending anyway: %s", exc)
    await send()


def _notify_expired(key_hash: str, key: APIKey) -> None:
    from ..webhooks import notify_key_expired

    prefix, owner = key.prefix, key.owner_id
    _notify_once("expired", key_hash, lambda: notify_key_expired(prefix, owner))


class AuthService:
    def _hash_key(self, key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()

    async def create_api_key(self, session: AsyncSession, data: APIKeyCreate) -> tuple[str, APIKey]:
        raw_key = f"sk-gateway-{secrets.token_urlsafe(32)}"
        key_hash = self._hash_key(raw_key)

        # Apply auto-rotation policy if no explicit expiry was provided
        expires_at = data.expires_at
        if expires_at is None:
            try:
                from .config_service import get_config_service
                import os
                config = get_config_service()
                days_str = await config.get_setting(
                    session, "KEY_EXPIRY_DAYS",
                    os.getenv("KEY_EXPIRY_DAYS", "0"),
                )
                days = int(days_str)
                if days > 0:
                    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=days)
            except Exception as exc:
                logger.warning("Failed to read KEY_EXPIRY_DAYS: %s", exc)

        api_key = APIKey(
            key_hash=key_hash,
            prefix=raw_key[:15] + "...",
            owner_id=data.owner,
            scopes=data.scopes,
            expires_at=expires_at,
            rate_limit_rpm=data.rate_limit_rpm,
            rate_limit_tpm=getattr(data, "rate_limit_tpm", None),
            max_concurrency=getattr(data, "max_concurrency", None),
            monthly_budget_usd=getattr(data, "monthly_budget_usd", None),
            rotate_interval_days=getattr(data, "rotate_interval_days", None),
            rotation_grace_days=max(0, int(getattr(data, "rotation_grace_days", 7) or 7)),
        )
        session.add(api_key)
        return raw_key, api_key

    async def validate_key(self, session: AsyncSession, raw_key: str) -> Optional[APIKey]:
        key_hash = self._hash_key(raw_key)

        # Fast path: return cached result
        hit, cached = _key_cache.get(key_hash)
        if hit:
            # The key may have expired since it was cached.
            if cached is not None and _is_expired(cached):
                _key_cache.set(key_hash, None)
                _notify_expired(key_hash, cached)
                return None
            return cached  # may be None (negative cache)

        # Slow path: DB lookup
        result = await session.execute(select(APIKey).where(APIKey.key_hash == key_hash))
        key = result.scalars().first()

        if not key or not key.is_active:
            _key_cache.set(key_hash, None)
            return None

        if _is_expired(key):
            _key_cache.set(key_hash, None)
            _notify_expired(key_hash, key)
            return None

        if key.expires_at:
            # Warn if expiring within 7 days
            days_left = (key.expires_at - datetime.now(timezone.utc).replace(tzinfo=None)).days
            if 0 < days_left <= 7:
                from ..webhooks import notify_key_expiring

                prefix, owner = key.prefix, key.owner_id
                _notify_once("expiring", key_hash, lambda: notify_key_expiring(prefix, owner, days_left))

        _key_cache.set(key_hash, key)
        return key

    async def _copy_mcp_key_rules(self, session: AsyncSession, old_key_hash: str, new_key_hash: str) -> None:
        """The replacement key keeps the old key's MCP tool permissions.

        Runs inside the rotation transaction, in a SAVEPOINT, so a database
        without the MCP tables (pre-028) rotates exactly as before.
        """
        await session.flush()
        try:
            from ..mcp.governance import copy_key_rules

            async with session.begin_nested():
                await copy_key_rules(session, old_key_hash, new_key_hash)
        except Exception as exc:
            logger.warning("MCP permission copy on key rotation skipped: %s", exc)

    async def rotate_key(self, session: AsyncSession, prefix: str,
                         grace_days: Optional[int] = None) -> tuple[str, APIKey, APIKey] | None:
        """Rotate an API key: issue a replacement and put the old key in a grace window.

        The new key inherits owner, scopes, quotas, budgets and rotation policy.
        The old key stays valid for ``grace_days`` more days (zero-downtime
        overlap), is marked rotated, and both cache entries are handled so the
        switch takes effect promptly. Returns (raw_new_key, new_key, old_key)
        or None when the prefix is unknown. The raw key is shown exactly once.
        """
        result = await session.execute(select(APIKey).where(APIKey.prefix == prefix))
        old = result.scalars().first()
        if not old:
            return None
        if not old.is_active:
            raise ValueError("Key is already revoked")
        if old.rotated_at is not None:
            raise ValueError("Key was already rotated; rotate the current key instead")

        grace = grace_days if grace_days is not None and grace_days >= 0 else max(1, int(old.rotation_grace_days or 7))
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        rotate_interval = old.rotate_interval_days
        old_key_hash = old.key_hash
        old_prefix = old.prefix
        old_owner = old.owner_id

        # Old key: grace-window expiry (max of remaining life and grace).
        old_grace_until = now + timedelta(days=grace)
        old_expires_at = old.expires_at
        if old_expires_at is None or old_expires_at > old_grace_until:
            old_expires_at = old_grace_until

        # Claim the old key first, atomically. Only the caller whose conditional
        # UPDATE flips rotated_at from NULL wins (rowcount == 1); a concurrent
        # rotation on another replica sees rowcount 0 and creates nothing. The
        # claim and the replacement key share one transaction, so a failure
        # rolls the claim back and the old key stays rotatable.
        claim = await session.execute(
            update(APIKey)
            .where(APIKey.key_hash == old_key_hash)
            .where(APIKey.rotated_at.is_(None))
            .where(APIKey.is_active == True)  # noqa: E712
            .values(rotated_at=now, rotate_interval_days=None, expires_at=old_expires_at)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount != 1:
            await session.rollback()
            raise ValueError("Key was already rotated; rotate the current key instead")

        try:
            data = APIKeyCreate(
                owner=old_owner,
                scopes=list(old.scopes or []),
                rate_limit_rpm=old.rate_limit_rpm,
                rate_limit_tpm=old.rate_limit_tpm,
                max_concurrency=old.max_concurrency,
                monthly_budget_usd=old.monthly_budget_usd,
                rotate_interval_days=rotate_interval,
                rotation_grace_days=grace,
            )
            raw_new, new = await self.create_api_key(session, data)
            new.rotated_from = old_prefix
            # A rotated key keeps the rotation policy, not the KEY_EXPIRY_DAYS default,
            # unless no policy exists (then create_api_key's default stands).
            if rotate_interval:
                new.expires_at = now + timedelta(days=int(rotate_interval))
            elif old.expires_at is None:
                new.expires_at = None
            session.add(new)
            await self._copy_mcp_key_rules(session, old_key_hash, new.key_hash)
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        await session.refresh(old)
        await session.refresh(new)

        # Invalidate the old key's cached validation so the new expiry applies at once.
        _key_cache.invalidate(old_key_hash)
        cache_bus.publish_invalidation("auth.key", old_key_hash)

        from ..webhooks import notify_key_rotated

        spawn(
            notify_key_rotated(old_prefix, new.prefix, old_owner, grace, auto=False),
            name="webhook:key_rotated",
        )

        return raw_new, new, old

    async def revoke_key(self, session: AsyncSession, prefix: str) -> bool:
        result = await session.execute(select(APIKey).where(APIKey.prefix == prefix))
        key = result.scalars().first()

        if key:
            key.is_active = False
            session.add(key)
            await session.commit()
            # Invalidate cache immediately on revoke
            _key_cache.invalidate(key.key_hash)
            cache_bus.publish_invalidation("auth.key", key.key_hash)
            return True
        return False


auth_service = AuthService()


def get_auth_service() -> AuthService:
    return auth_service
