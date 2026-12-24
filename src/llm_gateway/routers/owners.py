import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.routing import APIRoute
from typing import List, Optional
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime
from ..models import APIKey, APIKeyCreate, Owner, OwnerResponse, ProviderKey, OwnerType, OwnerPermission, LLMBackend
from ..services import AuthService, OwnerService, get_auth_service, get_owner_service
from ..database import get_session
from ..pagination import pagination_params
from .admin import current_active_user, is_admin_or_manager, require_admin
from ..licensing.gate import require_gate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin-owners"])


def require_writer(user=Depends(current_active_user)):
    """Any signed-in user except VIEWER. Viewers can read their own owners and
    keys but not create, change or delete them (the Owners page is hidden from
    them, yet the API used to accept writes)."""
    role_val = user.role.value if hasattr(user.role, "value") else str(user.role)
    if not user.is_superuser and str(role_val).upper() == "VIEWER":
        raise HTTPException(status_code=403, detail="Viewers have read-only access")
    return user


# Projects (owners) management is the Licencia "projects" capability. Only the
# writes are gated: reads back the dashboard/proxy flows and every /keys route
# (API key management) stay open regardless of tier. Declared once and reused by
# each affected route so the owners->projects alias loop can copy it verbatim.
_projects_gate = [Depends(require_gate("projects"))]

class APIKeyResponse(BaseModel):
    api_key: str
    prefix: str
    owner_id: str
    scopes: List[str]
    created_at: datetime
    expires_at: Optional[datetime] = None

@router.post("/keys", response_model=APIKeyResponse)
async def create_api_key(
    key_data: APIKeyCreate,
    service: AuthService = Depends(get_auth_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_writer)
) -> APIKeyResponse:
    if not is_admin_or_manager(user):
        from sqlalchemy import select
        res = await session.execute(select(Owner).where(Owner.id == key_data.owner))
        owner_obj = res.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
            raise HTTPException(status_code=403, detail="Not authorized for this owner")

    # Check Licencia global key quota
    from ..licensing.entitlements import check_key_quota
    from sqlalchemy import select as sa_select, func
    total_keys_res = await session.execute(sa_select(func.count()).select_from(APIKey).where(APIKey.is_active == True))
    check_key_quota(total_keys_res.scalar() or 0)

    # Enforce max_keys limit
    owner_check = await session.execute(sa_select(Owner).where(Owner.id == key_data.owner))
    owner_record = owner_check.scalars().first()
    if owner_record:
        active_count_res = await session.execute(
            sa_select(func.count()).select_from(APIKey).where(
                APIKey.owner_id == key_data.owner, APIKey.is_active == True
            )
        )
        active_count = active_count_res.scalar() or 0
        if active_count >= owner_record.max_keys:
            raise HTTPException(
                status_code=400,
                detail=f"Owner '{key_data.owner}' has reached the maximum of {owner_record.max_keys} active API keys. Revoke an existing key first."
            )

    raw_key, api_key = await service.create_api_key(session, key_data)
    await session.commit()
    await session.refresh(api_key)
    return APIKeyResponse(
        api_key=raw_key,
        prefix=api_key.prefix,
        owner_id=api_key.owner_id,
        scopes=api_key.scopes,
        created_at=api_key.created_at,
        expires_at=api_key.expires_at
    )

@router.get("/keys", response_model=List[APIKey])
async def list_api_keys(
    session: AsyncSession = Depends(get_session),
    user = Depends(current_active_user),
    pagination: tuple = Depends(pagination_params),
) -> list:
    skip, limit = pagination
    from sqlalchemy import select
    if is_admin_or_manager(user):
        query = select(APIKey)
    else:
        query = select(APIKey).join(Owner, APIKey.owner_id == Owner.id).where(Owner.user_id == str(user.id))
    result = await session.execute(query.offset(skip).limit(limit))
    return result.scalars().all()

