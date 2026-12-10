"""Regression tests for the multi-replica GPU/node agent push path.

A pushed agent snapshot reaches only the replica its request landed on, so:

* every replica flushes its own 1m hardware rollups (not just the leader),
* the push is published to Redis under ``obs:push_host:`` / ``obs:push_node:``,
* every replica notices Redis changes (``sync_remote_revision``) and overlays
  the fresher pushed state (``read_push_states`` + ``api._merge_fresher``) when
  it builds the live payload.

Tests tagged "new API" call functions that did not exist before the change; the
rest fail on the old behaviour for the reason given in their docstring.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from llm_gateway.models import GpuMetrics1m, NodeMetrics1m
from llm_gateway.observability import agents as agents_mod
from llm_gateway.observability import api as obs_api
from llm_gateway.observability import ingest
from llm_gateway.observability import leader as leader_mod
from llm_gateway.observability import store as store_mod
from llm_gateway.observability.collect import poller
from llm_gateway.observability.store import HardwareStats
from llm_gateway.services import telemetry_rollup as tr

# tests/ is on sys.path (it is not a package); reuse the existing fixtures/helpers.
from test_live_hub_and_ingest import (  # noqa: F401
    FakeIngestSession,
    _ingest_app,
    _make_push_body,
    _make_sample,
    _reset_ingest_and_poller,  # autouse: clean ingest + poller module state
)
from test_obs_tiers import _clean_singletons, db_sess  # noqa: F401  (autouse / DB fixture)


# --------------------------------------------------------------------------- #
# Fakes and fixtures
# --------------------------------------------------------------------------- #
class FakeRedis:
    """Tiny in-memory async Redis: get/set/mget/delete/scan_iter(match=glob)."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.ex: dict[str, int | None] = {}
        self.scan_calls: list[str | None] = []

    async def get(self, key):
        return self.kv.get(key)

    async def set(self, key, value, ex=None, **_kw):
        self.kv[key] = value
        self.ex[key] = ex
        return True

    async def mget(self, keys):
        return [self.kv.get(k) for k in keys]

    async def delete(self, *keys):
        return sum(1 for k in keys if self.kv.pop(k, None) is not None)

    async def scan_iter(self, match=None, count=None):
        self.scan_calls.append(match)
        for key in list(self.kv):
            if fnmatch.fnmatchcase(key, match or "*"):
                yield key


class BrokenRedis(FakeRedis):
    """Every read/scan fails, like an unreachable Redis."""

    async def get(self, key):
        raise ConnectionError("redis down")

    async def mget(self, keys):
        raise ConnectionError("redis down")

    async def scan_iter(self, match=None, count=None):
        raise ConnectionError("redis down")
        yield  # pragma: no cover  (makes this an async generator)


@pytest.fixture
def fake_redis(monkeypatch) -> FakeRedis:
    r = FakeRedis()

    async def _get():
        return r

    monkeypatch.setattr(poller, "_get_redis", _get)
    return r


@pytest.fixture
def no_redis(monkeypatch) -> None:
    async def _none():
        return None

    monkeypatch.setattr(poller, "_get_redis", _none)


@pytest.fixture(autouse=True)
def _fresh_remote_state(monkeypatch):
    monkeypatch.setattr(poller, "_remote_sig", None, raising=False)
    monkeypatch.setattr(poller, "_revision", 0)
    # is_leader() falls back to _last_leader, which any earlier test that ran a real poll
    # tick (test_obs_poller) leaves True on SQLite: pin it so "follower" really means follower.
    monkeypatch.setattr(leader_mod, "_last_leader", False)
    leader_mod.set_leader_override(None)
    yield
    leader_mod.set_leader_override(None)


def _host_state(name: str, fetched_at: str | None, *, util: float = 10.0, status: str = "ok") -> dict:
    state = {
        "name": name,
        "status": status,
        "mode": "push",
        "gpus": [{"index": 0, "util_pct": util}],
    }
    if fetched_at is not None:
        state["fetched_at"] = fetched_at
    return state


def _put(r: FakeRedis, prefix: str, name: str, state: dict) -> None:
    r.kv[f"{prefix}{name}"] = json.dumps(state)


# --------------------------------------------------------------------------- #
# (a) _full_tail on a non-leader replica
# --------------------------------------------------------------------------- #
@pytest.fixture
def tail_calls(monkeypatch) -> list[str]:
    """Stub every _full_tail step with a recorder; leader/rollup due by default."""
    calls: list[str] = []

    def rec(name: str):
        async def _step(*_a, **_k):
            calls.append(name)
            return 0

        return _step

    monkeypatch.setattr(poller, "publish_replica", rec("replica"))
    monkeypatch.setattr(poller, "flush_telemetry_rollups", rec("telemetry"))
    monkeypatch.setattr(agents_mod, "flush_agent_records", rec("agents"))
    monkeypatch.setattr(poller, "flush_hardware_rollups", rec("hardware"))
    monkeypatch.setattr(poller, "sync_remote_revision", rec("sync"), raising=False)  # new API
    monkeypatch.setattr(poller, "publish_targets", rec("targets"))
    monkeypatch.setattr("llm_gateway.alerts.incidents.alert_tick", rec("alerts"))
    monkeypatch.setattr("llm_gateway.services.telemetry_rollup.run_rollup_once", rec("rollup"))
    monkeypatch.setattr(poller, "_last_rollup", -1e9)  # 1h/1d rollup is due
    return calls


