"""Tests for Pillar 3: Agent Observability (Execution Waterfall, Custom Step Ingest & Model-Switch Timeline)."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from llm_gateway import database
from llm_gateway.auth.models import Role, User
from llm_gateway.licensing.client import get_licencia_client
from llm_gateway.licensing.models import LicenseState, LicenseTier
from llm_gateway.main import app as main_app
from llm_gateway.models import AgentRun, AgentStep
from llm_gateway.observability import agents as agents_mod
from llm_gateway.observability.agents import (
    AgentRecorder,
    agent_run_detail,
    agent_run_timeline,
    flush_agent_records,
    normalize_span_kind,
    record_client_step,
)
from llm_gateway.routers.admin import current_active_user
from llm_gateway.routers.agent_steps import router as agent_steps_router


def _set_plan(tier: LicenseTier, features: dict | None = None) -> None:
    get_licencia_client().state = LicenseState(
        tier=tier,
        is_valid=True,
        is_community=(tier == LicenseTier.COMMUNITY),
        features=features or {},
        limits={},
    )


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
async def obs_db(monkeypatch):
    """Isolated in-memory SQLite DB patched into database.get_session_context + fresh recorder."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def _ctx():
        async with session_factory() as s:
            yield s

    monkeypatch.setattr(database, "get_session_context", _ctx)

    rec = AgentRecorder()
    monkeypatch.setattr(agents_mod, "_recorder", rec)

    yield session_factory, rec

    await engine.dispose()


def _make_steps_test_app() -> FastAPI:
    """Mount agent_steps_router with lightweight header-based user injection for unit tests."""
    test_app = FastAPI()

    @test_app.middleware("http")
    async def _inject_user(request: Request, call_next):
        api_key = request.headers.get("x-api-key")
        if api_key == "valid-key-tenant-a":
            request.state.user = SimpleNamespace(owner_id="tenant-a", key_hash="hash-a")
        elif api_key == "valid-key-tenant-b":
            request.state.user = SimpleNamespace(owner_id="tenant-b", key_hash="hash-b")
        return await call_next(request)

    test_app.include_router(agent_steps_router)
    return test_app


# --------------------------------------------------------------------------- #
# 1. Span kind normalization (AgentStep.kind max_length=8)
# --------------------------------------------------------------------------- #
def test_normalize_span_kind_bounds_and_aliases():
    for canonical in ("llm", "mcp", "tool", "db", "compact", "handoff", "error", "cache"):
        assert normalize_span_kind(canonical) == canonical
        assert len(normalize_span_kind(canonical)) <= 8

    assert normalize_span_kind("COMPACTION") == "compact"
    assert normalize_span_kind("database") == "db"
    assert normalize_span_kind("sql") == "db"
    assert normalize_span_kind("llm_call") == "llm"
    assert normalize_span_kind("mcp_tool") == "mcp"
    assert normalize_span_kind("err") == "error"
    assert normalize_span_kind("very_long_custom_span_kind") == "very_lon"
    assert len(normalize_span_kind("very_long_custom_span_kind")) <= 8
    assert normalize_span_kind(None) == "tool"
    assert normalize_span_kind("   ") == "tool"


