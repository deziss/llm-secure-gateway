"""Regression tests for the 2.1.2 review fixes (one section per fixed item).

Every test here fails on the pre-fix code; see the section comments for why.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote

import pytest
from typing import Optional
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

import llm_gateway.config as config
from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.models import (
    APIKey,
    GpuMetrics1h,
    ModelPricing,
    ModelTelemetry1h,
    ModelTelemetryRollup,
    NodeMetrics1h,
    Owner,
)
from llm_gateway.observability import api as obs_api
from llm_gateway.observability import ingest
from llm_gateway.observability import leader as leader_mod
from llm_gateway.observability import store as store_mod
from llm_gateway.observability.collect import poller
from llm_gateway.routers import owners, spa
from llm_gateway.services import retention_service
from llm_gateway.services import telemetry_rollup as tr
from llm_gateway.services.auth_service import _key_cache
from llm_gateway.services.spend_service import upsert_model_pricing

CSRF = {"x-csrf-token": "test-csrf-token"}


@pytest.fixture
async def db_sess():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


@pytest.fixture
def built_app(tmp_path, monkeypatch):
    """A fake `vite build` output so the SPA tests never depend on Node."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text('<!doctype html><div id="root"></div>')
    monkeypatch.setattr(spa, "APP_DIR", tmp_path)
    return tmp_path


@pytest.fixture
async def anon_client(db_sess):
    """The real app, no auth overrides: what an unauthenticated caller sees."""
    from llm_gateway.main import app

    async def _sess():
        yield db_sess

    app.dependency_overrides[get_session] = _sess
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


# --------------------------------------------------------------------------- #
# 1. middleware.py: SPA paths skip auth/policy for GET/HEAD only.
#    Pre-fix, an anonymous POST /reports skipped AuthMiddleware and reached the
#    proxy catch-all (500/5xx here instead of 401).
# --------------------------------------------------------------------------- #
def _scope(path: str, method: str) -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
        "headers": [], "client": ("127.0.0.1", 1234), "server": ("test", 80),
        "scheme": "http", "root_path": "",
    }


async def _drive(middleware, path: str, method: str):
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await middleware(_scope(path, method), receive, send)
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return status


def _recording_app():
    calls: list[str] = []

    async def inner(scope, receive, send):
        calls.append(scope["method"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return inner, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/reports", "/settings", "/servers", "/login"])
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_auth_middleware_blocks_anonymous_writes_on_spa_paths(path, method):
    from llm_gateway.middleware import AuthMiddleware

    inner, calls = _recording_app()
    status = await _drive(AuthMiddleware(inner), path, method)
    assert status == 401
    assert calls == [], f"anonymous {method} {path} reached the downstream app"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_auth_middleware_still_serves_spa_shell_for_get_and_head(method):
    from llm_gateway.middleware import AuthMiddleware

    inner, calls = _recording_app()
    assert await _drive(AuthMiddleware(inner), "/reports", method) == 200
    assert calls == [method]


@pytest.mark.asyncio
async def test_policy_middleware_evaluates_spa_path_writes_but_not_reads():
    from llm_gateway.middleware import PolicyMiddleware

    engine = MagicMock()
    engine.evaluate = AsyncMock(return_value=False)
    with patch("llm_gateway.policy.get_policy_engine", return_value=engine), \
            patch("llm_gateway.audit.get_audit_logger", return_value=MagicMock()):
        inner, calls = _recording_app()
        assert await _drive(PolicyMiddleware(inner), "/reports", "POST") == 403
        assert engine.evaluate.await_count == 1 and calls == []

        inner, calls = _recording_app()
        assert await _drive(PolicyMiddleware(inner), "/reports", "GET") == 200
        assert engine.evaluate.await_count == 1 and calls == ["GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/reports", "/settings"])
async def test_anonymous_post_to_spa_path_is_rejected_end_to_end(anon_client, built_app, path):
    r = await anon_client.post(path, json={"model": "x", "messages": []})
    assert r.status_code in (401, 403, 405), (path, r.status_code, r.text[:120])


@pytest.mark.asyncio
async def test_anonymous_get_reports_still_serves_spa_shell(anon_client, built_app):
    r = await anon_client.get("/reports")
    assert r.status_code == 200
    assert '<div id="root">' in r.text


# --------------------------------------------------------------------------- #
# 2. routers/owners.py: project owners cannot lift guard-rails on their own
#    key/project; admins/managers can; unchanged resends and name edits are OK.
#    Pre-fix, every PATCH below that expects 403 returned 200.
# --------------------------------------------------------------------------- #
def _owners_app(session: AsyncSession, *, user_id: str, role: Role, is_superuser: bool = False) -> FastAPI:
    app = FastAPI()
    app.include_router(owners.router)
    user = SimpleNamespace(id=user_id, email=f"{user_id}@test.local", role=role, is_superuser=is_superuser)
    app.dependency_overrides[current_active_user] = lambda: user

    async def _sess():
        yield session

    app.dependency_overrides[get_session] = _sess
    return app


def _http(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://gateway.local")


@pytest.fixture
async def owned_project(db_sess):
    """Project `proj-1` owned by developer `u-1`, with one budgeted key."""
    _key_cache.clear()
    async with _http(_owners_app(db_sess, user_id="admin-1", role=Role.ADMIN, is_superuser=True)) as ac:
        r = await ac.post("/admin/owners", json={
            "id": "proj-1", "type": "project", "name": "Proj One", "email": "p1@test.local",
            "user_id": "u-1", "max_keys": 5, "monthly_budget_usd": 120.0,
            "block_endpoints": True, "is_active": True,
        })
        assert r.status_code == 200, r.text
        rk = await ac.post("/admin/keys", json={
            "owner": "proj-1", "scopes": ["llm:chat"], "rate_limit_rpm": 100, "monthly_budget_usd": 45.0,
        })
        assert rk.status_code == 200, rk.text
    return SimpleNamespace(prefix=rk.json()["prefix"])


async def _key_row(session: AsyncSession, prefix: str) -> APIKey:
    session.expire_all()
    return (await session.execute(select(APIKey).where(APIKey.prefix == prefix))).scalars().first()


async def _owner_row(session: AsyncSession) -> Owner:
    session.expire_all()
    return (await session.execute(select(Owner).where(Owner.id == "proj-1"))).scalars().first()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"monthly_budget_usd": 999.0},
    {"monthly_budget_usd": None},
    {"rate_limit_rpm": 100000},
    {"rate_limit_tpm": 1},
    {"max_concurrency": 64},
    {"monthly_budget_usd": 45.0, "rate_limit_rpm": 5000},  # one unchanged + one changed
])
async def test_key_owner_cannot_change_budget_or_rate_limit(db_sess, owned_project, body):
    async with _http(_owners_app(db_sess, user_id="u-1", role=Role.DEVELOPER)) as ac:
        r = await ac.patch(f"/admin/keys/{owned_project.prefix}", json=body)
    assert r.status_code == 403, r.text
    key = await _key_row(db_sess, owned_project.prefix)
    assert key.monthly_budget_usd == 45.0 and key.rate_limit_rpm == 100  # untouched


