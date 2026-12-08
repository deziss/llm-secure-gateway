"""Serve the React admin UI (``frontend/``) built to ``static/app``.

The SPA lives under ``/app``. Hashed bundles are under ``/app/assets/`` (served
with an immutable one-year cache); every other ``/app/*``
path returns ``index.html`` so client-side routes survive a reload.

``GET /admin/ui/context`` is the SPA's bootstrap call: the same facts the Jinja
templates got from ``get_template_context`` (role, license capabilities, scope
options, dev-mode flag) as JSON. It answers 200 for anonymous visitors too, with
``user: null``, so the login page can read ``registration`` / ``remember_days``.
"""

from __future__ import annotations

import pathlib

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from ..auth.users import fastapi_users
from ..config import ALLOW_INSECURE_HTTP, REMEMBER_ME_DAYS
from ..licensing.gate import capability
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


class UIContext(BaseModel):
    version: str
    user: UIUser | None
    caps: dict[str, bool]
    tier: str
    registration: bool
    remember_days: int
    allow_insecure_http: bool
    scope_options: list[ScopeOption]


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


@router.get("/admin/ui/context", response_model=UIContext, tags=["admin-ui"])
async def ui_context(user=Depends(_optional_user)) -> UIContext:
    caps = {k: bool(v) for k, v in (_template_caps() or {}).items()}
    try:
        registration = bool(capability("registration"))
    except Exception:
        registration = False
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
    )


def _index() -> FileResponse | PlainTextResponse:
    index = APP_DIR / "index.html"
    if not index.is_file():
        return PlainTextResponse(
            "Admin UI is not built. Run `make frontend` (or `pnpm -C frontend build`).",
            status_code=503,
        )
    return FileResponse(index, media_type="text/html")


@router.get("/app", include_in_schema=False)
@router.get("/app/", include_in_schema=False)
async def spa_root():
    return _index()


@router.get("/app/{path:path}", include_in_schema=False)
async def spa_fallback(path: str):
    # Missing hashed bundles must 404, not return HTML (a stale tab would
    # otherwise try to execute index.html as JavaScript).
    if path.startswith("assets/") or "." in path.rsplit("/", 1)[-1]:
        # Hashed bundles, or top-level public files (favicon.svg) copied by Vite.
        target = (APP_DIR / path).resolve()
        if target.is_file() and target.is_relative_to(APP_DIR.resolve()):
            headers = _IMMUTABLE if path.startswith("assets/") else None
            return FileResponse(target, headers=headers)
        return PlainTextResponse("Not found", status_code=404)
    return _index()