class APIKeyUpdate(BaseModel):
    monthly_budget_usd: Optional[float] = None
    # None clears the key's own limit so it inherits the project's, then the
    # gateway default; 0 makes the key unlimited for that dimension.
    rate_limit_rpm: Optional[int] = Field(default=None, ge=0)
    rate_limit_tpm: Optional[int] = Field(default=None, ge=0)
    max_concurrency: Optional[int] = Field(default=None, ge=0)


@router.patch("/keys/{prefix}", response_model=APIKey)
async def update_api_key(
    prefix: str,
    update: APIKeyUpdate,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_writer),
) -> APIKey:
    from sqlalchemy import select
    from ..models import _utcnow
    from ..services.auth_service import _key_cache

    res = await session.execute(select(APIKey).where(APIKey.prefix == prefix))
    key = res.scalars().first()
    if not key:
        raise HTTPException(status_code=404, detail="Key not found")
    if not is_admin_or_manager(user):
        res_owner = await session.execute(select(Owner).where(Owner.id == key.owner_id))
        owner_obj = res_owner.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
            raise HTTPException(status_code=403, detail="Not authorized")

    updates = update.model_dump(exclude_unset=True)
    changed = {f for f, v in updates.items() if v != getattr(key, f, None)}
    if changed and not is_admin_or_manager(user):
        # Budgets and rate limits are guard-rails set by admins/managers;
        # a key's owner must not be able to lift them on their own key.
        raise HTTPException(
            status_code=403,
            detail="Only admins or managers can change key budgets and rate limits",
        )
    for field in ("monthly_budget_usd", "rate_limit_rpm", "rate_limit_tpm", "max_concurrency"):
        if field in updates:
            setattr(key, field, updates[field])
    key.updated_at = _utcnow()
    session.add(key)
    await session.commit()
    await session.refresh(key)
    _key_cache.invalidate(key.key_hash)
    from .. import cache_bus
    from ..services.spend_service import invalidate_key_budget

    cache_bus.publish_invalidation("auth.key", key.key_hash)
    if "monthly_budget_usd" in updates:
        invalidate_key_budget(key.key_hash)
    return key


@router.delete("/keys/{prefix}")
async def revoke_api_key(
    prefix: str,
    service: AuthService = Depends(get_auth_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_writer)
) -> dict:
    from sqlalchemy import select
    if not is_admin_or_manager(user):
        res = await session.execute(select(APIKey).where(APIKey.prefix == prefix))
        key = res.scalars().first()
        if not key:
            raise HTTPException(status_code=404, detail="Key not found")
        res_owner = await session.execute(select(Owner).where(Owner.id == key.owner_id))
        owner_obj = res_owner.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
             raise HTTPException(status_code=403, detail="Not authorized")
             
    success = await service.revoke_key(session, prefix)
    if not success:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"status": "revoked"}


class RotateKeyRequest(BaseModel):
    grace_days: Optional[int] = None


@router.post("/keys/{prefix}/rotate", response_model=APIKeyResponse)
async def rotate_api_key(
    prefix: str,
    body: RotateKeyRequest = RotateKeyRequest(),
    service: AuthService = Depends(get_auth_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_writer)
) -> APIKeyResponse:
    """Rotate an API key with zero downtime.

    Mints a replacement key (same owner, scopes and quotas), keeps the old key
    valid for ``grace_days`` (default: the key's rotation_grace_days, else 7)
    so clients can switch without an outage, and marks the old key rotated.
    The new raw key is returned exactly once -- copy it now.
    """
    from sqlalchemy import select
    if not is_admin_or_manager(user):
        res = await session.execute(select(APIKey).where(APIKey.prefix == prefix))
        key = res.scalars().first()
        if not key:
            raise HTTPException(status_code=404, detail="Key not found")
        res_owner = await session.execute(select(Owner).where(Owner.id == key.owner_id))
        owner_obj = res_owner.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
            raise HTTPException(status_code=403, detail="Not authorized")

    if body.grace_days is not None and not (0 <= body.grace_days <= 90):
        raise HTTPException(status_code=422, detail="grace_days must be between 0 and 90")

    # New key counts against the same quota checks as POST /keys.
    from ..licensing.entitlements import check_key_quota
    from sqlalchemy import select as sa_select, func
    total_keys_res = await session.execute(sa_select(func.count()).select_from(APIKey).where(APIKey.is_active == True))
    check_key_quota(total_keys_res.scalar() or 0)

    try:
        result = await service.rotate_key(session, prefix, grace_days=body.grace_days)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if result is None:
        raise HTTPException(status_code=404, detail="Key not found")

    raw_key, new_key, old_key = result
    from ..audit import get_audit_logger
    get_audit_logger().log("api_key_rotated", getattr(user, "email", None), old_key.prefix, "info",
                           {"new_prefix": new_key.prefix, "owner": new_key.owner_id,
                            "grace_until": old_key.expires_at.isoformat() if old_key.expires_at else ""})
    return APIKeyResponse(
        api_key=raw_key,
        prefix=new_key.prefix,
        owner_id=new_key.owner_id,
        scopes=new_key.scopes,
        created_at=new_key.created_at,
        expires_at=new_key.expires_at,
    )