@pytest.mark.asyncio
async def test_key_owner_may_resend_unchanged_values(db_sess, owned_project):
    async with _http(_owners_app(db_sess, user_id="u-1", role=Role.DEVELOPER)) as ac:
        r = await ac.patch(f"/admin/keys/{owned_project.prefix}",
                           json={"monthly_budget_usd": 45.0, "rate_limit_rpm": 100})
    assert r.status_code == 200, r.text
    assert r.json()["monthly_budget_usd"] == 45.0 and r.json()["rate_limit_rpm"] == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("role,is_superuser", [(Role.ADMIN, True), (Role.MANAGER, False)])
async def test_admin_and_manager_can_change_key_limits(db_sess, owned_project, role, is_superuser):
    async with _http(_owners_app(db_sess, user_id="boss", role=role, is_superuser=is_superuser)) as ac:
        r = await ac.patch(f"/admin/keys/{owned_project.prefix}",
                           json={"monthly_budget_usd": 999.0, "rate_limit_rpm": 777})
    assert r.status_code == 200, r.text
    key = await _key_row(db_sess, owned_project.prefix)
    assert key.monthly_budget_usd == 999.0 and key.rate_limit_rpm == 777


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("max_keys", 500),
    ("monthly_budget_usd", 1_000_000.0),
    ("monthly_budget_usd", None),
    ("block_endpoints", False),
    ("is_active", False),
])
async def test_project_owner_cannot_change_guard_rail_fields(db_sess, owned_project, field, value):
    async with _http(_owners_app(db_sess, user_id="u-1", role=Role.DEVELOPER)) as ac:
        r = await ac.patch("/admin/owners/proj-1", json={field: value})
    assert r.status_code == 403, r.text
    assert field in r.json()["detail"]
    owner = await _owner_row(db_sess)
    assert (owner.max_keys, owner.monthly_budget_usd, owner.block_endpoints, owner.is_active) == (5, 120.0, True, True)


@pytest.mark.asyncio
async def test_project_owner_may_resend_unchanged_values_and_rename(db_sess, owned_project):
    async with _http(_owners_app(db_sess, user_id="u-1", role=Role.DEVELOPER)) as ac:
        same = await ac.patch("/admin/owners/proj-1", json={
            "max_keys": 5, "monthly_budget_usd": 120.0, "block_endpoints": True, "is_active": True,
        })
        assert same.status_code == 200, same.text
        renamed = await ac.patch("/admin/owners/proj-1", json={
            "name": "Renamed", "description": "new text",
            "max_keys": 5, "monthly_budget_usd": 120.0, "block_endpoints": True, "is_active": True,
        })
        assert renamed.status_code == 200, renamed.text
    owner = await _owner_row(db_sess)
    assert owner.name == "Renamed" and owner.description == "new text"


@pytest.mark.asyncio
async def test_admin_can_change_every_owner_field(db_sess, owned_project):
    async with _http(_owners_app(db_sess, user_id="admin-1", role=Role.ADMIN, is_superuser=True)) as ac:
        r = await ac.patch("/admin/owners/proj-1", json={
            "max_keys": 9, "monthly_budget_usd": 7.5, "block_endpoints": False, "is_active": False, "name": "N",
        })
    assert r.status_code == 200, r.text
    owner = await _owner_row(db_sess)
    assert (owner.max_keys, owner.monthly_budget_usd, owner.block_endpoints, owner.is_active, owner.name) == (
        9, 7.5, False, False, "N")


