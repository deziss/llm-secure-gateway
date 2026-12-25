"""Tests for the Redis Context Manager (RCM): isolation, APC safety, clearing, compaction, retrieval, and persistence."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from llm_gateway.context import (
    ContextConfig,
    ContextStore,
    build_epoch_prompt,
    classify_relation,
    clear_stale_tool_results,
    compact_messages,
    compute_prefix_hashes,
    extract_identifiers,
    format_retrieved_block,
    metrics_snapshot,
    prepare_context,
    rank_memories,
    resolve_session_id,
    stable_prefix_hash,
    tenant_hash,
)
from llm_gateway.context.metrics import reset_for_tests as reset_ctx_metrics
from llm_gateway.models import ContextBlob, ContextEvent, ContextSession


# --------------------------------------------------------------------------- #
# Minimal fake async Redis (supports Lua CAS semantics & failure injection)
# --------------------------------------------------------------------------- #
class FakeRedis:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.streams: dict[str, list[dict[str, str]]] = {}

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("redis down")

    async def hgetall(self, key: str) -> dict[str, str]:
        self._check()
        return dict(self.hashes.get(key, {}))

    async def hget(self, key: str, field: str) -> str | None:
        self._check()
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key: str, mapping: dict[str, str]) -> int:
        self._check()
        self.hashes.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})
        return len(mapping)

    async def expire(self, key: str, ttl: int) -> bool:
        self._check()
        return True

    async def get(self, key: str) -> str | None:
        self._check()
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        self._check()
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def delete(self, *keys: str) -> int:
        self._check()
        n = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                n += 1
            if k in self.hashes:
                del self.hashes[k]
                n += 1
            if k in self.streams:
                del self.streams[k]
                n += 1
        return n

    async def xadd(self, key: str, fields: dict[str, str], maxlen: int | None = None, approximate: bool = True) -> str:
        self._check()
        s = self.streams.setdefault(key, [])
        s.append(dict(fields))
        return f"{len(s)}-0"

    async def eval(self, script: str, numkeys: int, *args: str) -> int:
        self._check()
        sess_key, epoch_key = args[0], args[1]
        expected_v, new_epoch, new_v, new_tok, new_cnt, now_s, _ttl, summary_json = args[2:10]
        cur = self.hashes.get(sess_key, {}).get("memory_version")
        if cur is None or int(cur) == int(expected_v):
            self.hashes.setdefault(sess_key, {}).update({
                "epoch": new_epoch,
                "memory_version": new_v,
                "current_tokens": new_tok,
                "compaction_count": new_cnt,
                "last_compaction_at": now_s,
                "updated_at": now_s,
            })
            self.kv[epoch_key] = summary_json
            return 1
        return 0


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        tables = [ContextSession.__table__, ContextBlob.__table__, ContextEvent.__table__]
        await conn.run_sync(lambda sync_conn: SQLModel.metadata.create_all(sync_conn, tables=tables))
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        yield session
    await engine.dispose()


class _DummyReq:
    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.headers = headers or {}


# --------------------------------------------------------------------------- #
# Session identity, prefix hashes & fork detection
# --------------------------------------------------------------------------- #
def test_session_id_and_tenant_isolation():
    assert tenant_hash("owner-a") != tenant_hash("owner-b")
    sid = resolve_session_id(
        {"x-llm-gateway-session-id": "copilot-1"},
        {"messages": [{"role": "user", "content": "hi"}]},
        owner_id="owner-a",
    )
    assert sid == "copilot-1"

    auto_a = resolve_session_id(
        {},
        {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}]},
        owner_id="owner-a",
        model="qwen",
    )
    auto_b = resolve_session_id(
        {},
        {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}]},
        owner_id="owner-b",
        model="qwen",
    )
    assert auto_a and auto_a.startswith("auto:")
    assert auto_a != auto_b


def test_agent_and_subagent_context_isolation():
    body = {"messages": [{"role": "user", "content": "implement feature"}]}
    parent_sid = resolve_session_id(
        {"x-llm-gateway-session-id": "s-42", "x-llm-gateway-agent": "claude-code"},
        body,
        owner_id="owner-a",
    )
    sub1_sid = resolve_session_id(
        {
            "x-llm-gateway-session-id": "s-42",
            "x-llm-gateway-parent-agent": "claude-code",
            "x-llm-gateway-agent": "research",
            "x-llm-gateway-run-id": "run-1",
        },
        body,
        owner_id="owner-a",
    )
    sub2_sid = resolve_session_id(
        {
            "x-llm-gateway-session-id": "s-42",
            "x-llm-gateway-parent-agent": "claude-code",
            "x-llm-gateway-agent": "research",
            "x-llm-gateway-run-id": "run-2",
        },
        body,
        owner_id="owner-a",
    )
    # Parent and every subagent run get strictly separate session keys.
    assert parent_sid == "s-42::a:claude-code"
    assert sub1_sid == "s-42::p:claude-code::a:research::r:run-1"
    assert sub2_sid == "s-42::p:claude-code::a:research::r:run-2"
    assert len({parent_sid, sub1_sid, sub2_sid}) == 3

    # Opt-out returns bare session id.
    bare = resolve_session_id(
        {"x-llm-gateway-session-id": "s-42", "x-llm-gateway-agent": "claude-code"},
        body,
        owner_id="owner-a",
        isolate_agents=False,
    )
    assert bare == "s-42"


def test_prefix_relation_append_retry_fork():
    msgs = [
        {"role": "system", "content": "You are a coding assistant."},
        {"role": "user", "content": "Fix bug"},
        {"role": "assistant", "content": "Checking..."},
    ]
    h1 = compute_prefix_hashes(msgs, model="qwen", owner_id="t1")
    assert classify_relation(None, 0, h1).kind == "new"
    assert classify_relation(h1[-1], len(h1), h1).kind == "retry"

    msgs_append = msgs + [{"role": "user", "content": "Run tests"}]
    h2 = compute_prefix_hashes(msgs_append, model="qwen", owner_id="t1")
    assert classify_relation(h1[-1], len(h1), h2).kind == "append"

    msgs_fork = [msgs[0], {"role": "user", "content": "Completely different"}]
    h3 = compute_prefix_hashes(msgs_fork, model="qwen", owner_id="t1")
    assert classify_relation(h1[-1], len(h1), h3).kind == "fork"


# --------------------------------------------------------------------------- #
# Tier 1: Reversible tool-result clearing (OpenAI + Anthropic)
# --------------------------------------------------------------------------- #
def test_clear_stale_tool_results_openai_preserves_pairs_and_is_idempotent():
    big_log = "INFO running src/app/service.py line ok\n" * 150
    messages = [
        {"role": "system", "content": "System instructions."},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": big_log},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "function": {"name": "run_tests", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "all tests passed"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c3", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c3", "content": big_log},
    ]
    res = clear_stale_tool_results(
        messages,
        owner_id="t1",
        session_id="s1",
        min_bytes=1024,
        keep_recent_pairs=1,
        preserve_recent_errors=False,
    )
    assert res.cleared_count == 1
    assert res.tokens_saved > 0
    assert res.messages[0] == messages[0]  # immutable system prefix
    assert res.messages[2]["role"] == "tool" and res.messages[2]["tool_call_id"] == "c1"
    assert res.messages[2]["content"].startswith("[archived ref=ctx_")
    assert res.messages[6]["content"] == big_log  # newest kept verbatim
    assert res.blobs[0].tool_name == "read_file"
    assert res.blobs[0].content == big_log

    # Re-running is idempotent: stub is never double-archived.
    res2 = clear_stale_tool_results(
        res.messages,
        owner_id="t1",
        session_id="s1",
        min_bytes=1024,
        keep_recent_pairs=1,
        preserve_recent_errors=False,
    )
    assert res2.cleared_count == 0


def test_clear_stale_tool_results_anthropic_preserves_wrapper():
    big_out = "x" * 3000
    messages = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_1", "name": "grep", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": big_out}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_2", "name": "read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_2", "content": "recent"}]},
    ]
    res = clear_stale_tool_results(
        messages,
        owner_id="t1",
        session_id="s2",
        min_bytes=512,
        keep_recent_pairs=1,
        preserve_recent_errors=False,
    )
    assert res.cleared_count == 1
    block = res.messages[1]["content"][0]
    assert block["type"] == "tool_result" and block["tool_use_id"] == "tu_1"
    assert block["content"].startswith("[archived ref=ctx_")
    assert res.messages[3]["content"][0]["content"] == "recent"


# --------------------------------------------------------------------------- #
# Tier 2: Compaction, APC stability & Lua CAS race protection
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_compaction_fallback_and_apc_safe_prefix():
    sys_msg = {"role": "system", "content": "Immutable system prompt with tools."}
    middle = [
        {"role": "user", "content": f"Turn {i}: update src/module_{i}.py " + ("detail " * 80)}
        for i in range(6)
    ]
    tail = [
        {"role": "user", "content": "Final question"},
    ]
    messages = [sys_msg, *middle, *tail]

    async def broken_llm(_transcript: str, _prev: dict | None):
        raise RuntimeError("helper model down")

    res = await compact_messages(
        messages,
        current_epoch=0,
        keep_recent_turns=2,
        ref_ids=["ctx_demo1"],
        summarize_fn=broken_llm,
    )
    assert not res.preserved_previous
    assert res.epoch == 1
    assert res.used_llm is False
    assert res.tokens_after < res.tokens_before
    # System prefix stays byte-identical at index 0.
    assert res.messages[0] == sys_msg
    assert "ctx_demo1" in res.messages[1]["content"]

    p1 = stable_prefix_hash(messages, tools=[{"name": "t"}], model="qwen", owner_id="t1")
    p2 = stable_prefix_hash(res.messages, tools=[{"name": "t"}], model="qwen", owner_id="t1")
    assert p1 == p2


@pytest.mark.asyncio
async def test_store_lua_cas_and_tenant_isolated_blobs(db_session: AsyncSession):
    redis = FakeRedis()
    store = ContextStore(redis_client=redis, ttl_days=7)

    await store.upsert_session_state(
        "owner-a", "sess-1", model="qwen", current_tokens=50000, db=db_session
    )
    ok = await store.promote_epoch_cas(
        "owner-a", "sess-1", expected_version=1, new_epoch=1, new_tokens=15000,
        summary={"objective": "ep1"}, db=db_session,
    )
    assert ok is True

    # Stale worker with expected_version=1 MUST fail CAS.
    stale = await store.promote_epoch_cas(
        "owner-a", "sess-1", expected_version=1, new_epoch=2, new_tokens=10000,
        summary={"objective": "stale"}, db=db_session,
    )
    assert stale is False
    state = await store.get_session_state("owner-a", "sess-1", db=db_session)
    assert state is not None and state["epoch"] == 1 and state["memory_version"] == 2

    # Tenant isolation on identical session_id and blob ref_id.
    assert await store.get_session_state("owner-b", "sess-1", db=db_session) is None
    await store.put_blob(
        "owner-a", "sess-1", ref_id="ctx_secret1", content="secret output",
        summary_stub="[archived]", db=db_session,
    )
    assert (await store.get_blob("owner-a", "ctx_secret1", db=db_session))["content"] == "secret output"
    assert await store.get_blob("owner-b", "ctx_secret1", db=db_session) is None

    # Redis outage falls back to Postgres cleanly.
    redis.fail = True
    assert (await store.get_blob("owner-a", "ctx_secret1", db=db_session))["content"] == "secret output"


# --------------------------------------------------------------------------- #
# Tier 3: Hybrid retrieval & provenance tags
# --------------------------------------------------------------------------- #
def test_hybrid_retrieval_exact_identifier_and_filters():
    assert "shared-lib.git" in extract_identifiers("Update shared-lib.git URL in src/ci/build.yaml")
    candidates = [
        {
            "ref_id": "ctx_1",
            "kind": "tool_output",
            "tool_name": "read_file",
            "content": "Unrelated CSS styling tweaks for sidebar header.",
            "meta": {"repo": "app", "branch": "main", "paths": ["ui/style.css"]},
            "created_at": "2026-12-19T10:00:00",
        },
        {
            "ref_id": "ctx_2",
            "kind": "tool_output",
            "tool_name": "bash",
            "content": "origin https://git.example/shared-lib.git (fetch)",
            "meta": {"repo": "app", "branch": "main", "repo_rev": "abc123", "paths": ["config/repos.yaml"]},
            "created_at": "2026-12-19T09:50:00",
        },
    ]
    ranked = rank_memories("Update shared-lib.git in config/repos.yaml", candidates, top_k=2)
    assert ranked[0].ref_id == "ctx_2"
    rendered = format_retrieved_block(ranked)
    assert "ref=ctx_2" in rendered and "repo_rev=abc123" in rendered

    filtered = rank_memories("shared-lib.git", candidates, filters={"repo": "other"})
    assert filtered == []


# --------------------------------------------------------------------------- #
# End-to-end prepare_context + Redis down fail-open + retention
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_prepare_context_modes_and_redis_fail_open(db_session: AsyncSession):
    reset_ctx_metrics()
    redis = FakeRedis()
    store = ContextStore(redis_client=redis)
    big = "log line with src/api/handler.py ok\n" * 160
    body = {
        "model": "qwen",
        "messages": [
            {"role": "system", "content": "Immutable system prompt."},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "function": {"name": "bash", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": big},
            {"role": "user", "content": "Check src/api/handler.py and summarize."},
        ],
    }
    req = _DummyReq({"x-llm-gateway-session-id": "s-e2e"})

    # Mode off: zero mutation.
    p_off = await prepare_context(
        request=req, body=body, model="qwen", backend=None, session=db_session,
        owner_id="owner-1", cfg=ContextConfig(mode="off"), store=store, max_context_override=4000,
    )
    assert p_off.body is body and p_off.action == "none"

    # Mode observe: headers + session persisted, messages untouched.
    p_obs = await prepare_context(
        request=req, body=body, model="qwen", backend=None, session=db_session,
        owner_id="owner-1", cfg=ContextConfig(mode="observe"), store=store, max_context_override=4000,
    )
    assert not p_obs.mutated and p_obs.headers["X-Gateway-Context-Session"] == "s-e2e"

    # Mode clear_tools: archives tool blob and reduces tokens.
    p_clr = await prepare_context(
        request=req, body=body, model="qwen", backend=None, session=db_session,
        owner_id="owner-1",
        cfg=ContextConfig(mode="clear_tools", blob_min_bytes=512, keep_recent_tool_pairs=0),
        store=store, max_context_override=4000,
    )
    assert p_clr.mutated and p_clr.action == "clear_tools"
    assert p_clr.tokens_after < p_clr.tokens_before
    assert p_clr.body["messages"][0] == body["messages"][0]

    # Mode hybrid: tail-appends retrieved memories right before final user message.
    p_hyb = await prepare_context(
        request=req, body=p_clr.body, model="qwen", backend=None, session=db_session,
        owner_id="owner-1",
        cfg=ContextConfig(mode="hybrid", blob_min_bytes=512, keep_recent_tool_pairs=0, compact_trigger_pct=95),
        store=store, max_context_override=10000,
    )
    # System prompt still byte-identical at index 0.
    assert p_hyb.body["messages"][0] == body["messages"][0]
    assert metrics_snapshot()["requests_observed"] >= 3

    # Redis outage must fail open cleanly.
    bad_store = ContextStore(redis_client=FakeRedis(fail=True))
    p_down = await prepare_context(
        request=req, body=body, model="qwen", backend=None, session=db_session,
        owner_id="owner-1", cfg=ContextConfig(mode="clear_tools", keep_recent_tool_pairs=0),
        store=bad_store, max_context_override=4000,
    )
    assert p_down.body is not None and p_down.headers.get("X-Gateway-Context-Mode") == "clear_tools"
    assert await db_session.get(ContextBlob, (await store.list_blobs("owner-1", "s-e2e", db=db_session))[0]["ref_id"]) is not None


@pytest.mark.asyncio
async def test_compact_mode_preserves_prefix_below_bg_summary_pct(db_session: AsyncSession):
    """Below bg_summary_pct, compact mode must not rewrite tool results so vLLM APC stays warm."""
    store = ContextStore()
    req = _DummyReq({"x-llm-gateway-session-id": "s-apc"})
    big = "file contents line\n" * 200
    body = {
        "model": "qwen3-coder-next",
        "messages": [
            {"role": "system", "content": "System prompt."},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": big},
            {"role": "user", "content": "Edit AnswerPanel.tsx"},
        ],
    }
    plan = await prepare_context(
        request=req,
        body=body,
        model="qwen3-coder-next",
        backend=None,
        session=db_session,
        owner_id="owner-apc",
        cfg=ContextConfig(mode="compact", blob_min_bytes=256, keep_recent_tool_pairs=0, bg_summary_pct=55, compact_trigger_pct=65),
        store=store,
        max_context_override=262000,
    )
    assert not plan.mutated
    assert plan.body is body
    assert plan.action == "observe"