@router.get("/owners/{owner_id}/keys", response_model=List[APIKey])
async def list_owner_keys(
    owner_id: str,
    session: AsyncSession = Depends(get_session),
    user = Depends(current_active_user),
    pagination: tuple = Depends(pagination_params),
) -> list:
    skip, limit = pagination
    from sqlalchemy import select
    if not is_admin_or_manager(user):
        res = await session.execute(select(Owner).where(Owner.id == owner_id))
        owner_obj = res.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
            raise HTTPException(status_code=403, detail="Not authorized")

    result = await session.execute(
        select(APIKey).where(APIKey.owner_id == owner_id).offset(skip).limit(limit)
    )
    return result.scalars().all()

class ProviderKeyRequest(BaseModel):
    provider: str
    key: str

_OWNER_LIMIT_FIELDS = frozenset({"rate_limit_rpm", "rate_limit_tpm", "max_concurrency"})

# Quota/guard-rail fields a project owner may not change on their own project.
_ADMIN_ONLY_OWNER_FIELDS = frozenset({"max_keys", "monthly_budget_usd", "block_endpoints", "is_active"}) | _OWNER_LIMIT_FIELDS


class OwnerUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    type: Optional[OwnerType] = None
    is_active: Optional[bool] = None
    block_endpoints: Optional[bool] = None
    description: Optional[str] = None
    max_keys: Optional[int] = None
    monthly_budget_usd: Optional[float] = None
    # Project-wide limits. None clears the limit (inherit the gateway default);
    # 0 makes the project unlimited for that dimension.
    rate_limit_rpm: Optional[int] = Field(default=None, ge=0)
    rate_limit_tpm: Optional[int] = Field(default=None, ge=0)
    max_concurrency: Optional[int] = Field(default=None, ge=0)

@router.post("/owners", response_model=Owner, dependencies=_projects_gate)
async def create_owner(
    owner: Owner,
    service: OwnerService = Depends(get_owner_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_writer)
) -> Owner:
    from sqlalchemy import func, select as sa_select
    from ..licensing.entitlements import check_project_quota

    active_count_res = await session.execute(
        sa_select(func.count()).select_from(Owner).where(Owner.is_active == True)
    )
    check_project_quota(active_count_res.scalar() or 0)

    try:
        new_owner = await service.create_owner(
            session, 
            id=owner.id, 
            name=owner.name, 
            email=owner.email, 
            type=owner.type,
            user_id=owner.user_id if is_admin_or_manager(user) else str(user.id),
            description=owner.description,
            max_keys=owner.max_keys,
            is_active=owner.is_active,
            block_endpoints=owner.block_endpoints,
            monthly_budget_usd=owner.monthly_budget_usd,
            # Limits are guard-rails an admin sets, so a self-service project keeps
            # the gateway defaults at creation and inherits from there.
            rate_limit_rpm=owner.rate_limit_rpm if is_admin_or_manager(user) else None,
            rate_limit_tpm=owner.rate_limit_tpm if is_admin_or_manager(user) else None,
            max_concurrency=owner.max_concurrency if is_admin_or_manager(user) else None,
        )
        await session.commit()
        await session.refresh(new_owner)
        from ..services.owner_service import invalidate_owner_flags
        invalidate_owner_flags(new_owner.id)

        from ..services.email_service import get_email_service
        try:
            get_email_service().send_admin_alert_background(
                "New Owner Added",
                f"Name: {owner.name}\nID: {owner.id}\nType: {owner.type}"
            )
        except Exception as e:
            logger.warning("Failed to send owner alert: %s", e)
        return new_owner
    except HTTPException:
        await session.rollback()
        raise
    except ValueError as e:
        await session.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        await session.rollback()
        logger.error("Error creating owner: %s", e)
        raise HTTPException(status_code=500, detail="Internal server error while creating owner")

