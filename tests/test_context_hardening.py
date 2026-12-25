"""Enterprise hardening tests for Redis Context Manager (RCM) & streaming tool guard."""
from __future__ import annotations

import json
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from llm_gateway import config
from llm_gateway.context import compactor, manager, store as store_mod
from llm_gateway.context.metrics import snapshot as metrics_snapshot, reset_for_tests as reset_ctx_metrics
from llm_gateway.context.store import (
    _RELEASE_LOCK_LUA,
    ContextStore,
    check_redis_policy,
    close_redis_client,
    delete_tenant,
)
from llm_gateway.auth.models import Role
from llm_gateway.models import ContextBlob, ContextEvent, ContextSession
from llm_gateway.routers import context as context_router
from llm_gateway.services import tool_name_guard


class HardeningFakeRedis:
    """Async FakeRedis supporting Lua release-lock, HINCRBY, RPUSH/LPOP, scan_iter, and CONFIG GET."""

    def __init__(self, *, policy: str = "noeviction", config_error: Exception | None = None) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.policy = policy
        self.config_error = config_error
        self.closed = False

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        n = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                n += 1
            if k in self.hashes:
                del self.hashes[k]
                n += 1
            if k in self.lists:
                del self.lists[k]
                n += 1
        return n

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hset(self, key: str, mapping: dict[str, str]) -> int:
        self.hashes.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})
        return len(mapping)

    async def hincrby(self, key: str, field: str, amount: int) -> int:
        h = self.hashes.setdefault(key, {})
        val = int(h.get(field, "0")) + int(amount)
        h[field] = str(val)
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    async def rpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    async def lpop(self, key: str) -> str | None:
        items = self.lists.get(key)
        if not items:
            return None
        return items.pop(0)

    async def eval(self, script: str, numkeys: int, *args: str) -> int:
        if script == _RELEASE_LOCK_LUA:
            key, token = args[0], args[1]
            if self.kv.get(key) == token:
                del self.kv[key]
                return 1
            return 0
        raise NotImplementedError("unexpected script")

    async def scan_iter(self, match: str = "*"):
        import fnmatch

        all_keys = set(self.kv) | set(self.hashes) | set(self.lists)
        for k in sorted(all_keys):
            if fnmatch.fnmatch(k, match):
                yield k

    async def config_get(self, name: str) -> dict[str, str]:
        if self.config_error is not None:
            raise self.config_error
        return {name: self.policy}

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        tables = [ContextSession.__table__, ContextBlob.__table__, ContextEvent.__table__]
        await conn.run_sync(lambda c: SQLModel.metadata.create_all(c, tables=tables))
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


@pytest.mark.asyncio
async def test_atomic_lua_release_lock_prevents_clobbering_other_holder():
    r = HardeningFakeRedis()
    st = ContextStore(redis_client=r)
    tok_a = await st.acquire_compaction_lock("own", "s1", ttl_s=30)
    assert tok_a is not None
    # Wrong token must NOT delete the lock
    await st.release_compaction_lock("own", "s1", "tok-wrong")
    assert await st.acquire_compaction_lock("own", "s1", ttl_s=30) is None
    # Matching token releases cleanly
    await st.release_compaction_lock("own", "s1", tok_a)
    tok_c = await st.acquire_compaction_lock("own", "s1", ttl_s=30)
    assert tok_c is not None


@pytest.mark.asyncio
async def test_blob_encryption_at_rest_and_legacy_plaintext_fallback(db_session):
    r = HardeningFakeRedis()
    st = ContextStore(redis_client=r)
    secret_text = "top-secret-tool-output-12345"

    await st.put_blob(
        owner_id="owner-enc",
        session_id="sess-enc",
        ref_id="ref-enc-1",
        content=secret_text,
        kind="tool_result",
        tool_name="read_file",
        tool_call_id="call_1",
        token_estimate=10,
        summary_stub="read output",
        db=db_session,
    )

    # Raw Postgres bytes must be encrypted with enc1: prefix
    row = await db_session.get(ContextBlob, "ref-enc-1")
    assert row is not None
    assert row.content_compressed.startswith(b"enc1:")
    assert secret_text.encode() not in row.content_compressed

    # Raw Redis value must be encrypted envelope
    redis_vals = list(r.kv.values())
    assert len(redis_vals) == 1
    assert redis_vals[0].startswith("enc:v1:")
    assert secret_text not in redis_vals[0]

    # Reading back from Redis or DB decrypts properly
    got_redis = await st.get_blob("owner-enc", "ref-enc-1", db=db_session)
    assert got_redis is not None and got_redis["content"] == secret_text

    r.kv.clear()
    got_db = await st.get_blob("owner-enc", "ref-enc-1", db=db_session)
    assert got_db is not None and got_db["content"] == secret_text

    # Legacy unencrypted zlib blob in Postgres must still decode cleanly
    legacy_text = "legacy-plain-zlib-payload"
    db_session.add(
        ContextBlob(
            ref_id="ref-legacy-1",
            owner_id="owner-enc",
            session_id="sess-enc",
            kind="tool_result",
            content_type="text/plain",
            byte_size=len(legacy_text),
            token_estimate=5,
            summary_stub="legacy",
            content_compressed=zlib.compress(legacy_text.encode("utf-8")),
        )
    )
    await db_session.commit()
    got_legacy = await st.get_blob("owner-enc", "ref-legacy-1", db=db_session)
    assert got_legacy is not None and got_legacy["content"] == legacy_text


