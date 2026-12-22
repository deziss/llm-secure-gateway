"""Tests for optional external guardrail sidecar and KV-events tracker."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from llm_gateway.routing.kv_events import (
    KvBlockEvent,
    KvEventStore,
    get_kv_event_store,
)
from llm_gateway.services.guardrail_external import (
    MAX_TEXT_BYTES,
    evaluate_external_guardrail,
)
from llm_gateway.services.guardrails_service import GuardrailAction, GuardrailPhase


def _run(coro):
    return asyncio.run(coro)


def _clear_guardrail_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "GUARDRAIL_EXTERNAL_URL",
        "GUARDRAIL_EXTERNAL_API_KEY",
        "GUARDRAIL_EXTERNAL_TIMEOUT_S",
        "GUARDRAIL_EXTERNAL_FAIL_MODE",
        "GUARDRAIL_EXTERNAL_THRESHOLD",
        "GUARDRAIL_EXTERNAL_ALLOW_PRIVATE",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# External guardrail sidecar tests
# ---------------------------------------------------------------------------


def test_external_guardrail_disabled_by_default(monkeypatch: pytest.MonkeyPatch):
    _clear_guardrail_env(monkeypatch)
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"action": "block"})

    async def _go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await evaluate_external_guardrail(
                GuardrailPhase.PRE_CALL, "hello", model="gpt-4o", client=client
            )

    decision = _run(_go())
    assert decision.action == GuardrailAction.ALLOW
    assert decision.is_allowed is True
    assert called is False


@pytest.mark.parametrize(
    ("body", "expected_action", "expected_allowed"),
    [
        ({"action": "allow", "score": 0.1, "reason": "clean"}, GuardrailAction.ALLOW, True),
        ({"action": "warn", "score": 0.4, "reason": "borderline"}, GuardrailAction.WARN, True),
        ({"action": "block", "score": 0.95, "reason": "injection"}, GuardrailAction.BLOCK, False),
        ({"blocked": True, "score": 0.2}, GuardrailAction.BLOCK, False),
        ({"blocked": False, "score": 0.2}, GuardrailAction.ALLOW, True),
        ({"flagged": True}, GuardrailAction.BLOCK, False),
        ({"flagged": False}, GuardrailAction.ALLOW, True),
        ({"score": 0.7}, GuardrailAction.BLOCK, False),
        ({"score": 0.69}, GuardrailAction.ALLOW, True),
    ],
)
def test_external_guardrail_json_parsing(
    monkeypatch: pytest.MonkeyPatch,
    body: dict,
    expected_action: GuardrailAction,
    expected_allowed: bool,
):
    _clear_guardrail_env(monkeypatch)
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_URL", "https://guard.example.com/check")
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_API_KEY", "secret-token")
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_THRESHOLD", "0.7")

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json=body)

    async def _go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await evaluate_external_guardrail(
                GuardrailPhase.PRE_CALL,
                "user text",
                model="gpt-4o",
                owner_id="user-1",
                client=client,
            )

    decision = _run(_go())
    assert decision.action == expected_action
    assert decision.is_allowed is expected_allowed
    assert captured["auth"] == "Bearer secret-token"
    assert captured["payload"] == {
        "phase": "pre_call",
        "text": "user text",
        "model": "gpt-4o",
        "owner_id": "user-1",
    }


def test_external_guardrail_truncates_payload_to_32kb(monkeypatch: pytest.MonkeyPatch):
    _clear_guardrail_env(monkeypatch)
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_URL", "https://guard.example.com/check")

    sent_len = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sent_len
        payload = json.loads(request.content.decode("utf-8"))
        sent_len = len(payload["text"].encode("utf-8"))
        return httpx.Response(200, json={"action": "allow"})

    async def _go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await evaluate_external_guardrail(
                GuardrailPhase.POST_CALL, "a" * (MAX_TEXT_BYTES + 5000), client=client
            )

    decision = _run(_go())
    assert decision.action == GuardrailAction.ALLOW
    assert sent_len == MAX_TEXT_BYTES


@pytest.mark.parametrize(
    ("fail_mode", "expected_action"),
    [("open", GuardrailAction.ALLOW), ("closed", GuardrailAction.BLOCK)],
)
def test_external_guardrail_timeout_fail_modes(
    monkeypatch: pytest.MonkeyPatch, fail_mode: str, expected_action: GuardrailAction
):
    _clear_guardrail_env(monkeypatch)
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_URL", "https://guard.example.com/check")
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_FAIL_MODE", fail_mode)
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_TIMEOUT_S", "0.2")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async def _go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await evaluate_external_guardrail(
                GuardrailPhase.PRE_CALL, "hello", client=client
            )

    decision = _run(_go())
    assert decision.action == expected_action


def test_external_guardrail_ssrf_blocks_metadata_ip(monkeypatch: pytest.MonkeyPatch):
    _clear_guardrail_env(monkeypatch)
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_URL", "http://169.254.169.254/latest/meta-data")
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_FAIL_MODE", "open")
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"action": "allow"})

    async def _go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await evaluate_external_guardrail(
                GuardrailPhase.PRE_CALL, "hello", client=client
            )

    decision = _run(_go())
    assert decision.action == GuardrailAction.BLOCK
    assert "ssrf" in (decision.reason or "").lower()
    assert called is False


def test_external_guardrail_allows_private_when_opted_in(monkeypatch: pytest.MonkeyPatch):
    _clear_guardrail_env(monkeypatch)
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_URL", "http://127.0.0.1:9000/check")
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_ALLOW_PRIVATE", "true")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"action": "warn", "reason": "local check"})

    async def _go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await evaluate_external_guardrail(
                GuardrailPhase.PRE_CALL, "hello", client=client
            )

    decision = _run(_go())
    assert decision.action == GuardrailAction.WARN


# ---------------------------------------------------------------------------
# KV-events store tests
# ---------------------------------------------------------------------------


def test_kv_event_store_stored_evicted_cleared():
    store = KvEventStore(max_blocks_per_backend=10)
    assert store.ingest_event(KvBlockEvent("b1", "llama", "h1", "stored")) is True
    assert store.ingest_event(KvBlockEvent("b1", "llama", "h2", "stored")) is True
    assert store.ingest_event(KvBlockEvent("b1", "llama", "h1", "evicted")) is True

    snap = store.snapshot()
    assert snap["backends"]["b1"]["block_count"] == 1
    assert snap["backends"]["b1"]["stored_events"] == 2
    assert snap["backends"]["b1"]["evicted_events"] == 1

    assert store.ingest_event(KvBlockEvent("b1", "", "", "cleared")) is True
    snap = store.snapshot()
    assert snap["backends"]["b1"]["block_count"] == 0
    assert snap["backends"]["b1"]["cleared_events"] == 1


def test_kv_event_store_lru_cap():
    store = KvEventStore(max_blocks_per_backend=2)
    store.ingest_batch(
        [
            KvBlockEvent("b1", "m", "h1", "stored"),
            KvBlockEvent("b1", "m", "h2", "stored"),
            # Touch h1 so h2 becomes least recently used
            KvBlockEvent("b1", "m", "h1", "stored"),
            KvBlockEvent("b1", "m", "h3", "stored"),
        ]
    )
    snap = store.snapshot()
    assert snap["backends"]["b1"]["block_count"] == 2
    # h1 and h3 remain; h2 was evicted
    assert store.best_backend_for_hashes(["b1"], ["h1"]) == ("b1", 1.0)
    assert store.best_backend_for_hashes(["b1"], ["h3"]) == ("b1", 1.0)
    assert store.best_backend_for_hashes(["b1"], ["h2"]) == (None, 0.0)


def test_kv_event_store_best_backend_ranking():
    store = KvEventStore()
    store.ingest_batch(
        [
            KvBlockEvent("b1", "m", "h1", "stored"),
            KvBlockEvent("b1", "m", "h3", "stored"),  # missing h2 stops prefix reuse
            KvBlockEvent("b2", "m", "h1", "stored"),
            KvBlockEvent("b2", "m", "h2", "stored"),
            KvBlockEvent("b3", "m", "h1", "stored"),
            KvBlockEvent("b3", "m", "h2", "stored"),
            KvBlockEvent("b3", "m", "h3", "stored"),
        ]
    )
    assert store.best_backend_for_hashes(["b1", "b2", "b3"], ["h1", "h2", "h3", "h4"]) == (
        "b3",
        pytest.approx(0.75),
    )
    assert store.best_backend_for_hashes(["b1", "b2"], ["h1", "h2", "h3"]) == (
        "b2",
        pytest.approx(2 / 3),
    )
    assert store.best_backend_for_hashes(["b1"], ["h9"]) == (None, 0.0)
    assert store.best_backend_for_hashes([], ["h1"]) == (None, 0.0)
    assert store.best_backend_for_hashes(["b1"], []) == (None, 0.0)


def test_get_kv_event_store_singleton():
    assert get_kv_event_store() is get_kv_event_store()
