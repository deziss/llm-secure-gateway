"""2.2.1: a follower replica with no shared leader snapshot scrapes for itself.

Without Redis (docker-compose.prod.yml runs 2 replicas, Redis is opt-in) the
PG-lock leader scraped everything and the other replica served empty
Infrastructure pages, so the UI flipped between full and empty as the load
balancer alternated.
"""
import pytest

from llm_gateway.observability import leader
from llm_gateway.observability.collect import poller


@pytest.fixture
def counted_config(monkeypatch):
    calls: list[int] = []

    async def fake_read_config():
        calls.append(1)
        return [], [], {}, []

    monkeypatch.setattr(poller, "_read_config", fake_read_config)
    return calls


SHARED = {
    "instance": "leader-1",
    "generated_at": "2026-12-10T08:00:00+00:00",
    "servers": [{"name": "srv-a", "status": "ok", "fetched_at": "2026-12-10T08:00:00+00:00"}],
    "gpu_hosts": [{"name": "h1", "status": "ok", "gpus": [], "fetched_at": "2026-12-10T08:00:00+00:00"}],
    "nodes": [],
}


def _as_follower(monkeypatch, shared: bool):
    async def follower(*a, **k):
        return False

    async def read_shared():
        return SHARED if shared else None

    monkeypatch.setattr(leader, "try_acquire_leader", follower)
    monkeypatch.setattr(leader, "is_leader", lambda: False)
    monkeypatch.setattr(poller, "read_cluster_targets", read_shared)
    monkeypatch.setattr(poller, "_shared", None)


async def test_follower_without_shared_snapshot_scrapes_locally(monkeypatch, counted_config):
    _as_follower(monkeypatch, shared=False)
    await poller.poll_once(5.0)
    assert counted_config == [1]


async def test_follower_with_shared_snapshot_skips_scrape(monkeypatch):
    _as_follower(monkeypatch, shared=True)
    fetches: list[str] = []
    host = {"name": "h1", "source": "agent", "url": "http://h1:9835", "enabled": True, "mode": "pull"}

    async def fake_read_config():
        return [], [host], {}, []

    async def fake_fetch(client, h, token):
        fetches.append(h["name"])
        return {"name": "h1", "status": "ok", "gpus": []}

    monkeypatch.setattr(poller, "_read_config", fake_read_config)
    monkeypatch.setattr(poller, "_fetch_host", fake_fetch)
    await poller.poll_once(5.0)
    assert fetches == []


async def test_follower_get_snapshot_serves_leader_scrape(monkeypatch, counted_config):
    """Routing, history and gauges read get_snapshot(): on a follower it is the leader's view."""
    _as_follower(monkeypatch, shared=True)
    monkeypatch.setattr(poller, "_servers", {})
    monkeypatch.setattr(poller, "_hosts", {})
    await poller.poll_once(5.0)
    snap = poller.get_snapshot()
    assert [s["name"] for s in snap["servers"]] == ["srv-a"]
    assert [h["name"] for h in snap["gpu_hosts"]] == ["h1"]


async def test_leader_ignores_stale_shared_snapshot(monkeypatch):
    monkeypatch.setattr(poller, "_shared", SHARED)
    monkeypatch.setattr(poller, "_shared_at", poller._clock())
    monkeypatch.setattr(poller, "_servers", {})
    monkeypatch.setattr(leader, "is_leader", lambda: True)
    assert poller.get_snapshot()["servers"] == []


async def test_follower_local_scrape_does_not_record_hardware(monkeypatch):
    _as_follower(monkeypatch, shared=False)
    host = {"name": "h1", "source": "agent", "url": "http://h1:9835", "enabled": True, "mode": "pull"}

    async def fake_read_config():
        return [], [host], {}, []

    async def fake_fetch(client, h, token):
        return {"name": "h1", "status": "ok", "gpus": [{"index": 0, "util_pct": 5}]}

    recorded: list[str] = []

    class _HW:
        def record_gpu_sample(self, name, gpus):
            recorded.append(name)

        def record_node_sample(self, name, data):
            recorded.append(name)

    from llm_gateway.observability import store

    monkeypatch.setattr(poller, "_read_config", fake_read_config)
    monkeypatch.setattr(poller, "_fetch_host", fake_fetch)
    monkeypatch.setattr(store, "get_hardware_stats", lambda: _HW())
    monkeypatch.setattr(poller, "_hosts", {})
    await poller.poll_once(5.0, kinds=frozenset({"gpu"}))
    assert "h1" in poller._hosts
    assert recorded == []


def test_merge_traces_dedupes_and_sorts():
    from llm_gateway.observability.traces import merge_traces

    a = [{"request_id": "1", "timestamp": "2026-12-10T08:00:01"}, {"request_id": "2", "timestamp": "2026-12-10T08:00:03"}]
    b = [{"request_id": "2", "timestamp": "2026-12-10T08:00:03"}, {"request_id": "3", "timestamp": "2026-12-10T08:00:02"}]
    out = merge_traces([a, b], limit=10)
    assert [t["request_id"] for t in out] == ["2", "3", "1"]
    assert len(merge_traces([a, b], limit=2)) == 2


async def test_traces_shared_across_replicas(monkeypatch):
    import json

    from tests.test_push_multireplica import FakeRedis
    from llm_gateway.observability.traces import RequestTrace, TraceRingBuffer
    from llm_gateway.observability import traces as traces_mod
    from llm_gateway.observability import api as obs_api

    r = FakeRedis()

    async def _expire(key, ttl):
        return True

    r.expire = _expire

    async def _get():
        return r

    buf = TraceRingBuffer(capacity=10)
    buf.record(RequestTrace(request_id="mine", timestamp="2026-12-10T08:00:01", model="m"))
    monkeypatch.setattr(poller, "_get_redis", _get)
    monkeypatch.setattr(poller, "_instance", lambda: "rep-1")
    monkeypatch.setattr(poller, "_traces_published_version", -1)
    monkeypatch.setattr(traces_mod, "_global_trace_buffer", buf)
    monkeypatch.setattr(obs_api, "get_trace_buffer", lambda: buf)

    await poller.publish_traces()
    assert json.loads(r.kv["obs:traces:rep-1"])[0]["request_id"] == "mine"

    r.kv["obs:traces:rep-2"] = json.dumps([{"request_id": "theirs", "timestamp": "2026-12-10T08:00:05", "model": "m"}])
    out = await obs_api.list_recent_traces(limit=10, user=None)
    assert [t["request_id"] for t in out] == ["theirs", "mine"]