# --------------------------------------------------------------------------- #
# 3. routers/spa.py legacy_app_subpath: never a protocol-relative redirect.
#    Pre-fix, /app/%09/evil.com redirected to "/%09/evil.com" (a tab that a
#    browser strips, leaving "//evil.com"), and %5C was kept as a backslash.
# --------------------------------------------------------------------------- #
_SAFE_LOCATION = re.compile(r"^/(?![/\\\s])")


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "/app//evil.com",
    "/app///evil.com",
    "/app/%5Cevil.com",
    "/app/%5C%5Cevil.com",
    "/app/%09/evil.com",
    "/app/%0A/evil.com",
    "/app/%0D%0A/evil.com",
    "/app/%20/evil.com",
    "/app/%2F/evil.com",
])
async def test_legacy_app_redirect_is_never_protocol_relative(client, built_app, url):
    r = await client.get(url, follow_redirects=False)
    if r.status_code != 302:
        # CR/LF in a path may be refused outright by the stack; that is also safe
        assert url.count("%0") and 400 <= r.status_code < 500, (url, r.status_code)
        return
    raw = r.headers["location"]
    assert not raw.startswith(("//", "/\\")), raw
    # what a browser would see after percent-decoding and dropping tab/newline
    decoded = re.sub(r"[\t\r\n]", "", unquote(raw))
    assert _SAFE_LOCATION.match(decoded), (url, raw, decoded)
    assert _SAFE_LOCATION.match(raw), (url, raw)


