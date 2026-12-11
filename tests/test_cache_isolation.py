"""Response cache isolation: answers are scoped to one project, the key covers
every field that changes the answer, tool turns never match by similarity,
and the lookup runs only after the model-permission check."""
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from llm_gateway.services import cache_service as cs

MSGS = [{"role": "user", "content": "What is the capital of France?"}]


def _cfg(exact="true", semantic="false"):
    values = {"ENABLE_EXACT_CACHE": exact, "ENABLE_SEMANTIC_CACHE": semantic,
              "SEMANTIC_CACHE_THRESHOLD": "0.85"}
    cfg = MagicMock()
    cfg.get_setting = AsyncMock(side_effect=lambda _s, k, d=None: values.get(k, d))
    return cfg


def _body(**extra):
    return {"model": "m", "messages": MSGS, "temperature": 0, **extra}


@pytest.fixture(autouse=True)
def _clean_semantic_index():
    cs._semantic_index.clear()
    yield
    cs._semantic_index.clear()


# ── key ──────────────────────────────────────────────────────────────────

def test_key_differs_per_tenant():
    b = _body()
    assert cs.request_cache_key(b, "m", cs.tenant_scope("a")) != cs.request_cache_key(b, "m", cs.tenant_scope("b"))


@pytest.mark.parametrize("field,value", [
    ("tools", [{"type": "function", "function": {"name": "f", "parameters": {}}}]),
    ("tool_choice", "required"),
    ("response_format", {"type": "json_object"}),
    ("top_p", 0.5),
    ("seed", 7),
    ("stop", ["\n"]),
    ("n", 2),
    ("max_completion_tokens", 10),
])
def test_key_covers_answer_changing_fields(field, value):
    t = cs.tenant_scope("a")
    assert cs.request_cache_key(_body(), "m", t) != cs.request_cache_key(_body(**{field: value}), "m", t)


def test_key_ignores_transport_fields():
    t = cs.tenant_scope("a")
    assert cs.request_cache_key(_body(), "m", t) == cs.request_cache_key(
        _body(user="u1", stream=False, metadata={"x": 1}), "m", t)


def test_semantic_eligible_excludes_tool_turns():
    assert cs.semantic_eligible(_body())
    assert not cs.semantic_eligible(_body(tools=[{"type": "function"}]))
    assert not cs.semantic_eligible(_body(response_format={"type": "json_object"}))
    tool_turn = {"messages": MSGS + [
        {"role": "assistant", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "42"},
    ]}
    assert not cs.semantic_eligible(tool_turn)


# ── lookup ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_exact_hit_is_not_served_to_another_project(db_session):
    owner_a, owner_b = f"a-{uuid.uuid4()}", f"b-{uuid.uuid4()}"
    cfg = _cfg()
    first = await cs.lookup(_body(), "m", owner_a, db_session, cfg)
    assert first.active and first.hit is None
    await cs.store_cached(first.key, {"answer": "Paris"}, "m", 1, 1, session=db_session, tenant=first.tenant)

    again = await cs.lookup(_body(), "m", owner_a, db_session, cfg)
    assert again.hit == {"answer": "Paris"} and again.headers["X-Cache"] == "HIT"

    other = await cs.lookup(_body(), "m", owner_b, db_session, cfg)
    assert other.hit is None


@pytest.mark.asyncio
async def test_semantic_hit_is_not_served_to_another_project(db_session):
    cfg = _cfg(exact="false", semantic="true")
    owner_a, owner_b = f"a-{uuid.uuid4()}", f"b-{uuid.uuid4()}"
    first = await cs.lookup(_body(), "m", owner_a, db_session, cfg)
    assert first.prompt
    await cs.store_cached(first.key, {"answer": "Paris"}, "m", 1, 1,
                          session=db_session, prompt=first.prompt, tenant=first.tenant)

    same = await cs.lookup(_body(), "m", owner_a, db_session, cfg)
    assert same.hit == {"answer": "Paris"} and same.headers["X-Cache"] == "SEMANTIC-HIT"
    assert (await cs.lookup(_body(), "m", owner_b, db_session, cfg)).hit is None


