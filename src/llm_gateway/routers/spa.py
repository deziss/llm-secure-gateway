"""Serve the React admin UI (``frontend/``) built to ``static/app``.

The SPA lives at the site root (``/``). Hashed bundles are under ``/assets/``
(served with an immutable one-year cache); every SPA page route returns
``index.html`` so client-side routes survive a reload, and legacy ``/app/*``
bookmarks redirect permanently-compatible (302) to the root paths.

``GET /admin/ui/context`` is the SPA's bootstrap call: the same facts the Jinja
templates got from ``get_template_context`` (role, license capabilities, scope
options, dev-mode flag) as JSON. It answers 200 for anonymous visitors too, with
``user: null``, so the login page can read ``registration`` / ``remember_days``.
"""

from __future__ import annotations

import pathlib

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.users import fastapi_users
from ..config import ALLOW_INSECURE_HTTP, REMEMBER_ME_DAYS
from ..database import get_session
from ..licensing.client import get_licencia_client
from ..licensing.entitlements import _community_quota_unlimited
from ..licensing.gate import capability, effective_limits
from ..models import ModelServer, Owner
from ..observability import VERSION
from .ui import _SCOPE_HELP, _template_caps, _tier_name

APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "static" / "app"

router = APIRouter()
# Vite content-hashes every bundle name, so a cached copy can never be stale.
_IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}
_optional_user = fastapi_users.current_user(active=True, optional=True)


class UIUser(BaseModel):
    id: str
    email: str
    role: str
    is_superuser: bool = False


class ScopeOption(BaseModel):
    value: str
    help: str


class UILimits(BaseModel):
    max_projects: int | None = None
    max_backends: int | None = None
    max_keys: int | None = None


class UIUsage(BaseModel):
    projects: int = 0
    backends: int = 0


class UIContext(BaseModel):
    version: str
    user: UIUser | None
    caps: dict[str, bool]
    tier: str
    registration: bool
    remember_days: int
    allow_insecure_http: bool
    scope_options: list[ScopeOption]
    limits: UILimits = UILimits()
    usage: UIUsage = UIUsage()


def _scope_options() -> list[ScopeOption]:
    from ..models import APIKeyScope

    return [
        ScopeOption(value=s.value, help=_SCOPE_HELP.get(s.value, ""))
        for s in APIKeyScope
        if ":" in s.value
    ]


def _role(user) -> str:
    role = user.role.value if hasattr(user.role, "value") else str(user.role)
    return role.lower()


def _ui_limits() -> UILimits:
    try:
        if _community_quota_unlimited():
            return UILimits(max_projects=None, max_backends=None, max_keys=None)
        lim = effective_limits(get_licencia_client().state)
        return UILimits(
            max_projects=lim.get("max_projects"),
            max_backends=lim.get("max_backends"),
            max_keys=lim.get("max_keys"),
        )
    except Exception:
        return UILimits(max_projects=1, max_backends=2, max_keys=5)


@router.get("/admin/ui/context", response_model=UIContext, tags=["admin-ui"])
async def ui_context(
    user=Depends(_optional_user),
    session: AsyncSession = Depends(get_session),
) -> UIContext:
    caps = {k: bool(v) for k, v in (_template_caps() or {}).items()}
    try:
        registration = bool(capability("registration"))
    except Exception:
        registration = False
    proj_count = 0
    srv_count = 0
    if user is not None:
        try:
            proj_count = int(
                (await session.execute(select(func.count()).select_from(Owner).where(Owner.is_active == True))).scalar()
                or 0
            )
            srv_count = int(
                (await session.execute(select(func.count()).select_from(ModelServer))).scalar() or 0
            )
        except Exception:
            pass
    return UIContext(
        version=VERSION,
        user=(
            UIUser(
                id=str(user.id),
                email=user.email,
                role=_role(user),
                is_superuser=bool(getattr(user, "is_superuser", False)),
            )
            if user
            else None
        ),
        caps=caps,
        tier=_tier_name(),
        registration=registration,
        remember_days=REMEMBER_ME_DAYS,
        allow_insecure_http=ALLOW_INSECURE_HTTP,
        scope_options=_scope_options(),
        limits=_ui_limits(),
        usage=UIUsage(projects=proj_count, backends=srv_count),
    )


def _index() -> FileResponse | PlainTextResponse:
    index = APP_DIR / "index.html"
    if not index.is_file():
        return PlainTextResponse(
            "Admin UI is not built. Run `make frontend` (or `pnpm -C frontend build`).",
            status_code=503,
        )
    return FileResponse(index, media_type="text/html")


SPA_EXACT_ROUTES: tuple[str, ...] = (
    "/",
    "/login",
    "/register",
    "/forgot-password",
    "/reset-password",
    "/servers",
    "/projects",
    "/spend",
    "/reports",
    "/aliases",
    "/data-sources",
    "/users",
    "/audit",
    "/settings",
    "/observability",
    "/observe",
    "/playground",
)
SPA_SUBTREE_PREFIXES: tuple[str, ...] = (
    "/assets/",
    "/observability/",
    "/observe/",
    "/playground/",
    "/app/",
)


def is_spa_path(path: str) -> bool:
    """True if ``path`` belongs to the React SPA shell, assets, or ``/app`` redirect."""
    return (
        path in SPA_EXACT_ROUTES
        or path in ("/app", "/favicon.png")
        or path.startswith(SPA_SUBTREE_PREFIXES)
    )


@router.get("/", include_in_schema=False)
async def spa_root():
    return _index()


@router.get("/assets/{path:path}", include_in_schema=False)
async def spa_asset(path: str):
    # Missing hashed bundles must 404, not return HTML (a stale tab would
    # otherwise try to execute index.html as JavaScript).
    assets_root = (APP_DIR / "assets").resolve()
    target = (assets_root / path).resolve()
    if target.is_file() and target.is_relative_to(assets_root):
        return FileResponse(target, headers=_IMMUTABLE)
    return PlainTextResponse("Not found", status_code=404)


@router.get("/favicon.png", include_in_schema=False)
async def spa_favicon():
    app_root = APP_DIR.resolve()
    target = (app_root / "favicon.png").resolve()
    if target.is_file() and target.is_relative_to(app_root):
        return FileResponse(target)
    return PlainTextResponse("Not found", status_code=404)


@router.get("/app", include_in_schema=False)
@router.get("/app/", include_in_schema=False)
async def legacy_app_root(request: Request):
    query = request.url.query
    return RedirectResponse(f"/?{query}" if query else "/", status_code=302)


@router.get("/app/{path:path}", include_in_schema=False)
async def legacy_app_subpath(path: str, request: Request):
    query = request.url.query
    # Strip leading "/", "\\" and whitespace/control chars (browsers drop tabs and
    # newlines in URLs) so "/app//evil.com", "/app/%5Cevil.com" or "/app/%09/evil.com"
    # cannot become a protocol-relative off-site redirect.
    clean = path.lstrip("/\\" + "".join(map(chr, range(33))))
    target = f"/{clean}" if clean else "/"
    return RedirectResponse(f"{target}?{query}" if query else target, status_code=302)


async def _spa_page():
    return _index()


for _route in (
    "/login",
    "/register",
    "/forgot-password",
    "/reset-password",
    "/servers",
    "/projects",
    "/spend",
    "/reports",
    "/aliases",
    "/data-sources",
    "/users",
    "/audit",
    "/settings",
    "/observability",
    "/observability/{path:path}",
    "/observe",
    "/observe/{path:path}",
    "/playground",
    "/playground/{path:path}",
):
    router.add_api_route(_route, _spa_page, methods=["GET"], include_in_schema=False)
