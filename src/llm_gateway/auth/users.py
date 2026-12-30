import json
import logging
import time
import uuid
from typing import Optional
import jwt
from fastapi import Depends, Request
from fastapi_users import FastAPIUsers, exceptions
from fastapi_users.authentication import (
    AuthenticationBackend,
    BearerTransport,
    CookieTransport,
    JWTStrategy,
)
from fastapi_users.jwt import decode_jwt, generate_jwt
from .. import config
from .models import User
from .manager import get_user_manager
from .manager import SECRET

logger = logging.getLogger(__name__)

# SystemSetting keys for selective session revocation (zero Alembic migration)
SSO_ONLY_ACTIVATED_AT_KEY = "SSO_ONLY_ACTIVATED_AT"
USER_SESSION_REVOKED_AT_KEY = "USER_SESSION_REVOKED_AT_JSON"
GLOBAL_SESSION_REVOKED_AT_KEY = "GLOBAL_SESSION_REVOKED_AT"

# Transports
bearer_transport = BearerTransport(tokenUrl="auth/jwt/login")


SESSION_SECONDS = 3600
REMEMBER_SECONDS = config.REMEMBER_ME_DAYS * 24 * 3600


def _parse_int(raw, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


async def mark_user_sessions_revoked(session, user_id) -> int:
    """Revoke every token issued to ``user_id`` so far. The caller commits.

    Returns the revocation time (epoch seconds). A running gateway caches the
    setting, so the caller should also invalidate ``config.settings``.
    """
    from sqlalchemy import select

    from ..models import SystemSetting
    from .models import _utcnow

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
            pass

    revoked_at = int(time.time())
    revoked_map[str(user_id)] = revoked_at
    serialized = json.dumps(revoked_map)
    if row is None:
        session.add(SystemSetting(key=USER_SESSION_REVOKED_AT_KEY, value=serialized))
    else:
        row.value = serialized
        row.updated_at = _utcnow()
        session.add(row)
    return revoked_at


async def _is_token_revoked(data: dict, user: User, user_manager) -> bool:
    """Return True if the JWT is revoked by SSO-only activation or per-user revocation."""
    session = getattr(getattr(user_manager, "user_db", None), "session", None)
    if session is None:
        return False

    from ..services.config_service import get_config_service
    from .sso.provisioning import BREAK_GLASS_KEY, emergency_password_login

    cfg = get_config_service()
    iat = _parse_int(data.get("iat"), 0)
    auth_method = data.get("auth_method")

    # 1. Selective password-session revocation when SSO-only mode is activated.
    activated_raw = await cfg.get_setting(session, SSO_ONLY_ACTIVATED_AT_KEY, "0")
    activated_at = _parse_int(activated_raw, 0)
    if activated_at > 0 and auth_method != "sso" and iat < activated_at:
        if not emergency_password_login():
            raw_bg = await cfg.get_setting(session, BREAK_GLASS_KEY, "")
            bg_emails = [
                e.strip().lower()
                for e in raw_bg.replace(";", ",").split(",")
                if e.strip()
            ]
            if bg_emails:
                is_exempt = (user.email or "").strip().lower() in bg_emails
            else:
                is_exempt = bool(user.is_superuser)
            if not is_exempt:
                return True

    # 2. Global session revocation (signs everyone out without rotating AUTH_SECRET).
    global_raw = await cfg.get_setting(session, GLOBAL_SESSION_REVOKED_AT_KEY, "0")
    global_revoked_at = _parse_int(global_raw, 0)
    if global_revoked_at > 0 and iat < global_revoked_at:
        return True

    # 3. Per-user session revocation (applies to all tokens: password, sso, break-glass).
    raw_map = await cfg.get_setting(session, USER_SESSION_REVOKED_AT_KEY, "{}")
    if raw_map:
        try:
            revoked_map = json.loads(raw_map)
        except (TypeError, ValueError):
            logger.warning("Corrupt JSON in SystemSetting %s; ignoring", USER_SESSION_REVOKED_AT_KEY)
            revoked_map = {}
        if isinstance(revoked_map, dict):
            revoked_at = _parse_int(revoked_map.get(str(user.id)), 0)
            if revoked_at > 0 and iat < revoked_at:
                return True

    return False


class GatewayJWTStrategy(JWTStrategy):
    """JWTStrategy that embeds ``iat`` and ``auth_method`` and checks revocation state."""

    def __init__(
        self,
        secret,
        lifetime_seconds: Optional[int],
        token_audience: list[str] = ["fastapi-users:auth"],
        algorithm: str = "HS256",
        public_key=None,
        auth_method: str = "password",
    ):
        super().__init__(
            secret=secret,
            lifetime_seconds=lifetime_seconds,
            token_audience=token_audience,
            algorithm=algorithm,
            public_key=public_key,
        )
        self.auth_method = auth_method

    async def write_token(self, user: User) -> str:
        data = {
            "sub": str(user.id),
            "aud": self.token_audience,
            "iat": int(time.time()),
            "auth_method": self.auth_method,
        }
        return generate_jwt(
            data, self.encode_key, self.lifetime_seconds, algorithm=self.algorithm
        )

    async def read_token(self, token: Optional[str], user_manager) -> Optional[User]:
        if token is None:
            return None

        try:
            data = decode_jwt(
                token, self.decode_key, self.token_audience, algorithms=[self.algorithm]
            )
            user_id = data.get("sub")
            if user_id is None:
                return None
        except jwt.PyJWTError:
            return None

        try:
            parsed_id = user_manager.parse_id(user_id)
            user = await user_manager.get(parsed_id)
        except (exceptions.UserNotExists, exceptions.InvalidID):
            return None

        if user is None:
            return None

        if await _is_token_revoked(data, user, user_manager):
            return None

        return user


def build_cookie_transport(max_age: int = SESSION_SECONDS) -> CookieTransport:
    # fastapi-users defaults cookie_secure=True, which browsers drop on plain
    # HTTP from any host but localhost. Only dev mode turns it off.
    return CookieTransport(
        cookie_max_age=max_age,
        cookie_samesite="lax",
        cookie_secure=not config.ALLOW_INSECURE_HTTP,
    )


cookie_transport = build_cookie_transport()
# "Remember me": same cookie name, longer cookie and token lifetime. Reading the cookie
# needs nothing extra: the cookie backend verifies the token's own exp claim.
remember_cookie_transport = build_cookie_transport(REMEMBER_SECONDS)

# Strategy
def get_jwt_strategy() -> GatewayJWTStrategy:
    return GatewayJWTStrategy(secret=SECRET, lifetime_seconds=SESSION_SECONDS, auth_method="password")


def get_remember_jwt_strategy() -> GatewayJWTStrategy:
    return GatewayJWTStrategy(secret=SECRET, lifetime_seconds=REMEMBER_SECONDS, auth_method="password")


def get_sso_jwt_strategy() -> GatewayJWTStrategy:
    return GatewayJWTStrategy(secret=SECRET, lifetime_seconds=SESSION_SECONDS, auth_method="sso")


def get_sso_remember_jwt_strategy() -> GatewayJWTStrategy:
    return GatewayJWTStrategy(secret=SECRET, lifetime_seconds=REMEMBER_SECONDS, auth_method="sso")

# Backends
auth_backend_bearer = AuthenticationBackend(
    name="jwt",
    transport=bearer_transport,
    get_strategy=get_jwt_strategy,
)

auth_backend_cookie = AuthenticationBackend(
    name="cookie",
    transport=cookie_transport,
    get_strategy=get_jwt_strategy,
)

# Login-only backend for "Remember me" (mounted at /auth/cookie-remember). Not listed in
# FastAPIUsers below: auth_backend_cookie already reads the same cookie.
auth_backend_cookie_remember = AuthenticationBackend(
    name="cookie-remember",
    transport=remember_cookie_transport,
    get_strategy=get_remember_jwt_strategy,
)

# FastAPI Users Instance
fastapi_users = FastAPIUsers[User, uuid.UUID](
    get_user_manager,
    [auth_backend_bearer, auth_backend_cookie],
)

current_active_user = fastapi_users.current_user(active=True)
current_superuser = fastapi_users.current_user(active=True, superuser=True)
optional_current_active_user = fastapi_users.current_user(active=True, optional=True)

async def set_ui_user(request: Request, ui_user: Optional[User] = Depends(optional_current_active_user)) -> None:
    # If the user is authenticated via UI cookie, and no API Key has been set by middleware
    if ui_user and getattr(request.state, "user", None) is None:
        request.state.user = ui_user
        request.state.auth_method = "cookie"