@router.patch("/owners/{owner_id}", response_model=Owner, dependencies=_projects_gate)
async def update_owner(
    owner_id: str,
    update: OwnerUpdate,
    service: OwnerService = Depends(get_owner_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_writer)
) -> Owner:
    updates = update.model_dump(exclude_unset=True)
    if not is_admin_or_manager(user):
        from sqlalchemy import select
        res = await session.execute(select(Owner).where(Owner.id == owner_id))
        owner_obj = res.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
            raise HTTPException(status_code=403, detail="Not authorized")
        # The edit form resends every field; only an actual change is refused.
        restricted = sorted(
            f for f in set(updates) & _ADMIN_ONLY_OWNER_FIELDS
            if updates[f] != getattr(owner_obj, f, None)
        )
        if restricted:
            raise HTTPException(
                status_code=403,
                detail=f"Only admins or managers can change: {', '.join(restricted)}",
            )
    owner = await service.update_owner(session, owner_id, updates)
    if not owner:
        raise HTTPException(status_code=404, detail="Owner not found")
    await session.commit()
    await session.refresh(owner)
    if set(updates) & _OWNER_LIMIT_FIELDS:
        from ..services.limits_service import invalidate_owner
        invalidate_owner(owner_id)
    if "monthly_budget_usd" in updates:
        from ..services.spend_service import invalidate_owner_budget
        invalidate_owner_budget(owner_id)
    if "block_endpoints" in updates:
        from ..services.owner_service import invalidate_owner_flags
        invalidate_owner_flags(owner_id)
    return owner

@router.post("/owners/{owner_id}/keys", response_model=ProviderKey)
async def set_provider_key(
    owner_id: str,
    req: ProviderKeyRequest,
    service: OwnerService = Depends(get_owner_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_writer)
) -> ProviderKey:
    if not is_admin_or_manager(user):
        from sqlalchemy import select
        res = await session.execute(select(Owner).where(Owner.id == owner_id))
        owner_obj = res.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
            raise HTTPException(status_code=403, detail="Not authorized")
    new_key = await service.set_provider_key(session, owner_id, req.provider, req.key)
    await session.commit()
    await session.refresh(new_key)
    return new_key

