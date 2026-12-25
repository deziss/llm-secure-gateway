"""Tests for adaptive LLM request throttling, GPU forecasting, fair priority queueing, and fallback."""
from __future__ import annotations

import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from llm_gateway.auth.models import Role
from llm_gateway.models import (
    FallbackChain,
    GpuMetrics1h,
    Owner,
    OwnerPermission,
    OwnerType,
    SystemSetting,
)
from llm_gateway.routers import throttle as throttle_router
from llm_gateway.services.backpressure_service import throttle_headers
from llm_gateway.services.gpu_forecaster import (
    GpuForecaster,
    HoltDES,
    estimate_retry_after_s,
)
from llm_gateway.services.throttle_service import (
    FairAdmissionQueue,
    Gradient2Limiter,
    ThrottleConfig,
    ThrottleController,
    resolve_throttle_config,
    validate_throttle_config,
)


class _FakeConfigService:
    async def get_setting(self, session, key: str, default=None):
        row = await session.get(SystemSetting, key)
        return row.value if row is not None else default


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        tables = [
            Owner.__table__,
            OwnerPermission.__table__,
            SystemSetting.__table__,
            FallbackChain.__table__,
            GpuMetrics1h.__table__,
        ]
        await conn.run_sync(lambda c: SQLModel.metadata.create_all(c, tables=tables))
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def test_holt_des_trend_clamping_and_gap_reset():
    h = HoltDES(alpha=0.5, beta=0.3, min_value=0.0, max_value=100.0, max_dt_s=60.0)
    assert h.forecast(30.0) is None
    for i in range(6):
        h.update(40.0 + i * 5.0, ts=100.0 + i * 5.0)
    pred = h.forecast(30.0)
    assert pred is not None and pred > 65.0 and pred <= 100.0
    assert h.trend_per_s > 0.0

    # Large gap resets trend instead of extrapolating stale slope; level smooths toward 20.0
    h.update(20.0, ts=1000.0)
    assert h.trend_per_s == 0.0
    assert h.forecast(30.0) < 60.0


def test_estimate_retry_after_s():
    assert estimate_retry_after_s(0, 1.0) == 1
    assert estimate_retry_after_s(10, 2.0) == 5
    assert estimate_retry_after_s(1000, 0.1) == 60
    assert estimate_retry_after_s(5, 0.0) >= 1


@pytest.mark.asyncio
async def test_gpu_forecaster_seasonal_baselines_and_pressure(db_session):
    fc = GpuForecaster()
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for d in (1, 2):
        # Seed historical same weekday/hour as heavy (85-95% util)
        db_session.add(
            GpuMetrics1h(
                bucket_time=(now - timedelta(days=7 * d)).replace(tzinfo=None),
                host="gpu-159",
                gpu_index=0,
                util_avg=85.0,
                util_max=95.0,
                mem_pct_max=92.0,
                temp_max=82.0,
                sample_count=60,
            )
        )
    await db_session.commit()

    count = await fc.refresh_seasonal_baselines(db_session, lookback_days=30)
    assert count >= 1

    # Rising KV ramp triggers soft/hard pressure via forecast even before current hits hard cap
    cfg = ThrottleConfig(mode="queue", soft_kv_pct=80.0, hard_kv_pct=95.0, forecast_horizon_s=30.0)
    for i in range(6):
        fc.ingest_snapshot(
            {
                "servers": [{"name": "160", "kv_cache_pct": 60.0 + i * 6.0, "waiting": 2}],
                "gpu_hosts": [{"name": "gpu-159", "gpus": [{"index": 0, "util_pct": 50.0, "mem_used_mib": 40000, "mem_total_mib": 48000, "temp_c": 70.0}]}],
            },
            now=100.0 + i * 5.0,
        )
    reading = fc.get_pressure("160", "qwen", gpu_host="gpu-159", cfg=cfg, now=now)
    assert reading.score > 0.5
    assert reading.soft_tripped is True
    assert reading.hard_tripped is True  # forecast crosses 95%
    assert reading.seasonal.get("util_p90") is not None

    snap = fc.forecasts_snapshot()
    assert "gpus" in snap and "servers" in snap


