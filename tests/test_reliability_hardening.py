"""Background supervision, ingest claims, key expiry and admin password handling."""
import asyncio
import gc
import importlib
import importlib.util
import json
import pathlib
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from llm_gateway import background
from llm_gateway.auth.models import Role, User
from llm_gateway.auth.passwords import password_helper
from llm_gateway.background import TaskSupervisor, drain, spawn
from llm_gateway.models import APIKey, SystemSetting
from llm_gateway.observability import ingest
from llm_gateway.observability.collect import poller
from llm_gateway.services import dataplane_sync

# The package re-exports an `auth_service` instance that hides the module.
auth_mod = importlib.import_module("llm_gateway.services.auth_service")

pytestmark = pytest.mark.asyncio

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- #
# spawn / drain
# --------------------------------------------------------------------------- #
async def test_spawned_task_survives_garbage_collection():
    done = []

    async def work():
        await asyncio.sleep(0.01)
        done.append(True)

    spawn(work())
    gc.collect()
    await drain(1.0)
    assert done == [True]


async def test_spawn_logs_failures(caplog):
    async def boom():
        raise ValueError("smtp down")

    spawn(boom(), name="email:test")
    await drain(1.0)
    await asyncio.sleep(0)
    assert "email:test" in caplog.text and "smtp down" in caplog.text


async def test_drain_cancels_work_past_the_timeout():
    task = spawn(asyncio.sleep(60))
    await drain(0.01)
    assert task.cancelled()


async def test_spawn_without_a_running_loop_is_a_noop():
    async def work():
        raise AssertionError("must not run")

    assert await asyncio.to_thread(lambda: spawn(work())) is None


# --------------------------------------------------------------------------- #
# TaskSupervisor
# --------------------------------------------------------------------------- #
async def test_supervisor_restarts_a_crashed_loop_and_reports_it():
    sup = TaskSupervisor(backoff_min=0.05)
    runs = []
    recovered = asyncio.Event()

    async def loop():
        runs.append(1)
        if len(runs) == 1:
            raise RuntimeError("crash")
        recovered.set()
        await asyncio.Event().wait()

    sup.start("demo", loop)
    await asyncio.sleep(0.01)
    assert sup.failing() == ["demo"]
    await asyncio.wait_for(recovered.wait(), 1.0)
    assert sup.failing() == []
    await sup.stop()


async def test_supervisor_does_not_restart_a_loop_that_returns():
    sup = TaskSupervisor(backoff_min=0.0)
    runs = []

    async def loop():
        runs.append(1)

    sup.start("once", loop)
    await asyncio.sleep(0.02)
    assert runs == [1] and sup.failing() == []
    await sup.stop()


async def test_supervisor_stop_waits_for_loops_to_unwind():
    sup = TaskSupervisor()
    events = []

    async def loop():
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.02)
            events.append("rows handed back")

    sup.start("writer", loop)
    await asyncio.sleep(0)
    await sup.stop()
    assert events == ["rows handed back"]


async def test_ready_probe_reports_a_restarting_loop_without_failing(client, monkeypatch):
    from llm_gateway import database

    class _Session:
        async def __aenter__(self):
            return AsyncMock()

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(database, "_async_session", _Session)
    monkeypatch.setattr(background.supervisor, "_failing", {"poller"})
    resp = await client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json()["checks"]["background_loops"] == {"status": "restarting", "loops": "poller"}


async def test_health_answers_promptly_when_the_database_hangs(client, monkeypatch):
    from llm_gateway import database, main

    class _HungSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, *_args):
            await asyncio.Event().wait()

    monkeypatch.setattr(database, "_async_session", _HungSession)
    monkeypatch.setattr(main, "_HEALTH_CHECK_TIMEOUT_S", 0.05)
    resp = await asyncio.wait_for(client.get("/health"), 2.0)
    assert resp.status_code == 200 and resp.json()["database"] == "down"


# --------------------------------------------------------------------------- #
# Ingest claims
# --------------------------------------------------------------------------- #
class ScriptRedis:
    """Runs the two ack scripts against a dict."""

    def __init__(self):
        self.kv = {}

    async def eval(self, script, _numkeys, key, *args):
        await asyncio.sleep(0)
        if script == ingest._CLAIM_LUA:
            cur = self.kv.get(key)
            if cur is not None and int(args[0]) <= int(cur):
                return cur
            self.kv[key] = str(args[0])
            return None
        if self.kv.get(key) == str(args[0]):
            del self.kv[key]
            return 1
        return 0


@pytest.fixture
def ack_redis(monkeypatch):
    holder = {"client": ScriptRedis()}

    async def _get():
        return holder["client"]

    monkeypatch.setattr(poller, "_get_redis", _get)
    ingest.reset_ingest_state()
    yield holder
    ingest.reset_ingest_state()


async def test_claim_is_shared_across_replicas_and_restarts(ack_redis):
    assert await ingest._claim_seq("gpu:a", 10) is None
    ingest.reset_ingest_state()  # another replica, or this one after a restart
    assert await ingest._claim_seq("gpu:a", 10) == 10
    assert await ingest._claim_seq("gpu:a", 9) == 10
    assert await ingest._claim_seq("gpu:a", 11) is None