@pytest.mark.asyncio
async def test_legacy_app_subpath_keeps_path_and_query(client, built_app):
    r = await client.get("/app/reports?x=1", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/reports?x=1"
    r = await client.get("/app/observability/deployments?tab=a&b=2", follow_redirects=False)
    assert r.headers["location"] == "/observability/deployments?tab=a&b=2"
    r = await client.get("/app/", follow_redirects=False)
    assert r.headers["location"] == "/"


# --------------------------------------------------------------------------- #
# 4. services/report_pdf.py: non-ASCII title/meta must not crash the writer.
#    Pre-fix: UnicodeEncodeError from `.encode("ascii")` in _Pdf._text.
# --------------------------------------------------------------------------- #
def test_pdf_title_and_meta_accept_non_ascii():
    from llm_gateway.services.report_pdf import _Pdf

    doc = _Pdf()
    doc.title("Rapport — café ✓")
    doc.meta("Période: über 中文 (a\\b)")
    pdf = doc.build("Rapport — café ✓")
    assert pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF")
    assert b"Rapport ? caf? ?" in pdf


def test_render_report_pdf_with_non_ascii_everywhere():
    from llm_gateway.services.report_pdf import Table, render_report_pdf

    table = Table(
        title="Modèles",
        columns=[("Modèle", 2.0, "l"), ("Requêtes", 1.0, "r")],
        rows=[["café-✓", "12"]],
    )
    pdf = render_report_pdf(
        "Rapport — café ✓", ["Créé par équipe", ""],
        "Texte élégant — fin.", [table],
    )
    assert pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF")
    pdf.decode("latin-1")  # pure ASCII body apart from the binary-marker comment line


# --------------------------------------------------------------------------- #
# 5. Pricing upsert: omitted optional fields keep the existing row's value,
#    explicit null clears. Pre-fix, omitting them wiped description and
#    cached_input_cost_per_1m.
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_post_pricing_omitted_optionals_keep_existing(client):
    base = {"model": "keep-me", "provider": "acme", "input_cost_per_1m": 1.0, "output_cost_per_1m": 2.0}
    first = await client.post("/admin/pricing", headers=CSRF, json={
        **base, "cached_input_cost_per_1m": 0.1, "description": "negotiated"})
    assert first.status_code == 201, first.text

    second = await client.post("/admin/pricing", headers=CSRF, json={
        **base, "input_cost_per_1m": 1.5, "output_cost_per_1m": 2.5})
    assert second.status_code == 201, second.text
    body = second.json()
    assert body["id"] == first.json()["id"]
    assert body["input_cost_per_1m"] == 1.5 and body["output_cost_per_1m"] == 2.5
    assert body["cached_input_cost_per_1m"] == 0.1
    assert body["description"] == "negotiated"


@pytest.mark.asyncio
async def test_post_pricing_explicit_null_clears_cached_cost(client):
    base = {"model": "clear-me", "provider": "acme", "input_cost_per_1m": 1.0, "output_cost_per_1m": 2.0}
    await client.post("/admin/pricing", headers=CSRF, json={
        **base, "cached_input_cost_per_1m": 0.1, "description": "negotiated"})

    cleared = await client.post("/admin/pricing", headers=CSRF, json={**base, "cached_input_cost_per_1m": None})
    assert cleared.status_code == 201, cleared.text
    assert cleared.json()["cached_input_cost_per_1m"] is None
    assert cleared.json()["description"] == "negotiated"  # still omitted -> kept

    cleared_desc = await client.post("/admin/pricing", headers=CSRF, json={**base, "description": None})
    assert cleared_desc.json()["description"] is None


@pytest.mark.asyncio
async def test_post_pricing_new_row_without_optionals_has_none(client):
    r = await client.post("/admin/pricing", headers=CSRF, json={
        "model": "fresh", "provider": "acme", "input_cost_per_1m": 1.0, "output_cost_per_1m": 2.0})
    assert r.status_code == 201, r.text
    assert r.json()["cached_input_cost_per_1m"] is None and r.json()["description"] is None


@pytest.mark.asyncio
async def test_upsert_model_pricing_unset_keeps_and_none_clears(db_sess):
    await upsert_model_pricing(db_sess, "m", "acme", 1.0, 2.0, cached_input_cost_per_1m=0.2, description="d")
    kept = await upsert_model_pricing(db_sess, "m", "acme", 3.0, 4.0)
    assert (kept.input_cost_per_1m, kept.cached_input_cost_per_1m, kept.description) == (3.0, 0.2, "d")
    cleared = await upsert_model_pricing(db_sess, "m", "acme", 3.0, 4.0,
                                         cached_input_cost_per_1m=None, description=None)
    assert cleared.cached_input_cost_per_1m is None and cleared.description is None
    rows = (await db_sess.execute(select(ModelPricing).where(ModelPricing.model == "m"))).scalars().all()
    assert len(rows) == 1


# --------------------------------------------------------------------------- #
# 6. observability/api.py: POST /port-access/explain keeps the key out of URLs.
#    Pre-fix, the route only accepted GET (405).
# --------------------------------------------------------------------------- #
def _obs_app(role: Role) -> FastAPI:
    app = FastAPI()
    app.include_router(obs_api.router)
    app.dependency_overrides[current_active_user] = lambda: SimpleNamespace(
        id="u1", role=role, is_superuser=False)

    async def _sess():
        yield None

    app.dependency_overrides[get_session] = _sess
    return app


@pytest.mark.asyncio
async def test_port_access_explain_post_works_for_manager_and_get_still_works():
    expected = hashlib.sha256(b"sk-test-123").hexdigest()
    async with _http(_obs_app(Role.MANAGER)) as ac:
        post = await ac.post("/admin/observability/port-access/explain", json={"key": "sk-test-123"})
        assert post.status_code == 200, post.text
        assert post.json() == {"key_hash": expected}
        get = await ac.get("/admin/observability/port-access/explain?key=sk-test-123")
        assert get.status_code == 200 and get.json() == {"key_hash": expected}


@pytest.mark.asyncio
async def test_port_access_explain_post_validation_and_authorization():
    async with _http(_obs_app(Role.MANAGER)) as ac:
        for bad in ({}, {"key": ""}, {"key": "x" * 513}, {"nope": "x"}):
            r = await ac.post("/admin/observability/port-access/explain", json=bad)
            assert r.status_code == 422, (bad, r.status_code)
        # the key must not be accepted from the query string on POST
        assert (await ac.post("/admin/observability/port-access/explain?key=abc")).status_code == 422
    async with _http(_obs_app(Role.VIEWER)) as ac:
        r = await ac.post("/admin/observability/port-access/explain", json={"key": "sk"})
        assert r.status_code == 403


@pytest.mark.asyncio
async def test_port_access_explain_post_through_csrf_middleware(client):
    r = await client.post("/admin/observability/port-access/explain",
                          json={"key": "sk-test-123"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["key_hash"] == hashlib.sha256(b"sk-test-123").hexdigest()


def test_get_port_access_explain_is_marked_deprecated():
    from llm_gateway.main import app

    spec = app.openapi()["paths"]["/admin/observability/port-access/explain"]
    assert spec["get"].get("deprecated") is True
    assert "post" in spec


# --------------------------------------------------------------------------- #
# 7. observability/ingest.py: a pushed node sample cannot override the
#    gateway-owned identity/status keys. Pre-fix the sample was spread last.
# --------------------------------------------------------------------------- #
class _FakeIngestSession:
    def __init__(self, node_hosts):
        self.node_hosts = node_hosts

    async def execute(self, stmt):
        rows = self.node_hosts if "node_hosts" in str(stmt) else []
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    async def rollback(self):
        pass

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_node_push_sample_cannot_override_gateway_owned_fields(monkeypatch):
    ingest.reset_ingest_state()
    monkeypatch.setattr(poller, "_hosts", {})
    monkeypatch.setattr(poller, "_nodes", {})
    monkeypatch.setattr(poller, "_servers", {})
    monkeypatch.setattr(poller, "_targets", [])
    monkeypatch.setattr(poller, "_revision", 0)

    async def no_redis():
        return None

    monkeypatch.setattr(poller, "_get_redis", no_redis)

    token = "node-secret"
    sess = _FakeIngestSession([SimpleNamespace(
        name="node-1", token_hash=ingest.hash_agent_token(token), enabled=True,
        source="linux_agent", url="http://node-1:9100")])
    app = FastAPI()
    app.include_router(ingest.router)

    async def _sess():
        yield sess

    app.dependency_overrides[get_session] = _sess

    body = gzip.compress(json.dumps({
        "host": "node-1", "agent_version": "2.1.0", "seq": 1,
        "sent_at": "2026-12-08T08:00:00+00:00",
        "samples": [{
            "seq": 1, "ts": "2026-12-08T08:00:00+00:00", "cpu_pct": 12.5,
            "name": "evil-host", "status": "error", "mode": "pull",
            "source": "evil", "enabled": False, "error": "boom", "url": "http://evil",
            "agent_version": "9.9.9",
        }],
    }).encode())
    try:
        async with _http(app) as ac:
            r = await ac.post("/api/v1/agents/ingest", content=body,
                              headers={"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"})
        assert r.status_code == 200, r.text
        node = poller._nodes["node-1"]
        assert node["name"] == "node-1"
        assert node["status"] == "ok"
        assert node["mode"] == "push"
        assert node["source"] == "linux_agent"
        assert node["enabled"] is True
        assert node["error"] is None
        assert node["url"] == "http://node-1:9100"
        assert node["agent_version"] == "2.1.0"
        assert node["cpu_pct"] == 12.5  # ordinary metrics still pass through
        assert "evil-host" not in poller._nodes
    finally:
        ingest.reset_ingest_state()


# --------------------------------------------------------------------------- #
# 8. services/telemetry_rollup.py planner and rollup job.
# --------------------------------------------------------------------------- #
def test_pick_tier_respects_span_and_bin_size():
    h = 3600
    assert tr._pick_tier(6 * h + 60, 300) == "1m"          # "6h" window is now+1min wide
    assert tr._pick_tier(6 * h, 300) == "1m"
    assert tr._pick_tier(24 * h, 3600) == "1h"
    assert tr._pick_tier(24 * h, 300) == "1m"              # 1h rows cannot fill 5-minute bins
    assert tr._pick_tier(7 * 86400 + 60, 3600) == "1h"
    assert tr._pick_tier(30 * 86400, 86400) == "1d"
    assert tr._pick_tier(30 * 86400, 3600) == "1h"         # 1d rows cannot fill hourly bins
    assert tr._pick_tier(0, None) == "1m"
    assert tr._pick_tier(3 * 86400, None) == "1h"
    assert tr._pick_tier(30 * 86400, None) == "1d"


def _m1(bt, requests, server="srv", model="m", **kw):
    return ModelTelemetryRollup(bucket_time=bt, server=server, server_type="vllm", model=model,
                                requests=requests, **kw)


def _m1h(bt, requests, server="srv", model="m", **kw):
    return ModelTelemetry1h(bucket_time=bt, server=server, server_type="vllm", model=model,
                            requests=requests, **kw)


@pytest.fixture(autouse=False)
def clean_live_stats():
    store_mod.get_live_stats().clear_minute_rollups()
    yield
    store_mod.get_live_stats().clear_minute_rollups()


@pytest.mark.asyncio
async def test_6h_history_peak_rps_is_the_true_rate_not_12x(db_sess, clean_live_stats):
    """Steady 1 req/s in 1m rows, with 1h rows for the closed hours also present.

    Pre-fix, the 6h window (span 6h+1min) read the 1h tier and dropped each
    3600-request hour into one 5-minute bin: peak 12 rps.
    """
    now = datetime(2026, 12, 10, 14, 37)
    first_min = now - timedelta(hours=6)
    for i in range(6 * 60 + 1):
        db_sess.add(_m1(first_min + timedelta(minutes=i), 60))
    for h in range(8, 14):  # closed hours 08:00..13:00, as the rollup job would have built them
        db_sess.add(_m1h(datetime(2026, 12, 10, h), 3600))
    await db_sess.commit()

    out = await tr.query_model_history(db_sess, "6h", server="srv", model="m", now=now)
    m = out["models"][0]
    assert m["peak_rps"] == pytest.approx(1.0)
    assert max(p["rps"] for p in m["series"]) == pytest.approx(1.0)
    assert m["total_requests"] == (6 * 60 + 1) * 60  # 1m rows only: the 1h rows are not added on top


@pytest.mark.asyncio
async def test_24h_history_includes_closed_hour_not_yet_rolled_up(db_sess, clean_live_stats):
    """The 1h tier's watermark is one hour behind: the closed hour must come from 1m rows.

    Pre-fix, the 1h tier was read up to the start of the current hour and the 1m
    tier only from it, so the closed hour 13:00 read as zero (800, not 1400).
    """
    now = datetime(2026, 12, 10, 14, 2)
    for h in range(0, 13):  # 1h tier built through 12:00
        db_sess.add(_m1h(datetime(2026, 12, 10, h), 60))
    for mi in range(60):    # 13:00 closed but not rolled up yet
        db_sess.add(_m1(datetime(2026, 12, 10, 13, mi), 10))
    for mi in range(2):     # open hour
        db_sess.add(_m1(datetime(2026, 12, 10, 14, mi), 10))
    await db_sess.commit()

    out = await tr.query_model_history(db_sess, "24h", server="srv", model="m", now=now)
    m = out["models"][0]
    assert m["total_requests"] == 13 * 60 + 60 * 10 + 2 * 10
    hour13 = sum(p["requests"] for p in m["series"] if p["timestamp"].startswith("2026-12-10T13"))
    assert hour13 == 600


@pytest.mark.asyncio
async def test_24h_history_does_not_double_count_rolled_up_hours(db_sess, clean_live_stats):
    """1m rows still present for an hour the 1h tier covers must not be added twice."""
    now = datetime(2026, 12, 10, 14, 2)
    db_sess.add(_m1h(datetime(2026, 12, 10, 12), 600))
    for mi in range(60):
        db_sess.add(_m1(datetime(2026, 12, 10, 12, mi), 10))
    await db_sess.commit()
    out = await tr.query_model_history(db_sess, "24h", server="srv", model="m", now=now)
    assert out["models"][0]["total_requests"] == 600


@pytest.mark.asyncio
async def test_rollup_second_run_only_rebuilds_from_watermark_lookback(db_sess):
    now = datetime(2026, 12, 8, 15, 30)
    old_hour = datetime(2026, 12, 8, 2, 0)      # far behind the 1h watermark
    recent_hour = datetime(2026, 12, 8, 12, 0)  # inside the 3h lookback of the 14:00 watermark
    wm_hour = datetime(2026, 12, 8, 14, 0)
    for h in (old_hour, recent_hour, wm_hour):
        db_sess.add(_m1(h, 10))
    await db_sess.commit()

    first = await tr.run_rollup_once(db_sess, now=now)
    assert first["model_1h"] == 3

    async def hours():
        db_sess.expire_all()
        rows = (await db_sess.execute(select(ModelTelemetry1h))).scalars().all()
        return {r.bucket_time: r.requests for r in rows}

    assert await hours() == {old_hour: 10, recent_hour: 10, wm_hour: 10}

    # Untouched data: a second run changes nothing (idempotent) ...
    await tr.run_rollup_once(db_sess, now=now)
    assert await hours() == {old_hour: 10, recent_hour: 10, wm_hour: 10}

    # ... a late row inside the lookback is picked up, one older than it is not
    # re-aggregated (that work is O(retention) and may see pruned children).
    db_sess.add(_m1(old_hour + timedelta(minutes=30), 5))
    db_sess.add(_m1(recent_hour + timedelta(minutes=30), 7))
    await db_sess.commit()
    second = await tr.run_rollup_once(db_sess, now=now)
    assert second["model_1h"] == 2  # recent_hour and wm_hour only
    assert await hours() == {old_hour: 10, recent_hour: 17, wm_hour: 10}


@pytest.mark.asyncio
async def test_rollup_gpu_and_node_tiers_use_the_same_lookback(db_sess):
    from llm_gateway.models import GpuMetrics1m, NodeMetrics1m

    now = datetime(2026, 12, 8, 15, 30)
    for hour in (datetime(2026, 12, 8, 2), datetime(2026, 12, 8, 14)):
        db_sess.add(GpuMetrics1m(bucket_time=hour, host="gh", gpu_index=0,
                                 util_min=10.0, util_avg=20.0, util_max=30.0, sample_count=1))
        db_sess.add(NodeMetrics1m(bucket_time=hour, host="nh", cpu_avg=50.0, cpu_max=60.0, sample_count=1))
    await db_sess.commit()
    first = await tr.run_rollup_once(db_sess, now=now)
    assert first["gpu_1h"] == 2 and first["node_1h"] == 2
    second = await tr.run_rollup_once(db_sess, now=now)
    assert second["gpu_1h"] == 1 and second["node_1h"] == 1  # only wm-3h .. wm is re-read
    assert len((await db_sess.execute(select(GpuMetrics1h))).scalars().all()) == 2
    assert len((await db_sess.execute(select(NodeMetrics1h))).scalars().all()) == 2


# --------------------------------------------------------------------------- #
# 9. observability/leader.py: a Redis error stands the replica down; only a
#    sustained outage (>= 2 * ttl) falls back to the PG advisory lock.
#    Pre-fix, any Redis error fell straight through to the PG/"True" path,
#    creating a second leader.
# --------------------------------------------------------------------------- #
class _BrokenRedis:
    def __init__(self, exc):
        self.exc = exc

    async def eval(self, *a, **k):
        raise self.exc

    async def get(self, *a, **k):
        raise self.exc

    async def set(self, *a, **k):
        raise self.exc

    async def expire(self, *a, **k):
        raise self.exc


@pytest.fixture
def pristine_leader(monkeypatch):
    monkeypatch.setattr(leader_mod, "_redis_fail_since", None, raising=False)
    monkeypatch.setattr(leader_mod, "_last_leader", False)
    monkeypatch.setattr(leader_mod, "_pg_lock_conn", None)
    monkeypatch.setattr(leader_mod, "_is_leader_override", None)
    pg = AsyncMock(return_value=True)
    monkeypatch.setattr(leader_mod, "_acquire_pg_advisory", pg)
    yield pg


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [RuntimeError("redis down"), asyncio.TimeoutError(), ConnectionError("refused"),
                                 AttributeError("no eval")])
@pytest.mark.parametrize("pg_free", [True, False])
async def test_redis_error_on_postgres_defers_to_the_pg_lock(pristine_leader, exc, pg_free):
    """On Postgres the lease holder also holds the PG lock, so it is safe to use at once."""
    pristine_leader.return_value = pg_free
    got = await leader_mod.try_acquire_leader("obs:leader", 15, holder="rep-1", redis_client=_BrokenRedis(exc))
    assert got is pg_free
    assert leader_mod.is_leader() is pg_free
    pristine_leader.assert_awaited_once()
    assert leader_mod._redis_fail_since is not None


@pytest.mark.asyncio
async def test_redis_outage_without_postgres_stands_down_for_twice_the_ttl(pristine_leader, monkeypatch):
    pristine_leader.return_value = None  # SQLite: no shared lock
    client = _BrokenRedis(RuntimeError("redis down"))
    clock = {"t": 1000.0}
    monkeypatch.setattr(leader_mod, "time", SimpleNamespace(monotonic=lambda: clock["t"]), raising=False)

    assert await leader_mod.try_acquire_leader("k", 15, holder="r", redis_client=client) is False
    clock["t"] += 2 * 15 - 1  # still inside 2 * ttl
    assert await leader_mod.try_acquire_leader("k", 15, holder="r", redis_client=client) is False

    clock["t"] += 2  # now 2 * ttl + 1 after the first failure
    assert await leader_mod.try_acquire_leader("k", 15, holder="r", redis_client=client) is True


@pytest.mark.asyncio
async def test_redis_recovery_resets_the_outage_clock(pristine_leader):
    class Healthy(_BrokenRedis):
        async def eval(self, *a, **k):
            return 1

    leader_mod._redis_fail_since = time.monotonic() - 5
    assert await leader_mod.try_acquire_leader("k", 15, holder="r", redis_client=Healthy(None)) is True
    assert leader_mod._redis_fail_since is None


@pytest.mark.asyncio
async def test_redis_leader_stands_down_while_another_replica_holds_pg_lock(pristine_leader):
    class Healthy(_BrokenRedis):
        async def eval(self, *a, **k):
            return 1

    pristine_leader.return_value = False
    assert await leader_mod.try_acquire_leader("k", 15, holder="r", redis_client=Healthy(None)) is False


@pytest.mark.asyncio
async def test_pg_guard_error_trusts_the_redis_lease(pristine_leader):
    class Healthy(_BrokenRedis):
        async def eval(self, *a, **k):
            return 1

    pristine_leader.side_effect = OSError("db down")
    assert await leader_mod.try_acquire_leader("k", 15, holder="r", redis_client=Healthy(None)) is True


class _Cluster:
    """Two replicas sharing one Redis lease and one PG advisory lock (simulated).

    The leader module keeps per-process state, so each replica's turn swaps
    that state in and out; the PG lock and Redis lease live here.
    """

    def __init__(self, monkeypatch):
        self.lease: Optional[str] = None
        self.pg_owner: Optional[str] = None
        self.redis_up = {"A": True, "B": True}
        self.state = {r: {"_redis_fail_since": None, "_last_leader": False} for r in ("A", "B")}
        self.cur = None
        cluster = self

        async def acquire_pg(lock_name="obs_leader", *, raise_errors=False):
            if cluster.pg_owner in (None, cluster.cur):
                cluster.pg_owner = cluster.cur
                return True
            return False

        async def release_pg(lock_name):
            if cluster.pg_owner == cluster.cur:
                cluster.pg_owner = None

        monkeypatch.setattr(leader_mod, "_acquire_pg_advisory", acquire_pg)
        monkeypatch.setattr(leader_mod, "_release_pg_lock", release_pg)

    def _client(self, replica):
        cluster = self

        class C:
            async def eval(self, _lua, _n, _key, holder, _ttl):
                if not cluster.redis_up[replica]:
                    raise ConnectionError("link cut")
                if cluster.lease in (None, holder):
                    cluster.lease = holder
                    return 1
                return 0

        return C()

    async def tick(self, replica) -> bool:
        self.cur = replica
        for k, v in self.state[replica].items():
            setattr(leader_mod, k, v)
        got = await leader_mod.try_acquire_leader("k", 15, holder=replica, redis_client=self._client(replica))
        for k in self.state[replica]:
            self.state[replica][k] = getattr(leader_mod, k)
        return got

    async def round(self) -> dict:
        return {"A": await self.tick("A"), "B": await self.tick("B")}


@pytest.mark.asyncio
async def test_cluster_one_replica_redis_cut_never_makes_two_leaders(pristine_leader, monkeypatch):
    c = _Cluster(monkeypatch)
    assert await c.round() == {"A": True, "B": False}
    c.redis_up["B"] = False  # only B's link is cut; A keeps renewing
    for _ in range(10):  # well past 2 x TTL of failures on B
        assert await c.round() == {"A": True, "B": False}


@pytest.mark.asyncio
async def test_cluster_full_redis_outage_keeps_the_same_leader(pristine_leader, monkeypatch):
    c = _Cluster(monkeypatch)
    assert await c.round() == {"A": True, "B": False}
    c.redis_up = {"A": False, "B": False}
    for _ in range(5):
        assert await c.round() == {"A": True, "B": False}  # no gap, no second leader


@pytest.mark.asyncio
async def test_cluster_fallback_holder_hands_over_after_redis_returns(pristine_leader, monkeypatch):
    c = _Cluster(monkeypatch)
    c.redis_up = {"A": False, "B": False}
    assert await c.tick("B") is True  # B took the PG lock during the outage
    c.redis_up = {"A": True, "B": True}
    seen = []
    for _ in range(3):
        r = await c.round()
        assert sum(r.values()) <= 1  # never two leaders
        seen.append(r)
    assert seen[-1] == {"A": True, "B": False}  # B gave the PG lock back to the lease holder


# --------------------------------------------------------------------------- #
# 10. observability/api.py _enrich_ray_apps: a tagged replica belongs only to
#     the app/deployment in its tag. Pre-fix, engine_models re-attached
#     ServeReplica:b:d2 to app a / d1 (replicas 2 instead of 1).
# --------------------------------------------------------------------------- #
def test_ray_tagged_replica_is_not_counted_for_sibling_deployment():
    apps = [
        {"name": "a", "deployments": [{"name": "d1", "model_name": "m1"}]},
        {"name": "b", "deployments": [{"name": "d2", "model_name": "m2"}]},
    ]
    proc_a = {"pid": 111, "name": "ray::ServeReplica:a:d1", "engine": "ray",
              "engine_models": ["m1", "m2"], "used_memory_mib": 2000}
    proc_b = {"pid": 222, "name": "ray::ServeReplica:b:d2", "engine": "ray",
              "engine_models": ["m1", "m2"], "used_memory_mib": 1000}
    hosts = [{"name": "h1", "gpus": [{"index": 0, "processes": [proc_a, proc_b], "mem_total_mib": 8000}]}]

    out = obs_api._enrich_ray_apps(apps, hosts, None)
    d1 = out[0]["deployments"][0]
    d2 = out[1]["deployments"][0]
    assert (d1["gpu_replicas"], d1["vram_used_mib"]) == (1, 2000.0)
    assert (d2["gpu_replicas"], d2["vram_used_mib"]) == (1, 1000.0)


def test_ray_tagged_replica_of_other_app_alone_does_not_match():
    apps = [{"name": "a", "deployments": [{"name": "d1", "model_name": "m1"}]}]
    only_b = {"pid": 222, "name": "ray::ServeReplica:b:d2", "engine": "ray",
              "engine_models": ["m1"], "used_memory_mib": 1000}
    hosts = [{"name": "h1", "gpus": [{"index": 0, "processes": [only_b]}]}]
    d1 = obs_api._enrich_ray_apps(apps, hosts, None)[0]["deployments"][0]
    assert d1["gpu_replicas"] == 0 and d1["vram_used_mib"] is None and d1["gpus"] == []


def test_ray_untagged_ray_process_still_matches_by_model():
    apps = [{"name": "a", "deployments": [{"name": "d1", "model_name": "m1"}]}]
    untagged = {"pid": 5, "name": "ray::Worker", "engine": "ray", "engine_models": ["m1"],
                "used_memory_mib": 300}
    hosts = [{"name": "h1", "gpus": [{"index": 0, "processes": [untagged]}]}]
    d1 = obs_api._enrich_ray_apps(apps, hosts, None)[0]["deployments"][0]
    assert d1["gpu_replicas"] == 1 and d1["vram_used_mib"] == 300.0


# --------------------------------------------------------------------------- #
# 11. services/retention_service.py: 0 = keep forever is a valid tier window,
#     and a misordered config no longer kills the retention loop.
#     Pre-fix: ValueError from validate_retention_ordering / retention_loop.
# --------------------------------------------------------------------------- #
def test_zero_one_minute_retention_passes_ordering(monkeypatch):
    monkeypatch.setattr(config, "OBS_RETENTION_1M_DAYS", 0)
    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 90)
    monkeypatch.setattr(config, "OBS_RETENTION_1D_DAYS", 400)
    retention_service.validate_retention_ordering()

    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 0)  # also keep-forever
    retention_service.validate_retention_ordering()

    monkeypatch.setattr(config, "OBS_RETENTION_1D_DAYS", 30)  # 1h forever, 1d finite: no ordering to violate
    retention_service.validate_retention_ordering()


