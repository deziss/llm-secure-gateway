"""Legacy admin-UI URLs and the shared UI context helpers.

The Jinja admin pages were replaced by the React app served at ``/app``
(see ``routers/spa.py``). Every old page URL now redirects to its new route,
keeping the query string, so bookmarks, emailed links and muscle memory keep
working. The helpers below feed ``GET /admin/ui/context``.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from ..licensing.gate import capabilities

router = APIRouter(include_in_schema=False)

# Scopes offered in the policy-rule picker. Taken from the APIKeyScope enum (see
# spa._scope_options) so the list can't drift from what the policy engine
# accepts; this only adds the human-readable help line.
_SCOPE_HELP = {
    "llm:chat": "Chat and text completions",
    "llm:embed": "Embeddings",
    "llm:read": "List models and running models",
    "llm:*": "Any LLM endpoint",
    "admin:*": "Admin API",
}


def _template_caps() -> dict:
    """License capabilities for the UI.

    The UI treats a missing/empty value as OPEN, so an unresponsive licensing
    layer only costs the lock states -- pages still render.
    """
    try:
        return capabilities()
    except Exception:
        return {}


def _tier_name() -> str:
    """Active plan name for upgrade prompts; never raises."""
    try:
        from ..licensing.client import get_licencia_client

        return get_licencia_client().state.tier.value
    except Exception:
        return "community"


# Old page URL -> new SPA route.
LEGACY_REDIRECTS: dict[str, str] = {
    "/": "/app/",
    "/admin": "/app/",
    "/admin/": "/app/",
    "/admin/dashboard": "/app/",
    "/auth/login": "/app/login",
    "/auth/register": "/app/register",
    "/auth/forgot-password": "/app/forgot-password",
    "/auth/reset-password": "/app/reset-password",
    # Reset emails before 2.0 linked here (a path no page ever served).
    "/auth/reset_password": "/app/reset-password",
    "/admin/view/servers": "/app/servers",
    "/admin/view/backends": "/app/servers",
    "/admin/view/projects": "/app/projects",
    "/admin/view/owners": "/app/projects",
    "/admin/view/bots": "/app/settings?tab=bots",
    "/admin/observability": "/app/observability",
    "/admin/view/users": "/app/users",
    "/admin/view/playground": "/app/playground",
    "/admin/view/playground/chat": "/app/playground/chat",
    "/admin/view/playground/embed": "/app/playground/embed",
    "/admin/view/playground/compare": "/app/playground/compare",
    "/admin/view/spend": "/app/spend",
    "/admin/view/aliases": "/app/aliases",
    "/admin/view/settings": "/app/settings",
    "/admin/view/audit": "/app/audit",
}


def _make_redirect(target: str):
    async def redirect(request: Request) -> RedirectResponse:
        query = request.url.query
        return RedirectResponse(f"{target}?{query}" if query else target, status_code=302)

    return redirect


for _old, _new in LEGACY_REDIRECTS.items():
    router.add_api_route(_old, _make_redirect(_new), methods=["GET"], include_in_schema=False)
