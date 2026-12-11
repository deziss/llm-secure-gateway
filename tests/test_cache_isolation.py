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