def _leader_stub(monkeypatch, calls: list[str], value: bool) -> None:
    async def _acquire(*_a, **_k):
        calls.append("leader")
        return value

    monkeypatch.setattr(leader_mod, "try_acquire_leader", _acquire)


LEADER_ONLY = {"targets", "alerts", "rollup"}


async def test_full_tail_follower_flushes_hardware_and_skips_leader_only_steps(monkeypatch, tail_calls):
    """Old code returned right after the leader check, so a follower never flushed hardware."""
    _leader_stub(monkeypatch, tail_calls, False)

    await poller._full_tail(None, False)

    assert tail_calls.count("hardware") == 1
    assert tail_calls.count("sync") == 1
    assert not LEADER_ONLY & set(tail_calls), tail_calls
    # per-replica steps all ran
    assert {"replica", "telemetry", "agents", "hardware", "sync", "leader"} <= set(tail_calls)


async def test_full_tail_runs_hardware_flush_before_the_leader_check(monkeypatch, tail_calls):
    """The flush must not sit behind try_acquire_leader (it may be slow or raise)."""
    _leader_stub(monkeypatch, tail_calls, False)

    await poller._full_tail(None, False)

    assert tail_calls.index("hardware") < tail_calls.index("leader")
    assert tail_calls.index("sync") < tail_calls.index("leader")
    assert tail_calls[-1] == "leader"  # follower stops right after the leader check


async def test_full_tail_leader_runs_everything_once(monkeypatch, tail_calls):
    _leader_stub(monkeypatch, tail_calls, True)

    await poller._full_tail(None, False)

    for step in ("hardware", "sync", "targets", "alerts", "rollup"):
        assert tail_calls.count(step) == 1, (step, tail_calls)
    # leader-only steps come after the leader check
    assert tail_calls.index("leader") < tail_calls.index("targets")


async def test_full_tail_hardware_flush_failure_does_not_stop_the_tail(monkeypatch, tail_calls):
    async def _boom(*_a, **_k):
        tail_calls.append("hardware")
        raise RuntimeError("db down")

    monkeypatch.setattr(poller, "flush_hardware_rollups", _boom)
    _leader_stub(monkeypatch, tail_calls, True)

    await poller._full_tail(None, False)

    assert {"hardware", "sync", "leader", "targets"} <= set(tail_calls)


async def test_full_tail_sync_failure_does_not_stop_the_tail(monkeypatch, tail_calls):
    async def _boom(*_a, **_k):
        tail_calls.append("sync")
        raise RuntimeError("redis hiccup")

    monkeypatch.setattr(poller, "sync_remote_revision", _boom, raising=False)
    _leader_stub(monkeypatch, tail_calls, True)

    await poller._full_tail(None, False)

    assert {"sync", "leader", "targets"} <= set(tail_calls)


async def test_full_tail_propagates_cancellation_from_hardware_flush(monkeypatch, tail_calls):
    async def _cancel(*_a, **_k):
        raise asyncio.CancelledError

    monkeypatch.setattr(poller, "flush_hardware_rollups", _cancel)
    _leader_stub(monkeypatch, tail_calls, True)

    with pytest.raises(asyncio.CancelledError):
        await poller._full_tail(None, False)
    assert "leader" not in tail_calls and "targets" not in tail_calls


