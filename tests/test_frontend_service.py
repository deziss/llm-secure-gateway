"""Separate frontend container: nginx route lists match the SPA, SERVE_UI=false drops page routes."""
import pathlib
import re
import subprocess
import sys

from llm_gateway.routers.spa import SPA_EXACT_ROUTES, SPA_SUBTREE_PREFIXES

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONFIGS = [ROOT / "frontend" / "nginx" / "default.conf.template", ROOT / "nginx.conf"]


def _exact_regex(text: str) -> re.Pattern:
    m = re.search(r"location ~ \^/\(([^)]*)\)\$", text)
    assert m, "exact-route location missing"
    return re.compile(rf"^/({m.group(1)})$")


def _prefix_regex(text: str) -> re.Pattern:
    m = re.search(r"location ~ \^/\(([^)]*)\)/ ", text)
    assert m, "subtree location missing"
    return re.compile(rf"^/({m.group(1)})/")


def test_nginx_configs_cover_every_spa_route():
    for cfg in CONFIGS:
        text = cfg.read_text()
        exact, prefix = _exact_regex(text), _prefix_regex(text)
        assert "location = /" in text and "location /assets/" in text
        for route in SPA_EXACT_ROUTES:
            if route == "/":
                continue
            assert exact.match(route), f"{cfg.name} misses {route}"
        for pre in SPA_SUBTREE_PREFIXES:
            if pre in ("/assets/", "/app/"):
                continue  # bundles have their own location; /app/* redirects live in the gateway
            assert prefix.match(pre + "x"), f"{cfg.name} misses {pre}"


def test_nginx_configs_never_claim_api_paths():
    for cfg in CONFIGS:
        text = cfg.read_text()
        exact, prefix = _exact_regex(text), _prefix_regex(text)
        for api in ("/mcp", "/v1/chat/completions", "/admin/ui/context", "/auth/login", "/health",
                    "/oauth/authorize", "/.well-known/oauth-protected-resource", "/app/servers"):
            assert not exact.match(api) and not prefix.match(api), f"{cfg.name} would serve {api} as UI"


def _routes_with(env_value: str) -> set[str]:
    code = ("import os; os.environ['SERVE_UI']=%r\n"
            "from llm_gateway.routers import spa\n"
            "print('\\n'.join(r.path for r in spa.router.routes))") % env_value
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=ROOT)
    return set(out.stdout.split())


def test_serve_ui_false_keeps_only_the_context_endpoint():
    off = _routes_with("false")
    assert "/admin/ui/context" in off
    assert "/" not in off and "/servers" not in off and "/assets/{path:path}" not in off


def test_serve_ui_default_serves_pages():
    on = _routes_with("true")
    assert {"/", "/servers", "/assets/{path:path}", "/app/{path:path}", "/admin/ui/context"} <= on