# --------------------------------------------------------------------------- #
# 2. Multi-hop run: llm m1 -> mcp tool -> db via /v1/agents/steps -> model switch llm m2 -> error
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_multihop_waterfall_model_switch_and_client_step_ingest(obs_db):
    _session_factory, rec = obs_db
    steps_app = _make_steps_test_app()

    run_id = "run-multihop-1"
    session_id = "sess-mh-42"

    # Hop 1: initial LLM call on model m1
    rec.record_llm_step(
        run_ctx={"run_id": run_id, "agent": "orchestrator", "session_key": session_id, "kind": "llm"},
        model="qwen2.5-7b",
        server="vllm-1",
        owner_id="tenant-a",
        ok=True,
        cancelled=False,
        dur_ms=120.0,
        ttft_ms=22.5,
        tokens_in=300,
        tokens_out=80,
        cost_usd=0.002,
    )
    # Hop 2: MCP tool call
    agents_mod.record_mcp_step(
        run_ctx={"run_id": run_id, "agent": "orchestrator", "session_key": session_id},
        server="postgres",
        tool="query_schema",
        ok=True,
        dur_ms=45.0,
        owner_id="tenant-a",
    )

    # Hop 3: DB step ingested via POST /v1/agents/steps using headers + body
    async with AsyncClient(transport=ASGITransport(app=steps_app), base_url="http://test") as c:
        resp = await c.post(
            "/v1/agents/steps",
            headers={
                "x-api-key": "valid-key-tenant-a",
                "x-llm-gateway-run-id": run_id,
                "x-llm-gateway-agent": "orchestrator",
                "x-llm-gateway-session-id": session_id,
            },
            json={
                "name": "pg_select_orders",
                "kind": "db",
                "duration_ms": 35.0,
                "status": "ok",
            },
        )
        assert resp.status_code == 202, resp.text
        assert resp.json() == {"accepted": True, "run_id": run_id, "kind": "db"}

        # Also ingest a compaction step via body fallback (no run headers)
        resp_compact = await c.post(
            "/v1/agents/steps",
            headers={"x-api-key": "valid-key-tenant-a"},
            json={
                "run_id": run_id,
                "agent": "orchestrator",
                "session_id": session_id,
                "name": "rcm_compact_window",
                "kind": "compact",
                "duration_ms": 15.0,
                "status": "ok",
            },
        )
        assert resp_compact.status_code == 202

    # Hop 4: LLM call switches to stronger model m2
    rec.record_llm_step(
        run_ctx={"run_id": run_id, "agent": "orchestrator", "session_key": session_id, "kind": "llm"},
        model="gpt-4o",
        server="openai-primary",
        owner_id="tenant-a",
        ok=True,
        cancelled=False,
        dur_ms=200.0,
        ttft_ms=55.0,
        tokens_in=500,
        tokens_out=150,
        cost_usd=0.015,
    )

    # Hop 5: final error step (via /v1/agents/steps with status=error)
    async with AsyncClient(transport=ASGITransport(app=steps_app), base_url="http://test") as c:
        resp_err = await c.post(
            "/v1/agents/steps",
            headers={
                "x-api-key": "valid-key-tenant-a",
                "x-llm-gateway-run-id": run_id,
                "x-llm-gateway-agent": "orchestrator",
                "x-llm-gateway-session-id": session_id,
            },
            json={
                "name": "deploy_webhook",
                "kind": "tool",
                "duration_ms": 85.0,
                "status": "error",
                "error": "502 Bad Gateway",
            },
        )
        assert resp_err.status_code == 202

    # Verify live peek_run works BEFORE flushing to DB
    peeked = rec.peek_run(run_id)
    assert peeked is not None
    assert len(peeked["steps"]) == 6

    # Verify timeline BEFORE flush (live in-memory view)
    live_tl = await agent_run_timeline(run_id)
    assert live_tl is not None
    assert len(live_tl["timeline"]) == 6

    # Flush to DB and verify timeline again
    written = await flush_agent_records()
    assert written == 7  # 1 run + 6 steps
    assert rec.peek_run(run_id) is None

    tl = await agent_run_timeline(run_id)
    assert tl is not None

    # Check waterfall steps & model_switched_from marker
    wf = tl["timeline"]
    assert [s["kind"] for s in wf] == ["llm", "mcp", "db", "compact", "llm", "tool"]
    assert [s["seq"] for s in wf] == [1, 2, 3, 4, 5, 6]
    assert wf[0]["offset_ms"] == pytest.approx(0.0)
    assert all(wf[i]["offset_ms"] >= wf[i - 1]["offset_ms"] for i in range(1, len(wf)))
    assert wf[0]["model_switched_from"] is None
    assert wf[4]["model"] == "gpt-4o"
    assert wf[4]["model_switched_from"] == "qwen2.5-7b"
    assert wf[5]["status"] == "error"
    assert wf[5]["error"] == "502 Bad Gateway"

    # Total pct_of_total sums to ~100%
    assert sum(s["pct_of_total"] for s in wf) == pytest.approx(100.0, abs=0.2)

    # Milestone events: model_switch, compaction, error
    ev_types = [e["type"] for e in tl["events"]]
    assert "model_switch" in ev_types
    assert "compaction" in ev_types
    assert "error" in ev_types
    ms_ev = next(e for e in tl["events"] if e["type"] == "model_switch")
    assert ms_ev["from_model"] == "qwen2.5-7b"
    assert ms_ev["to_model"] == "gpt-4o"

    # Summary time / token / cost breakdown
    summary = tl["summary"]
    assert summary["total_steps"] == 6
    assert summary["total_duration_ms"] == pytest.approx(500.0)
    assert summary["llm_ms"] == pytest.approx(320.0)
    assert summary["mcp_ms"] == pytest.approx(45.0)
    assert summary["db_ms"] == pytest.approx(35.0)
    assert summary["tool_ms"] == pytest.approx(85.0)
    assert summary["other_ms"] == pytest.approx(15.0)
    assert summary["llm_calls"] == 2
    assert summary["mcp_calls"] == 1
    assert summary["tool_calls"] == 1
    assert summary["model_switches"] == 1
    assert summary["errors"] == 1
    assert summary["tokens_in"] == 800
    assert summary["tokens_out"] == 230
    assert summary["cost_usd"] == pytest.approx(0.017)
    assert summary["models_used"] == ["qwen2.5-7b", "gpt-4o"]


