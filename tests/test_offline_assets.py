"""
Regression tests guaranteeing the admin UI stays fully self-hosted.

The old dashboard once pulled Tailwind, jQuery and friends from public CDNs; on
an air-gapped or egress-filtered host that left it unusable. The React UI in
``frontend/`` bundles every dependency (fonts included) with Vite, and the CSP
is 'self'-only. These tests fail the build if an external asset creeps back in.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "llm_gateway"
FRONTEND = ROOT / "frontend"
BUILT = SRC / "static" / "app"

EXTERNAL_TAG_RE = re.compile(
    r"""<(?:script|link|img|iframe)\b[^>]*?\b(?:src|href)\s*=\s*["'](?:https?:)?//[^"']+["']""",
    re.IGNORECASE | re.DOTALL,
)
EXTERNAL_CSS_RE = re.compile(r"""(?:@import\s+|url\(\s*)["']?(?:https?:)?//""", re.IGNORECASE)
EXTERNAL_IMPORT_RE = re.compile(r"""\b(?:from|import)\s*\(?\s*["']https?://""")


def _sources():
    files = [FRONTEND / "index.html"]
    for ext in ("*.ts", "*.tsx", "*.css"):
        files += sorted((FRONTEND / "src").rglob(ext))
    return [f for f in files if f.is_file()]


def test_frontend_sources_exist():
    assert (FRONTEND / "index.html").is_file()
    assert len(_sources()) > 10


@pytest.mark.parametrize("path", _sources(), ids=lambda p: str(p.relative_to(FRONTEND)))
def test_no_external_assets_in_frontend_sources(path):
    text = path.read_text()
    assert not EXTERNAL_TAG_RE.search(text), f"{path.name} loads a tag from an external origin"
    assert not EXTERNAL_CSS_RE.search(text), f"{path.name} imports CSS or a font from an external origin"
    assert not EXTERNAL_IMPORT_RE.search(text), f"{path.name} imports a module from a URL"


def test_built_bundle_is_self_hosted():
    """When the bundle is built (Docker image, `make frontend`), check what actually ships."""
    index = BUILT / "index.html"
    if not index.is_file():
        pytest.skip("frontend not built")
    assert not EXTERNAL_TAG_RE.search(index.read_text())
    for css in BUILT.rglob("*.css"):
        assert not EXTERNAL_CSS_RE.search(css.read_text()), f"{css.name} references an external URL"


def test_fonts_are_bundled_packages():
    pkg = (FRONTEND / "package.json").read_text()
    assert "@fontsource-variable/" in pkg
    css = (FRONTEND / "src" / "styles" / "app.css").read_text()
    assert "fonts.googleapis" not in css and "fonts.gstatic" not in css


def test_csp_allows_no_external_origins_or_inline_script():
    source = (SRC / "middleware.py").read_text()
    csp_block = source.split('Content-Security-Policy"] = (', 1)[1].split(")", 1)[0]
    assert "http://" not in csp_block and "https://" not in csp_block, csp_block
    assert "script_src = \"'self'\"" in source


def test_legacy_ui_is_gone():
    """The Jinja admin pages and vendored jQuery stack were retired in 2.0."""
    assert not (SRC / "static" / "js").exists()
    assert not (SRC / "static" / "css").exists()
    leftovers = [p.name for p in (SRC / "templates").glob("*.html")]
    assert not leftovers, f"legacy templates still shipped: {leftovers}"
