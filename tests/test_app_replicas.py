"""Multi-replica safety: cache invalidation bus, leader-gated sweeps, atomic key
rotation claims, and the no-Redis topology warning.

Two "replicas" are modelled in-process: two CacheBus instances (distinct
instance ids, separate local cache objects) joined by an in-memory broker that
behaves like a Redis pub/sub channel. The SQLite tests use a real file DB so two
sessions genuinely contend for the write lock.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

from llm_gateway import cache_bus
from llm_gateway.cache import TTLCache
from llm_gateway.models import APIKey, Owner, OwnerType


# ── fakes ─────────────────────────────────────────────────────────────────


class FakeBroker:
    def __init__(self) -> None:
        self.queues: list[asyncio.Queue] = []

    def transport(self) -> "FakeTransport":
        return FakeTransport(self)


class FakeTransport:
    def __init__(self, broker: FakeBroker) -> None:
        self._broker = broker
        self._queue: asyncio.Queue = asyncio.Queue()
        broker.queues.append(self._queue)

    async def publish(self, channel: str, payload: str) -> None:
        assert channel == cache_bus.CHANNEL
        for q in self._broker.queues:
            q.put_nowait(payload)

    async def messages(self):
        yield None  # subscribed
        while True:
            yield await self._queue.get()


async def _until(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


def _replica(name: str, broker: FakeBroker, cache: TTLCache) -> cache_bus.CacheBus:
    bus = cache_bus.CacheBus(instance_id=name)
    bus.register("auth.key", cache)
    bus.transport = broker.transport()
    return bus


# ── cache bus ─────────────────────────────────────────────────────────────


async def test_revoke_on_replica_a_evicts_key_from_replica_b():
    broker = FakeBroker()
    cache_a, cache_b = TTLCache(ttl_seconds=60), TTLCache(ttl_seconds=60)
    replica_a = _replica("replica-a", broker, cache_a)
    replica_b = _replica("replica-b", broker, cache_b)

    sub_b = asyncio.create_task(replica_b.run_subscriber(replica_b.transport))
    try:
        cache_a.set("hash-1", "key-object")
        cache_b.set("hash-1", "key-object")

        # Replica A revokes: local invalidate (call site) plus publish.
        cache_a.invalidate("hash-1")
        replica_a.publish("auth.key", "hash-1")

        await _until(lambda: cache_b.get("hash-1")[0] is False)
        assert cache_b.get("hash-1") == (False, None)
    finally:
        sub_b.cancel()


async def test_publish_is_not_applied_back_to_origin():
    broker = FakeBroker()
    cache_a = TTLCache(ttl_seconds=60)
    replica_a = _replica("replica-a", broker, cache_a)
    sub_a = asyncio.create_task(replica_a.run_subscriber(replica_a.transport))
    try:
        cache_a.set("hash-1", "v")
        replica_a.publish("auth.key", "hash-1")
        await asyncio.sleep(0.05)
        assert cache_a.get("hash-1") == (True, "v")
    finally:
        sub_a.cancel()


async def test_clear_all_message_clears_remote_cache():
    broker = FakeBroker()
    cache_a, cache_b = TTLCache(ttl_seconds=60), TTLCache(ttl_seconds=60)
    replica_a = _replica("replica-a", broker, cache_a)
    replica_b = _replica("replica-b", broker, cache_b)
    sub_b = asyncio.create_task(replica_b.run_subscriber(replica_b.transport))
    try:
        cache_b.set("x", 1)
        cache_b.set("y", 2)
        replica_a.publish("auth.key", None)
        await _until(lambda: cache_b.get("x")[0] is False)
        assert cache_b.get("y")[0] is False
    finally:
        sub_b.cancel()


async def test_real_key_cache_is_evicted_by_bus_message():
    """The module-level auth _key_cache is registered under the name writers publish."""
    import importlib

    # services/__init__ re-exports an AuthService instance under the same name,
    # so fetch the module explicitly.
    auth_mod = importlib.import_module("llm_gateway.services.auth_service")
    key_cache = auth_mod._key_cache

    assert "auth.key" in cache_bus.bus._caches
    broker = FakeBroker()
    replica_b = cache_bus.CacheBus(instance_id="replica-b")
    replica_b.register("auth.key", key_cache)
    sub_b = asyncio.create_task(replica_b.run_subscriber(broker.transport()))
    try:
        key_cache.set("real-hash", "cached-key")
        other = cache_bus.CacheBus(instance_id="replica-a")
        other.transport = broker.transport()
        other.publish("auth.key", "real-hash")
        await _until(lambda: key_cache.get("real-hash")[0] is False)
    finally:
        sub_b.cancel()
        key_cache.clear()


async def test_no_redis_means_no_subscriber_and_no_publish(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert cache_bus.start_subscriber() is None

    bus = cache_bus.CacheBus(instance_id="solo")
    bus.register("auth.key", TTLCache(ttl_seconds=60))
    bus.publish("auth.key", "h")  # transport is None: no-op, no task
    assert bus.transport is None
    assert bus._pending == set()


async def test_malformed_messages_do_not_kill_subscriber(caplog):
    class ScriptedTransport:
        def __init__(self, items):
            self._items = items

        async def publish(self, channel, payload):  # pragma: no cover - unused
            pass

        async def messages(self):
            yield None
            for item in self._items:
                yield item
            await asyncio.Event().wait()  # keep the stream open

    cache = TTLCache(ttl_seconds=60)
    cache.set("good", "v")
    bus = cache_bus.CacheBus(instance_id="replica-b")
    bus.register("auth.key", cache)
    transport = ScriptedTransport([
        "not json at all",
        "[1, 2, 3]",
        json.dumps({"cache": 42, "key": None, "origin": "x"}),
        json.dumps({"cache": "auth.key", "key": 7, "origin": "x"}),
        json.dumps({"cache": "unknown.cache", "key": None, "origin": "x"}),
        json.dumps({"cache": "auth.key", "key": "good", "origin": "replica-a"}),
    ])
    with caplog.at_level(logging.WARNING, logger="llm_gateway.cache_bus"):
        task = asyncio.create_task(bus.run_subscriber(transport))
        try:
            await _until(lambda: cache.get("good")[0] is False)
            assert not task.done()
        finally:
            task.cancel()
    assert any("malformed" in r.getMessage() for r in caplog.records)


async def test_subscriber_reconnects_after_error_and_resyncs(monkeypatch):
    monkeypatch.setattr(cache_bus, "_BACKOFF_MIN_S", 0.01)

    class FlakyTransport:
        def __init__(self):
            self.attempts = 0

        async def publish(self, channel, payload):  # pragma: no cover
            pass

        async def messages(self):
            self.attempts += 1
            if self.attempts == 1:
                yield None
                raise ConnectionError("redis went away")
            yield None  # resubscribed
            await asyncio.Event().wait()

    cache = TTLCache(ttl_seconds=60)
    cache.set("stale", "v")
    bus = cache_bus.CacheBus(instance_id="replica-b")
    bus.register("auth.key", cache)
    transport = FlakyTransport()
    task = asyncio.create_task(bus.run_subscriber(transport))
    try:
        # Reconnect after an error clears local caches: anything published in the gap is lost.
        await _until(lambda: transport.attempts >= 2 and cache.get("stale")[0] is False)
        assert not task.done()
    finally:
        task.cancel()


def test_bus_registers_all_shared_caches():
    import llm_gateway.policy  # noqa: F401
    import llm_gateway.services.config_service  # noqa: F401
    import llm_gateway.services.policy_profiles  # noqa: F401

    assert {"auth.key", "config.settings", "policy.rules", "policy.profile"} <= set(cache_bus.bus._caches)


# ── atomic rotation claim (SQLite file DB, two real sessions) ─────────────


@pytest.fixture
async def sqlite_engine(tmp_path):
    import llm_gateway.models  # noqa: F401  (registers tables)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'replicas.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield engine
    await engine.dispose()


async def _seed_key(engine, *, prefix: str, rotate_interval_days=None,
                    created_days_ago: int = 0) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        s.add(Owner(id="team-a", type=OwnerType.PROJECT, name="Team A"))
        s.add(APIKey(
            key_hash=f"hash-{prefix}", prefix=prefix, owner_id="team-a",
            scopes=["chat"], rate_limit_rpm=60,
            rotate_interval_days=rotate_interval_days,
            created_at=now - timedelta(days=created_days_ago),
        ))
        await s.commit()


async def _rotated_from_count(engine, prefix: str) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as s:
        rows = (await s.execute(select(APIKey).where(APIKey.rotated_from == prefix))).scalars().all()
        return len(rows)


@pytest.fixture
def quiet_webhooks(monkeypatch):
    import llm_gateway.webhooks as webhooks

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(webhooks, "notify_key_rotated", _noop)
    monkeypatch.setattr(webhooks, "notify_key_rotation_due", _noop)


async def test_concurrent_rotations_create_exactly_one_replacement(sqlite_engine, quiet_webhooks):
    from llm_gateway.services.auth_service import AuthService

    prefix = "sk-gateway-race"
    await _seed_key(sqlite_engine, prefix=prefix)
    svc = AuthService()

    async def rotate():
        async with AsyncSession(sqlite_engine, expire_on_commit=False) as s:
            return await svc.rotate_key(s, prefix)

    results = await asyncio.gather(rotate(), rotate(), return_exceptions=True)
    winners = [r for r in results if isinstance(r, tuple)]
    losers = [r for r in results if isinstance(r, Exception)]
    assert len(winners) == 1, results
    assert len(losers) == 1 and isinstance(losers[0], ValueError), results
    assert await _rotated_from_count(sqlite_engine, prefix) == 1


async def test_failed_rotation_rolls_back_claim(sqlite_engine, quiet_webhooks, monkeypatch):
    from llm_gateway.services.auth_service import AuthService

    prefix = "sk-gateway-rollback"
    await _seed_key(sqlite_engine, prefix=prefix)
    svc = AuthService()

    async def boom(self, session, data):
        raise RuntimeError("disk full")

    monkeypatch.setattr(AuthService, "create_api_key", boom)
    async with AsyncSession(sqlite_engine, expire_on_commit=False) as s:
        with pytest.raises(RuntimeError):
            await svc.rotate_key(s, prefix)

    async with AsyncSession(sqlite_engine, expire_on_commit=False) as s:
        old = (await s.execute(select(APIKey).where(APIKey.prefix == prefix))).scalars().one()
        assert old.rotated_at is None, "claim must not survive a failed rotation"

    monkeypatch.undo()
    async with AsyncSession(sqlite_engine, expire_on_commit=False) as s:
        out = await svc.rotate_key(s, prefix)
    assert out is not None
    assert await _rotated_from_count(sqlite_engine, prefix) == 1


async def test_second_sequential_rotation_is_refused(sqlite_engine, quiet_webhooks):
    from llm_gateway.services.auth_service import AuthService

    prefix = "sk-gateway-twice"
    await _seed_key(sqlite_engine, prefix=prefix)
    svc = AuthService()
    async with AsyncSession(sqlite_engine, expire_on_commit=False) as s:
        await svc.rotate_key(s, prefix)
    async with AsyncSession(sqlite_engine, expire_on_commit=False) as s:
        with pytest.raises(ValueError, match="already rotated"):
            await svc.rotate_key(s, prefix)
    assert await _rotated_from_count(sqlite_engine, prefix) == 1


async def test_concurrent_rotation_sweeps_notify_once(sqlite_engine, monkeypatch):
    from llm_gateway.services import rotation_service
    import llm_gateway.webhooks as webhooks

    notified: list[str] = []

    async def record(prefix, owner_id, interval):
        notified.append(prefix)

    monkeypatch.setattr(webhooks, "notify_key_rotation_due", record)
    monkeypatch.setattr(rotation_service, "notify_key_rotation_due", record)
    await _seed_key(sqlite_engine, prefix="sk-gateway-due", rotate_interval_days=1,
                    created_days_ago=3)

    async def sweep():
        async with AsyncSession(sqlite_engine, expire_on_commit=False) as s:
            return await rotation_service.run_rotation_sweep(s)

    await asyncio.gather(sweep(), sweep())
    assert notified == ["sk-gateway-due"]


# ── leader gating ─────────────────────────────────────────────────────────


async def test_retention_tick_skips_cleanup_on_follower(monkeypatch):
    from llm_gateway.observability import leader
    from llm_gateway.services import retention_service

    calls: list[int] = []

    async def fake_cleanup(*args, **kwargs):
        calls.append(1)
        return {}

    async def follower():
        return False

    monkeypatch.setattr(retention_service, "run_retention_cleanup", fake_cleanup)
    monkeypatch.setattr(leader, "try_acquire_leader", follower)

    assert await retention_service.retention_tick() is False
    assert calls == []


async def test_retention_tick_runs_cleanup_on_leader(monkeypatch):
    from llm_gateway.observability import leader
    from llm_gateway.services import retention_service

    calls: list[int] = []

    async def fake_cleanup(*args, **kwargs):
        calls.append(1)
        return {}

    async def leader_now():
        return True

    monkeypatch.setattr(retention_service, "run_retention_cleanup", fake_cleanup)
    monkeypatch.setattr(leader, "try_acquire_leader", leader_now)

    assert await retention_service.retention_tick() is True
    assert calls == [1]


async def test_rotation_loop_stays_alive_on_follower(monkeypatch):
    from llm_gateway.services import rotation_service

    sweeps: list[int] = []
    sleeps: list[float] = []

    async def follower():
        return False

    async def fake_sweep(session):
        sweeps.append(1)
        return 0

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:  # 30s startup, one follower tick, then stop
            raise asyncio.CancelledError()

    monkeypatch.setattr(rotation_service, "_is_sweep_leader", follower)
    monkeypatch.setattr(rotation_service, "run_rotation_sweep", fake_sweep)
    monkeypatch.setattr(rotation_service.asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await rotation_service.rotation_loop()
    assert sweeps == []
    assert len(sleeps) == 3  # the loop kept iterating after the follower tick


# ── replica topology warning ──────────────────────────────────────────────


def test_replica_warning_when_multi_replica_without_redis(monkeypatch, caplog):
    from llm_gateway import main

    monkeypatch.setenv("GATEWAY_REPLICAS", "3")
    monkeypatch.delenv("REDIS_URL", raising=False)
    with caplog.at_level(logging.WARNING):
        msg = main.check_replica_topology()
    assert msg is not None
    assert "PER REPLICA" in msg and "REDIS_URL" in msg
    assert any(r.levelno == logging.WARNING and "GATEWAY_REPLICAS=3" in r.getMessage()
               for r in caplog.records)


@pytest.mark.parametrize("replicas, redis_url", [
    ("1", ""),           # single replica: nothing to warn about
    ("3", "redis://x"),  # shared state configured
    ("", ""),            # unset defaults to one replica
])
def test_no_replica_warning_in_safe_configurations(monkeypatch, replicas, redis_url):
    from llm_gateway import main

    monkeypatch.setenv("GATEWAY_REPLICAS", replicas)
    monkeypatch.setenv("REDIS_URL", redis_url)
    assert main.check_replica_topology() is None


def test_invalid_replica_count_falls_back_to_one(monkeypatch):
    from llm_gateway import main

    monkeypatch.setenv("GATEWAY_REPLICAS", "many")
    assert main.gateway_replica_count() == 1