async def test_full_tail_follower_persists_pending_hardware_rollups_to_the_db(
    monkeypatch, db_sess, tail_calls
):
    """End to end with the real flush: a push-only follower's samples land in the DB."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _ctx():
        yield db_sess

    monkeypatch.setattr("llm_gateway.database.get_session_context", _ctx)
    monkeypatch.setattr(poller, "flush_hardware_rollups", _real_flush_hardware)  # undo the stub
    _leader_stub(monkeypatch, tail_calls, False)

    t = datetime(2026, 12, 8, 10, 15)
    hw = store_mod.get_hardware_stats()
    hw.record_gpu_sample("gpu-push", [_gpu_sample(util=55.0)], now=t)
    hw.record_node_sample("node-push", {"cpu_pct": 30.0, "mem_used_pct": 40.0}, now=t)

    await poller._full_tail(None, False)

    g = (await db_sess.execute(select(GpuMetrics1m))).scalars().all()
    n = (await db_sess.execute(select(NodeMetrics1m))).scalars().all()
    assert [(r.host, r.sample_count, r.util_avg) for r in g] == [("gpu-push", 1, pytest.approx(55.0))]
    assert [(r.host, r.sample_count) for r in n] == [("node-push", 1)]
    assert "targets" not in tail_calls  # still a follower


# Captured before any test stubs it, to restore the real implementation above.
_real_flush_hardware = poller.flush_hardware_rollups


# --------------------------------------------------------------------------- #
# (b) concurrent 1m flushes of the same (minute, host, gpu) merge correctly
# --------------------------------------------------------------------------- #
_T = datetime(2026, 12, 8, 10, 15, 0)  # naive-UTC minute bucket


def _gpu_sample(index: int = 0, util: float = 50.0, mem_used: float = 1000.0, temp: float = 50.0,
                power: float = 100.0, xid: int = 0) -> dict:
    return {
        "index": index, "uuid": f"U{index}", "util_pct": util, "mem_used_mib": mem_used,
        "mem_total_mib": 10000.0, "temp_c": temp, "power_w": power, "xid_error": xid,
    }


def _writer(*samples_per_host: tuple[str, list[dict]]) -> HardwareStats:
    hw = HardwareStats()
    for host, gpus in samples_per_host:
        hw.record_gpu_sample(host, gpus, now=_T)
    return hw


@pytest.mark.parametrize("order", ["a-then-b", "b-then-a"])
async def test_two_writers_same_minute_merge_weighted_avg_min_max_count(db_sess, order):
    # Replica A saw 1 sample; replica B saw 2 samples for the same (minute, host, gpu).
    a = _writer(("gh1", [_gpu_sample(util=40, mem_used=1000, temp=50, power=100, xid=0)]))
    b = HardwareStats()
    b.record_gpu_sample("gh1", [_gpu_sample(util=80, mem_used=3000, temp=70, power=300, xid=2)], now=_T)
    b.record_gpu_sample("gh1", [_gpu_sample(util=100, mem_used=5000, temp=90, power=500, xid=1)], now=_T)

    a_rows, _ = a.take_hw_rollups()
    b_rows, _ = b.take_hw_rollups()
    assert [r["sample_count"] for r in a_rows] == [1] and [r["sample_count"] for r in b_rows] == [2]

    first, second = (a_rows, b_rows) if order == "a-then-b" else (b_rows, a_rows)
    await tr.flush_gpu_1m_batch(db_sess, first)
    await tr.flush_gpu_1m_batch(db_sess, second)

    rows = (await db_sess.execute(select(GpuMetrics1m))).scalars().all()
    assert len(rows) == 1  # one row per (bucket, host, gpu), not one per writer
    g = rows[0]
    assert g.sample_count == 3
    assert g.util_min == pytest.approx(40.0)
    assert g.util_max == pytest.approx(100.0)
    assert g.util_avg == pytest.approx((40 + 80 + 100) / 3)  # weighted by sample_count, not (40+90)/2
    assert g.mem_pct_avg == pytest.approx((10 + 30 + 50) / 3)
    assert g.mem_pct_min == pytest.approx(10.0) and g.mem_pct_max == pytest.approx(50.0)
    assert g.mem_used_mib_avg == pytest.approx((1000 + 3000 + 5000) / 3)
    assert g.temp_min == pytest.approx(50.0) and g.temp_max == pytest.approx(90.0)
    assert g.temp_avg == pytest.approx(70.0)
    assert g.power_min == pytest.approx(100.0) and g.power_max == pytest.approx(500.0)
    assert g.power_avg == pytest.approx(300.0)
    assert g.xid_max == 2


async def test_two_writers_keep_other_gpus_and_hosts_separate(db_sess):
    a = _writer(("gh1", [_gpu_sample(index=0, util=10), _gpu_sample(index=1, util=70)]),
                ("gh2", [_gpu_sample(index=0, util=90)]))
    b = _writer(("gh1", [_gpu_sample(index=0, util=30)]))

    await tr.flush_gpu_1m_batch(db_sess, a.take_hw_rollups()[0])
    await tr.flush_gpu_1m_batch(db_sess, b.take_hw_rollups()[0])

    by_key = {(r.host, r.gpu_index): r for r in (await db_sess.execute(select(GpuMetrics1m))).scalars().all()}
    assert set(by_key) == {("gh1", 0), ("gh1", 1), ("gh2", 0)}
    assert by_key[("gh1", 0)].sample_count == 2 and by_key[("gh1", 0)].util_avg == pytest.approx(20.0)
    assert by_key[("gh1", 1)].sample_count == 1 and by_key[("gh1", 1)].util_avg == pytest.approx(70.0)
    assert by_key[("gh2", 0)].sample_count == 1 and by_key[("gh2", 0)].util_avg == pytest.approx(90.0)


async def test_two_writers_same_minute_merge_node_rollups(db_sess):
    a, b = HardwareStats(), HardwareStats()
    a.record_node_sample("n1", {"cpu_pct": 20.0, "mem_used_pct": 10.0, "disk_pct": 50.0,
                                "net_rx_bps": 100.0, "net_tx_bps": 10.0, "load1": 1.0}, now=_T)
    b.record_node_sample("n1", {"cpu_pct": 60.0, "mem_used_pct": 30.0, "disk_pct": 60.0,
                                "net_rx_bps": 200.0, "net_tx_bps": 20.0, "load1": 2.0}, now=_T)
    b.record_node_sample("n1", {"cpu_pct": 80.0, "mem_used_pct": 50.0, "disk_pct": 70.0,
                                "net_rx_bps": 300.0, "net_tx_bps": 30.0, "load1": 3.0}, now=_T)

    await tr.flush_node_1m_batch(db_sess, a.take_hw_rollups()[1])
    await tr.flush_node_1m_batch(db_sess, b.take_hw_rollups()[1])

    rows = (await db_sess.execute(select(NodeMetrics1m))).scalars().all()
    assert len(rows) == 1
    n = rows[0]
    assert n.sample_count == 3
    assert n.cpu_avg == pytest.approx((20 + 60 + 80) / 3) and n.cpu_max == pytest.approx(80.0)
    assert n.mem_pct_avg == pytest.approx(30.0) and n.mem_pct_max == pytest.approx(50.0)
    assert n.disk_pct_avg == pytest.approx(60.0) and n.disk_pct_max == pytest.approx(70.0)
    assert n.net_rx_bps_avg == pytest.approx(200.0) and n.net_tx_bps_avg == pytest.approx(20.0)
    assert n.load_1m_avg == pytest.approx(2.0)


async def test_flush_hardware_rollups_twice_for_the_same_minute_merges_the_second_delta(db_sess):
    """Production entry point: a mid-minute flush followed by more pushes for that minute."""
    hw = store_mod.get_hardware_stats()
    hw.record_gpu_sample("gh1", [_gpu_sample(util=40)], now=_T)
    assert await poller.flush_hardware_rollups(db_sess) == 1

    hw.record_gpu_sample("gh1", [_gpu_sample(util=80)], now=_T)
    hw.record_gpu_sample("gh1", [_gpu_sample(util=100)], now=_T)
    assert await poller.flush_hardware_rollups(db_sess) == 1

    (g,) = (await db_sess.execute(select(GpuMetrics1m))).scalars().all()
    assert g.sample_count == 3
    assert (g.util_min, g.util_max) == (pytest.approx(40.0), pytest.approx(100.0))
    assert g.util_avg == pytest.approx((40 + 80 + 100) / 3)
    # nothing pending: a third flush is a no-op
    assert await poller.flush_hardware_rollups(db_sess) == 0


# --------------------------------------------------------------------------- #
# (c) sync_remote_revision (new API)
# --------------------------------------------------------------------------- #
async def test_sync_remote_revision_bumps_once_then_only_on_change(fake_redis):
    assert poller.revision() == 0

    assert await poller.sync_remote_revision() is True  # first sighting of shared state
    assert poller.revision() == 1

    # Redis unchanged: no bump, however often we poll.
    assert await poller.sync_remote_revision() is False
    assert await poller.sync_remote_revision() is False
    assert poller.revision() == 1

    # A GPU host push lands on another replica.
    _put(fake_redis, poller.PUSH_HOST_KEY_PREFIX, "gpu-a", _host_state("gpu-a", "2026-12-08T08:00:00+00:00"))
    assert await poller.sync_remote_revision() is True
    assert poller.revision() == 2
    assert await poller.sync_remote_revision() is False
    assert poller.revision() == 2

    # Same host pushes again with a new snapshot.
    _put(fake_redis, poller.PUSH_HOST_KEY_PREFIX, "gpu-a", _host_state("gpu-a", "2026-12-08T08:00:05+00:00"))
    assert await poller.sync_remote_revision() is True
    assert poller.revision() == 3


async def test_sync_remote_revision_tracks_node_pushes_targets_and_expiry(fake_redis):
    await poller.sync_remote_revision()
    base = poller.revision()

    _put(fake_redis, poller.PUSH_NODE_KEY_PREFIX, "node-1", {"name": "node-1", "fetched_at": "t1"})
    assert await poller.sync_remote_revision() is True  # node push

    fake_redis.kv[poller.TARGETS_KEY] = json.dumps({"instance": "leader", "generated_at": "t1"})
    assert await poller.sync_remote_revision() is True  # leader publishes scraped targets

    fake_redis.kv[poller.TARGETS_KEY] = json.dumps({"instance": "leader", "generated_at": "t2"})
    assert await poller.sync_remote_revision() is True  # ...and again next tick

    del fake_redis.kv[f"{poller.PUSH_NODE_KEY_PREFIX}node-1"]  # TTL expiry
    assert await poller.sync_remote_revision() is True
    assert poller.revision() == base + 4

    assert await poller.sync_remote_revision() is False
    assert poller.revision() == base + 4


async def test_sync_remote_revision_ignores_unrelated_keys(fake_redis):
    await poller.sync_remote_revision()
    rev = poller.revision()

    fake_redis.kv["obs:live:gw-2"] = json.dumps({"instance": "gw-2"})  # per-replica live stats
    fake_redis.kv["obs:leader"] = "gw-2"
    assert await poller.sync_remote_revision() is False
    assert poller.revision() == rev


async def test_sync_remote_revision_without_redis_returns_false_and_does_not_bump(no_redis):
    assert await poller.sync_remote_revision() is False
    assert await poller.sync_remote_revision() is False
    assert poller.revision() == 0
    assert poller._remote_sig is None


async def test_sync_remote_revision_redis_error_returns_false_and_does_not_bump(monkeypatch):
    async def _broken():
        return BrokenRedis()

    monkeypatch.setattr(poller, "_get_redis", _broken)

    assert await poller.sync_remote_revision() is False
    assert poller.revision() == 0
    assert poller._remote_sig is None


async def test_sync_remote_revision_recovers_after_redis_error(monkeypatch):
    live = FakeRedis()
    state = {"client": BrokenRedis()}

    async def _get():
        return state["client"]

    monkeypatch.setattr(poller, "_get_redis", _get)
    assert await poller.sync_remote_revision() is False  # outage: no bump
    state["client"] = live
    assert await poller.sync_remote_revision() is True  # back: first sighting bumps
    assert poller.revision() == 1


# --------------------------------------------------------------------------- #
# (d) read_push_states (new API)
# --------------------------------------------------------------------------- #
async def test_read_push_states_splits_host_and_node_keys_and_skips_bad_json(fake_redis):
    fake_redis.kv.update({
        "obs:push_host:gpu-a": json.dumps({"name": "gpu-a", "status": "ok"}),
        "obs:push_host:rack1:gpu-b": json.dumps({"name": "rack1:gpu-b"}),  # ':' in a host name
        "obs:push_node:node-1": json.dumps({"name": "node-1", "cpu_pct": 12.5}),
        "obs:push_host:corrupt": "{not json",
        "obs:push_node:corrupt-node": "<<<",
        "obs:push_host:a-list": json.dumps([1, 2, 3]),          # valid JSON, not an object
        "obs:push_node:a-string": json.dumps("hello"),
        "obs:push_host:empty": "",
        "obs:live:gw-1": json.dumps({"instance": "gw-1"}),       # other namespaces are ignored
        "obs:cluster:targets": json.dumps({"gpu_hosts": [{"name": "leader-host"}]}),
        "obs:push_hosts_unrelated": json.dumps({"name": "x"}),   # prefix lookalike
    })

    got = await poller.read_push_states()

    assert got is not None
    hosts, nodes = got
    assert hosts == {
        "gpu-a": {"name": "gpu-a", "status": "ok"},
        "rack1:gpu-b": {"name": "rack1:gpu-b"},
    }
    assert nodes == {"node-1": {"name": "node-1", "cpu_pct": 12.5}}
    # host/node namespaces are scanned by prefix glob
    assert set(fake_redis.scan_calls) == {"obs:push_host:*", "obs:push_node:*"}


async def test_read_push_states_empty_redis_returns_empty_dicts(fake_redis):
    assert await poller.read_push_states() == ({}, {})


async def test_read_push_states_without_redis_is_none(no_redis):
    assert await poller.read_push_states() is None


async def test_read_push_states_redis_error_is_none(monkeypatch):
    async def _broken():
        return BrokenRedis()

    monkeypatch.setattr(poller, "_get_redis", _broken)
    assert await poller.read_push_states() is None


# --------------------------------------------------------------------------- #
# (e) ingest publishes under the right Redis key
# --------------------------------------------------------------------------- #
def _ingest_session(*, gpu: tuple[str, str] | None = None, node: tuple[str, str] | None = None):
    """FakeIngestSession for (name, token) of a GPU host and/or a node host."""
    def row(name, token, source, url):
        return SimpleNamespace(name=name, token_hash=ingest.hash_agent_token(token), enabled=True,
                               source=source, url=url)

    return FakeIngestSession(
        gpu_hosts=[row(*gpu, "agent", f"http://{gpu[0]}:9835")] if gpu else [],
        node_hosts=[row(*node, "linux_agent", f"http://{node[0]}:9100")] if node else [],
    )


async def _push(app, token: str, body: bytes):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            "/api/v1/agents/ingest", content=body,
            headers={"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"},
        )


def _node_push_body(host: str, seq: int = 1, cpu: float = 12.5) -> bytes:
    import gzip

    return gzip.compress(json.dumps({
        "host": host, "agent_version": "2.1.0", "seq": seq,
        "sent_at": "2026-12-08T08:00:00+00:00",
        "samples": [{"seq": seq, "ts": "2026-12-08T08:00:00+00:00", "cpu_pct": cpu, "mem_used_pct": 33.0}],
    }).encode())


async def test_node_push_is_published_under_push_node_key(fake_redis):
    """Old code wrote nodes under obs:push_host:<name>."""
    app = _ingest_app(_ingest_session(node=("node-1", "node-secret")))

    r = await _push(app, "node-secret", _node_push_body("node-1"))

    assert r.status_code == 200, r.text
    assert set(fake_redis.kv) == {"obs:push_node:node-1"}
    stored = json.loads(fake_redis.kv["obs:push_node:node-1"])
    assert stored["name"] == "node-1" and stored["mode"] == "push" and stored["status"] == "ok"
    assert stored["cpu_pct"] == 12.5
    assert fake_redis.ex["obs:push_node:node-1"] == 60


async def test_gpu_push_is_published_under_push_host_key(fake_redis):
    app = _ingest_app(_ingest_session(gpu=("gpu-a", "gpu-secret")))

    r = await _push(app, "gpu-secret", _make_push_body("gpu-a", seq=3, samples=[_make_sample(3, 66.0)]))

    assert r.status_code == 200, r.text
    assert set(fake_redis.kv) == {"obs:push_host:gpu-a"}
    stored = json.loads(fake_redis.kv["obs:push_host:gpu-a"])
    assert stored["name"] == "gpu-a" and stored["mode"] == "push"
    assert stored["gpus"][0]["util_pct"] == 66.0
    assert fake_redis.ex["obs:push_host:gpu-a"] == 60


async def test_gpu_host_and_node_with_the_same_name_do_not_clobber_each_other(fake_redis):
    """A box usually has one GPU host and one node host with the same name.

    Old code stored both under obs:push_host:box1, so whichever pushed last
    overwrote the other (and the other kind's reader got the wrong shape).
    """
    sess = _ingest_session(gpu=("box1", "gpu-token"), node=("box1", "node-token"))
    app = _ingest_app(sess)

    r1 = await _push(app, "gpu-token", _make_push_body("box1", seq=1, samples=[_make_sample(1, 71.0)]))
    # Same seq on purpose: ingest's dedup counter is keyed by kind and host name, so the
    # node agent's first push is not mistaken for a duplicate of the GPU agent's.
    r2 = await _push(app, "node-token", _node_push_body("box1", seq=1, cpu=9.0))

    assert r1.status_code == 200 and r2.status_code == 200
    assert set(fake_redis.kv) == {"obs:push_host:box1", "obs:push_node:box1"}
    assert json.loads(fake_redis.kv["obs:push_host:box1"])["gpus"][0]["util_pct"] == 71.0
    assert json.loads(fake_redis.kv["obs:push_node:box1"])["cpu_pct"] == 9.0


async def test_publish_push_host_kind_selects_prefix_and_defaults_to_host(fake_redis):
    await ingest._publish_push_host("h", {"name": "h"})
    await ingest._publish_push_host("n", {"name": "n"}, kind="node")

    assert set(fake_redis.kv) == {"obs:push_host:h", "obs:push_node:n"}


async def test_publish_push_host_swallows_redis_failures(monkeypatch, no_redis):
    await ingest._publish_push_host("h", {"name": "h"}, kind="node")  # no Redis: no-op

    class _SetBroken(FakeRedis):
        async def set(self, *a, **k):
            raise ConnectionError("down")

    async def _get():
        return _SetBroken()

    monkeypatch.setattr(poller, "_get_redis", _get)
    await ingest._publish_push_host("h", {"name": "h"})  # must not raise


async def test_what_ingest_writes_is_what_read_push_states_reads(fake_redis):
    """Writer (ingest) and reader (poller) must agree on prefixes."""
    sess = _ingest_session(gpu=("gpu-a", "gt"), node=("node-1", "nt"))
    app = _ingest_app(sess)
    await _push(app, "gt", _make_push_body("gpu-a", seq=1))
    await _push(app, "nt", _node_push_body("node-1"))

    hosts, nodes = await poller.read_push_states()

    assert set(hosts) == {"gpu-a"} and set(nodes) == {"node-1"}
    assert hosts["gpu-a"]["mode"] == "push" and nodes["node-1"]["cpu_pct"] == 12.5


# --------------------------------------------------------------------------- #
# (f) api._merge_fresher / _fetched_at (new API)
# --------------------------------------------------------------------------- #
def _by_name(rows: list[dict]) -> dict[str, dict]:
    return {r["name"]: r for r in rows}


def test_merge_fresher_newer_pushed_replaces_local():
    local = [_host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=10)]
    pushed = {"gpu-a": _host_state("gpu-a", "2026-12-08T08:00:05+00:00", util=90)}

    out = obs_api._merge_fresher(local, pushed)

    assert len(out) == 1 and out[0]["gpus"][0]["util_pct"] == 90


def test_merge_fresher_older_or_equal_pushed_is_ignored():
    local = [_host_state("gpu-a", "2026-12-08T08:00:05+00:00", util=10)]

    older = obs_api._merge_fresher(local, {"gpu-a": _host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=90)})
    equal = obs_api._merge_fresher(local, {"gpu-a": _host_state("gpu-a", "2026-12-08T08:00:05+00:00", util=90)})

    assert older[0]["gpus"][0]["util_pct"] == 10
    assert equal[0]["gpus"][0]["util_pct"] == 10  # ties keep the local copy


def test_merge_fresher_unknown_host_is_added_and_known_hosts_kept():
    local = [_host_state("pull-1", "2026-12-08T08:00:00+00:00"), _host_state("gpu-a", "2026-12-08T08:00:00+00:00")]
    pushed = {"gpu-remote": _host_state("gpu-remote", "2026-12-08T07:00:00+00:00", util=77)}

    out = obs_api._merge_fresher(local, pushed)

    assert set(_by_name(out)) == {"pull-1", "gpu-a", "gpu-remote"}
    assert _by_name(out)["gpu-remote"]["gpus"][0]["util_pct"] == 77


def test_merge_fresher_without_pushed_returns_current_unchanged():
    local = [_host_state("gpu-a", "2026-12-08T08:00:00+00:00")]
    assert obs_api._merge_fresher(local, {}) is local


def test_merge_fresher_does_not_mutate_its_inputs():
    local = [_host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=10)]
    pushed = {"gpu-a": _host_state("gpu-a", "2026-12-08T08:00:05+00:00", util=90),
              "gpu-b": _host_state("gpu-b", "2026-12-08T08:00:05+00:00")}
    local_before, pushed_before = json.dumps(local), json.dumps(pushed)

    obs_api._merge_fresher(local, pushed)

    assert json.dumps(local) == local_before and json.dumps(pushed) == pushed_before


@pytest.mark.parametrize("local_ts, pushed_ts, pushed_wins", [
    # "Z" suffix parses (datetime.fromisoformat rejects it before 3.11 without the replace)
    ("2026-12-08T08:00:00+00:00", "2026-12-08T08:00:05Z", True),
    ("2026-12-08T08:00:10Z", "2026-12-08T08:00:05+00:00", False),
    ("2026-12-08T08:00:00Z", "2026-12-08T08:00:05Z", True),
    # naive timestamps are read as UTC and can be compared with aware ones (no TypeError)
    ("2026-12-08T08:00:00", "2026-12-08T08:00:05", True),
    ("2026-12-08T08:00:00", "2026-12-08T08:00:05+00:00", True),
    ("2026-12-08T08:00:10", "2026-12-08T08:00:05Z", False),
    # sub-second precision
    ("2026-12-08T08:00:00.100000+00:00", "2026-12-08T08:00:00.200000+00:00", True),
    # a non-UTC offset is converted, not compared as wall-clock text
    ("2026-12-08T08:00:00+00:00", "2026-12-08T09:00:00+02:00", False),   # 07:00Z < 08:00Z
    ("2026-12-08T08:00:00+00:00", "2026-12-08T11:00:00+02:00", True),    # 09:00Z > 08:00Z
])
def test_merge_fresher_timestamp_formats(local_ts, pushed_ts, pushed_wins):
    local = [_host_state("gpu-a", local_ts, util=10)]
    out = obs_api._merge_fresher(local, {"gpu-a": _host_state("gpu-a", pushed_ts, util=90)})
    assert out[0]["gpus"][0]["util_pct"] == (90 if pushed_wins else 10)


@pytest.mark.parametrize("bad", [None, "", "not-a-date", "2026-13-45T99:99:99", 12345])
def test_merge_fresher_missing_or_garbage_pushed_fetched_at_loses(bad):
    local = [_host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=10)]
    pushed_state = _host_state("gpu-a", None, util=90)
    if bad is not None:
        pushed_state["fetched_at"] = bad

    out = obs_api._merge_fresher(local, {"gpu-a": pushed_state})

    assert out[0]["gpus"][0]["util_pct"] == 10


def test_merge_fresher_local_without_fetched_at_loses_to_any_dated_push():
    local = [_host_state("gpu-a", None, util=10)]
    out = obs_api._merge_fresher(local, {"gpu-a": _host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=90)})
    assert out[0]["gpus"][0]["util_pct"] == 90


def test_merge_fresher_both_undated_keeps_local():
    local = [_host_state("gpu-a", None, util=10)]
    out = obs_api._merge_fresher(local, {"gpu-a": _host_state("gpu-a", None, util=90)})
    assert out[0]["gpus"][0]["util_pct"] == 10


def test_fetched_at_is_always_timezone_aware_and_orders_correctly():
    aware = obs_api._fetched_at({"fetched_at": "2026-12-08T08:00:00Z"})
    naive = obs_api._fetched_at({"fetched_at": "2026-12-08T08:00:00"})
    assert aware.tzinfo is not None and naive.tzinfo is not None
    assert aware == naive
    assert obs_api._fetched_at({}) < aware
    assert obs_api._fetched_at({"fetched_at": "garbage"}) < aware


# --------------------------------------------------------------------------- #
# (g) build_payload on a replica that never received the push
# --------------------------------------------------------------------------- #
async def test_build_payload_shows_gpu_host_pushed_to_another_replica(fake_redis):
    """Old build_payload only knew poller._hosts, so the host was missing here."""
    leader_mod.set_leader_override(True)
    assert poller._hosts == {}  # this replica never saw the push
    _put(fake_redis, poller.PUSH_HOST_KEY_PREFIX, "gpu-remote",
         _host_state("gpu-remote", "2026-12-08T08:00:00+00:00", util=64))

    payload = await obs_api.build_payload({})

    gpus = _by_name(payload["gpus"])
    assert set(gpus) == {"gpu-remote"}
    assert gpus["gpu-remote"]["gpus"][0]["util_pct"] == 64
    assert payload["nodes"] == []


async def test_build_payload_shows_node_pushed_to_another_replica(fake_redis):
    leader_mod.set_leader_override(True)
    _put(fake_redis, poller.PUSH_NODE_KEY_PREFIX, "node-remote",
         {"name": "node-remote", "status": "ok", "mode": "push", "cpu_pct": 41.0,
          "fetched_at": "2026-12-08T08:00:00+00:00"})

    payload = await obs_api.build_payload({})

    assert _by_name(payload["nodes"])["node-remote"]["cpu_pct"] == 41.0
    assert payload["gpus"] == []


async def test_build_payload_prefers_fresher_pushed_state_over_stale_local(fake_redis, monkeypatch):
    leader_mod.set_leader_override(True)
    monkeypatch.setattr(poller, "_hosts", {
        "gpu-a": _host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=10),
        "pull-1": _host_state("pull-1", "2026-12-08T08:00:00+00:00", util=5),
    })
    # The agent re-pushed to another replica after this one last heard from it.
    _put(fake_redis, poller.PUSH_HOST_KEY_PREFIX, "gpu-a", _host_state("gpu-a", "2026-12-08T08:00:07+00:00", util=95))

    payload = await obs_api.build_payload({})

    gpus = _by_name(payload["gpus"])
    assert gpus["gpu-a"]["gpus"][0]["util_pct"] == 95
    assert gpus["pull-1"]["gpus"][0]["util_pct"] == 5  # untouched


async def test_build_payload_keeps_local_state_when_it_is_fresher(fake_redis, monkeypatch):
    leader_mod.set_leader_override(True)
    monkeypatch.setattr(poller, "_hosts", {"gpu-a": _host_state("gpu-a", "2026-12-08T08:00:09+00:00", util=10)})
    _put(fake_redis, poller.PUSH_HOST_KEY_PREFIX, "gpu-a", _host_state("gpu-a", "2026-12-08T08:00:03+00:00", util=95))

    payload = await obs_api.build_payload({})

    assert _by_name(payload["gpus"])["gpu-a"]["gpus"][0]["util_pct"] == 10


async def test_build_payload_follower_overlays_push_on_top_of_leader_targets(fake_redis, monkeypatch):
    """Follower: leader's scraped snapshot is stale for gpu-a; the Redis push is newer."""
    leader_mod.set_leader_override(False)
    fake_redis.kv[poller.TARGETS_KEY] = json.dumps({
        "instance": "gw-leader", "generated_at": "2026-12-08T08:00:00+00:00",
        "servers": [], "nodes": [],
        "gpu_hosts": [_host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=10),
                      _host_state("pull-1", "2026-12-08T08:00:00+00:00", util=5)],
    })
    _put(fake_redis, poller.PUSH_HOST_KEY_PREFIX, "gpu-a", _host_state("gpu-a", "2026-12-08T08:00:08+00:00", util=88))
    _put(fake_redis, poller.PUSH_HOST_KEY_PREFIX, "gpu-new", _host_state("gpu-new", "2026-12-08T08:00:08+00:00", util=33))

    payload = await obs_api.build_payload({})

    gpus = _by_name(payload["gpus"])
    assert set(gpus) == {"gpu-a", "pull-1", "gpu-new"}
    assert gpus["gpu-a"]["gpus"][0]["util_pct"] == 88
    assert gpus["gpu-new"]["gpus"][0]["util_pct"] == 33
    assert gpus["pull-1"]["gpus"][0]["util_pct"] == 5