@pytest.mark.asyncio
async def test_prefix_len_persists_and_tokens_saved_increments_atomically(db_session):
    r = HardeningFakeRedis()
    st = ContextStore(redis_client=r)

    await st.upsert_session_state(
        "own-p",
        "s-p",
        model="qwen3.8-flash-next",
        max_context_tokens=262144,
        current_tokens=10000,
        prefix_len=14,
        tokens_saved_delta=500,
        db=db_session,
    )
    st_loaded = await st.get_session_state("own-p", "s-p", db=db_session)
    assert st_loaded["prefix_len"] == 14
    assert st_loaded["tokens_saved_total"] == 500

    # Atomic increment via dedicated method
    total = await st.increment_tokens_saved("own-p", "s-p", 250, db=db_session)
    assert total == 750

    # Confirm DB value matches after clearing Redis
    r.hashes.clear()
    st_db = await st.get_session_state("own-p", "s-p", db=db_session)
    assert st_db["prefix_len"] == 14
    assert st_db["tokens_saved_total"] == 750


@pytest.mark.asyncio
async def test_quotas_and_gdpr_delete_tenant(db_session, monkeypatch):
    r = HardeningFakeRedis()
    st = ContextStore(redis_client=r)
    monkeypatch.setenv("CONTEXT_REDIS_URL", "redis://fake")
    monkeypatch.setattr(store_mod, "_redis_client", r)
    monkeypatch.setattr(store_mod, "_redis_url_used", "redis://fake")
    monkeypatch.setattr(store_mod, "_redis_disabled_until", 0.0)

    await st.upsert_session_state(
        "tenant-a",
        "s1",
        model="m",
        max_context_tokens=1000,
        current_tokens=100,
        db=db_session,
    )
    await st.put_blob(
        owner_id="tenant-a",
        session_id="s1",
        ref_id="ref-a1",
        content="alpha",
        kind="tool_result",
        tool_name="t",
        tool_call_id="c1",
        token_estimate=2,
        summary_stub="a",
        db=db_session,
    )
    await st.upsert_session_state(
        "tenant-b",
        "s2",
        model="m",
        max_context_tokens=1000,
        current_tokens=100,
        db=db_session,
    )

    assert await st.check_session_quota("tenant-a", db=db_session, max_sessions=1) is False
    assert await st.check_session_quota("tenant-a", db=db_session, max_sessions=2) is True
    assert await st.check_blob_quota("tenant-a", "s1", db=db_session, max_blobs=1) is False
    assert await st.check_blob_quota("tenant-a", "s1", db=db_session, max_blobs=2) is True

    # Module-level wrapper deletes tenant-a completely without touching tenant-b
    deleted = await delete_tenant("tenant-a", db=db_session)
    assert deleted["sessions_deleted"] == 1
    assert deleted["blobs_deleted"] == 1
    assert deleted["redis_deleted"] >= 1

    assert await db_session.get(ContextBlob, "ref-a1") is None
    assert (await st.get_session_state("tenant-b", "s2", db=db_session))["current_tokens"] == 100


@pytest.mark.asyncio
async def test_check_redis_policy_and_close(monkeypatch):
    r_warn = HardeningFakeRedis(policy="allkeys-lru")
    assert await check_redis_policy(redis_client=r_warn) == "allkeys-lru"

    r_ok = HardeningFakeRedis(policy="noeviction")
    assert await check_redis_policy(redis_client=r_ok) == "noeviction"

    r_err = HardeningFakeRedis(config_error=PermissionError("CONFIG disabled"))
    assert await check_redis_policy(redis_client=r_err) is None

    monkeypatch.setattr(store_mod, "_redis_client", r_ok)
    monkeypatch.setattr(store_mod, "_redis_url_used", "redis://fake")
    await close_redis_client()
    assert r_ok.closed is True


@pytest.mark.asyncio
async def test_compaction_redis_queue_retry_and_dlq(monkeypatch):
    r = HardeningFakeRedis()
    monkeypatch.setattr(store_mod, "_get_redis_client", lambda *a, **kw: r)

    job = {"owner_id": "own", "session_id": "s1", "attempt": 1}
    assert await compactor._push_redis_job(job) is True
    raw = await r.lpop(compactor.COMPACT_QUEUE_KEY)
    popped = json.loads(raw) if raw else None
    assert popped is not None and popped["session_id"] == "s1"

    # Retry until DLQ
    await compactor._handle_job_failure({"session_id": "s1", "attempt": 1}, RuntimeError("boom"))
    retry_1 = json.loads(r.lists[compactor.COMPACT_QUEUE_KEY][0])
    assert retry_1["attempt"] == 2
    assert not r.lists.get(compactor.COMPACT_DLQ_KEY)

    await compactor._handle_job_failure(
        {"session_id": "s1", "attempt": compactor._MAX_COMPACT_ATTEMPTS},
        RuntimeError("boom-final"),
    )
    dlq_item = json.loads(r.lists[compactor.COMPACT_DLQ_KEY][0])
    assert dlq_item["error"] == "boom-final"
    assert "failed_at" in dlq_item


