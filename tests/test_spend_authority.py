"""Spend-authority conformance: the ceiling must hold under concurrency.

check_budget() alone cannot pass these: N parallel requests all read the same committed
SUM, and all N are "correct". These tests pin the in-flight reservation semantics.
"""
import asyncio
import os

import pytest
from fastapi import HTTPException

from llm_gateway.services import spend_authority as sa


class FakeRequest:
    class _State:
        pass

    def __init__(self):
        self.state = self._State()


# --------------------------------------------------------------------- estimation
def test_estimate_body_tokens_scales_with_prompt():
    short = {"messages": [{"role": "user", "content": "hi"}]}
    long = {"messages": [{"role": "user", "content": "x" * 4000}]}
    assert sa.estimate_body_tokens(short) < sa.estimate_body_tokens(long)
    assert sa.estimate_body_tokens({"messages": [{"role": "user", "content": "x" * 400}]}) == 100


def test_estimate_handles_content_parts_prompt_and_junk():
    assert sa.estimate_body_tokens({"prompt": "x" * 800}) == 200
    parts = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "x" * 400}, {"type": "image_url", "image_url": {"url": "…"}}]}]}
    assert sa.estimate_body_tokens(parts) == 100
    assert sa.estimate_body_tokens(None) == 0
    assert sa.estimate_body_tokens({"messages": "not-a-list"}) == 0


def test_requested_output_cap_prefers_client_then_default():
    assert sa.requested_output_cap({"max_tokens": 55}) == 55
    assert sa.requested_output_cap({"max_completion_tokens": 77}) == 77
    assert sa.requested_output_cap({}) == sa.DEFAULT_EST_OUTPUT
    assert sa.requested_output_cap({"max_tokens": -5}) == sa.DEFAULT_EST_OUTPUT
    os.environ["SPEND_RESERVE_OUTPUT_TOKENS"] = "250"
    try:
        assert sa.requested_output_cap({}) == 250
    finally:
        del os.environ["SPEND_RESERVE_OUTPUT_TOKENS"]


def test_estimate_cost_uses_pricing_table_and_free_for_local():
    from llm_gateway.services.spend_service import DEFAULT_PRICING
    body = {"messages": [{"role": "user", "content": "x" * 4000}], "max_tokens": 1000}
    paid = sa.estimate_cost(DEFAULT_PRICING, "gpt-4o", "openai", body)
    local = sa.estimate_cost(DEFAULT_PRICING, "mistral:7b", "ollama", body)
    assert paid > 0
    assert local == 0.0


# ------------------------------------------------------------- local store semantics
@pytest.mark.asyncio
async def test_local_store_serializes_reserves_against_ceiling():
    """20 parallel reserves of $1 against a $10 ceiling: exactly 10 win, atomically."""
    store = sa.LocalHoldStore()
    buckets = {"owner:team": 1.0}
    ceilings = {"owner:team": 10.0}

    async def attempt():
        return await store.reserve(dict(buckets), ceilings)

    results = await asyncio.gather(*[attempt() for _ in range(20)])
    granted = sum(1 for ok, _ in results if ok)
    assert granted == 10, "the ceiling is a hard limit: no overspend, no arbitrary starvation"


@pytest.mark.asyncio
async def test_local_store_release_frees_headroom():
    store = sa.LocalHoldStore()
    buckets = {"owner:t": 1.0}
    ceilings = {"owner:t": 2.0}
    ok1, h1 = await store.reserve(dict(buckets), ceilings)
    ok2, h2 = await store.reserve(dict(buckets), ceilings)
    ok3, _ = await store.reserve(dict(buckets), ceilings)
    assert (ok1, ok2, ok3) == (True, True, False)
    await store.release(h1)
    ok4, _ = await store.reserve(dict(buckets), ceilings)
    assert ok4
    await store.release(h2)


