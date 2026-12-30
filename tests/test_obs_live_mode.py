"""2.3.0 B: Community live-only observability.

Community keeps the in-memory live boards (models, servers, groups, one GPU host) and loses
everything stored or historical. These tests pin:

* the route classification of observability/api.py (an unclassified route fails the suite),
* the HTTP behaviour that follows from it on a community licence,
* topic narrowing in the live hub,
* that a live-mode poller tick persists nothing and keeps the in-memory buckets bounded,
* the GPU host quota (402 on create, ``plan_limit`` on the boards, 403 on push),
* that node pushes are refused in live mode.

conftest unlocks every gate (enterprise) by default; each test that needs the community plan
pins it explicitly and conftest restores the state on teardown.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func
from sqlmodel import select

from llm_gateway.auth.models import Role
from llm_gateway.licensing.client import get_licencia_client
from llm_gateway.licensing.models import LicenseState, LicenseTier
from llm_gateway.models import (
    AgentRun,
    AgentStep,
    GpuHost,
    GpuMetrics1m,
    ModelTelemetryRollup,
    NodeHost,
    NodeMetrics1m,
)
from llm_gateway.observability import agents as agents_mod
from llm_gateway.observability import api as obs_api
from llm_gateway.observability import ingest
from llm_gateway.observability import leader as leader_mod
from llm_gateway.observability import live_hub
from llm_gateway.observability import store as store_mod
from llm_gateway.observability.collect import poller

# tests/ is on sys.path (it is not a package); reuse the existing fixtures and helpers.
from test_live_hub_and_ingest import (  # noqa: F401
    _ingest_app,
    _make_push_body,
    _reset_ingest_and_poller,  # autouse: clean ingest + poller module state
)
from test_obs_tiers import _clean_singletons, _make_obs_app, db_sess  # noqa: F401  (autouse / fixtures)

CSRF = {"x-csrf-token": "test-csrf-token"}


def set_plan(tier: LicenseTier, features: dict | None = None, limits: dict | None = None) -> None:
    get_licencia_client().state = LicenseState(
        tier=tier, is_valid=True, is_community=tier == LicenseTier.COMMUNITY,
        features=features or {}, limits=limits or {},
    )


def set_community() -> None:
    set_plan(LicenseTier.COMMUNITY)


# --------------------------------------------------------------------------- #
# 1. Route classification: every route in observability/api.py has to be classified here
# --------------------------------------------------------------------------- #
LIVE, HISTORY, PRO, PRO_INTEGRATIONS = "live", "history", "pro", "pro+integrations"

ROUTE_CLASS: dict[tuple[str, str], str] = {
    # Served from memory on every plan.
    ("GET", "/live"): LIVE,
    ("GET", "/stream"): LIVE,
    ("GET", "/groups"): LIVE,
    ("PUT", "/groups"): LIVE,
    ("GET", "/gpu-hosts"): LIVE,
    ("POST", "/gpu-hosts"): LIVE,  # quota applies (402)
    ("PUT", "/gpu-hosts/{name}"): LIVE,
    ("POST", "/gpu-hosts/{name}/token"): LIVE,
    ("POST", "/gpu-hosts/{name}/test"): LIVE,
    ("DELETE", "/gpu-hosts/{name}"): LIVE,
    ("PUT", "/servers/{name}/gpu"): LIVE,
    ("GET", "/fleet-control"): LIVE,
    ("GET", "/port-access"): LIVE,
    ("GET", "/port-access/traces"): LIVE,
    ("GET", "/port-access/diagnostics"): LIVE,
    ("POST", "/port-access/explain"): LIVE,
    ("GET", "/agents/health"): LIVE,
    # The catalog degrades to the (never gated) Prometheus card without the integrations capability.
    ("GET", "/integrations"): LIVE,
    # Open route, but only the 1s window: longer timeframes check obs_mode() inline.
    ("GET", "/history"): HISTORY,
    # Stored data, nodes, k8s, traces and agents: the full observability capability.
    ("GET", "/gpu-history"): PRO,
    ("GET", "/traces"): PRO,
    ("POST", "/tracemalloc"): PRO,
    ("GET", "/node-hosts"): PRO,
    ("POST", "/node-hosts"): PRO,
    ("PUT", "/node-hosts/{name}"): PRO,
    ("POST", "/node-hosts/{name}/token"): PRO,
    ("POST", "/node-hosts/{name}/test"): PRO,
    ("DELETE", "/node-hosts/{name}"): PRO,
    ("GET", "/k8s-clusters"): PRO,
    ("POST", "/k8s-clusters"): PRO,
    ("PUT", "/k8s-clusters/{name}"): PRO,
    ("POST", "/k8s-clusters/{name}/test"): PRO,
    ("DELETE", "/k8s-clusters/{name}"): PRO,
    ("GET", "/agent-runs"): PRO,
    ("GET", "/agent-runs/{run_id}"): PRO,
    ("GET", "/agents/summary"): PRO,
    ("GET", "/agent-insights"): PRO,
    ("GET", "/agent-runs/{run_id}/compare"): PRO,
    ("GET", "/agent-runs/{run_id}/timeline"): PRO,
    # Export integrations: their own capability on top of the observability one.
    ("PUT", "/integrations/{name}"): PRO_INTEGRATIONS,
    ("POST", "/integrations/{name}/enabled"): PRO_INTEGRATIONS,
    ("DELETE", "/integrations/{name}"): PRO_INTEGRATIONS,
    ("POST", "/integrations/{name}/test"): PRO_INTEGRATIONS,
}


def _actual_routes() -> dict[tuple[str, str], object]:
    prefix = obs_api.router.prefix
    out = {}
    for route in obs_api.router.routes:
        for method in route.methods - {"HEAD", "OPTIONS"}:
            out[(method, route.path[len(prefix):])] = route
    return out


def _route_gates(route) -> set[str]:
    return {n for d in route.dependencies for n in getattr(d.dependency, "gate_names", ())}


def test_every_observability_route_is_classified():
    actual = set(_actual_routes())
    unclassified = sorted(actual - set(ROUTE_CLASS))
    stale = sorted(set(ROUTE_CLASS) - actual)
    assert not unclassified, (
        f"new routes in observability/api.py must be classified in ROUTE_CLASS (live set or "
        f"Depends(require_gate('observability'))): {unclassified}")
    assert not stale, f"ROUTE_CLASS lists routes that no longer exist: {stale}"


@pytest.mark.parametrize(("key", "klass"), sorted(ROUTE_CLASS.items()))
def test_route_carries_the_gate_its_class_requires(key, klass):
    gates = _route_gates(_actual_routes()[key])
    if klass in (LIVE, HISTORY):
        assert not gates & {"observability", "observability_live"}, (key, gates)
    elif klass == PRO:
        assert "observability" in gates, (key, gates)
    else:
        assert {"observability", "integrations"} <= gates, (key, gates)


def _url(path: str) -> str:
    return "/admin/observability" + path.replace("{name}", "x").replace("{run_id}", "x")


@pytest.mark.parametrize(
    ("method", "path"),
    sorted(k for k, v in ROUTE_CLASS.items() if v in (PRO, PRO_INTEGRATIONS)),
)
async def test_pro_routes_403_on_community(client: AsyncClient, method, path):
    set_community()
    r = await client.request(method, _url(path), headers=CSRF, json={} if method != "GET" else None)
    assert r.status_code == 403, (method, path, r.text)
    assert "Licencia license" in r.json()["detail"]


async def test_pro_routes_reach_their_handler_on_enterprise(client: AsyncClient):
    """Same routes, autouse enterprise licence: the gate is not what answers."""
    assert (await client.get(_url("/traces"))).status_code == 200
    assert (await client.get(_url("/node-hosts"))).status_code == 200
    assert (await client.get(_url("/k8s-clusters"))).status_code == 200


async def test_mount_gate_closes_everything_when_observability_is_off(client: AsyncClient):
    set_plan(LicenseTier.COMMUNITY, {"observability_live": False})
    for path in ("/live", "/groups", "/gpu-hosts", "/history"):
        assert (await client.get(_url(path))).status_code == 403, path


async def test_live_routes_open_on_community(client: AsyncClient):
    set_community()
    assert (await client.get(_url("/groups"))).status_code == 200
    assert (await client.get(_url("/gpu-hosts"))).status_code == 200
    assert (await client.get(_url("/live"))).status_code == 200
    # the integrations catalog degrades to the Prometheus card
    body = (await client.get(_url("/integrations"))).json()
    assert [i["name"] for i in body["integrations"]] == ["prometheus"] and body["gated"] is True


async def test_history_serves_only_the_1s_window_in_live_mode(db_sess):
    set_community()
    async with AsyncClient(transport=ASGITransport(app=_make_obs_app(db_sess)), base_url="http://test") as c:
        ok = await c.get("/admin/observability/history", params={"timeframe": "1s"})
        assert ok.status_code == 200 and ok.json()["timeframe"] == "1s"
        for tf in ("1m", "1h", "6h", "12h", "24h", "7d", "30d"):
            r = await c.get("/admin/observability/history", params={"timeframe": tf})
            assert r.status_code == 403, tf
            assert "1s" in r.json()["detail"]

        set_plan(LicenseTier.PRO)
        assert (await c.get("/admin/observability/history", params={"timeframe": "1h"})).status_code == 200


# --------------------------------------------------------------------------- #
# 2. Live hub: topics narrow to what the plan serves
# --------------------------------------------------------------------------- #
def _full_payload() -> dict:
    return {
        "instance": "i", "replicas": [], "scope": "replica", "generated_at": "t",
        "process": {"rss_bytes": 1}, "models": [{"server": "s", "model": "m"}],
        "groups": [{"group": "g"}], "servers": [{"name": "s"}], "gpus": [{"name": "h"}],
        "nodes": [{"name": "n"}], "sinks": [{"name": "k"}],
        "deployments": {"engines": [{"server": "s"}], "containers": [], "docker_errors": [], "clusters": []},
    }


def _hub() -> live_hub.LiveHub:
    async def build(_overrides):
        return _full_payload()

    return live_hub.LiveHub(payload_builder=build, rev_fn=lambda: 1, overrides_fn=lambda: {})


def test_narrow_topics_by_plan():
    everything = live_hub.parse_topics(None)
    set_community()
    narrowed = live_hub.narrow_topics(everything)
    assert set(narrowed) == {"models", "groups", "servers", "gpus", "process"}
    assert not {"nodes", "deployments", "sinks"} & set(narrowed)
    assert live_hub.narrow_topics(("nodes", "deployments")) == ()
    set_plan(LicenseTier.PRO)
    assert live_hub.narrow_topics(everything) == everything


async def test_hub_payload_drops_pro_topics_in_live_mode():
    set_community()
    got = await _hub().get_payload(1, {}, topics="models,nodes,deployments,sinks")
    assert "models" in got and not {"nodes", "deployments", "sinks"} & set(got)
    default = await _hub().get_payload(1, {}, topics=None)
    assert not {"nodes", "deployments", "sinks"} & set(default)
    assert {"models", "groups", "servers", "gpus", "process"} <= set(default)

    set_plan(LicenseTier.PRO)
    full = await _hub().get_payload(1, {}, topics="nodes,deployments")
    assert full["nodes"] == [{"name": "n"}] and "deployments" in full


async def test_stream_snapshot_and_patches_never_carry_pro_topics_in_live_mode():
    class Req:
        headers: dict = {}

        async def is_disconnected(self):
            return True

    set_community()
    frames = [f async for f in _hub().stream_events(Req(), {}, topics="models,nodes,deployments")]
    snap = next(f for f in frames if f.startswith("event: snapshot"))
    data = json.loads(snap.split("data: ", 1)[1].split("\n", 1)[0])
    assert "models" in data and "nodes" not in data and "deployments" not in data

    # An empty narrowed set must not widen to "all topics" when diffing.
    prev, curr = _full_payload(), _full_payload()
    curr["nodes"] = [{"name": "n2"}]
    assert live_hub.compute_patch(prev, curr, ()) == {}


async def test_live_endpoint_narrows_topics_over_http(client: AsyncClient):
    set_community()
    body = (await client.get(_url("/live"), params={"topics": "models,nodes,deployments,sinks,gpus"})).json()
    assert "models" in body and "gpus" in body
    assert not {"nodes", "deployments", "sinks"} & set(body)
    set_plan(LicenseTier.PRO)
    body = (await client.get(_url("/live"), params={"topics": "nodes,deployments"})).json()
    assert "nodes" in body and "deployments" in body


# --------------------------------------------------------------------------- #
# 3. Poller: live mode polls servers + the first N GPU hosts and persists nothing
# --------------------------------------------------------------------------- #
T0 = datetime(2026, 1, 1)


def _poll_config(hits: list[str]):
    """One model server, two pull GPU hosts (gpu-a is the older one) and one node host."""
    async def fake_read():
        return (
            [{"name": "srv1", "server_type": "vllm", "base_url": "http://srv1.invalid:8000",
              "api_key": None, "models": ["m"], "gpu_host": None, "gpu_indices": None}],
            [
                {"name": "gpu-b", "url": "http://gpu-b.invalid:9400", "source": "dcgm", "enabled": True,
                 "mode": "pull", "created_at": T0 + timedelta(days=30)},
                {"name": "gpu-a", "url": "http://gpu-a.invalid:9400", "source": "dcgm", "enabled": True,
                 "mode": "pull", "created_at": T0},
            ],
            {},
            [{"name": "node-1", "url": "http://node-1.invalid:9100", "source": "node_exporter",
              "enabled": True, "mode": "pull"}],
        )

    async def handler(request):
        hits.append(request.url.host)
        return httpx.Response(200, text="vllm:num_requests_running 1\n")

    return fake_read, httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_poller_mode_follows_the_licence():
    set_community()
    assert poller._obs_mode() == "live"
    set_plan(LicenseTier.PRO)
    assert poller._obs_mode() == "full"
    set_plan(LicenseTier.COMMUNITY, {"observability_live": False})
    assert poller._obs_mode() == "off"


def test_allowed_gpu_hosts_keeps_the_oldest():
    rows = [{"name": "z", "created_at": T0}, {"name": "a", "created_at": T0 + timedelta(days=1)},
            {"name": "m", "created_at": None}]
    assert poller.allowed_gpu_hosts(rows, 1) == {"m"}  # no timestamp sorts first
    assert poller.allowed_gpu_hosts(rows, 2) == {"m", "z"}
    assert poller.allowed_gpu_hosts(rows, None) == {"z", "a", "m"}
    assert poller.allowed_gpu_hosts(rows, 0) == set()


async def test_live_tick_polls_servers_and_first_gpu_host_only(monkeypatch):
    set_community()
    leader_mod.set_leader_override(True)
    hits: list[str] = []
    fake_read, client = _poll_config(hits)
    monkeypatch.setattr(poller, "_read_config", fake_read)
    await poller.poll_once(interval=1.0, client=client)
    await client.aclose()

    assert "srv1.invalid" in hits and "gpu-a.invalid" in hits
    assert "gpu-b.invalid" not in hits and "node-1.invalid" not in hits
    snap = poller.get_snapshot()
    by_name = {h["name"]: h for h in snap["gpu_hosts"]}
    assert by_name["gpu-a"]["status"] == "ok"
    assert by_name["gpu-b"]["status"] == "plan_limit" and by_name["gpu-b"]["gpus"] == []
    assert snap["nodes"] == []


async def test_full_plan_polls_everything(monkeypatch):
    set_plan(LicenseTier.PRO)
    leader_mod.set_leader_override(True)
    hits: list[str] = []
    fake_read, client = _poll_config(hits)
    monkeypatch.setattr(poller, "_read_config", fake_read)
    await poller.poll_once(interval=1.0, client=client)
    await client.aclose()
    assert {"srv1.invalid", "gpu-a.invalid", "gpu-b.invalid", "node-1.invalid"} <= set(hits)
    assert {h["status"] for h in poller.get_snapshot()["gpu_hosts"]} == {"ok"}


async def test_gpu_host_quota_lifts_with_a_licence_override(monkeypatch):
    set_plan(LicenseTier.COMMUNITY, limits={"max_gpu_hosts": 2})
    leader_mod.set_leader_override(True)
    hits: list[str] = []
    fake_read, client = _poll_config(hits)
    monkeypatch.setattr(poller, "_read_config", fake_read)
    await poller.poll_once(interval=1.0, client=client)
    await client.aclose()
    assert {"gpu-a.invalid", "gpu-b.invalid"} <= set(hits) and "node-1.invalid" not in hits


async def test_plan_limit_state_is_not_rewritten_every_tick(monkeypatch):
    """An idle over-limit host must not bump fetched_at (and so the live revision) on each tick."""
    set_community()
    leader_mod.set_leader_override(True)
    fake_read, client = _poll_config([])
    monkeypatch.setattr(poller, "_read_config", fake_read)
    await poller.poll_once(interval=1.0, client=client)
    first = dict(poller._hosts["gpu-b"])
    await poller.poll_once(interval=1.0, client=client)
    await client.aclose()
    assert first["status"] == "plan_limit"
    assert poller._hosts["gpu-b"] == first


async def test_poller_loop_follows_the_licence_every_tick(monkeypatch):
    """full/live poll, off idles (draining buffers), and a change takes effect without a restart."""
    import asyncio

    mode = {"v": "live"}
    polls: list[str] = []
    tails: list[str] = []
    drains: list[str] = []

    async def fake_poll(*_a, **_k):
        polls.append(mode["v"])

    async def fake_tail(*_a, **_k):
        tails.append(mode["v"])

    async def fake_drain():
        drains.append(mode["v"])

    monkeypatch.setattr(poller, "_obs_mode", lambda: mode["v"])
    monkeypatch.setattr(poller, "_interval", lambda: 0.05)
    monkeypatch.setattr(poller, "poll_once", fake_poll)
    monkeypatch.setattr(poller, "_full_tail", fake_tail)
    monkeypatch.setattr(poller, "_drain_idle_buffers", fake_drain)

    task = asyncio.ensure_future(poller.poller_loop())
    try:
        await asyncio.sleep(0.3)
        assert polls and set(polls) == {"live"} and tails

        mode["v"] = "off"
        await asyncio.sleep(0.15)  # let an in-flight tick finish
        seen = len(polls)
        await asyncio.sleep(0.3)
        assert len(polls) == seen, "off must stop polling"
        assert drains and set(drains) == {"off"}

        mode["v"] = "full"
        await asyncio.sleep(0.3)
        assert "full" in polls
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _seed_in_memory_data() -> None:
    """Request-path style data that a tick would normally flush: minute buckets, hw samples, agent steps."""
    stats = store_mod.get_live_stats()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for i in range(1, 6):
        stats.record_server_scrape("srv1", "vllm", "m", server_rps=1.0, now=now - timedelta(minutes=i))
    stats.record_server_scrape("srv1", "vllm", "m", server_rps=1.0, now=now)
    hw = store_mod.get_hardware_stats()
    hw.record_gpu_sample("gpu-a", [{"index": 0, "name": "A100", "util_pct": 50.0, "mem_used_mib": 1.0,
                                    "mem_total_mib": 2.0}], now=now - timedelta(minutes=3))
    hw.record_node_sample("node-1", {"cpu_pct": 10.0, "mem_used_pct": 20.0}, now=now - timedelta(minutes=3))
    agents_mod.record_llm_step(
        run_ctx={"run_id": "r1", "agent": "bot", "kind": "llm"}, model="m", server="srv1", owner_id=None,
        ok=True, cancelled=False, dur_ms=5.0, ttft_ms=None, tokens_in=1, tokens_out=1, cost_usd=0.0)


async def _row_counts(sess) -> dict[str, int]:
    out = {}
    for model in (ModelTelemetryRollup, GpuMetrics1m, NodeMetrics1m, AgentRun, AgentStep):
        out[model.__name__] = int((await sess.execute(select(func.count()).select_from(model))).scalar() or 0)
    return out


def _patch_db(monkeypatch, sess) -> list[int]:
    """Route every poller/agent DB session to ``sess`` and count how often one is opened."""
    opened: list[int] = []

    @asynccontextmanager
    async def _ctx():
        opened.append(1)
        yield sess

    monkeypatch.setattr("llm_gateway.database.get_session_context", _ctx)
    return opened


async def test_live_tick_writes_no_rows_and_buckets_stay_bounded(monkeypatch, db_sess):
    set_community()
    leader_mod.set_leader_override(True)
    opened = _patch_db(monkeypatch, db_sess)
    rollup_calls: list[str] = []
    traces_calls: list[str] = []

    async def no_rollup():
        rollup_calls.append("rollup")

    async def no_traces():
        traces_calls.append("traces")

    monkeypatch.setattr("llm_gateway.services.telemetry_rollup.run_rollup_once", no_rollup)
    monkeypatch.setattr(poller, "publish_traces", no_traces)
    monkeypatch.setattr(poller, "_last_rollup", -1e9)  # the 1h/1d rollup would be due

    hits: list[str] = []
    fake_read, client = _poll_config(hits)
    monkeypatch.setattr(poller, "_read_config", fake_read)

    stats = store_mod.get_live_stats()
    for _ in range(3):  # several ticks, each with fresh request-path data
        _seed_in_memory_data()
        await poller.poll_once(interval=1.0, client=client)
        await poller._full_tail(client, False)
        assert len(stats._minute_buckets) <= 2, "live ticks must evict closed minute buckets"
        assert stats._rollup_inflight == {}, "every take must be confirmed (or released)"
    await client.aclose()

    assert opened == [], "a live tick must not open a database session"
    assert await _row_counts(db_sess) == {k: 0 for k in
                                          ("ModelTelemetryRollup", "GpuMetrics1m", "NodeMetrics1m", "AgentRun", "AgentStep")}
    assert rollup_calls == [] and traces_calls == []
    assert agents_mod.get_recorder().take() == ([], []), "queued agent runs/steps are discarded"
    snap_hw = store_mod.get_hardware_stats().snapshot_open_hw()
    assert snap_hw == ([], []) or len(snap_hw[0]) + len(snap_hw[1]) <= 2


async def test_unbounded_growth_is_gone_over_a_simulated_half_hour(monkeypatch):
    """The regression this fixes: Community never flushed, so minute buckets piled up forever."""
    set_community()
    stats = store_mod.get_live_stats()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for i in range(30, -1, -1):
        stats.record_server_scrape("srv1", "vllm", "m", server_rps=1.0, now=now - timedelta(minutes=i))
        await poller.flush_telemetry_rollups()
        assert len(stats._minute_buckets) <= 2
    assert len(stats._rollup_stored) <= 2


async def test_flushes_still_persist_on_the_full_plan(monkeypatch, db_sess):
    """Control for the tests above: same data, full plan, rows land."""
    set_plan(LicenseTier.PRO)
    _patch_db(monkeypatch, db_sess)
    _seed_in_memory_data()
    assert await poller.flush_telemetry_rollups() > 0
    assert await poller.flush_hardware_rollups() > 0
    await agents_mod.flush_agent_records()
    counts = await _row_counts(db_sess)
    assert counts["ModelTelemetryRollup"] > 0 and counts["GpuMetrics1m"] > 0 and counts["AgentRun"] > 0


async def test_full_tail_runs_traces_and_tier_rollups_only_on_the_full_plan(monkeypatch):
    calls: list[str] = []

    async def rec(name):
        calls.append(name)

    async def traces():
        await rec("traces")

    async def rollup():
        await rec("rollup")

    monkeypatch.setattr(poller, "publish_traces", traces)
    monkeypatch.setattr("llm_gateway.services.telemetry_rollup.run_rollup_once", rollup)
    leader_mod.set_leader_override(True)

    set_plan(LicenseTier.PRO)
    monkeypatch.setattr(poller, "_last_rollup", -1e9)
    await poller._full_tail(None, False)
    assert {"traces", "rollup"} <= set(calls)

    calls.clear()
    set_community()
    monkeypatch.setattr(poller, "_last_rollup", -1e9)
    await poller._full_tail(None, False)
    assert calls == []


# --------------------------------------------------------------------------- #
# 4. GPU host quota
# --------------------------------------------------------------------------- #
async def test_gpu_host_create_is_402_past_the_community_quota(db_sess):
    set_community()
    async with AsyncClient(transport=ASGITransport(app=_make_obs_app(db_sess, Role.ADMIN)),
                           base_url="http://test") as c:
        body = {"name": "gpu-a", "url": "http://gpu-a:9835", "source": "agent"}
        assert (await c.post("/admin/observability/gpu-hosts", json=body)).status_code == 201
        r = await c.post("/admin/observability/gpu-hosts", json={**body, "name": "gpu-b"})
        assert r.status_code == 402, r.text
        assert "GPU host limit reached (1 on community tier)" in r.json()["detail"]
        # a duplicate name is still a 409, not a quota error
        assert (await c.post("/admin/observability/gpu-hosts", json=body)).status_code == 409

        # freeing the slot lets the next one in
        assert (await c.delete("/admin/observability/gpu-hosts/gpu-a")).status_code == 200
        assert (await c.post("/admin/observability/gpu-hosts",
                             json={**body, "name": "gpu-b"})).status_code == 201


async def test_gpu_host_quota_follows_the_licence(db_sess):
    async with AsyncClient(transport=ASGITransport(app=_make_obs_app(db_sess, Role.ADMIN)),
                           base_url="http://test") as c:
        def body(i):
            return {"name": f"gpu-{i}", "url": f"http://gpu-{i}:9835", "source": "agent"}

        set_plan(LicenseTier.COMMUNITY, limits={"max_gpu_hosts": 2})
        assert (await c.post("/admin/observability/gpu-hosts", json=body(1))).status_code == 201
        assert (await c.post("/admin/observability/gpu-hosts", json=body(2))).status_code == 201
        assert (await c.post("/admin/observability/gpu-hosts", json=body(3))).status_code == 402

        set_plan(LicenseTier.PRO)  # unlimited unless the licence caps it
        assert (await c.post("/admin/observability/gpu-hosts", json=body(3))).status_code == 201
        set_plan(LicenseTier.ENTERPRISE, limits={"max_gpu_hosts": 1})
        assert (await c.post("/admin/observability/gpu-hosts", json=body(4))).status_code == 201


# --------------------------------------------------------------------------- #
# 5. Push ingest: node pushes are refused, GPU pushes only inside the quota
# --------------------------------------------------------------------------- #
TOKENS = {"gpu-a": "tok-gpu-a", "gpu-b": "tok-gpu-b", "node-a": "tok-node-a"}


async def _seed_push_hosts(sess) -> None:
    sess.add(GpuHost(name="gpu-a", url="", source="agent", mode="push", created_at=T0,
                     token_hash=ingest.hash_agent_token(TOKENS["gpu-a"])))
    sess.add(GpuHost(name="gpu-b", url="", source="agent", mode="push", created_at=T0 + timedelta(days=9),
                     token_hash=ingest.hash_agent_token(TOKENS["gpu-b"])))
    sess.add(NodeHost(name="node-a", url="", source="linux_agent", mode="push",
                      token_hash=ingest.hash_agent_token(TOKENS["node-a"])))
    await sess.commit()


async def _push(sess, host: str, seq: int = 1):
    app = _ingest_app(sess)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.post(
            "/api/v1/agents/ingest",
            content=_make_push_body(host, seq=seq),
            headers={"Authorization": f"Bearer {TOKENS[host]}", "Content-Encoding": "gzip"},
        )


async def test_node_push_is_403_in_live_mode(db_sess):
    await _seed_push_hosts(db_sess)
    set_community()
    r = await _push(db_sess, "node-a")
    assert r.status_code == 403, r.text
    assert "node-a" not in poller._nodes
    assert poller._revision == 0


async def test_node_push_still_accepted_on_the_full_plan(db_sess):
    await _seed_push_hosts(db_sess)
    set_plan(LicenseTier.PRO)
    r = await _push(db_sess, "node-a")
    assert r.status_code == 200, r.text
    assert "node-a" in poller._nodes


async def test_gpu_push_inside_the_quota_is_accepted_in_live_mode(db_sess):
    await _seed_push_hosts(db_sess)
    set_community()
    r = await _push(db_sess, "gpu-a")
    assert r.status_code == 200, r.text
    assert poller._hosts["gpu-a"]["status"] == "ok"


async def test_gpu_push_beyond_the_quota_is_refused(db_sess):
    await _seed_push_hosts(db_sess)
    set_community()
    r = await _push(db_sess, "gpu-b")  # the newer host: gpu-a holds the single slot
    assert r.status_code == 403, r.text
    assert "limit" in r.json()["detail"]
    assert "gpu-b" not in poller._hosts

    set_plan(LicenseTier.PRO)  # unlimited: both hosts are fine
    assert (await _push(db_sess, "gpu-b")).status_code == 200
