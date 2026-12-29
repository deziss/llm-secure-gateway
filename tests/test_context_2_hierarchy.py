"""Tests for Context 2.0 5-tier inheritance, off-falls-through rule, and R1 diagnostics."""
import hashlib
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel

from llm_gateway.auth.models import Role, User
from llm_gateway.context.settings import (
    _agent_override_cache,
    _key_override_cache,
    _project_override_cache,
    _user_override_cache,
    resolve_context_policy,
)
from llm_gateway.models import APIKey, AgentContextProfile, Owner, OwnerType
from llm_gateway.observability.agents import get_agent_trace_health
from llm_gateway.services.port_access_service import DirectPortTraceStore


class _FakeConfigService:
    def __init__(self, settings: dict):
        self._s = settings

    async def get_setting(self, _session, key, default=None):
        return self._s.get(key, default)


@pytest.fixture
async def db_sess():
    _project_override_cache.clear()
    _key_override_cache.clear()
    _user_override_cache.clear()
    _agent_override_cache.clear()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


async def test_five_tier_inheritance_and_off_falls_through(db_sess: AsyncSession):
    uid = uuid.uuid4()
    key_hash = hashlib.sha256(b"sk-test-ctx2").hexdigest()
    db_sess.add(Owner(id="proj-1", name="P1", type=OwnerType.PROJECT, context_config={"keep_recent_turns": 12, "summary_model": "model-proj", "mode": "off"}))
    db_sess.add(APIKey(key_hash=key_hash, prefix="sk-test", owner_id="proj-1", scopes=["*"], context_config={"target_pct": 40, "summary_model": "model-key", "mode": "off", "isolate_agents": False}))
    db_sess.add(User(id=uid, email="u@t.local", hashed_password="x", role=Role.DEVELOPER, context_config={"compact_trigger_pct": 75, "mode": "off"}))
    db_sess.add(AgentContextProfile(owner_id="proj-1", user_id=str(uid), agent_name="coding-agent", context_config={"mode": "off", "keep_recent_tool_pairs": 16}))
    await db_sess.commit()

    cs = _FakeConfigService({
        "CONTEXT_MEMORY_MODE": "compact",
        "CONTEXT_COMPACT_TRIGGER_PCT": 60,
        "CONTEXT_TARGET_PCT": 50,
        "CONTEXT_KEEP_RECENT_TURNS": 8,
        "CONTEXT_SUMMARY_MODEL": "model-global",
        "CONTEXT_ISOLATE_AGENTS": True,
    })

    out = await resolve_context_policy(
        agent_id="coding-agent",
        user_id=str(uid),
        api_key_hash=key_hash,
        project_id="proj-1",
        config_service=cs,
        session=db_sess,
    )
    eff = out["effective"]
    src = out["sources"]

    # Non-global mode="off" at project, api_key, user, and agent must inherit global="compact".
    assert eff["mode"] == "compact"
    assert src["mode"] == "global"

    # Per-field resolution across all 5 tiers:
    assert eff["keep_recent_tool_pairs"] == 16 and src["keep_recent_tool_pairs"] == "agent"
    assert eff["compact_trigger_pct"] == 75 and src["compact_trigger_pct"] == "user"
    assert eff["target_pct"] == 40 and src["target_pct"] == "api_key"
    assert eff["summary_model"] == "model-key" and src["summary_model"] == "api_key"
    assert eff["keep_recent_turns"] == 12 and src["keep_recent_turns"] == "project"

    # Explicit boolean False must remain a valid override, never inherited.
    assert eff["isolate_agents"] is False and src["isolate_agents"] == "api_key"

    assert out["inheritance"] == {
        "agent": "partial",
        "user": "partial",
        "api_key": "partial",
        "project": "partial",
        "global": "active",
    }


async def test_global_off_disables_context_when_no_active_override(db_sess: AsyncSession):
    db_sess.add(Owner(id="proj-off", name="P", type=OwnerType.PROJECT, context_config={"mode": "off"}))
    await db_sess.commit()
    cs = _FakeConfigService({"CONTEXT_MEMORY_MODE": "off"})
    out = await resolve_context_policy(project_id="proj-off", config_service=cs, session=db_sess)
    assert out["effective"]["mode"] == "off"
    assert out["inheritance"]["global"] == "off"


def test_diagnostics_helpers_return_structured_fields():
    store = DirectPortTraceStore()
    diag = store.get_diagnostics()
    for field in (
        "hosts_total",
        "hosts_reporting",
        "ports_watched",
        "ports_listening",
        "active_socket_peers",
        "routed_connections",
        "direct_candidates",
        "excluded_trusted",
        "excluded_self_egress",
        "excluded_gpu_noise",
        "cooldown_suppressed",
        "unexplained_connections",
        "recorded_traces",
        "redis_replication",
    ):
        assert field in diag

    health = get_agent_trace_health()
    for field in (
        "queue_depth",
        "max_queue",
        "active_runs",
        "steps_dropped",
        "steps_flushed_total",
        "flush_errors",
        "last_flush_at",
        "obs_mode",
    ):
        assert field in health
