"""Tests for Part C (Tiered Storage, Histograms, Retention, Planner) and
Part D (Leader Lease, Push/Pull Host Mode + Tokens, Alert Partial Unique Index, Agent Flush Durability).
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

import llm_gateway.config as config
from llm_gateway.alerts.engine import Finding
from llm_gateway.alerts.incidents import apply_findings
from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.database import get_session
from llm_gateway.models import (
    AgentRun,
    AgentStep,
    AlertIncident,
    GpuHost,
    GpuMetrics1h,
    GpuMetrics1m,
    ModelTelemetry1d,
    ModelTelemetry1h,
    ModelTelemetryRollup,
    NodeHost,
    NodeMetrics1h,
    NodeMetrics1m,
)
from llm_gateway.observability import agents as agents_mod
from llm_gateway.observability import api as obs_api
from llm_gateway.observability import leader as leader_mod
from llm_gateway.observability import store as store_mod
from llm_gateway.observability.collect import poller
from llm_gateway.observability.store import (
    TTFT_HIST_LEN,
    HardwareStats,
    LiveStats,
    merge_histograms,
    percentile_from_hist,
)
from llm_gateway.services.retention_service import run_retention_cleanup, validate_retention_ordering
from llm_gateway.services.telemetry_rollup import (
    flush_gpu_1m_batch,
    flush_node_1m_batch,
    query_gpu_history,
    query_model_history,
    run_rollup_once,
)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _clean_singletons():
    store_mod.get_live_stats().clear_minute_rollups()
    store_mod.get_hardware_stats().clear_hw_rollups()
    leader_mod.set_leader_override(None)
    poller._servers.clear()
    poller._hosts.clear()
    poller._nodes.clear()
    poller._backoff.clear()
    poller._targets.clear()
    yield
    store_mod.get_live_stats().clear_minute_rollups()
    store_mod.get_hardware_stats().clear_hw_rollups()
    leader_mod.set_leader_override(None)


@pytest.fixture
async def db_sess():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


def _make_obs_app(session: AsyncSession, role=Role.ADMIN):
    app = FastAPI()
    app.include_router(obs_api.router)
    user = SimpleNamespace(id="u1", role=role, is_superuser=(role == Role.ADMIN))
    app.dependency_overrides[current_active_user] = lambda: user

    async def _sess():
        yield session

    app.dependency_overrides[get_session] = _sess
    return app


# --------------------------------------------------------------------------- #
# 1. Fixed TTFT Histogram + Immediate Bucket Eviction
# --------------------------------------------------------------------------- #
def test_ttft_histogram_bounded_memory_and_merging():
    st = LiveStats()
    key = ("s1", "vllm", "m1")
    t1 = datetime(2026, 12, 8, 10, 0, 10)
    for ttft_s in (0.008, 0.020, 0.080, 0.200, 0.400, 0.800, 2.0, 4.0, 9.0, 20.0, 40.0):
        st.dispatch(key, now=t1)
        st.finish(key, was_generating=False, success=True, ttft=ttft_s, now=t1)

    mb = next(iter(st._minute_buckets.values()))
    assert not hasattr(mb, "ttft_list")
    assert len(mb.ttft_hist) == TTFT_HIST_LEN
    assert sum(mb.ttft_hist) == 11

    p50 = percentile_from_hist(mb.ttft_hist, 0.5)
    p90 = percentile_from_hist(mb.ttft_hist, 0.9)
    assert p50 is not None and p90 is not None and p90 >= p50

    merged = merge_histograms([mb.ttft_hist, mb.ttft_hist])
    assert sum(merged) == 22
    assert percentile_from_hist(merged, 0.5) == pytest.approx(p50)


def test_immediate_eviction_of_closed_confirmed_minutes_keeps_open_minute():
    cur_min = _now().replace(second=0, microsecond=0)
    old_min = cur_min - timedelta(minutes=2)

    st = LiveStats(wall_clock=lambda: cur_min + timedelta(seconds=15))
    key = ("s1", "vllm", "m1")

    # Closed minute + open current minute
    st.dispatch(key, now=old_min)
    st.finish(key, was_generating=False, success=True, ttft=0.05, now=old_min)
    st.dispatch(key, now=cur_min)
    st.finish(key, was_generating=False, success=True, ttft=0.05, now=cur_min)

    taken = st.take_minute_rollups()
    assert len(taken) == 2
    st.confirm_minute_rollups(taken)

    # Closed minute evicted immediately; open current minute retained in memory
    assert (old_min, "s1", "m1") not in st._minute_buckets
    assert (cur_min, "s1", "m1") in st._minute_buckets
    assert st.take_minute_rollups() == []

    # Another request in current minute only emits delta=1, not 2
    st.dispatch(key, now=cur_min + timedelta(seconds=30))
    st.finish(key, was_generating=False, success=True, ttft=0.05, now=cur_min + timedelta(seconds=30))
    delta = st.take_minute_rollups()
    assert len(delta) == 1
    assert delta[0]["requests"] == 1


# --------------------------------------------------------------------------- #
# 2. HardwareStats (GPU + Node 1m aggregator) & Rollup Persistence (1m -> 1h -> 1d)
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_hw_aggregator_flush_and_failure_recovery(db_sess: AsyncSession):
    hw = HardwareStats()
    t = _now().replace(second=0, microsecond=0) - timedelta(minutes=1)
    hw.record_gpu_sample("gh1", [{"index": 0, "uuid": "U0", "util_pct": 40.0, "mem_used_mib": 1000, "mem_total_mib": 10000, "temp_c": 55, "power_w": 150, "xid_error": 0}], now=t)
    hw.record_gpu_sample("gh1", [{"index": 0, "uuid": "U0", "util_pct": 80.0, "mem_used_mib": 3000, "mem_total_mib": 10000, "temp_c": 65, "power_w": 250, "xid_error": 1}], now=t)
    hw.record_node_sample("nh1", {"cpu_pct": 25.0, "mem_used_pct": 50.0, "disk": {"used_pct": 60.0}, "net_rx_bps": 1000.0, "net_tx_bps": 500.0, "load1": 2.0}, now=t)

    gpu_rows, node_rows = hw.take_hw_rollups()
    assert len(gpu_rows) == 1
    assert len(node_rows) == 1

    # Simulate failure -> release retains data
    hw.release_hw_rollups(gpu_rows, node_rows)
    gpu_rows2, node_rows2 = hw.take_hw_rollups()
    assert len(gpu_rows2) == 1 and len(node_rows2) == 1

    await flush_gpu_1m_batch(db_sess, gpu_rows2)
    await flush_node_1m_batch(db_sess, node_rows2)
    hw.confirm_hw_rollups(gpu_rows2, node_rows2)

    g = (await db_sess.execute(select(GpuMetrics1m))).scalars().first()
    assert g is not None
    assert g.util_min == pytest.approx(40.0)
    assert g.util_avg == pytest.approx(60.0)
    assert g.util_max == pytest.approx(80.0)
    assert g.xid_max == 1
    assert g.sample_count == 2

    n = (await db_sess.execute(select(NodeMetrics1m))).scalars().first()
    assert n is not None and n.cpu_avg == pytest.approx(25.0) and n.disk_pct_max == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_tiered_rollup_idempotency_and_open_hour_exclusion(db_sess: AsyncSession):
    now = datetime(2026, 12, 8, 15, 30, 0)
    closed_day = datetime(2026, 12, 7, 10, 0, 0)
    closed_hour_today = datetime(2026, 12, 8, 14, 0, 0)
    open_hour = datetime(2026, 12, 8, 15, 5, 0)

    for m_off in (0, 1):
        hist = [0] * TTFT_HIST_LEN
        hist[3] = 2  # (50, 100] ms
        db_sess.add(ModelTelemetryRollup(
            bucket_time=closed_day + timedelta(minutes=m_off),
            server="s1", server_type="vllm", model="m1",
            requests=10, errors=1, prompt_tokens=100, completion_tokens=50, total_tokens=150,
            ttft_sum_ms=160.0, ttft_count=2, ttft_hist=hist,
        ))
    db_sess.add(ModelTelemetryRollup(
        bucket_time=closed_hour_today,
        server="s1", server_type="vllm", model="m1",
        requests=5, total_tokens=50,
    ))
    db_sess.add(ModelTelemetryRollup(
        bucket_time=open_hour,
        server="s1", server_type="vllm", model="m1",
        requests=999, total_tokens=999,
    ))
    db_sess.add(GpuMetrics1m(
        bucket_time=closed_hour_today, host="gh1", gpu_index=0,
        util_min=20.0, util_avg=30.0, util_max=40.0, sample_count=2,
    ))
    db_sess.add(NodeMetrics1m(
        bucket_time=closed_hour_today, host="nh1",
        cpu_avg=50.0, cpu_max=70.0, sample_count=2,
    ))
    await db_sess.commit()

    res1 = await run_rollup_once(db_sess, now=now)
    assert res1["model_1h"] == 2  # closed_day 10:00 and closed_hour_today 14:00 (open_hour excluded!)
    assert res1["model_1d"] == 1  # closed_day 2026-12-07 only

    # Re-running rollup must be idempotent (no doubling!). The second run only re-reads
    # source rows from each target tier's watermark minus a lookback, so the 12-07 10:00
    # hour (more than 3h behind the 14:00 watermark) is no longer re-aggregated: one
    # fewer model_1h row touched, stored rollups unchanged (asserted below).
    res2 = await run_rollup_once(db_sess, now=now)
    assert res2 == {**res1, "model_1h": 1}

    h_rows = (await db_sess.execute(select(ModelTelemetry1h).order_by(ModelTelemetry1h.bucket_time))).scalars().all()
    assert len(h_rows) == 2
    assert h_rows[0].requests == 20
    assert sum(h_rows[0].ttft_hist) == 4
    assert 50.0 <= h_rows[0].ttft_p50_ms <= 100.0
    assert h_rows[1].requests == 5

    d_rows = (await db_sess.execute(select(ModelTelemetry1d))).scalars().all()
    assert len(d_rows) == 1 and d_rows[0].requests == 20

    gh = (await db_sess.execute(select(GpuMetrics1h))).scalars().all()
    nh = (await db_sess.execute(select(NodeMetrics1h))).scalars().all()
    assert len(gh) == 1 and gh[0].util_avg == pytest.approx(30.0)
    assert len(nh) == 1 and nh[0].cpu_avg == pytest.approx(50.0)


# --------------------------------------------------------------------------- #
# 3. Query Planner + No Flush-on-Read + /gpu-history
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_query_planner_tiers_and_no_flush_on_read(db_sess: AsyncSession, monkeypatch):
    now = _now().replace(second=0, microsecond=0)
    cur_hour = now.replace(minute=0)
    closed_hour = cur_hour - timedelta(hours=2)
    closed_day = (now - timedelta(days=5)).replace(hour=0, minute=0)

    # Seed distinct numbers in 1h and 1d vs 1m so we can prove which tier the planner chose
    db_sess.add(ModelTelemetryRollup(
        bucket_time=closed_hour, server="s1", server_type="vllm", model="m1", requests=1, total_tokens=10,
    ))
    db_sess.add(ModelTelemetry1h(
        bucket_time=closed_hour, server="s1", server_type="vllm", model="m1", requests=100, total_tokens=1000,
    ))
    db_sess.add(ModelTelemetry1d(
        bucket_time=closed_day, server="s1", server_type="vllm", model="m1", requests=5000, total_tokens=50000,
    ))
    db_sess.add(GpuMetrics1h(
        bucket_time=closed_hour, host="gh1", gpu_index=0, util_avg=77.0, sample_count=3,
    ))
    db_sess.add(NodeMetrics1h(
        bucket_time=closed_hour, host="nh1", cpu_avg=33.0, sample_count=3,
    ))
    await db_sess.commit()

    # Add an un-flushed in-memory open request + GPU sample
    st = store_mod.get_live_stats()
    st.dispatch(("s1", "vllm", "m1"), now=now)
    st.finish(("s1", "vllm", "m1"), was_generating=False, success=True, output_tokens=20, total_tokens=20, now=now)
    hw = store_mod.get_hardware_stats()
    hw.record_gpu_sample("gh1", [{"index": 0, "util_pct": 90.0}], now=now)

    app = _make_obs_app(db_sess)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # 24h reads 1h tier (100) + open in-memory minute (1) = 101 (NOT 1m closed_hour's 1!)
        r_24h = await ac.get("/admin/observability/history?timeframe=24h")
        assert r_24h.status_code == 200
        d_24h = r_24h.json()
        assert d_24h["tier"] == "1h"
        assert d_24h["models"][0]["summary"]["total_requests"] == 101
        assert len(d_24h["models"][0]["series"]) <= 300

        # 30d reads 1d tier (5000) + today's unrolled 1h (100 if closed_hour is today) + open minute (1)
        r_30d = await ac.get("/admin/observability/history?timeframe=30d")
        assert r_30d.status_code == 200
        assert r_30d.json()["tier"] == "1d"
        expected_30d = 5001 + (100 if closed_hour >= now.replace(hour=0, minute=0) else 0)
        assert r_30d.json()["models"][0]["summary"]["total_requests"] == expected_30d

        # Verify NO flush-on-read occurred (LiveStats still holds pending open minute!)
        assert len(st.take_minute_rollups()) == 1

        # /gpu-history returns GPU & node series merged with open in-memory sample
        r_gpu = await ac.get("/admin/observability/gpu-history?timeframe=24h")
        assert r_gpu.status_code == 200
        gd = r_gpu.json()
        assert gd["tier"] == "1h"
        assert len(gd["gpus"]) == 1
        assert len(gd["nodes"]) == 1
        assert len(gd["gpus"][0]["series"]) <= 300


# --------------------------------------------------------------------------- #
# 4. Retention Ordering & Tiered Pruning
# --------------------------------------------------------------------------- #
def test_retention_ordering_validation(monkeypatch):
    monkeypatch.setattr(config, "OBS_RETENTION_1M_DAYS", 7)
    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 90)
    monkeypatch.setattr(config, "OBS_RETENTION_1D_DAYS", 400)
    validate_retention_ordering()

    # 0 = keep forever: never pruned, so it cannot outrun the rollup job.
    monkeypatch.setattr(config, "OBS_RETENTION_1M_DAYS", 0)
    validate_retention_ordering()

    monkeypatch.setattr(config, "OBS_RETENTION_1M_DAYS", 7)
    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 1)
    with pytest.raises(ValueError):
        validate_retention_ordering()


@pytest.mark.asyncio
async def test_retention_prunes_tiers_and_preserves_firing_incidents(db_sess: AsyncSession, monkeypatch):
    monkeypatch.setattr(config, "OBS_RETENTION_1M_DAYS", 7)
    monkeypatch.setattr(config, "OBS_RETENTION_1H_DAYS", 90)
    monkeypatch.setattr(config, "OBS_RETENTION_1D_DAYS", 400)
    monkeypatch.setattr(config, "OBS_RETENTION_GPU_1M_DAYS", 3)
    monkeypatch.setattr(config, "OBS_RETENTION_INCIDENTS_DAYS", 90)
    monkeypatch.setattr(config, "RETENTION_DAYS_AUDIT", 0)
    monkeypatch.setattr(config, "RETENTION_DAYS_TRACES", 0)
    monkeypatch.setattr(config, "RETENTION_DAYS_SPEND_METRICS", 0)

    now = _now()
    db_sess.add(ModelTelemetry1h(bucket_time=now - timedelta(days=100), server="s", model="m"))
    db_sess.add(ModelTelemetry1h(bucket_time=now - timedelta(days=5), server="s", model="m"))
    db_sess.add(ModelTelemetry1d(bucket_time=now - timedelta(days=450), server="s", model="m"))
    db_sess.add(ModelTelemetry1d(bucket_time=now - timedelta(days=10), server="s", model="m"))
    db_sess.add(GpuMetrics1m(bucket_time=now - timedelta(days=5), host="h", gpu_index=0))
    db_sess.add(GpuMetrics1m(bucket_time=now - timedelta(days=1), host="h", gpu_index=0))
    db_sess.add(NodeMetrics1m(bucket_time=now - timedelta(days=5), host="h"))
    db_sess.add(NodeMetrics1m(bucket_time=now - timedelta(days=1), host="h"))
    db_sess.add(AlertIncident(
        rule_id="r1", target="t1", state="resolved",
        started_at=now - timedelta(days=120), resolved_at=now - timedelta(days=100),
    ))
    db_sess.add(AlertIncident(
        rule_id="r1", target="t2", state="firing",
        started_at=now - timedelta(days=120),
    ))
    await db_sess.commit()

    counts = await run_retention_cleanup(session=db_sess)
    assert counts["model_telemetry_1h"] == 1
    assert counts["model_telemetry_1d"] == 1
    assert counts["gpu_metrics_1m"] == 1
    assert counts["node_metrics_1m"] == 1
    assert counts["alert_incidents"] == 1

    # Firing incident preserved!
    remaining = (await db_sess.execute(select(AlertIncident))).scalars().all()
    assert len(remaining) == 1 and remaining[0].state == "firing" and remaining[0].target == "t2"


# --------------------------------------------------------------------------- #
# 5. Leader Lease + Poller Gating
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_leader_lease_two_replicas_race():
    class FakeRedis:
        def __init__(self):
            self.kv = {}

        async def get(self, k):
            return self.kv.get(k)

        async def expire(self, k, ttl):
            return k in self.kv

        async def set(self, k, v, ex=None, nx=False):
            if nx and k in self.kv:
                return False
            self.kv[k] = v
            return True

        async def delete(self, k):
            return self.kv.pop(k, None) is not None

    r = FakeRedis()
    assert await leader_mod.try_acquire_leader("obs:leader", 15, holder="rep-1", redis_client=r) is True
    assert await leader_mod.try_acquire_leader("obs:leader", 15, holder="rep-2", redis_client=r) is False
    # Holder can renew
    assert await leader_mod.try_acquire_leader("obs:leader", 15, holder="rep-1", redis_client=r) is True
    # After release, rep-2 acquires
    await leader_mod.release_leader("obs:leader", holder="rep-1", redis_client=r)
    assert await leader_mod.try_acquire_leader("obs:leader", 15, holder="rep-2", redis_client=r) is True


@pytest.mark.asyncio
async def test_poller_skips_followers_and_push_hosts(monkeypatch):
    hits = []

    async def handler(request):
        hits.append(str(request.url))
        return httpx.Response(200, text="vllm:num_requests_running 1\n")

    async def fake_read():
        return (
            [{"name": "srv1", "server_type": "vllm", "base_url": "http://srv1.invalid:8000",
              "api_key": None, "models": ["m"], "gpu_host": None, "gpu_indices": None}],
            [
                {"name": "gpu-push", "url": "", "source": "agent", "enabled": True, "mode": "push"},
                {"name": "gpu-pull", "url": "http://pull.invalid:9400", "source": "dcgm", "enabled": True, "mode": "pull"},
            ],
            {},
            [{"name": "node-push", "url": "", "source": "linux_agent", "enabled": True, "mode": "push"}],
        )

    monkeypatch.setattr(poller, "_read_config", fake_read)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    # Follower that can read the leader's shared snapshot does not scrape
    async def _shared():
        return {"servers": [], "gpu_hosts": [], "nodes": []}

    monkeypatch.setattr(poller, "read_cluster_targets", _shared)
    leader_mod.set_leader_override(False)
    await poller.poll_once(interval=1.0, client=client)
    assert hits == []

    # Leader scrapes server and pull gpu host, skips push gpu/node hosts
    leader_mod.set_leader_override(True)
    await poller.poll_once(interval=1.0, client=client)
    assert any("srv1.invalid" in u for u in hits)
    assert any("pull.invalid" in u for u in hits)
    assert "gpu-push" not in poller._hosts
    assert "node-push" not in poller._nodes
    await client.aclose()


# --------------------------------------------------------------------------- #
# 6. Host Push/Pull Mode + Token Endpoints
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_host_mode_and_token_rotation(db_sess: AsyncSession):
    app = _make_obs_app(db_sess, role=Role.ADMIN)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # Push-mode GPU host allowed with empty URL
        rg = await ac.post("/admin/observability/gpu-hosts", json={
            "name": "edge-gpu-1", "url": "", "source": "agent", "mode": "push",
        })
        assert rg.status_code == 201
        assert rg.json()["mode"] == "push"
        assert rg.json()["has_token"] is False
        assert "token_hash" not in rg.json()

        # Issue token
        rt = await ac.post("/admin/observability/gpu-hosts/edge-gpu-1/token")
        assert rt.status_code == 200
        tok = rt.json()["token"]
        assert len(tok) >= 20

        # List shows has_token=True, never exposes token_hash
        rl = await ac.get("/admin/observability/gpu-hosts")
        assert rl.status_code == 200
        assert rl.json()[0]["has_token"] is True
        assert "token_hash" not in rl.json()[0]

        # Node host push + token
        rn = await ac.post("/admin/observability/node-hosts", json={
            "name": "edge-node-1", "url": "", "source": "linux_agent", "mode": "push",
        })
        assert rn.status_code == 201
        rtn = await ac.post("/admin/observability/node-hosts/edge-node-1/token")
        assert rtn.status_code == 200 and len(rtn.json()["token"]) >= 20

    # Non-admin denied token issuance
    mgr_app = _make_obs_app(db_sess, role=Role.MANAGER)
    async with AsyncClient(transport=ASGITransport(app=mgr_app), base_url="http://test") as mc:
        assert (await mc.post("/admin/observability/gpu-hosts/edge-gpu-1/token")).status_code == 403
        assert (await mc.post("/admin/observability/node-hosts/edge-node-1/token")).status_code == 403


# --------------------------------------------------------------------------- #
# 7. Alert Incident Partial Unique Index + IntegrityError Dedup
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_alert_incident_partial_unique_and_dedup(db_sess: AsyncSession, monkeypatch):
    # DB partial unique index prevents duplicate firing (rule_id, target)
    db_sess.add(AlertIncident(rule_id="r1", target="srv-1", state="firing"))
    await db_sess.commit()

    db_sess.add(AlertIncident(rule_id="r1", target="srv-1", state="firing"))
    with pytest.raises(IntegrityError):
        await db_sess.commit()
    await db_sess.rollback()

    # Multiple resolved episodes for the same (rule_id, target) ARE allowed
    db_sess.add(AlertIncident(rule_id="r1", target="srv-2", state="resolved"))
    db_sess.add(AlertIncident(rule_id="r1", target="srv-2", state="resolved"))
    await db_sess.commit()

    # apply_findings handles concurrent race IntegrityError cleanly
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _ctx():
        yield db_sess

    monkeypatch.setattr("llm_gateway.alerts.incidents.get_session_context", _ctx)

    # Simulate an empty initial firing lookup while DB already has firing row
    class _RaceSession:
        def __init__(self, inner):
            self._inner = inner
            self._first_firing_q = True

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def execute(self, stmt, *a, **kw):
            if self._first_firing_q and "alert_incidents" in str(stmt) and "firing" in str(stmt):
                self._first_firing_q = False
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [], first=lambda: None))
            return await self._inner.execute(stmt, *a, **kw)

    @asynccontextmanager
    async def _race_ctx():
        yield _RaceSession(db_sess)

    monkeypatch.setattr("llm_gateway.alerts.incidents.get_session_context", _race_ctx)
    stats = await apply_findings([
        Finding(
            rule_id="r1", rule_name="R1", metric="waiting", target="srv-1",
            severity="warning", value=10.0, threshold=5.0, comparator=">=", summary="dup",
        )
    ], notify=False)
    assert stats["suppressed"] == 1
    assert stats["fired"] == 0


# --------------------------------------------------------------------------- #
# 8. Agent Flush At-Least-Once Durability & Batching
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_agent_flush_preserves_data_on_commit_failure(monkeypatch):
    from contextlib import asynccontextmanager

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    rec = agents_mod.AgentRecorder()
    monkeypatch.setattr(agents_mod, "_recorder", rec)

    for i in range(3):
        rec.record_llm_step(
            run_ctx={"run_id": f"run-{i}", "agent": "coder", "session_key": "ses-1"},
            model="gpt-4o", server="s1", owner_id="o1",
            ok=True, cancelled=False, dur_ms=10.0, ttft_ms=2.0,
            tokens_in=10, tokens_out=5, cost_usd=0.01,
        )

    # Fail commit on first flush
    async with AsyncSession(engine, expire_on_commit=False) as bad_sess:
        async def _fail_commit():
            raise RuntimeError("db down")

        monkeypatch.setattr(bad_sess, "commit", _fail_commit)

        @asynccontextmanager
        async def _bad_ctx():
            yield bad_sess

        monkeypatch.setattr("llm_gateway.database.get_session_context", _bad_ctx)
        with pytest.raises(RuntimeError):
            await agents_mod.flush_agent_records()

    # Data was released back into _recorder!
    assert len(rec._runs) == 3
    assert len(rec._steps) == 3

    # Record another step on run-0 before recovery flush
    rec.record_llm_step(
        run_ctx={"run_id": "run-0", "agent": "coder", "session_key": "ses-1"},
        model="gpt-4o", server="s1", owner_id="o1",
        ok=True, cancelled=False, dur_ms=12.0, ttft_ms=3.0,
        tokens_in=5, tokens_out=5, cost_usd=0.01,
    )

    select_count = {"n": 0}

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            select_count["n"] += 1

    async with AsyncSession(engine, expire_on_commit=False) as good_sess:
        @asynccontextmanager
        async def _good_ctx():
            yield good_sess

        monkeypatch.setattr("llm_gateway.database.get_session_context", _good_ctx)
        written = await agents_mod.flush_agent_records()
        assert written == 7  # 3 runs + 4 steps
        # Batched queries: 1 AgentRun IN + 1 sibling IN + 1 AgentStep max_seq IN (<= 3 SELECTs, not N+1!)
        assert select_count["n"] <= 3

        runs = (await good_sess.execute(select(AgentRun))).scalars().all()
        steps = (await good_sess.execute(select(AgentStep).order_by(AgentStep.run_id, AgentStep.seq))).scalars().all()
        assert len(runs) == 3
        assert len(steps) == 4
        r0 = next(r for r in runs if r.run_id == "run-0")
        assert r0.requests == 2

    await engine.dispose()


# --------------------------------------------------------------------------- #
# 9. Graceful-shutdown flush covers every in-memory buffer
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_shutdown_flush_covers_all_buffers_and_survives_failures(monkeypatch):
    """main.flush_all_buffers() must attempt telemetry + hardware + agent flushes.

    Every replica also flushes hardware rollups from the poll loop; shutdown
    persists whatever is still buffered, and a failing buffer must not stop the
    remaining ones.
    """
    from llm_gateway.main import flush_all_buffers

    calls: list[str] = []

    async def _ok_telemetry():
        calls.append("telemetry")
        return 1

    async def _boom_hardware():
        calls.append("hardware")
        raise RuntimeError("db down")

    async def _ok_agents():
        calls.append("agents")
        return 2

    monkeypatch.setattr(poller, "flush_telemetry_rollups", _ok_telemetry)
    monkeypatch.setattr(poller, "flush_hardware_rollups", _boom_hardware)
    monkeypatch.setattr(agents_mod, "flush_agent_records", _ok_agents)

    await flush_all_buffers()

    assert calls == ["telemetry", "hardware", "agents"]


@pytest.mark.asyncio
async def test_shutdown_flush_persists_agent_steps_written_as_follower(monkeypatch):
    """Steps proxied on a replica are on disk after graceful shutdown."""
    from contextlib import asynccontextmanager

    from llm_gateway.main import flush_all_buffers

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    rec = agents_mod.AgentRecorder()
    monkeypatch.setattr(agents_mod, "_recorder", rec)
    rec.record_llm_step(
        run_ctx={"run_id": "run-shutdown", "agent": "coder", "session_key": "ses-1"},
        model="gpt-4o", server="s1", owner_id="o1",
        ok=True, cancelled=False, dur_ms=10.0, ttft_ms=2.0,
        tokens_in=10, tokens_out=5, cost_usd=0.01,
    )

    async with AsyncSession(engine, expire_on_commit=False) as sess:

        @asynccontextmanager
        async def _ctx():
            yield sess

        # Telemetry/hardware buffers are empty here; agent buffer has data.
        monkeypatch.setattr("llm_gateway.database.get_session_context", _ctx)
        await flush_all_buffers()

        runs = (await sess.execute(select(AgentRun))).scalars().all()
        steps = (await sess.execute(select(AgentStep))).scalars().all()
        assert [r.run_id for r in runs] == ["run-shutdown"]
        assert len(steps) == 1

    assert len(rec._runs) == 0 and len(rec._steps) == 0
    await engine.dispose()
