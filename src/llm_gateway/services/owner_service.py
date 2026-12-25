import os
import logging
from typing import Dict, List, Optional
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession
from cryptography.fernet import Fernet

from .. import cache_bus
from ..cache import TTLCache
from ..models import Owner, OwnerType, ProviderKey

logger = logging.getLogger(__name__)

# Cache encrypted provider BYOK tokens (or None for negative lookup) so hot
# proxy requests avoid querying providerkey on every call while never keeping
# plaintext keys in the cache.
_provider_key_cache = TTLCache(ttl_seconds=30.0, max_size=2048)
cache_bus.register("owner.provider_keys", _provider_key_cache)

# Cache Owner hot-path flags (block_endpoints) so warm proxy requests avoid
# querying the owner table on every call while cache_bus keeps replicas coherent.
_owner_flags_cache = TTLCache(ttl_seconds=30.0, max_size=2048)
cache_bus.register("owner.flags", _owner_flags_cache)


def invalidate_provider_key(owner_id: str, provider: str) -> None:
    cache_key = f"{owner_id}:{provider}"
    _provider_key_cache.invalidate(cache_key)
    cache_bus.publish_invalidation("owner.provider_keys", cache_key)


def invalidate_owner_flags(owner_id: Optional[str] = None) -> None:
    """Invalidate cached owner flags for one owner (or all when None)."""
    if owner_id is None:
        _owner_flags_cache.clear()
    else:
        _owner_flags_cache.invalidate(owner_id)
    cache_bus.publish_invalidation("owner.flags", owner_id)


async def get_owner_block_endpoints(session: AsyncSession, owner_id: str) -> bool:
    """Return Owner.block_endpoints through the shared TTL cache.

    Returns False when the owner does not exist (matching
    ``if owner_obj and getattr(owner_obj, "block_endpoints", True):``).
    """
    if not owner_id or owner_id == "anonymous":
        return False
    hit, block = _owner_flags_cache.get(owner_id)
    if hit:
        return bool(block)
    result = await session.execute(
        select(Owner.block_endpoints).where(Owner.id == owner_id)
    )
    row = result.first()
    if row is None:
        block = False
    else:
        val = row[0]
        block = True if val is None else bool(val)
    _owner_flags_cache.set(owner_id, block)
    return block


_NULLABLE_OWNER_FIELDS = frozenset({
    "monthly_budget_usd", "description", "email",
    # A project limit set back to NULL means "inherit the gateway default"
    # again, so clearing it must be possible.
    "rate_limit_rpm", "rate_limit_tpm", "max_concurrency",
})


class OwnerService:
    def __init__(self):
        raw_key = os.getenv("ENCRYPTION_KEY")
        if not raw_key:
            raise RuntimeError(
                "ENCRYPTION_KEY environment variable is required but not set. "
                "Generate one with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            )
        self.fernet = Fernet(raw_key.encode() if isinstance(raw_key, str) else raw_key)

    def encrypt(self, data: str) -> str:
        return self.fernet.encrypt(data.encode()).decode()

    def decrypt(self, token: str) -> str:
        return self.fernet.decrypt(token.encode()).decode()

    async def create_owner(
        self,
        session: AsyncSession,
        id: str,
        name: str,
        email: str = None,
        type: OwnerType = OwnerType.USER,
        **kwargs,
    ) -> Owner:
        existing = await session.get(Owner, id)
        if existing:
            raise ValueError(f"Owner with id '{id}' already exists")
        owner = Owner(id=id, name=name, email=email, type=type, **kwargs)
        session.add(owner)
        return owner

    async def get_owner(self, session: AsyncSession, id: str) -> Optional[Owner]:
        return await session.get(Owner, id)

    async def update_owner(self, session: AsyncSession, id: str, updates: Dict) -> Optional[Owner]:
        owner = await self.get_owner(session, id)
        if not owner:
            return None
        for key, value in updates.items():
            if not hasattr(owner, key):
                continue
            if value is not None or key in _NULLABLE_OWNER_FIELDS:
                setattr(owner, key, value)
        session.add(owner)
        return owner

    async def set_provider_key(self, session: AsyncSession, owner_id: str, provider: str, key: str) -> ProviderKey:
        from sqlalchemy.exc import IntegrityError

        encrypted = self.encrypt(key)
        result = await session.execute(
            select(ProviderKey).where(ProviderKey.owner_id == owner_id, ProviderKey.provider_id == provider)
        )
        existing = result.scalars().first()
        if existing:
            existing.encrypted_key = encrypted
            session.add(existing)
            pk = existing
            await session.commit()
            await session.refresh(pk)
        else:
            pk = ProviderKey(owner_id=owner_id, provider_id=provider, encrypted_key=encrypted)
            session.add(pk)
            try:
                await session.commit()
                await session.refresh(pk)
            except IntegrityError:
                await session.rollback()
                retry = await session.execute(
                    select(ProviderKey).where(
                        ProviderKey.owner_id == owner_id,
                        ProviderKey.provider_id == provider,
                    )
                )
                pk = retry.scalars().first()
                if not pk:
                    raise
                pk.encrypted_key = encrypted
                session.add(pk)
                await session.commit()
                await session.refresh(pk)
        invalidate_provider_key(owner_id, provider)

        # Auto-detect and populate provider model rates from catalog
        try:
            from .pricing_catalog import auto_seed_pricing_for_provider
            await auto_seed_pricing_for_provider(session, provider)
        except Exception as exc:
            logger.warning("Could not auto-seed pricing for provider %s: %s", provider, exc)

        return pk

    async def get_decrypted_key(self, session: AsyncSession, owner_id: str, provider: str) -> Optional[str]:
        cache_key = f"{owner_id}:{provider}"
        hit, encrypted = _provider_key_cache.get(cache_key)
        if not hit:
            result = await session.execute(
                select(ProviderKey).where(ProviderKey.owner_id == owner_id, ProviderKey.provider_id == provider)
            )
            pk = result.scalars().first()
            encrypted = pk.encrypted_key if pk else None
            _provider_key_cache.set(cache_key, encrypted)
        if encrypted:
            return self.decrypt(encrypted)
        return None

    async def list_owners(
        self, session: AsyncSession, *, skip: int = 0, limit: int = 50
    ) -> List[Owner]:
        query = select(Owner).offset(skip).limit(limit)
        result = await session.execute(query)
        return list(result.scalars().all())

    async def delete_owner(self, session: AsyncSession, id: str) -> None:
        owner = await self.get_owner(session, id)
        if owner:
            await session.delete(owner)


def _make_owner_service() -> OwnerService:
    try:
        return OwnerService()
    except RuntimeError as e:
        logger.error(str(e))
        raise


owner_service = _make_owner_service()


def get_owner_service() -> OwnerService:
    return owner_service
