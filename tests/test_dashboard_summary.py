"""Dashboard summary aggregates, run against a real (in-memory SQLite) database."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel

from llm_gateway.models import APIKey, AuditLog, CachedResponse, LLMBackend, Owner, SpendRecord
from llm_gateway.routers.dashboard import dashboard_summary


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
async def session():
    from llm_gateway.observability.store import get_live_stats

    get_live_stats().clear_minute_rollups()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    get_live_stats().clear_minute_rollups()
    await engine.dispose()


async def _seed(s):
    now = _now()
    s.add(Owner(id="team:a", type="project", name="Team A", monthly_budget_usd=10.0))
    s.add(Owner(id="team:b", type="project", name="Team B", monthly_budget_usd=100.0))
    s.add(APIKey(key_hash="h1", prefix="sk-aaa", owner_id="team:a", scopes=["llm:chat"],
                 monthly_budget_usd=5.0, expires_at=now + timedelta(days=2)))
    s.add(APIKey(key_hash="h2", prefix="sk-bbb", owner_id="team:b", scopes=["llm:chat"],
                 expires_at=now + timedelta(days=30)))
    # Today: 9.0 on team:a via key h1 (90% of owner budget, 180% of key budget)
    s.add(SpendRecord(owner_id="team:a", api_key_hash="h1", model="gpt-4o", provider="openai",
                      input_tokens=100, output_tokens=50, cost_usd=9.0, created_at=now))
    s.add(SpendRecord(owner_id="team:b", api_key_hash="h2", model="llama3", provider="ollama",
                      input_tokens=10, output_tokens=5, cost_usd=0.0, created_at=now))
    s.add(SpendRecord(owner_id="team:b", api_key_hash="h2", model="llama3", provider="ollama",
                      input_tokens=10, output_tokens=5, cost_usd=0.0, created_at=now))
    s.add(CachedResponse(cache_key="c1", model="gpt-4o", response_json="{}", input_tokens=100,
                         output_tokens=50, hit_count=3, expires_at=now + timedelta(hours=1)))
    s.add(CachedResponse(cache_key="c2", model="gpt-4o", response_json="{}", hit_count=99,
                         expires_at=now - timedelta(hours=1)))  # expired: ignored
    s.add(AuditLog(event_type="policy_eval", identity="apikey:x", resource="/v1/chat", decision="deny", timestamp=now))
    s.add(AuditLog(event_type="policy_eval", identity="apikey:y", resource="/v1/chat", decision="allow", timestamp=now))
    s.add(AuditLog(event_type="key_created", identity="admin", resource="k", decision="error",
                   timestamp=now - timedelta(days=3)))  # outside 24h
    s.add(LLMBackend(name="b1", base_url="http://b1", backend_type="ollama", models=["llama3", "qwen"]))
    await s.commit()


async def test_summary_aggregates(session):
    await _seed(session)
    service = AsyncMock()
    service.get_setting = AsyncMock(return_value="true")
    out = await dashboard_summary(session=session, service=service, user=None)

    today = out["spend"]["today"]
    assert today["cost_usd"] == 9.0
    assert today["requests"] == 3
    assert (today["input_tokens"], today["output_tokens"]) == (120, 60)
    assert len(out["spend"]["daily"]) == 14
    assert out["spend"]["daily"][-1]["cost_usd"] == 9.0

    assert out["top_models"][0] == {"model": "llama3", "requests": 2, "tokens": 30, "cost_usd": 0.0}

    budgets = {(b["kind"], b["label"]) for b in out["alerts"]["budgets"]}
    assert budgets == {("owner", "Team A"), ("key", "sk-aaa…")}
    assert [k["label"] for k in out["alerts"]["expiring_keys"]] == ["sk-aaa…"]

    assert out["cache"] == {"entries": 1, "hits": 3, "tokens_saved": 450}

    sec = out["security"]
    assert sec["audit_enabled"] is True
    assert (sec["denied_24h"], sec["errors_24h"]) == (1, 0)
    assert len(sec["recent"]) == 1

    assert out["backends"] == [{"name": "b1", "backend_type": "ollama", "models": 2, "state": "idle", "avg_latency_ms": None}]


async def test_summary_headline_and_traffic_shape(session):
    await _seed(session)
    service = AsyncMock()
    service.get_setting = AsyncMock(return_value="true")
    out = await dashboard_summary(session=session, service=service, user=None)

    assert out["uptime_seconds"] >= 0
    assert out["range"] == "24h"
    hl = out["headline"]
    assert set(hl) >= {"requests", "errors", "error_rate", "avg_rps", "requests_delta_pct",
                       "ttft_p50_ms", "ttft_p90_ms", "avg_ttft_ms"}

    traffic = out["traffic_24h"]
    assert traffic["granularity"] == "hour"
    assert len(traffic["hourly"]) == 24
    assert {"error_rate", "peak_rps", "avg_rps", "ttft_p50_ms"} <= set(traffic)


async def test_summary_empty_database(session):
    service = AsyncMock()
    service.get_setting = AsyncMock(return_value="false")
    out = await dashboard_summary(session=session, service=service, user=None)
    assert out["spend"]["month"]["cost_usd"] == 0
    assert out["top_models"] == [] and out["backends"] == []
    assert out["alerts"] == {"budgets": [], "expiring_keys": []}
    assert out["security"]["audit_enabled"] is False
    assert out["headline"]["requests"] == 0 and out["headline"]["error_rate"] == 0.0
    assert out["traffic_24h"]["hourly"] and all(b["requests"] == 0 for b in out["traffic_24h"]["hourly"])


# ---- per-card endpoints (independent refresh cadences) -------------------

async def test_overview_payload_shape(session):
    from llm_gateway.routers.dashboard import dashboard_overview

    await _seed(session)
    service = AsyncMock()
    service.get_setting = AsyncMock(return_value="true")
    out = await dashboard_overview(session=session, service=service, user=None, range="7d")

    assert out["range"] == "7d"
    assert out["uptime_seconds"] >= 0
    assert out["month_cost_usd"] == 9.0
    assert "requests" in out["headline"]
    assert out["cache"]["entries"] == 1
    assert out["backends"][0]["name"] == "b1"
    # The slow aggregates live on their own endpoints.
    assert "spend" not in out and "top_models" not in out and "traffic_24h" not in out


async def test_spend_and_top_models_endpoints(session):
    from llm_gateway.routers.dashboard import dashboard_spend, dashboard_top_models

    await _seed(session)
    spend = await dashboard_spend(session=session, user=None)
    assert len(spend["daily"]) == 14 and spend["today"]["cost_usd"] == 9.0

    models = (await dashboard_top_models(session=session, user=None))["top_models"]
    assert models[0]["model"] == "llama3"


async def test_per_card_cache_control_headers(session):
    """Card endpoints carry per-card freshness so a shared/proxy cache and the
    browser SWR layer agree with the client's refresh cadence."""
    from fastapi import Request, Response

    from llm_gateway.routers import dashboard

    def fake_request(headers=None):
        scope = {"type": "http", "method": "GET", "path": "/", "headers":
                 [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
        return Request(scope)

    await _seed(session)

    payload = await dashboard._spend(session, dashboard._now())
    req, resp = fake_request(), Response()
    assert dashboard._cache_headers(payload, resp, req, dashboard._CACHE_CTRL_MINUTES) is None
    assert resp.headers["Cache-Control"] == dashboard._CACHE_CTRL_MINUTES

    # 304 path keeps the same Cache-Control.
    etag = resp.headers["ETag"]
    req2, resp2 = fake_request({"if-none-match": etag}), Response()
    cached = dashboard._cache_headers(payload, resp2, req2, dashboard._CACHE_CTRL_MINUTES)
    assert cached is not None and cached.status_code == 304
    assert cached.headers["Cache-Control"] == dashboard._CACHE_CTRL_MINUTES

    # Default stays the short dashboard control.
    req3, resp3 = fake_request(), Response()
    dashboard._cache_headers({"x": 1}, resp3, req3)
    assert resp3.headers["Cache-Control"] == dashboard._CACHE_CTRL


async def test_dashboard_degrades_when_rollup_schema_missing(session):
    """A deployment whose database predates the telemetry migrations must not
    500: the rollup-backed numbers go empty while the rest of the cards, which
    come from other tables, still render."""
    from sqlalchemy import text

    from llm_gateway.routers.dashboard import (
        dashboard_overview,
        dashboard_traffic_24h,
    )

    await _seed(session)
    await session.execute(text("DROP TABLE model_telemetry_rollups"))
    await session.commit()

    service = AsyncMock()
    service.get_setting = AsyncMock(return_value="true")

    out = await dashboard_overview(session=session, service=service, user=None, range="1h")
    assert out["headline"]["requests"] == 0 and out["headline"]["ttft_p50_ms"] is None
    # Non-telemetry cards are unaffected.
    assert out["month_cost_usd"] == 9.0 and out["backends"][0]["name"] == "b1"

    traffic = await dashboard_traffic_24h(session=session, user=None, range="1h")
    assert traffic["total_requests"] == 0 and traffic["hourly"]