@pytest.mark.asyncio
async def test_semantic_skipped_for_tool_requests(db_session):
    cfg = _cfg(exact="false", semantic="true")
    owner = f"a-{uuid.uuid4()}"
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    res = await cs.lookup(_body(tools=tools), "m", owner, db_session, cfg)
    assert res.active and res.prompt is None and res.hit is None


@pytest.mark.asyncio
async def test_lookup_off_or_uncacheable(db_session):
    assert not (await cs.lookup(_body(), "m", "a", db_session, _cfg(exact="false"))).active
    assert not (await cs.lookup(_body(stream=True), "m", "a", db_session, _cfg())).active


# ── ordering in the proxy ────────────────────────────────────────────────

def _request():
    from fastapi import Request
    req = MagicMock(spec=Request)
    req.method = "POST"
    req.url = "http://localhost:8000/v1/chat/completions"
    req.query_params = {}
    req.headers = {"user-agent": "pytest", "authorization": "Bearer sk-test"}
    req.state = MagicMock()
    req.state.user = MagicMock()
    req.state.user.owner_id = "no-access-owner"
    req.state.user.key_hash = "khash"
    req.json = AsyncMock(return_value=_body(model="gpt-4o"))
    return req


def _session():
    from sqlalchemy.ext.asyncio import AsyncSession
    session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.scalars.return_value.first.return_value = None
    result.scalars.return_value.all.return_value = []
    result.scalar_one_or_none.return_value = None
    result.scalar.return_value = None
    session.execute.return_value = result
    return session


@pytest.mark.asyncio
async def test_cache_hit_never_bypasses_model_permission():
    from llm_gateway.routers.proxy import proxy_request

    backend = MagicMock()
    backend.name = "b"
    backend.backend_type.value = "openai"
    backend.base_url = "http://upstream"
    backend.fallback_urls = []
    lookup = AsyncMock(return_value=cs.CacheLookup(key="k", hit={"cached": True}, headers={"X-Cache": "HIT"}))
    denied = AsyncMock(side_effect=HTTPException(status_code=403, detail="model not allowed"))

    with patch("llm_gateway.routers.proxy.apply_rate_limit", AsyncMock()), \
         patch("llm_gateway.services.spend_service.check_budget", AsyncMock()), \
         patch("llm_gateway.routers.proxy.get_target_backend", AsyncMock(return_value=backend)), \
         patch("llm_gateway.routers.proxy.check_owner_permissions", denied), \
         patch.object(cs, "lookup", lookup):
        with pytest.raises(HTTPException) as e:
            await proxy_request("v1/chat/completions", _request(), config_service=_cfg(), session=_session())

    assert e.value.status_code == 403
    denied.assert_awaited()
    lookup.assert_not_called()


# ── scope setting, namespace header, vLLM salt ───────────────────────────

def test_scope_variants():
    assert cs.tenant_scope("p1") == "owner:p1"
    assert cs.tenant_scope("p1", "kh", "key") == "key:kh"
    assert cs.tenant_scope("p1", None, "key") == "owner:p1"  # session without key
    assert cs.tenant_scope("p1", "kh", "shared") == "shared"
    assert cs.tenant_scope("p1", "kh", "project", "user-7") == "owner:p1|ns:user-7"
    assert cs.tenant_scope("p1", None, "shared", "faq") == "shared|ns:faq"


def test_namespace_header_sanitized():
    assert cs.namespace_from({cs.NAMESPACE_HEADER: "tenant-42"}) == "tenant-42"
    assert cs.namespace_from({cs.NAMESPACE_HEADER: "a b"}) is None
    assert cs.namespace_from({cs.NAMESPACE_HEADER: "x" * 129}) is None
    assert cs.namespace_from({}) is None


