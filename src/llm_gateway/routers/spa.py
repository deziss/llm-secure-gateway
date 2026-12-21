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
import os

from ..config import ALLOW_INSECURE_HTTP, REMEMBER_ME_DAYS
from ..database import get_session
from ..licensing.client import get_licencia_client
from ..licensing.entitlements import _community_quota_unlimited, resolve_max_gpu_hosts
from ..licensing.gate import capability, effective_limits
from ..models import GpuHost, ModelServer, Owner
from ..observability import VERSION
from .ui import _SCOPE_HELP, _template_caps, _tier_name

APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "static" / "app"


def serve_ui() -> bool:
    """False when the admin UI runs as its own container (``SERVE_UI=false``).

    The gateway then answers only ``/admin/ui/context`` here; pages and bundles come
    from the frontend service (frontend/Dockerfile).
    """
    return os.getenv("SERVE_UI", "true").strip().lower() not in ("0", "false", "no", "off")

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
    max_gpu_hosts: int | None = None
    max_mcp_servers: int | None = None


class UIUsage(BaseModel):
    projects: int = 0
    backends: int = 0
    gpu_hosts: int = 0
    mcp_servers: int = 0


class SSOProviderOption(BaseModel):
    id: str
    label: str


class UISupport(BaseModel):
    contact_name: str = ""
    email: str = ""
    support_url: str = ""
    docs_url: str = ""
    notes: str = ""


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
    support: UISupport = UISupport()
    # OIDC SSO (capability "sso"): enabled providers for the login buttons, whether
    # the password form is offered (false under SSO-only), and the provider that
    # started the current session (drives RP-initiated logout).
    sso_providers: list[SSOProviderOption] = []
    password_login: bool = True
    sso_session: str | None = None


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
    limits = _ui_limits_base()
    try:
        from ..mcp.quota import mcp_server_limit

        limits.max_mcp_servers = mcp_server_limit()
    except Exception:
        limits.max_mcp_servers = None
    return limits


def _ui_limits_base() -> UILimits:
    try:
        if _community_quota_unlimited():
            return UILimits(max_projects=None, max_backends=None, max_keys=None, max_gpu_hosts=None)
        state = get_licencia_client().state
        lim = effective_limits(state)
        return UILimits(
            max_projects=lim.get("max_projects"),
            max_backends=lim.get("max_backends"),
            max_keys=lim.get("max_keys"),
            max_gpu_hosts=resolve_max_gpu_hosts(state),
        )
    except Exception:
        return UILimits(max_projects=1, max_backends=2, max_keys=5, max_gpu_hosts=1)


@router.get("/admin/ui/context", response_model=UIContext, tags=["admin-ui"])
async def ui_context(
    request: Request,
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
    gpu_host_count = 0
    mcp_count = 0
    if user is not None:
        try:
            from ..mcp.models import McpServer

            mcp_count = int((await session.execute(select(func.count()).select_from(McpServer))).scalar() or 0)
        except Exception:
            # Table missing (migration 028 not applied yet): reset the aborted
            # transaction, then re-load ``user`` so the reads below do not
            # trigger a lazy refresh outside the async context.
            try:
                await session.rollback()
                await session.refresh(user)
            except Exception:
                pass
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
        try:
            gpu_host_count = int(
                (await session.execute(select(func.count()).select_from(GpuHost))).scalar() or 0
            )
        except Exception:
            # A failed statement aborts the Postgres transaction; reset so the response
            # still builds (the usage line just reads 0).
            try:
                await session.rollback()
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
        usage=UIUsage(projects=proj_count, backends=srv_count, gpu_hosts=gpu_host_count, mcp_servers=mcp_count),
        support=await _support_ui(session),
        **(await _sso_ui(session, request, user)),
    )


async def _support_ui(session: AsyncSession) -> UISupport:
    """Public contact & support metadata shown on /guides?tab=support (works logged out)."""
    from sqlmodel import select
    from ..models import SystemSetting

    keys = (
        "SUPPORT_CONTACT_NAME",
        "SUPPORT_EMAIL",
        "SUPPORT_URL",
        "SUPPORT_DOCS_URL",
        "SUPPORT_NOTES",
    )
    vals: dict[str, str] = {k: (os.getenv(k) or "").strip() for k in keys}
    try:
        rows = (
            await session.execute(select(SystemSetting).where(SystemSetting.key.in_(keys)))
        ).scalars().all()
        for row in rows:
            vals[row.key] = (row.value or "").strip()
    except Exception:
        pass
    return UISupport(
        contact_name=vals["SUPPORT_CONTACT_NAME"],
        email=vals["SUPPORT_EMAIL"],
        support_url=vals["SUPPORT_URL"],
        docs_url=vals["SUPPORT_DOCS_URL"],
        notes=vals["SUPPORT_NOTES"],
    )


async def _sso_ui(session: AsyncSession, request: Request, user) -> dict:
    from ..auth.sso.router import ui_sso_context

    return await ui_sso_context(session, request, user)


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
    "/guides",
    "/aliases",
    "/mcp-servers",  # MCP gateway admin; never "/mcp" (that is the MCP endpoint)
    "/mcp-clients",
    "/connected-apps",
    "/oauth/consent",  # MCP OAuth consent page (outside the admin layout)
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


async def spa_root():
    return _index()


async def spa_asset(path: str):
    # Missing hashed bundles must 404, not return HTML (a stale tab would
    # otherwise try to execute index.html as JavaScript).
    assets_root = (APP_DIR / "assets").resolve()
    target = (assets_root / path).resolve()
    if target.is_file() and target.is_relative_to(assets_root):
        return FileResponse(target, headers=_IMMUTABLE)
    return PlainTextResponse("Not found", status_code=404)


async def spa_favicon():
    app_root = APP_DIR.resolve()
    target = (app_root / "favicon.png").resolve()
    if target.is_file() and target.is_relative_to(app_root):
        return FileResponse(target)
    return PlainTextResponse("Not found", status_code=404)


async def legacy_app_root(request: Request):
    query = request.url.query
    return RedirectResponse(f"/?{query}" if query else "/", status_code=302)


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


_PAGE_ROUTES = (
    "/login",
    "/register",
    "/forgot-password",
    "/reset-password",
    "/servers",
    "/projects",
    "/spend",
    "/reports",
    "/guides",
    "/aliases",
    "/mcp-servers",  # MCP gateway admin; never "/mcp" (that is the MCP endpoint)
    "/mcp-clients",
    "/connected-apps",
    "/oauth/consent",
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
)


def _register_ui_routes() -> None:
    router.add_api_route("/", spa_root, methods=["GET"], include_in_schema=False)
    router.add_api_route("/assets/{path:path}", spa_asset, methods=["GET"], include_in_schema=False)
    router.add_api_route("/favicon.png", spa_favicon, methods=["GET"], include_in_schema=False)
    router.add_api_route("/app", legacy_app_root, methods=["GET"], include_in_schema=False)
    router.add_api_route("/app/", legacy_app_root, methods=["GET"], include_in_schema=False)
    router.add_api_route("/app/{path:path}", legacy_app_subpath, methods=["GET"], include_in_schema=False)
    for route in _PAGE_ROUTES:
        router.add_api_route(route, _spa_page, methods=["GET"], include_in_schema=False)


if serve_ui():
    _register_ui_routes()