def test_validate_and_resolve_throttle_config():
    assert validate_throttle_config(None) is None
    assert validate_throttle_config({}) is None

    cleaned = validate_throttle_config({
        "mode": "queue",
        "soft_kv_pct": 75,
        "hard_kv_pct": 92,
        "priority": 2,
        "fallback_targets": [{"backend_name": "159", "model": "llama-3.1-8b"}],
    })
    assert cleaned["mode"] == "queue"
    assert cleaned["priority"] == 2

    for bad in (
        {"unknown": 1},
        {"mode": "invalid"},
        {"soft_kv_pct": 95, "hard_kv_pct": 80},
        {"min_concurrency": 10, "max_concurrency": 5},
        {"fallback_targets": [{"backend_name": "159"}]},
    ):
        with pytest.raises(ValueError):
            validate_throttle_config(bad)


@pytest.mark.asyncio
async def test_resolve_throttle_config_global_and_project(db_session):
    cfg_svc = _FakeConfigService()
    db_session.add(SystemSetting(key="THROTTLE_MODE", value="observe"))
    db_session.add(SystemSetting(key="THROTTLE_SOFT_KV_PCT", value="78"))
    db_session.add(
        Owner(
            id="proj-a",
            type=OwnerType.PROJECT,
            name="Proj A",
            throttle_config={"mode": "throttle_and_fallback", "priority": 1, "allow_model_fallback": True},
        )
    )
    await db_session.commit()

    res = await resolve_throttle_config(cfg_svc, db_session, owner_id="proj-a")
    assert res["effective"]["mode"] == "throttle_and_fallback"
    assert res["sources"]["mode"] == "project"
    assert res["effective"]["soft_kv_pct"] == 78.0
    assert res["sources"]["soft_kv_pct"] == "global"
    assert res["effective"]["priority"] == 1
    assert res["effective"]["allow_model_fallback"] is True


def test_gradient2_limiter_shrinks_and_grows():
    lim = Gradient2Limiter(min_c=2, max_c=20, gradient_shrink=0.85, initial_limit=10)
    # Seed baseline low latency
    for _ in range(5):
        lim.record_latency(ttft_ms=100.0, itl_ms=10.0)
    healthy = lim.current_limit
    assert healthy >= 10

    # Spike latency + pressure -> shrinks
    for _ in range(8):
        lim.record_latency(ttft_ms=600.0, itl_ms=60.0, pressure=0.9)
    shrunk = lim.current_limit
    assert shrunk < healthy
    assert shrunk >= 2
    assert lim.snapshot()["current_limit"] == shrunk


@pytest.mark.asyncio
async def test_fair_admission_queue_priority_and_cancel():
    q = FairAdmissionQueue()
    order: list[str] = []

    async def waiter(name: str, prio: int):
        ok, _wait_ms, reason = await q.enqueue_and_wait(
            ("b1", "m1"), name, priority=prio, max_depth=10, max_owner_queued=5, timeout_s=5.0, aging_s=100.0
        )
        if ok:
            order.append(name)
        return ok, reason

    t_low = asyncio.create_task(waiter("low", prio=9))
    await asyncio.sleep(0.01)
    t_high = asyncio.create_task(waiter("high", prio=1))
    await asyncio.sleep(0.01)

    q.notify_next(("b1", "m1"), max_wake=1)
    await asyncio.sleep(0.01)
    q.notify_next(("b1", "m1"), max_wake=1)
    assert (await t_high)[0] is True
    assert (await t_low)[0] is True
    assert order == ["high", "low"]

    # Client disconnect cancels cleanly and leaves depth at 0
    t_cancel = asyncio.create_task(waiter("gone", prio=5))
    await asyncio.sleep(0.01)
    assert q.depth(("b1", "m1")) == 1
    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel
    assert q.depth(("b1", "m1")) == 0


@pytest.mark.asyncio
async def test_controller_modes_and_throttle_headers():
    ctrl = ThrottleController()
    cfg_off = ThrottleConfig(mode="off")
    d, t = await ctrl.admit("b1", "m1", "own1", cfg_off)
    assert d.allowed is True and d.action == "allow" and t is None

    # Hard breach in throttle_and_fallback triggers should_fallback
    cfg_fb = ThrottleConfig(mode="throttle_and_fallback", allow_model_fallback=True)
    hard_p = SimpleNamespace(score=0.98, reason="kv_forecast", soft_tripped=True, hard_tripped=True)
    d2, t2 = await ctrl.admit("b1", "m1", "own1", cfg_fb, pressure_reading=hard_p)
    assert d2.should_fallback is True
    assert d2.reason == "kv_forecast"
    if t2:
        t2.release()

    hdrs = throttle_headers(d2)
    assert "X-Gateway-Throttle-Action" in hdrs
    assert "X-Gateway-Pressure-Score" in hdrs
    assert hdrs["X-Gateway-Throttle-Reason"] == "kv_forecast"