async def test_concurrent_deliveries_are_claimed_once(ack_redis):
    results = await asyncio.gather(*(ingest._claim_seq("gpu:a", 5) for _ in range(5)))
    assert results.count(None) == 1


@pytest.mark.parametrize("redis_up", [True, False])
async def test_failed_batch_is_released_for_retry(ack_redis, redis_up):
    if not redis_up:
        ack_redis["client"] = None
    assert await ingest._claim_seq("gpu:a", 5) is None
    await ingest._release_seq("gpu:a", 5)
    assert await ingest._claim_seq("gpu:a", 5) is None


async def test_claim_falls_back_to_local_state_when_redis_fails(ack_redis):
    ack_redis["client"] = AsyncMock(eval=AsyncMock(side_effect=ConnectionError("down")))
    assert await ingest._claim_seq("gpu:a", 5) is None
    assert await ingest._claim_seq("gpu:a", 5) == 5


# --------------------------------------------------------------------------- #
# API key expiry
# --------------------------------------------------------------------------- #
@pytest.fixture
def notices(monkeypatch):
    from llm_gateway import webhooks

    monkeypatch.delenv("REDIS_URL", raising=False)
    auth_mod._key_cache.clear()
    auth_mod._notice_cache.clear()
    sent = {"expired": AsyncMock(), "expiring": AsyncMock()}
    monkeypatch.setattr(webhooks, "notify_key_expired", sent["expired"])
    monkeypatch.setattr(webhooks, "notify_key_expiring", sent["expiring"])
    yield sent
    auth_mod._key_cache.clear()
    auth_mod._notice_cache.clear()


async def _store_key(session, raw, expires_at):
    service = auth_mod.AuthService()
    key = APIKey(key_hash=service._hash_key(raw), prefix=raw[:15], owner_id="o", scopes=["llm:chat"],
                 expires_at=expires_at)
    session.add(key)
    await session.commit()
    return service, key


async def test_cached_key_is_refused_once_it_expires(db_session, notices):
    service, key = await _store_key(db_session, "sk-gateway-cached", _now() + timedelta(days=30))
    assert await service.validate_key(db_session, "sk-gateway-cached") is key
    key.expires_at = _now() - timedelta(seconds=1)  # time passes while the key is cached
    assert await service.validate_key(db_session, "sk-gateway-cached") is None
    await drain(1.0)
    notices["expired"].assert_awaited_once()


@pytest.mark.parametrize("kind,delta", [("expiring", timedelta(days=3)), ("expired", timedelta(days=-1))])
async def test_expiry_webhook_is_sent_once_per_day(db_session, notices, kind, delta):
    service, key = await _store_key(db_session, "sk-gateway-notice", _now() + delta)
    for _ in range(3):
        auth_mod._key_cache.clear()
        result = await service.validate_key(db_session, "sk-gateway-notice")
        assert (result is key) is (kind == "expiring")
    await drain(1.0)
    notices[kind].assert_awaited_once()


async def test_expiry_webhook_is_claimed_across_replicas(monkeypatch):
    client = AsyncMock()
    client.set = AsyncMock(side_effect=[True, None])
    monkeypatch.setattr(dataplane_sync, "get_redis_client", AsyncMock(return_value=client))
    send = AsyncMock()
    await auth_mod._send_notice("expired:h", send)
    await auth_mod._send_notice("expired:h", send)
    send.assert_awaited_once()


# --------------------------------------------------------------------------- #
# Admin password
# --------------------------------------------------------------------------- #
class _SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_exc):
        return False


async def _admin(session, password):
    user = User(email="root@test.local", hashed_password=password_helper.hash(password),
                role=Role.ADMIN, is_superuser=True)
    session.add(user)
    await session.commit()
    return user


def _matches(password, user):
    return password_helper.verify_and_update(password, user.hashed_password)[0]


async def test_startup_keeps_a_password_changed_in_the_ui(db_session, monkeypatch):
    from llm_gateway.main import create_default_admin

    user = await _admin(db_session, "changed-in-ui")
    monkeypatch.setenv("DEFAULT_ADMIN_EMAIL", user.email)
    monkeypatch.setenv("DEFAULT_ADMIN_PASSWORD", "old-env-password")
    monkeypatch.setattr("llm_gateway.database.engine", db_session.bind)
    await create_default_admin()
    await db_session.refresh(user)
    assert _matches("changed-in-ui", user)
    assert not _matches("old-env-password", user)


async def test_reset_script_sets_password_and_revokes_sessions(db_session, monkeypatch):
    spec = importlib.util.spec_from_file_location("reset_admin", ROOT / "scripts" / "reset_admin_password.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr("llm_gateway.database.get_session_context", lambda: _SessionContext(db_session))

    user = await _admin(db_session, "before")
    assert await script.reset_password(user.email, "after") is True
    assert _matches("after", user)
    row = (await db_session.execute(
        select(SystemSetting).where(SystemSetting.key == "USER_SESSION_REVOKED_AT_JSON"))).scalar_one()
    assert str(user.id) in json.loads(row.value)
    assert await script.reset_password("nobody@test.local", "x") is False
