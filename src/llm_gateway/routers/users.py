from fastapi import APIRouter, Depends, HTTPException
from typing import List, Optional
from datetime import datetime, timezone
from pydantic import BaseModel
import uuid
from sqlalchemy.ext.asyncio import AsyncSession
from ..auth.models import Role, User
from ..models import InviteCode
from ..database import get_session
from ..pagination import pagination_params
from .admin import require_admin, require_manager, get_user_manager
from ..licensing.gate import require_gate

router = APIRouter(prefix="/admin", tags=["admin-users"])


def _utc_iso(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()

class UserResponse(BaseModel):
    id: str
    email: str
    is_active: bool
    is_superuser: bool
    is_verified: bool
    role: Optional[Role] = None
    created_at: str
    last_login: Optional[str] = None

class UserUpdate(BaseModel):
    is_superuser: Optional[bool] = None
    is_active: Optional[bool] = None
    role: Optional[Role] = None

class AdminUserCreate(BaseModel):
    email: str
    password: str
    role: Role
    is_active: bool = True
    is_superuser: bool = False

@router.get("/users", response_model=List[UserResponse])
async def list_users(
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager),
    pagination: tuple = Depends(pagination_params),
) -> list:
    skip, limit = pagination
    from sqlalchemy import select
    result = await session.execute(select(User).offset(skip).limit(limit))
    users = result.scalars().all()
    return [
        UserResponse(
            id=str(u.id),
            email=u.email,
            is_active=u.is_active,
            is_superuser=u.is_superuser,
            is_verified=u.is_verified,
            role=u.role,
            created_at=_utc_iso(u.created_at),
            last_login=_utc_iso(u.last_login)
        ) 
        for u in users
    ]

@router.post("/users", response_model=UserResponse)
async def create_user_admin(
    user_data: AdminUserCreate,
    session: AsyncSession = Depends(get_session),
    user_manager = Depends(get_user_manager),
    user = Depends(require_admin)
) -> UserResponse:
    from sqlalchemy import select
    res = await session.execute(select(User).where(User.email == user_data.email))
    if res.scalars().first():
        raise HTTPException(status_code=400, detail="User with this email already exists")
    
    hashed_password = user_manager.password_helper.hash(user_data.password)
    new_user = User(
        id=uuid.uuid4(),
        email=user_data.email,
        hashed_password=hashed_password,
        is_active=user_data.is_active,
        is_superuser=user_data.is_superuser,
        role=user_data.role,
        is_verified=True
    )
    session.add(new_user)
    await session.commit()
    await session.refresh(new_user)
    
    return UserResponse(
        id=str(new_user.id),
        email=new_user.email,
        is_active=new_user.is_active,
        is_superuser=new_user.is_superuser,
        is_verified=new_user.is_verified,
        role=new_user.role,
        created_at=_utc_iso(new_user.created_at),
        last_login=None
    )

def _role_of(u) -> str:
    return (u.role.value if hasattr(u.role, "value") else str(u.role or "")).upper()


def _is_admin(u) -> bool:
    return bool(u.is_superuser) or _role_of(u) == Role.ADMIN.value


def _check_user_update_allowed(actor, target, update: "UserUpdate") -> None:
    """Who may change what on PATCH /admin/users/{id}.

    The route only requires MANAGER, and it used to write role,
    is_superuser and is_active with no further check, so a manager could
    promote themselves (or anyone) to ADMIN/superuser or deactivate the
    admins. Now:
      - nobody changes their own role, superuser flag or active state
        (prevents locking yourself out, and self-promotion);
      - only admins grant or revoke superuser;
      - only admins edit an admin or superuser account;
      - managers may set role only to DEVELOPER or VIEWER, and toggle
        is_active, on DEVELOPER/VIEWER accounts.
    """
    if str(actor.id) == str(target.id) and (
        update.role is not None or update.is_superuser is not None or update.is_active is not None
    ):
        raise HTTPException(status_code=403, detail="You cannot change your own role, superuser flag or active state")
    if _is_admin(actor):
        return
    if update.is_superuser is not None:
        raise HTTPException(status_code=403, detail="Only admins can change the superuser flag")
    if _is_admin(target):
        raise HTTPException(status_code=403, detail="Only admins can modify an admin account")
    if _role_of(target) == Role.MANAGER.value:
        raise HTTPException(status_code=403, detail="Only admins can modify a manager account")
    if update.role is not None and (update.role.value if hasattr(update.role, "value") else str(update.role)).upper() not in (Role.DEVELOPER.value, Role.VIEWER.value):
        raise HTTPException(status_code=403, detail="Managers can only assign the DEVELOPER or VIEWER role")


@router.patch("/users/{user_id}")
async def update_user(
    user_id: str,
    update: UserUpdate,
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager)
) -> dict:
    from sqlalchemy import select
    try:
        user_uuid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format")
    result = await session.execute(select(User).where(User.id == user_uuid))
    db_user = result.scalars().first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    _check_user_update_allowed(user, db_user, update)
    if update.is_superuser is not None:
        db_user.is_superuser = update.is_superuser
    if update.is_active is not None:
        db_user.is_active = update.is_active
    if hasattr(update, 'role') and update.role is not None:
        db_user.role = update.role
    session.add(db_user)
    await session.commit()
    return {"status": "updated"}

@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    session: AsyncSession = Depends(get_session),
    user = Depends(require_admin)
) -> dict:
    from sqlalchemy import select
    try:
        user_uuid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format")
    result = await session.execute(select(User).where(User.id == user_uuid))
    db_user = result.scalars().first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    await session.delete(db_user)
    await session.commit()
    return {"status": "deleted"}

