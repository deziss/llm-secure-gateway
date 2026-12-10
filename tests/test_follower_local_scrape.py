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


def _as_follower(monkeypatch, shared: bool):
    async def follower(*a, **k):
        return False

    async def snapshot_shared():
        return shared

    monkeypatch.setattr(leader, "try_acquire_leader", follower)
    monkeypatch.setattr(poller, "_leader_snapshot_shared", snapshot_shared)


async def test_follower_without_shared_snapshot_scrapes_locally(monkeypatch, counted_config):
    _as_follower(monkeypatch, shared=False)
    await poller.poll_once(5.0)
    assert counted_config == [1]


async def test_follower_with_shared_snapshot_skips_scrape(monkeypatch, counted_config):
    _as_follower(monkeypatch, shared=True)
    await poller.poll_once(5.0)
    assert counted_config == []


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


async def test_leader_snapshot_shared_false_without_redis(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(poller, "_redis", None)
    assert await poller._leader_snapshot_shared() is False