def test_fractional_retention_windows_still_rejected(monkeypatch):
    monkeypatch.setattr(config, "OBS_RETENTION_1M_DAYS", 7)
    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 1)
    monkeypatch.setattr(config, "OBS_RETENTION_1D_DAYS", 400)
    with pytest.raises(ValueError):
        retention_service.validate_retention_ordering()
    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 90)
    monkeypatch.setattr(config, "OBS_RETENTION_1D_DAYS", 30)  # 1d < 1h
    with pytest.raises(ValueError):
        retention_service.validate_retention_ordering()


@pytest.mark.asyncio
async def test_retention_loop_survives_invalid_ordering(monkeypatch, caplog):
    monkeypatch.setattr(config, "OBS_RETENTION_1M_DAYS", 7)
    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 1)  # invalid: < 2
    runs: list[int] = []

    async def fake_cleanup(*a, **k):
        runs.append(1)
        raise asyncio.CancelledError  # leave the otherwise endless loop

    monkeypatch.setattr(retention_service, "run_retention_cleanup", fake_cleanup)
    with caplog.at_level("ERROR", logger=retention_service.logger.name):
        with pytest.raises(asyncio.CancelledError):
            await retention_service.retention_loop()
    assert runs == [1], "the loop must reach the first cleanup run despite the invalid ordering"
    assert any("OBS_RETENTION_1H_DAYS" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_retention_loop_keeps_running_after_a_failed_cleanup(monkeypatch):
    monkeypatch.setattr(config, "OBS_RETENTION_1M_DAYS", 7)
    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 1)
    calls: list[int] = []

    async def flaky_cleanup(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db hiccup")

    async def fake_sleep(_s):
        if len(calls) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(retention_service, "run_retention_cleanup", flaky_cleanup)
    monkeypatch.setattr(retention_service, "asyncio",
                        SimpleNamespace(sleep=fake_sleep, CancelledError=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await retention_service.retention_loop()
    assert len(calls) == 2