@router.get("/owners", response_model=List[OwnerResponse])
async def list_owners(
    service: OwnerService = Depends(get_owner_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(current_active_user),
    pagination: tuple = Depends(pagination_params),
) -> list:
    skip, limit = pagination
    if is_admin_or_manager(user):
        return await service.list_owners(session, skip=skip, limit=limit)
    from sqlalchemy import select
    result = await session.execute(
        select(Owner).where(Owner.user_id == str(user.id)).offset(skip).limit(limit)
    )
    return list(result.scalars().all())

@router.delete("/owners/{owner_id}", dependencies=_projects_gate)
async def delete_owner(
    owner_id: str,
    service: OwnerService = Depends(get_owner_service),
    session: AsyncSession = Depends(get_session),
    user = Depends(require_writer)
) -> dict:
    if not is_admin_or_manager(user):
        from sqlalchemy import select
        res = await session.execute(select(Owner).where(Owner.id == owner_id))
        owner_obj = res.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
            raise HTTPException(status_code=403, detail="Not authorized to delete.")
    await service.delete_owner(session, owner_id)
    await session.commit()
    from ..services.owner_service import invalidate_owner_flags
    invalidate_owner_flags(owner_id)
    return {"status": "deleted"}

class OwnerPermissionCreate(BaseModel):
    backend_name: str
    allowed_models: List[str] = ["*"]
    allowed_endpoints: List[str] = ["*"]

@router.post(
    "/owners/{owner_id}/permissions",
    response_model=OwnerPermission,
    dependencies=_projects_gate,
)
async def create_owner_permission(
    owner_id: str,
    perm_data: OwnerPermissionCreate,
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin)
) -> OwnerPermission:
    from sqlalchemy import select
    res = await session.execute(select(LLMBackend).where(LLMBackend.name == perm_data.backend_name))
    if not res.scalars().first():
        raise HTTPException(status_code=404, detail="Backend not found")
    owner_res = await session.execute(select(Owner).where(Owner.id == owner_id))
    owner = owner_res.scalars().first()
    if not owner:
        raise HTTPException(status_code=404, detail="Owner not found")
    # allowed_endpoints is no longer enforced at the owner-permission level.
    # Endpoint-type auth is handled by API key scopes in PolicyMiddleware.
    new_perm = OwnerPermission(
        owner_id=owner_id,
        backend_name=perm_data.backend_name,
        allowed_models=perm_data.allowed_models,
        allowed_endpoints=["*"],
    )
    session.add(new_perm)
    await session.commit()
    await session.refresh(new_perm)
    from ..proxy_helpers import invalidate_owner_permissions

    invalidate_owner_permissions(owner_id)
    return new_perm

@router.get("/owners/{owner_id}/permissions", response_model=List[OwnerPermission])
async def list_owner_permissions(
    owner_id: str,
    session: AsyncSession = Depends(get_session),
    user = Depends(current_active_user),
    pagination: tuple = Depends(pagination_params),
) -> list:
    skip, limit = pagination
    if not is_admin_or_manager(user):
        from sqlalchemy import select
        res = await session.execute(select(Owner).where(Owner.id == owner_id))
        owner_obj = res.scalars().first()
        if not owner_obj or owner_obj.user_id != str(user.id):
            raise HTTPException(status_code=403, detail="Not authorized")
    from sqlalchemy import select
    result = await session.execute(
        select(OwnerPermission).where(OwnerPermission.owner_id == owner_id).offset(skip).limit(limit)
    )
    return result.scalars().all()

@router.delete(
    "/owners/{owner_id}/permissions/{permission_id}",
    dependencies=_projects_gate,
)
async def delete_owner_permission(
    owner_id: str,
    permission_id: int,
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin)
) -> dict:
    from sqlalchemy import select
    result = await session.execute(select(OwnerPermission).where(
        OwnerPermission.id == permission_id,
        OwnerPermission.owner_id == owner_id
    ))
    perm = result.scalars().first()
    if not perm:
        raise HTTPException(status_code=404, detail="Permission not found")
    await session.delete(perm)
    await session.commit()
    from ..proxy_helpers import invalidate_owner_permissions

    invalidate_owner_permissions(owner_id)
    return {"status": "deleted"}


# "Owners" are presented as "Projects" (a project holds API keys, a budget and
# backend access; users are the people who sign in). Every /admin/owners route
# is also served at /admin/projects with the same handler and guards.
# /admin/owners stays for existing API clients and is marked deprecated in
# the OpenAPI schema.
for _route in list(router.routes):
    if isinstance(_route, APIRoute) and _route.path.startswith("/admin/owners"):
        # route.path already includes the router prefix; add_api_route adds it again.
        router.add_api_route(
            _route.path[len(router.prefix):].replace("/owners", "/projects", 1),
            _route.endpoint,
            methods=sorted(_route.methods),
            response_model=_route.response_model,
            status_code=_route.status_code,
            # Copy the guard stack too, otherwise /admin/projects would dodge the
            # license gate (and require_writer/require_admin) that /admin/owners enforces.
            dependencies=list(_route.dependencies),
            name=f"{_route.name}__project",
            tags=["admin-projects"],
        )
        _route.deprecated = True