@pytest.mark.asyncio
async def test_key_scope_and_namespace_partition_lookups(db_session):
    owner = f"p-{uuid.uuid4()}"
    values = {"ENABLE_EXACT_CACHE": "true", "CACHE_SCOPE": "key"}
    cfg = MagicMock()
    cfg.get_setting = AsyncMock(side_effect=lambda _s, k, d=None: values.get(k, d))
    a = await cs.lookup(_body(), "m", owner, db_session, cfg, key_hash="ka")
    await cs.store_cached(a.key, {"answer": 1}, "m", 1, 1, session=db_session, tenant=a.tenant)
    assert (await cs.lookup(_body(), "m", owner, db_session, cfg, key_hash="ka")).hit == {"answer": 1}
    assert (await cs.lookup(_body(), "m", owner, db_session, cfg, key_hash="kb")).hit is None
    ns = await cs.lookup(_body(), "m", owner, db_session, cfg, key_hash="ka", namespace="u1")
    assert ns.hit is None


@pytest.mark.asyncio
async def test_shared_scope_serves_across_projects(db_session):
    values = {"ENABLE_EXACT_CACHE": "true", "CACHE_SCOPE": "shared"}
    cfg = MagicMock()
    cfg.get_setting = AsyncMock(side_effect=lambda _s, k, d=None: values.get(k, d))
    body = _body(messages=[{"role": "user", "content": f"faq {uuid.uuid4()}"}])
    a = await cs.lookup(body, "m", "p1", db_session, cfg)
    await cs.store_cached(a.key, {"answer": "faq"}, "m", 1, 1, session=db_session, tenant=a.tenant)
    assert (await cs.lookup(body, "m", "p2", db_session, cfg)).hit == {"answer": "faq"}


def test_upstream_salt_is_per_partition_and_secret(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET", "s1")
    a, b = cs.upstream_salt("p1", None, "project"), cs.upstream_salt("p2", None, "project")
    assert a and b and a != b and a == cs.upstream_salt("p1", None, "project")
    assert "p1" not in a
    assert cs.upstream_salt("p1", None, "shared") is None
    monkeypatch.setenv("AUTH_SECRET", "s2")
    assert cs.upstream_salt("p1", None, "project") != a


def test_cache_salt_only_reaches_vllm():
    from llm_gateway.proxy_helpers import normalize_backend_payload
    body = {"model": "m", "messages": MSGS, "cache_salt": "abc"}
    assert normalize_backend_payload(body, "vllm")["cache_salt"] == "abc"
    for t in ("openai", "sglang", "anthropic", "ollama"):
        assert "cache_salt" not in normalize_backend_payload(body, t)


# ── purge ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_purge_and_upgrade_purge_once(db_session):
    from sqlmodel import select
    from llm_gateway.models import CachedResponse, SystemSetting

    first = await cs.lookup(_body(), "m", "p1", db_session, _cfg())
    await cs.store_cached(first.key, {"answer": 1}, "m", 1, 1, session=db_session,
                          prompt="hello", tenant=first.tenant)
    assert (await db_session.execute(select(CachedResponse))).scalars().first() is not None

    counts = await cs.purge_if_key_changed(db_session)
    assert counts is not None and counts["db"] >= 1
    assert (await db_session.execute(select(CachedResponse))).scalars().first() is None
    assert not cs._semantic_index
    row = (await db_session.execute(select(SystemSetting).where(
        SystemSetting.key == cs.VERSION_SETTING))).scalars().first()
    assert row.value == cs.KEY_VERSION
    assert await cs.purge_if_key_changed(db_session) is None  # once per key version


@pytest.mark.asyncio
async def test_purge_endpoint_admin(client, admin_token_headers):
    r = await client.post("/admin/cache/purge", headers=admin_token_headers)
    assert r.status_code == 200
    assert set(r.json()["purged"]) == {"memory", "redis", "db"}


@pytest.mark.asyncio
async def test_settings_validate_cache_scope(client, admin_token_headers):
    bad = await client.patch("/admin/settings/CACHE_SCOPE", json={"value": "global"}, headers=admin_token_headers)
    assert bad.status_code == 422
    ok = await client.patch("/admin/settings/CACHE_SCOPE", json={"value": "key"}, headers=admin_token_headers)
    assert ok.status_code == 200
    assert (await client.patch("/admin/settings/VLLM_CACHE_SALT", json={"value": "yes"},
                               headers=admin_token_headers)).status_code == 422