@pytest.mark.asyncio
async def test_denied_reserve_leaves_no_trace_in_any_bucket():
    """A hold rejected by the key bucket must not linger against the owner bucket."""
    store = sa.LocalHoldStore()
    buckets = {"owner:t": 4.0, "key:abc": 4.0}
    ceilings = {"owner:t": 100.0, "key:abc": 5.0}
    ok, hold = await store.reserve(dict(buckets), ceilings)
    assert ok and hold is not None
    # Now owner has 4 held and key has 4 held. This next one passes owner (8<=100)
    # but fails key (8>5): owner must end up back at 4.
    ok2, hold2 = await store.reserve({"owner:t": 4.0, "key:abc": 4.0},
                                     {"owner:t": 100.0, "key:abc": 5.0})
    assert not ok2 and hold2 is None
    assert await store.current_held("owner:t") == 4.0
    assert await store.current_held("key:abc") == 4.0


@pytest.mark.asyncio
async def test_abandoned_holds_expire(monkeypatch):
    clock = {"t": 1000.0}
    store = sa.LocalHoldStore(clock=lambda: clock["t"])
    monkeypatch.setenv("SPEND_HOLD_TTL_SECONDS", "60")
    ok, hold = await store.reserve({"owner:t": 5.0}, {"owner:t": 5.0})
    assert ok
    clock["t"] += 61
    assert await store.current_held("owner:t") == 0.0, \
        "a hold from a dead worker must not gate the live budget"


# ----------------------------------------------------------- settle / refund maths
@pytest.mark.asyncio
async def test_settle_request_releases_hold_and_evicts_cache():
    sa.reset_store_for_tests()
    req = FakeRequest()
    req.state.spend_hold = sa.Hold(hold_id="h1", buckets={"owner:t1": 0.5}, placed_at=0.0)
    sa._cache_put("owner:t1", 0.42)

    await sa.settle_request(req)

    store = sa.get_store()
    assert await store.current_held("owner:t1") == 0.0
    assert sa._cache_get("owner:t1") is None, "settled bucket must be re-read, not cached"
    assert req.state.spend_hold is None
    # Idempotent: second settle is a no-op, never a negative hold.
    await sa.settle_request(req)
    assert await store.current_held("owner:t1") == 0.0


@pytest.mark.asyncio
async def test_release_below_zero_clamped_never_gives_free_headroom():
    store = sa.LocalHoldStore()
    ok, hold = await store.reserve({"owner:t": 1.0}, {"owner:t": 10.0})
    assert ok
    await store.release(hold)
    await store.release(hold)  # double release
    held = await store.current_held("owner:t")
    assert held == 0.0


# -------------------------------------------------------- authorize_request vs DB
@pytest.mark.asyncio
async def test_authorize_denies_when_headroom_cannot_absorb_estimate(db_session):
    from llm_gateway.models import Owner
    db_session.add(Owner(id="po-team", name="T", type="team", monthly_budget_usd=1.0))
    await db_session.commit()
    sa.reset_store_for_tests()
    # Real committed spend first: $0.99 of the $1 budget already billed, so even a small
    # estimate no longer fits (effective headroom $0.01 < estimate).
    from llm_gateway.services.spend_service import record_spend
    await record_spend(db_session, owner_id="po-team", api_key_hash=None,
                       model="known", provider="known", input_tokens=330_000,
                       output_tokens=0)  # $0.99 at the unknown-cloud $3/1M input rate
    await db_session.commit()
    req = FakeRequest()
    with pytest.raises(HTTPException) as exc:
        await sa.authorize_request(req, db_session, "po-team", None,
                                   "gpt-4o", "openai",
                                   {"messages": [{"role": "user", "content": "y" * 40000}],
                                    "max_tokens": 4000})
    assert exc.value.status_code == 429
    assert exc.value.detail["error"]["code"] == "budget_exceeded"
    assert exc.value.headers["X-Budget-Status"] == "exceeded"