@pytest.mark.asyncio
async def test_build_llm_summarize_fn_returns_none_when_unset(monkeypatch):
    monkeypatch.setattr(config, "CONTEXT_SUMMARY_MODEL", "")
    fn = compactor.build_llm_summarize_fn()
    assert callable(fn)
    assert await fn("transcript text", None) is None


def test_max_tokens_reservation_and_cache_usage_tracking():
    reset_ctx_metrics()
    assert manager._requested_output_tokens({"max_tokens": 8192}) == 8192
    assert manager._requested_output_tokens({"max_completion_tokens": 16384, "max_tokens": 4096}) == 16384
    assert manager._requested_output_tokens({"max_tokens": True}) == 0
    assert manager._effective_context_limit(100000, 20000) == 80000
    # Capped so available budget never collapses below half the window
    assert manager._effective_context_limit(100000, 90000) == 50000

    # OpenAI + Anthropic + partial/None usage dicts
    manager.record_upstream_cache_usage(None)
    manager.record_upstream_cache_usage({"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 800}})
    manager.record_upstream_cache_usage({"input_tokens": 200, "cache_read_input_tokens": 200})
    snap = metrics_snapshot()
    # OpenAI: 800/1000 = 0.8; Anthropic: 200/(200+200) = 0.5 -> average = 0.65
    assert snap["avg_prefix_cache_hit_ratio"] == pytest.approx(0.65, rel=1e-3)


def test_stream_tool_name_guard_immediate_text_and_split_alias():
    body = {
        "tools": [
            {"type": "function", "function": {"name": "read_file", "parameters": {}}},
        ]
    }
    guard = tool_name_guard.StreamToolNameGuard(body, model="qwen3.8-flash-next")

    # Normal text delta emits immediately
    text_ev = 'data: {"choices":[{"index":0,"delta":{"content":"hello"}}]}\n\n'.encode()
    out_text = guard.feed(text_ev)
    assert out_text == [text_ev]

    # Split tool call name buffered until arguments begin
    tc_part1 = 'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"read"}}]}}]}\n\n'.encode()
    tc_part2 = 'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"name":"File"}}]}}]}\n\n'.encode()
    tc_args = 'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\\"p\\":1}"}}]}}]}\n\n'.encode()

    assert guard.feed(tc_part1) == []
    assert guard.feed(tc_part2) == []
    flushed = b"".join(guard.feed(tc_args)).decode()
    assert '"read_file"' in flushed
    assert guard.report.aliased == [("readFile", "read_file")]

    done = guard.feed(b"data: [DONE]\n\n")
    assert b"".join(done) == b"data: [DONE]\n\n"
    assert guard.flush() == []


@pytest.mark.asyncio
async def test_admin_context_rbac_owner_scoping_and_gdpr_endpoint(monkeypatch):
    manager_user = SimpleNamespace(id="u-mgr", role=Role.MANAGER, is_superuser=False, username="mgr")
    admin_user = SimpleNamespace(id="u-adm", role=Role.ADMIN, is_superuser=True, username="adm")

    fake_session = MagicMock()
    exec_allowed = MagicMock()
    exec_allowed.scalars.return_value.first.return_value = SimpleNamespace(id="owner-allowed", user_id="u-mgr")
    exec_denied = MagicMock()
    exec_denied.scalars.return_value.first.return_value = SimpleNamespace(id="owner-other", user_id="u-someone-else")
    fake_session.execute = AsyncMock(side_effect=[exec_allowed, exec_denied])

    # Manager allowed for owner-allowed, denied for owner-other
    await context_router._ensure_owner_access(fake_session, manager_user, "owner-allowed")
    with pytest.raises(HTTPException) as exc_info:
        await context_router._ensure_owner_access(fake_session, manager_user, "owner-other")
    assert exc_info.value.status_code == 403

    # Admin allowed for any owner
    await context_router._ensure_owner_access(fake_session, admin_user, "owner-other")

    # GDPR delete endpoint calls delete_tenant and emits audit
    monkeypatch.setattr(
        store_mod,
        "delete_tenant",
        AsyncMock(return_value={"redis_deleted": 2, "db_deleted": 3, "events_deleted": 1, "blobs_deleted": 1, "sessions_deleted": 1}),
    )
    res = await context_router.delete_context_tenant("owner-other", session=fake_session, user=admin_user)
    assert res["owner_id"] == "owner-other"
    assert res["deleted"]["db_deleted"] == 3
