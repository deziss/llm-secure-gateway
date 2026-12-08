"""The React admin UI served at ``/`` (with legacy ``/app/*`` redirects): SPA routes, assets, CSP."""

import pytest

from llm_gateway.routers import spa


@pytest.fixture
def built_app(tmp_path, monkeypatch):
    """A fake `vite build` output so the tests never depend on Node."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(
        '<!doctype html><div id="root"></div><script type="module" src="/assets/index-abc.js"></script>'
    )
    (tmp_path / "assets" / "index-abc.js").write_text("console.log('app')")
    (tmp_path / "favicon.png").write_bytes(b"\x89PNG")
    monkeypatch.setattr(spa, "APP_DIR", tmp_path)
    return tmp_path


@pytest.mark.asyncio
async def test_client_routes_fall_back_to_index(client, built_app):
    for path in (
        "/",
        "/login",
        "/servers",
        "/observability/deployments",
        "/observe/models/vllm-42/qwen3.8-flash-next",
    ):
        r = await client.get(path)
        assert r.status_code == 200, path
        assert '<div id="root">' in r.text
        assert "no-store" in r.headers["cache-control"]


def test_reports_is_a_spa_path():
    assert spa.is_spa_path("/reports")
    assert "/reports" in spa.SPA_EXACT_ROUTES


@pytest.mark.asyncio
async def test_reports_route_serves_index(client, built_app):
    r = await client.get("/reports")
    assert r.status_code == 200
    assert '<div id="root">' in r.text
    assert "no-store" in r.headers["cache-control"]


@pytest.mark.asyncio
async def test_legacy_app_prefix_redirects_to_root(client, built_app):
    r = await client.get("/app", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/"
    r = await client.get("/app/observability?tab=models", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/observability?tab=models"


@pytest.mark.asyncio
async def test_hashed_assets_are_immutable(client, built_app):
    r = await client.get("/assets/index-abc.js")
    assert r.status_code == 200
    assert "immutable" in r.headers["cache-control"]


@pytest.mark.asyncio
async def test_missing_asset_is_404_not_html(client, built_app):
    r = await client.get("/assets/index-old.js")
    assert r.status_code == 404
    assert "<div" not in r.text


@pytest.mark.asyncio
async def test_public_file_served(client, built_app):
    r = await client.get("/favicon.png")
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_path_traversal_refused(client, built_app):
    r = await client.get("/assets/..%2f..%2fetc%2fpasswd")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_unbuilt_ui_explains_itself(client, tmp_path, monkeypatch):
    monkeypatch.setattr(spa, "APP_DIR", tmp_path / "nope")
    r = await client.get("/")
    assert r.status_code == 503
    assert "frontend" in r.text


@pytest.mark.asyncio
async def test_app_csp_forbids_inline_script(client, built_app):
    r = await client.get("/")
    csp = r.headers["content-security-policy"]
    script_src = next(p for p in csp.split(";") if p.strip().startswith("script-src"))
    assert "'unsafe-inline'" not in script_src
    # The retired Jinja URLs redirect into /app and carry the same strict policy.
    r = await client.get("/auth/login")
    assert r.status_code == 302
    legacy = r.headers["content-security-policy"]
    legacy_script = next(p for p in legacy.split(";") if p.strip().startswith("script-src"))
    assert "'unsafe-inline'" not in legacy_script