async def test_build_payload_without_redis_is_just_the_local_view(no_redis, monkeypatch):
    leader_mod.set_leader_override(True)
    monkeypatch.setattr(poller, "_hosts", {"gpu-a": _host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=10)})

    payload = await obs_api.build_payload({})

    assert [h["name"] for h in payload["gpus"]] == ["gpu-a"]
    assert payload["scope"] == "replica"


async def test_build_payload_survives_redis_failure_and_keeps_local_hosts(monkeypatch):
    leader_mod.set_leader_override(True)

    async def _broken():
        return BrokenRedis()

    monkeypatch.setattr(poller, "_get_redis", _broken)
    monkeypatch.setattr(poller, "_hosts", {"gpu-a": _host_state("gpu-a", "2026-12-08T08:00:00+00:00", util=10)})

    payload = await obs_api.build_payload({})

    assert [h["name"] for h in payload["gpus"]] == ["gpu-a"]


async def test_push_to_replica_a_is_visible_in_replica_b_payload_end_to_end(fake_redis, monkeypatch):
    """Replica A ingests GPU + node pushes; replica B (empty local state) serves them."""
    sess = _ingest_session(gpu=("gpu-a", "gt"), node=("node-1", "nt"))
    app = _ingest_app(sess)
    assert (await _push(app, "gt", _make_push_body("gpu-a", seq=1, samples=[_make_sample(1, 47.0)]))).status_code == 200
    assert (await _push(app, "nt", _node_push_body("node-1"))).status_code == 200
    assert "gpu-a" in poller._hosts and "node-1" in poller._nodes  # replica A has it locally

    # Switch to replica B: a follower with no local push state at all.
    monkeypatch.setattr(poller, "_hosts", {})
    monkeypatch.setattr(poller, "_nodes", {})
    leader_mod.set_leader_override(False)

    payload = await obs_api.build_payload({})

    gpus, nodes = _by_name(payload["gpus"]), _by_name(payload["nodes"])
    assert gpus["gpu-a"]["gpus"][0]["util_pct"] == 47.0 and gpus["gpu-a"]["mode"] == "push"
    assert nodes["node-1"]["cpu_pct"] == 12.5 and nodes["node-1"]["mode"] == "push"