# --------------------------------------------------------------------------- #
# 3. Partial flush deduplication + child sub-agent linking
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_partial_flush_no_duplicates_and_child_subagent_linking(obs_db):
    session_factory, rec = obs_db
    t0 = _now() - timedelta(seconds=10)

    # Seed partially flushed parent run + 1 DB step, plus 1 DB child run
    async with session_factory() as s:
        s.add(AgentRun(
            run_id="parent-run",
            agent="planner",
            session_key="sess-tree-1",
            owner_id="tenant-a",
            status="active",
            requests=1,
            errors=0,
            tokens_in=100,
            tokens_out=40,
            cost_usd=0.004,
            first_ts=t0,
            last_ts=t0 + timedelta(milliseconds=100),
        ))
        s.add(AgentStep(
            run_id="parent-run",
            seq=1,
            ts=t0,
            kind="llm",
            agent="planner",
            model="claude-3-5-haiku",
            status="ok",
            dur_ms=100.0,
            tokens_in=100,
            tokens_out=40,
        ))
        s.add(AgentRun(
            run_id="child-db",
            agent="sql-worker",
            parent_agent="planner",
            session_key="sess-tree-1",
            owner_id="tenant-a",
            status="completed",
            requests=2,
            errors=0,
            tokens_in=50,
            tokens_out=25,
            cost_usd=0.001,
            first_ts=t0 + timedelta(seconds=1),
            last_ts=t0 + timedelta(seconds=2),
        ))
        await s.commit()

    # Add a duplicate step in _recorder with the exact same timestamp & fields as DB seq=1
    with rec._lock:
        rec._steps.append({
            "run_id": "parent-run",
            "seq": 1,
            "ts": t0,
            "kind": "llm",
            "agent": "planner",
            "model": "claude-3-5-haiku",
            "server": None,
            "owner_id": "tenant-a",
            "status": "ok",
            "dur_ms": 100.0,
            "ttft_ms": None,
            "tokens_in": 100,
            "tokens_out": 40,
            "tool": None,
            "error": None,
        })

    # Add a brand new un-flushed step to parent-run AND an un-flushed child sub-agent run
    record_client_step(
        run_id="parent-run",
        agent="planner",
        name="delegate_reviewer",
        kind="handoff",
        duration_ms=12.0,
        owner_id="tenant-a",
        session_id="sess-tree-1",
    )
    record_client_step(
        run_id="child-live",
        agent="code-reviewer",
        parent_agent="planner",
        session_id="sess-tree-1",
        name="lint_diff",
        kind="tool",
        duration_ms=55.0,
        owner_id="tenant-a",
    )

    tl = await agent_run_timeline("parent-run")
    assert tl is not None
    # Duplicate DB step was NOT double-counted; only 2 unique steps exist
    assert tl["summary"]["total_steps"] == 2
    assert [s["kind"] for s in tl["timeline"]] == ["llm", "handoff"]
    assert [s["seq"] for s in tl["timeline"]] == [1, 2]

    # Handoff event extracted
    assert any(e["type"] == "handoff" for e in tl["events"])

    # Both DB child and live in-memory child linked via session_key + parent_agent == planner
    child_ids = [c["run_id"] for c in tl["children"]]
    assert child_ids == ["child-db", "child-live"]
    assert tl["children"][0]["duration_ms"] == pytest.approx(1000.0)

    # agent_run_detail also sees merged live steps
    detail = await agent_run_detail("parent-run")
    assert detail is not None
    assert len(detail["steps"]) == 2