@pytest.mark.asyncio
async def test_authorize_places_hold_under_ceiling(db_session):
    from llm_gateway.models import Owner
    db_session.add(Owner(id="roomy", name="T", type="team", monthly_budget_usd=100.0))
    await db_session.commit()
    sa.reset_store_for_tests()
    req = FakeRequest()
    await sa.authorize_request(req, db_session, "roomy", None,
                               "gpt-4o", "openai", {"messages": [], "max_tokens": 10})
    hold = getattr(req.state, "spend_hold", None)
    assert hold is not None and hold.is_open
    assert req.state.spend_basis["estimated_usd"] > 0
    store = sa.get_store()
    assert await store.current_held("owner:roomy") >= req.state.spend_basis["estimated_usd"]


@pytest.mark.asyncio
async def test_authorize_no_budget_means_no_hold(db_session):
    sa.reset_store_for_tests()
    req = FakeRequest()
    await sa.authorize_request(req, db_session, "nobody-registered", None,
                               "gpt-4o", "openai", {})
    assert getattr(req.state, "spend_hold", None) is None


@pytest.mark.asyncio
async def test_authorize_disabled_flag_skips_everything(db_session, monkeypatch):
    monkeypatch.setenv("SPEND_AUTHORITY", "false")
    sa.reset_store_for_tests()
    req = FakeRequest()
    await sa.authorize_request(req, db_session, "any", "keyhash", "gpt-4o", "openai", {})
    assert getattr(req.state, "spend_hold", None) is None


@pytest.mark.asyncio
async def test_concurrent_endpoint_level_authorize_never_oversells(db_session):
    """The real authorize_request path: 30 parallel authorizations against a $10 budget.

    Every granted request holds an estimate; granted_count * est <= budget must hold —
    the property check_budget could not provide.
    """
    from llm_gateway.models import Owner
    db_session.add(Owner(id="race", name="T", type="team", monthly_budget_usd=0.05))
    await db_session.commit()
    sa.reset_store_for_tests()

    body = {"messages": [{"role": "user", "content": "z" * 4000}], "max_tokens": 1000}
    est = None

    async def attempt(i: int):
        nonlocal est
        r = FakeRequest()
        try:
            await sa.authorize_request(r, db_session, "race", f"kh-{i}", "gpt-4o", "openai", body)
            return True
        except HTTPException as e:
            assert e.status_code == 429
            return False

    outcomes = await asyncio.gather(*[attempt(i) for i in range(30)])
    granted = sum(outcomes)
    from llm_gateway.services.spend_service import DEFAULT_PRICING
    est = sa.estimate_cost(DEFAULT_PRICING, "gpt-4o", "openai", body)
    assert 0 < granted < 30, "some fit, the rest hit the ceiling"
    assert granted * est <= 0.05, "granted reservations alone may not exceed the budget"
    assert granted == int(0.05 // est), "the ceiling should fill up exactly, no arbitrary starvation"


# ------------------------------------------------------------ X-Gateway-Spend-Basis header
@pytest.mark.asyncio
async def test_spend_basis_middleware_stamps_streamed_response():
    """The header must ride http.response.start — stream bodies can't carry it later."""
    from llm_gateway.middleware import SpendBasisMiddleware

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"data: x\n\n"})

    scope = {"type": "http", "state": {"spend_basis": {
        "estimated_usd": 0.0125,
        "buckets": {"owner:t": {"committed": 1.0, "ceiling": 10.0}},
    }}}
    sent = []

    async def send(msg):
        sent.append(msg)

    await SpendBasisMiddleware(app)(scope, None, send)
    raw = dict(sent[0]["headers"])
    value = raw.get(b"x-gateway-spend-basis")
    assert value is not None
    text = value.decode()
    assert "estimated_usd=0.012500" in text
    assert "headroom_usd=9.000000" in text
    assert "basis=estimate+inflight" in text


@pytest.mark.asyncio
async def test_spend_basis_middleware_silent_without_decision():
    from llm_gateway.middleware import SpendBasisMiddleware

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    sent = []

    async def send(msg):
        sent.append(msg)

    await SpendBasisMiddleware(app)({"type": "http", "state": {}}, None, send)
    assert b"x-gateway-spend-basis" not in dict(sent[0]["headers"])
