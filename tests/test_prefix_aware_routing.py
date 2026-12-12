"""prefix_aware routing: keys, rendezvous spread, load guard, learning, Redis degrade."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from llm_gateway.models import BackendType, LLMBackend
from llm_gateway.observability.collect.requests import get_live_stats
from llm_gateway.proxy_helpers import (
    _backend_latency,
    _model_quarantines,
    get_circuit_breaker,
    get_target_backend,
)
from llm_gateway.routing import decision
from llm_gateway.routing.affinity_store import AffinityStore, set_affinity_store
from llm_gateway.routing.prefix_aware import (
    AffinityRequest,
    build_keys,
    rendezvous_rank,
    select_prefix_aware,
    session_from_headers,
)
from llm_gateway.services import ConfigService

MODEL = "qwen"


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    _backend_latency.clear()
    _model_quarantines.clear()
    get_circuit_breaker()._circuits.clear()
    store = get_live_stats()
    if isinstance(getattr(store, "_keys", None), dict):
        store._keys.clear()
    set_affinity_store(AffinityStore())
    decision.reset_affinity_stats()
    decision.begin()
    snap = {"servers": [], "gpu_hosts": []}
    monkeypatch.setattr("llm_gateway.observability.collect.poller.get_snapshot", lambda: snap)
    yield snap
    set_affinity_store(None)
    get_circuit_breaker()._circuits.clear()
    _model_quarantines.clear()


def _b(name, weight=100, btype=BackendType.VLLM):
    return LLMBackend(name=name, base_url=f"http://{name}:8000", backend_type=btype,
                      models=[MODEL], weight=weight)


def _ns(name, weight=100):
    return SimpleNamespace(name=name, weight=weight, base_url=f"http://{name}:8000",
                           fallback_urls=None, backend_type="vllm", gpu_host=None, gpu_indices=None)


def _svc(backends, strategy="prefix_aware", extra=None):
    service = MagicMock(spec=ConfigService)
    service.list_backends = AsyncMock(return_value=backends)
    settings = {"ENABLE_EXPERIMENTAL_ROUTING": "false", "ROUTING_STRATEGY": strategy, **(extra or {})}

    async def get_setting(_s, key, default=""):
        return settings.get(key, default)

    service.get_setting = AsyncMock(side_effect=get_setting)
    return service, AsyncMock()


def _conv(turns):
    msgs = [{"role": "system", "content": "You are a coding agent."}]
    for i in range(turns):
        msgs.append({"role": "user", "content": f"question {i}"})
        if i < turns - 1:
            msgs.append({"role": "assistant", "content": f"answer {i}"})
    return {"model": MODEL, "messages": msgs}


# --- keys --------------------------------------------------------------------
def test_keys_are_stable_and_ignore_cache_control():
    body = _conv(3)
    k1 = build_keys(MODEL, body)
    k2 = build_keys(MODEL, _conv(3))
    assert k1 == k2
    marked = _conv(3)
    marked["messages"][1] = {"role": "user", "content": [
        {"type": "text", "text": "question 0", "cache_control": {"type": "ephemeral"}}]}
    plain = _conv(3)
    plain["messages"][1] = {"role": "user", "content": [{"type": "text", "text": "question 0"}]}
    assert build_keys(MODEL, marked) == build_keys(MODEL, plain)
    # Checkpoints: 5 non-system messages -> 1, 2, 4 and n-2=3, n-1=4, n=5.
    assert sorted(k1.checkpoints) == [1, 2, 3, 4, 5]


def test_next_turn_contains_previous_turn_key():
    t1, t2, t3 = (build_keys(MODEL, _conv(n)) for n in (1, 2, 3))
    assert t1.checkpoints[1] in t2.lookup_order()
    assert t2.checkpoints[3] == t3.checkpoints[3]   # n-2 of turn 3 == full turn 2
    assert t1.h1 == t2.h1 == t3.h1


def test_images_hashed_and_system_and_tools_in_root():
    a = {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]}
    b = {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}}]}]}
    assert build_keys(MODEL, a).h1 != build_keys(MODEL, b).h1
    assert build_keys(MODEL, {**a, "tools": [{"name": "x"}]}).h0 != build_keys(MODEL, a).h0
    sys_a = {"messages": [{"role": "system", "content": "A"}, {"role": "user", "content": "q"}]}
    sys_b = {"messages": [{"role": "system", "content": "B"}, {"role": "user", "content": "q"}]}
    assert build_keys(MODEL, sys_a).h0 != build_keys(MODEL, sys_b).h0


def test_salt_partitions_keys_only_when_given():
    body = _conv(2)
    off = build_keys(MODEL, body, salt=None)
    assert off == build_keys(MODEL, body, salt="")
    t1 = build_keys(MODEL, body, salt="tenant-a")
    t2 = build_keys(MODEL, body, salt="tenant-b")
    assert len({off.h1, t1.h1, t2.h1}) == 3


def test_session_header_order():
    assert session_from_headers({"x-llm-gateway-session-id": " s1 ", "x-llm-gateway-run-id": "r"}) == "s1"
    assert session_from_headers({"x-llm-gateway-run-id": "r9"}) == "r9"
    assert session_from_headers({}) is None
    k = build_keys(MODEL, _conv(2), session_id="s1")
    assert k.lookup_order()[0] == k.session


# --- rendezvous ----------------------------------------------------------------
def test_rendezvous_spread_follows_weights():
    bs = [_ns("a", 100), _ns("b", 100), _ns("c", 200)]
    counts = {"a": 0, "b": 0, "c": 0}
    n = 8000
    for i in range(n):
        counts[rendezvous_rank(bs, f"key-{i}")[0].name] += 1
    assert abs(counts["a"] / n - 0.25) < 0.03
    assert abs(counts["b"] / n - 0.25) < 0.03
    assert abs(counts["c"] / n - 0.50) < 0.03


def test_removing_a_backend_remaps_about_one_nth():
    bs = [_ns(x) for x in "abcd"]
    n = 4000
    before = {i: rendezvous_rank(bs, f"k{i}")[0].name for i in range(n)}
    after = {i: rendezvous_rank(bs[:3], f"k{i}")[0].name for i in range(n)}
    moved = [i for i in range(n) if before[i] != after[i]]
    assert all(before[i] == "d" for i in moved)        # only the removed backend's keys move
    assert abs(len(moved) / n - 0.25) < 0.03


# --- selection -------------------------------------------------------------------
def _snap(**servers):
    return {"servers": [{"name": k, "status": "ok", **v} for k, v in servers.items()], "gpu_hosts": []}


def test_spill_on_kv_and_queue():
    a, b, c = _ns("a"), _ns("b"), _ns("c")
    keys = build_keys(MODEL, _conv(1))
    ranked = rendezvous_rank([a, b, c], keys.h1)
    first, second = ranked[0].name, ranked[1].name

    snap = _snap(**{first: {"kv_cache_pct": 95.0, "waiting": 0}})
    ch = select_prefix_aware([a, b, c], MODEL, keys, snap, lambda _: 0, lambda p: p[0])
    assert (ch.backend.name, ch.result, ch.spilled_from) == (second, "spill", first)
    assert ch.reason == "spill_kv"

    snap = _snap(**{first: {"waiting": 5}})
    ch = select_prefix_aware([a, b, c], MODEL, keys, snap, lambda _: 0, lambda p: p[0])
    assert ch.backend.name == second and ch.reason == "spill_queue"

    # Below the queue cap (max(2, 2*min)) the conversation stays put.
    snap = _snap(**{first: {"waiting": 2}})
    ch = select_prefix_aware([a, b, c], MODEL, keys, snap, lambda _: 0, lambda p: p[0])
    assert ch.backend.name == first and ch.result == "hash"


def test_spill_falls_through_to_gpu_aware_when_second_also_busy():
    a, b, c = _ns("a"), _ns("b"), _ns("c")
    keys = build_keys(MODEL, _conv(1))
    ranked = rendezvous_rank([a, b, c], keys.h1)
    snap = _snap(**{ranked[0].name: {"kv_cache_pct": 99.0}, ranked[1].name: {"kv_cache_pct": 97.0}})
    seen = {}

    def gpu(pool):
        seen["pool"] = [x.name for x in pool]
        return ranked[2]

    ch = select_prefix_aware([a, b, c], MODEL, keys, snap, lambda _: 0, gpu)
    assert ch.backend is ranked[2] and ch.reason == "spill_kv_gpu_aware"
    assert ranked[0].name not in seen["pool"]


def test_no_prefix_cache_falls_back_to_gpu_aware():
    a, b = _ns("a"), _ns("b")
    snap = _snap(a={"deploy_prefix_caching": False}, b={"deploy_prefix_caching": False})
    ch = select_prefix_aware([a, b], MODEL, build_keys(MODEL, _conv(1)), snap, lambda _: 0, lambda p: p[1])
    assert ch.result == "fallback" and ch.backend is b


# --- get_target_backend integration ----------------------------------------------
async def _route(service, session, body, affinity=None):
    decision.begin()
    return await get_target_backend(MODEL, service, session, body=body, messages=body["messages"],
                                    affinity=affinity)


@pytest.mark.asyncio
async def test_five_turn_conversation_sticks_to_one_backend():
    bs = [_b("vllm-a"), _b("vllm-b")]
    service, session = _svc(bs)
    chosen = []
    for turn in range(1, 6):
        backend = await _route(service, session, _conv(turn))
        chosen.append(backend.name)
        assert decision.learn(backend.name)
    assert len(set(chosen)) == 1
    assert decision.current().reason == "learned"
    assert decision.header_value(admin_ui=False) is None      # API-key callers: no oracle
    assert decision.header_value(admin_ui=True) == f"prefix_aware:learned; backend={chosen[0]}"
    stats = decision.affinity_stats()[chosen[0]]
    assert stats["affinity_requests"] == 5 and stats["affinity_hits"] == 4


@pytest.mark.asyncio
async def test_learned_backend_overrides_hash():
    bs = [_b("vllm-a"), _b("vllm-b")]
    service, session = _svc(bs)
    body = _conv(2)
    first = await _route(service, session, body)
    other = next(b for b in bs if b.name != first.name)
    from llm_gateway.routing.affinity_store import get_affinity_store
    get_affinity_store().record(build_keys(MODEL, _conv(1)).lookup_order(), other.name)
    assert (await _route(service, session, body)).name == other.name


@pytest.mark.asyncio
async def test_fallback_target_is_learned_not_primary():
    bs = [_b("vllm-a"), _b("vllm-b")]
    service, session = _svc(bs)
    primary = await _route(service, session, _conv(1))
    other = next(b for b in bs if b.name != primary.name)
    decision.learn(other.name)                      # a fallback-chain target answered
    assert (await _route(service, session, _conv(2))).name == other.name


@pytest.mark.asyncio
async def test_open_breaker_and_quarantine_skip_affinity_target():
    bs = [_b("vllm-a"), _b("vllm-b")]
    service, session = _svc(bs)
    first = await _route(service, session, _conv(1))
    other = next(b for b in bs if b.name != first.name)
    br = get_circuit_breaker()
    br._circuits[first.base_url] = {"failures": 9, "state": "open", "last_failure": time.time()}
    assert (await _route(service, session, _conv(1))).name == other.name
    assert br._circuits[first.base_url]["state"] == "open"    # peek did not claim a probe

    br._circuits.clear()
    from llm_gateway.proxy_helpers import quarantine_model
    quarantine_model(first.name, MODEL, 60)
    assert (await _route(service, session, _conv(1))).name == other.name


@pytest.mark.asyncio
async def test_session_header_beats_prefix_keys():
    bs = [_b("vllm-a"), _b("vllm-b")]
    service, session = _svc(bs)
    aff = AffinityRequest(session_id="run-42")
    first = await _route(service, session, _conv(1), aff)
    other = next(b for b in bs if b.name != first.name)
    from llm_gateway.routing.affinity_store import get_affinity_store
    get_affinity_store().record([build_keys(MODEL, {}, session_id="run-42").session], other.name)
    # A different conversation in the same session still follows the session.
    picked = await _route(service, session, {"messages": [{"role": "user", "content": "unrelated"}]}, aff)
    assert picked.name == other.name and decision.current().reason == "session"


@pytest.mark.asyncio
async def test_salt_changes_routing_key():
    bs = [_b(f"vllm-{i}") for i in range(8)]
    service, session = _svc(bs)
    names = set()
    for t in range(12):
        names.add((await _route(service, session, _conv(1), AffinityRequest(salt=f"tenant-{t}"))).name)
    assert len(names) > 1     # tenants' identical prompts spread across replicas


def test_tenant_always_partitions_keys():
    body = _conv(2)
    a = build_keys(MODEL, body, session_id="s1", tenant="A")
    b = build_keys(MODEL, body, session_id="s1", tenant="B")
    assert a.h0 != b.h0 and a.h1 != b.h1 and a.session != b.session
    assert not set(a.lookup_order()) & set(b.lookup_order())
    assert AffinityRequest(salt="x", tenant="A").salt != AffinityRequest(salt="x", tenant="B").salt


@pytest.mark.asyncio
async def test_tenants_never_share_learned_affinity():
    bs = [_b("vllm-a"), _b("vllm-b")]
    service, session = _svc(bs)
    body = _conv(2)
    # Tenant B's baseline route for this exact prompt + session id.
    base_b = await _route(service, session, body, AffinityRequest(session_id="s", tenant="B"))
    other = next(b for b in bs if b.name != base_b.name)
    # Tenant A sends the same prompt and session id and teaches it the other backend.
    await _route(service, session, body, AffinityRequest(session_id="s", tenant="A"))
    assert decision.learn(other.name)
    again_a = await _route(service, session, body, AffinityRequest(session_id="s", tenant="A"))
    assert again_a.name == other.name and decision.current().reason in ("learned", "session")
    # Tenant B sees nothing of A's affinity.
    again_b = await _route(service, session, body, AffinityRequest(session_id="s", tenant="B"))
    assert again_b.name == base_b.name and decision.current().reason == "hash"


@pytest.mark.asyncio
async def test_non_prefix_engines_use_gpu_aware():
    bs = [_b("oa", btype=BackendType.OPENAI), _b("ob", btype=BackendType.OPENAI)]
    service, session = _svc(bs)
    await _route(service, session, _conv(1))
    d = decision.current()
    assert d.reason == "no_prefix_cache" and d.keys == []


# --- affinity store ------------------------------------------------------------------
class _SlowRedis:
    async def mget(self, keys):
        await asyncio.sleep(1.0)
        return ["remote"] * len(keys)


class _FastRedis:
    def __init__(self):
        self.data = {}

    async def mget(self, keys):
        return [self.data.get(k) for k in keys]

    def pipeline(self):
        outer = self

        class P:
            def __init__(self):
                self.ops = []

            def set(self, k, v, ex=None):
                self.ops.append((k, v, ex))

            async def execute(self):
                for k, v, _ex in self.ops:
                    outer.data[k] = v

        return P()


@pytest.mark.asyncio
async def test_redis_timeout_degrades_to_local():
    st = AffinityStore(redis=_SlowRedis())
    st._set_local("shallow", "local-b", time.time() + 60)
    t0 = time.monotonic()
    assert await st.lookup(["deep", "shallow"]) == ("shallow", "local-b")
    assert time.monotonic() - t0 < 0.5
    assert await st.lookup(["nothing"]) is None


@pytest.mark.asyncio
async def test_redis_shares_learning_between_replicas():
    r = _FastRedis()
    a, b = AffinityStore(redis=r), AffinityStore(redis=r)
    a.record(["k1", "k2"], "vllm-a", ttl_s=60)
    await asyncio.sleep(0)
    await asyncio.gather(*list(a._tasks))
    assert await b.lookup(["k2", "k1"]) == ("k2", "vllm-a")


def test_local_store_ttl_and_lru():
    st = AffinityStore(max_entries=2)
    st.record(["x"], "a")
    st.record(["y"], "b")
    st.record(["z"], "c")
    assert len(st) == 2 and "x" not in st._local
    st._set_local("old", "a", time.time() - 1)
    assert asyncio.run(st.lookup(["old"])) is None


# --- settings validation --------------------------------------------------------------
def test_settings_validation():
    from fastapi import HTTPException
    from llm_gateway.routers.settings import _validate_routing_setting

    for ok in (("ROUTING_STRATEGY", "prefix_aware"), ("ROUTING_STRATEGY", ""),
               ("PREFIX_AFFINITY_TTL_S", "600"), ("PREFIX_AFFINITY_MAX_KV_PCT", "85.5")):
        _validate_routing_setting(*ok)
    for bad in (("ROUTING_STRATEGY", "fastest"), ("PREFIX_AFFINITY_TTL_S", "5"),
                ("PREFIX_AFFINITY_TTL_S", "1.5"), ("PREFIX_AFFINITY_MAX_KV_PCT", "120")):
        with pytest.raises(HTTPException):
            _validate_routing_setting(*bad)