# --------------------------------------------------------------------------- #
# 4. Auth, validation, 404, and Pro-tier gate checks
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_ingest_auth_and_validation_checks(obs_db):
    steps_app = _make_steps_test_app()
    async with AsyncClient(transport=ASGITransport(app=steps_app), base_url="http://test") as c:
        # Unauthenticated request on /v1/agents/steps -> 401
        r_unauth = await c.post(
            "/v1/agents/steps",
            json={"name": "query_db", "kind": "db", "duration_ms": 10.0},
        )
        assert r_unauth.status_code == 401

        # Invalid kind -> 422
        r_bad_kind = await c.post(
            "/v1/agents/steps",
            headers={"x-api-key": "valid-key-tenant-a"},
            json={"name": "x", "kind": "invalid_kind", "duration_ms": 5.0},
        )
        assert r_bad_kind.status_code == 422

        # Negative duration -> 422
        r_neg_dur = await c.post(
            "/v1/agents/steps",
            headers={"x-api-key": "valid-key-tenant-a"},
            json={"name": "x", "kind": "tool", "duration_ms": -1.0},
        )
        assert r_neg_dur.status_code == 422

        # Invalid status -> 422
        r_bad_status = await c.post(
            "/v1/agents/steps",
            headers={"x-api-key": "valid-key-tenant-a"},
            json={"name": "x", "kind": "tool", "status": "pending"},
        )
        assert r_bad_status.status_code == 422

        # Name > 128 chars -> 422
        r_long_name = await c.post(
            "/v1/agents/steps",
            headers={"x-api-key": "valid-key-tenant-a"},
            json={"name": "a" * 129, "kind": "tool"},
        )
        assert r_long_name.status_code == 422


@pytest.mark.asyncio
async def test_timeline_api_pro_gate_roles_and_404(obs_db):
    _session_factory, _rec = obs_db
    record_client_step(
        run_id="api-run-1",
        agent="researcher",
        name="fetch_docs",
        kind="tool",
        duration_ms=40.0,
        owner_id="tenant-a",
        session_id="sess-api-1",
    )

    manager = User(
        id=uuid.uuid4(),
        email="mgr@test.local",
        hashed_password="hash",
        is_active=True,
        is_superuser=False,
        role=Role.MANAGER,
        is_verified=True,
    )
    viewer = User(
        id=uuid.uuid4(),
        email="viewer@test.local",
        hashed_password="hash",
        is_active=True,
        is_superuser=False,
        role=Role.VIEWER,
        is_verified=True,
    )

    prev_override = main_app.dependency_overrides.get(current_active_user)
    try:
        main_app.dependency_overrides[current_active_user] = lambda: manager
        async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as c:
            # Enterprise tier + manager -> 200 (sees buffered live run!)
            _set_plan(LicenseTier.ENTERPRISE)
            r_ok = await c.get("/admin/observability/agent-runs/api-run-1/timeline")
            assert r_ok.status_code == 200, r_ok.text
            body = r_ok.json()
            assert body["run"]["run_id"] == "api-run-1"
            assert body["summary"]["tool_calls"] == 1
            assert body["summary"]["tool_ms"] == pytest.approx(40.0)

            # Unknown run -> 404
            r_404 = await c.get("/admin/observability/agent-runs/does-not-exist/timeline")
            assert r_404.status_code == 404

            # Community tier -> 403 (Pro gate enforced)
            _set_plan(LicenseTier.COMMUNITY, {"observability": False, "observability_live": True})
            r_comm = await c.get("/admin/observability/agent-runs/api-run-1/timeline")
            assert r_comm.status_code == 403

            # Viewer role on Enterprise -> 403 (requires manager)
            _set_plan(LicenseTier.ENTERPRISE)
            main_app.dependency_overrides[current_active_user] = lambda: viewer
            r_viewer = await c.get("/admin/observability/agent-runs/api-run-1/timeline")
            assert r_viewer.status_code == 403
    finally:
        if prev_override is None:
            main_app.dependency_overrides.pop(current_active_user, None)
        else:
            main_app.dependency_overrides[current_active_user] = prev_override