class UserPasswordReset(BaseModel):
    password: str

@router.post("/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: str,
    reset: UserPasswordReset,
    session: AsyncSession = Depends(get_session),
    user_manager = Depends(get_user_manager),
    user = Depends(require_admin)
) -> dict:
    from sqlalchemy import select
    try:
        user_uuid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format")
    result = await session.execute(select(User).where(User.id == user_uuid))
    db_user = result.scalars().first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    hashed_password = user_manager.password_helper.hash(reset.password)
    db_user.hashed_password = hashed_password
    session.add(db_user)
    await session.commit()
    return {"status": "password_reset"}


@router.post("/users/revoke-all-sessions")
async def revoke_all_sessions(
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict:
    """Revoke every active session cookie globally without rotating AUTH_SECRET."""
    import time
    from sqlalchemy import select
    from .. import cache_bus
    from ..audit import get_audit_logger
    from ..auth.models import _utcnow
    from ..auth.users import GLOBAL_SESSION_REVOKED_AT_KEY
    from ..models import SystemSetting
    from ..services.config_service import _settings_cache

    stmt = select(SystemSetting).where(SystemSetting.key == GLOBAL_SESSION_REVOKED_AT_KEY)
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    revoked_at = int(time.time())
    if row is None:
        session.add(SystemSetting(key=GLOBAL_SESSION_REVOKED_AT_KEY, value=str(revoked_at)))
    else:
        row.value = str(revoked_at)
        row.updated_at = _utcnow()
        session.add(row)
    await session.commit()
    _settings_cache.invalidate(GLOBAL_SESSION_REVOKED_AT_KEY)
    cache_bus.publish_invalidation("config.settings", GLOBAL_SESSION_REVOKED_AT_KEY)

    get_audit_logger().log(
        "auth.all_sessions_revoked",
        getattr(user, "email", str(getattr(user, "id", ""))),
        "all_users",
        "allow",
        metadata={"revoked_at": revoked_at},
    )
    return {"status": "all_sessions_revoked", "revoked_at": revoked_at}


@router.post("/users/{user_id}/revoke-sessions")
async def revoke_user_sessions(
    user_id: str,
    session: AsyncSession = Depends(get_session),
    user=Depends(require_admin),
) -> dict:
    import json
    import time
    from sqlalchemy import select
    from .. import cache_bus
    from ..audit import get_audit_logger
    from ..auth.models import _utcnow
    from ..auth.users import USER_SESSION_REVOKED_AT_KEY
    from ..models import SystemSetting
    from ..services.config_service import _settings_cache

    try:
        user_uuid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid UUID format")
    result = await session.execute(select(User).where(User.id == user_uuid))
    db_user = result.scalars().first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    stmt = select(SystemSetting).where(SystemSetting.key == USER_SESSION_REVOKED_AT_KEY)
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    revoked_map: dict = {}
    if row is not None and row.value:
        try:
            parsed = json.loads(row.value)
            if isinstance(parsed, dict):
                revoked_map = parsed
        except ValueError:
            revoked_map = {}

    revoked_at = int(time.time())
    revoked_map[str(user_uuid)] = revoked_at
    serialized = json.dumps(revoked_map)
    if row is None:
        session.add(SystemSetting(key=USER_SESSION_REVOKED_AT_KEY, value=serialized))
    else:
        row.value = serialized
        row.updated_at = _utcnow()
        session.add(row)
    await session.commit()
    _settings_cache.invalidate(USER_SESSION_REVOKED_AT_KEY)
    cache_bus.publish_invalidation("config.settings", USER_SESSION_REVOKED_AT_KEY)

    get_audit_logger().log(
        "auth.sessions_revoked",
        getattr(user, "email", str(getattr(user, "id", ""))),
        str(user_uuid),
        "allow",
        metadata={"target_email": db_user.email, "revoked_at": revoked_at},
    )
    return {"status": "sessions_revoked", "user_id": str(user_uuid), "revoked_at": revoked_at}

@router.get("/invites")
async def list_invites(
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager),
    pagination: tuple = Depends(pagination_params),
) -> list:
    skip, limit = pagination
    from sqlalchemy import select
    result = await session.execute(
        select(InviteCode).order_by(InviteCode.created_at.desc()).offset(skip).limit(limit)
    )
    return result.scalars().all()

# Listing invites stays open (the Settings page shows the count); minting and
# revoking invite codes is the Licencia "invites" capability.
@router.post("/invites", dependencies=[Depends(require_gate("invites"))])
async def create_invite(
    user = Depends(require_manager),
    session: AsyncSession = Depends(get_session)
) -> InviteCode:
    import secrets
    import string
    alphabet = string.ascii_letters + string.digits
    code = ''.join(secrets.choice(alphabet) for i in range(12))
    new_invite = InviteCode(code=code, created_by=str(user.id))
    session.add(new_invite)
    await session.commit()
    await session.refresh(new_invite)
    return new_invite

@router.delete("/invites/{code}", dependencies=[Depends(require_gate("invites"))])
async def delete_invite(
    code: str,
    session: AsyncSession = Depends(get_session),
    user = Depends(require_manager)
) -> dict:
    from sqlalchemy import select
    result = await session.execute(select(InviteCode).where(InviteCode.code == code))
    invite = result.scalars().first()
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found")
    await session.delete(invite)
    await session.commit()
    return {"status": "deleted"}