@pytest.mark.asyncio
async def test_admin_throttle_api_rbac_and_validation(db_session, monkeypatch):
    admin = SimpleNamespace(id="u-adm", role=Role.ADMIN, is_superuser=True, email="adm@example.com")
    mgr1 = SimpleNamespace(id="u-m1", role=Role.MANAGER, is_superuser=False, email="m1@example.com")
    mgr2 = SimpleNamespace(id="u-m2", role=Role.MANAGER, is_superuser=False, email="m2@example.com")

    db_session.add(Owner(id="p1", type=OwnerType.PROJECT, name="Proj 1", user_id="u-m1"))
    db_session.add(Owner(id="p2", type=OwnerType.PROJECT, name="Proj 2", user_id="u-m2"))
    await db_session.commit()

    cfg_mod = importlib.import_module("llm_gateway.services.config_service")
    monkeypatch.setattr(cfg_mod, "get_config_service", lambda: _FakeConfigService())

    # Admin updates global settings
    g_res = await throttle_router.put_throttle_settings(
        throttle_router.ThrottleSettingsIn(config={"mode": "observe", "soft_kv_pct": 75.0}),
        session=db_session,
        user=admin,
    )
    assert g_res["global"]["mode"] == "observe"
    assert g_res["global"]["soft_kv_pct"] == 75.0

    # Manager 1 updates own project, blocked from p2
    p1_res = await throttle_router.put_project_throttle_config(
        "p1",
        throttle_router.ThrottleOverrideIn(config={"mode": "queue", "priority": 2}),
        session=db_session,
        user=mgr1,
    )
    assert p1_res["effective"]["mode"] == "queue"
    assert p1_res["effective"]["priority"] == 2

    with pytest.raises(HTTPException) as exc_rbac:
        await throttle_router.put_project_throttle_config(
            "p2", throttle_router.ThrottleOverrideIn(config={"mode": "queue"}), session=db_session, user=mgr1
        )
    assert exc_rbac.value.status_code == 403

    with pytest.raises(HTTPException) as exc_422:
        await throttle_router.put_project_throttle_config(
            "p1", throttle_router.ThrottleOverrideIn(config={"mode": "nope"}), session=db_session, user=mgr1
        )
    assert exc_422.value.status_code == 422

    # Manager 2 can read own project p2 (inherits global observe)
    p2_res = await throttle_router.get_project_throttle_config("p2", session=db_session, user=mgr2)
    assert p2_res["effective"]["mode"] == "observe"
    assert p2_res["sources"]["mode"] == "global"

    # Clear p1 override back to global
    p1_clr = await throttle_router.put_project_throttle_config(
        "p1", throttle_router.ThrottleOverrideIn(config=None), session=db_session, user=mgr1
    )
    assert p1_clr["effective"]["mode"] == "observe"
    assert p1_clr["sources"]["mode"] == "global"


def test_static_vllm_vram_preallocation_does_not_trip_default_hard_throttle():
    fc = GpuForecaster()
    cfg = ThrottleConfig(mode="queue")
    assert cfg.hard_vram_pct >= 99.0
    fc.ingest_snapshot(
        {
            "servers": [{"name": "160", "kv_cache_pct": 12.0, "waiting": 0}],
            "gpu_hosts": [
                {
                    "name": "Neysa160",
                    "gpus": [
                        {
                            "index": 4,
                            "util_pct": 15.0,
                            "mem_used_mib": 97900,
                            "mem_total_mib": 100000,
                            "temp_c": 45.0,
                        }
                    ],
                }
            ],
        },
        now=100.0,
    )
    reading = fc.get_pressure("160", "qwen3-coder-next", gpu_host="Neysa160", cfg=cfg)
    assert reading.hard_tripped is False
