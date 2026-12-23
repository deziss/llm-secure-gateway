"""Tests for P2 wiring: external guardrail sidecar + KV-events routing/API."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from llm_gateway.auth.models import Role
from llm_gateway.routers import kv_events as kv_events_router
from llm_gateway.routing.kv_events import KvBlockEvent, get_kv_event_store
from llm_gateway.routing.prefix_aware import PrefixKeys, select_prefix_aware
from llm_gateway.services.guardrail_external import is_external_guardrail_enabled


def test_is_external_guardrail_enabled(monkeypatch):
    monkeypatch.delenv("GUARDRAIL_EXTERNAL_URL", raising=False)
    assert is_external_guardrail_enabled() is False
    monkeypatch.setenv("GUARDRAIL_EXTERNAL_URL", "https://guard.example.com/check")
    assert is_external_guardrail_enabled() is True


@pytest.mark.asyncio
async def test_kv_events_admin_api_and_prefix_aware_selection():
    admin = SimpleNamespace(id="u-adm", role=Role.ADMIN, is_superuser=True, email="adm@example.com")
    mgr = SimpleNamespace(id="u-mgr", role=Role.MANAGER, is_superuser=False, email="mgr@example.com")

    res = await kv_events_router.ingest_kv_events(
        kv_events_router.KvEventBatchIn(
            events=[
                kv_events_router.KvEventIn(
                    backend="b-kv-hit",
                    model="m1",
                    block_hash="hash-1",
                    event="stored",
                ),
                kv_events_router.KvEventIn(
                    backend="b-kv-hit",
                    model="m1",
                    block_hash="hash-2",
                    event="stored",
                ),
            ]
        ),
        user=admin,
    )
    assert res == {"applied": 2, "received": 2}

    snap = await kv_events_router.get_kv_events_snapshot(user=mgr)
    assert snap["backends"]["b-kv-hit"]["block_count"] == 2

    b1 = SimpleNamespace(name="b-other", backend_type="vllm", weight=100)
    b2 = SimpleNamespace(name="b-kv-hit", backend_type="vllm", weight=100)
    keys = PrefixKeys(h0="root", checkpoints={1: "hash-1", 2: "hash-2"})
    choice = select_prefix_aware(
        [b1, b2],
        "m1",
        keys,
        snapshot={},
        get_inflight=lambda _b: 0,
        gpu_fallback=lambda cands: cands[0],
        learned=("hash-1", "b-other"),
    )
    assert choice.backend.name == "b-kv-hit"
    assert choice.result == "kv_event"

    # Clear test state from singleton store
    get_kv_event_store().ingest_event(
        KvBlockEvent(backend="b-kv-hit", model="m1", block_hash="", event="cleared")
    )


@pytest.mark.asyncio
async def test_proxy_calls_external_guardrail_when_enabled(monkeypatch):
    import json
    from llm_gateway.routers import v2_proxy
    from llm_gateway.services import guardrail_external
    from llm_gateway.services.guardrails_service import GuardrailAction, GuardrailDecision

    monkeypatch.setenv("GUARDRAIL_EXTERNAL_URL", "https://guard.example.com/check")
    called = {}

    async def _fake_ext(phase, text, *, model="", owner_id=None, client=None):
        called["text"] = text
        return GuardrailDecision(action=GuardrailAction.BLOCK, reason="ml_classifier_block")

    monkeypatch.setattr(guardrail_external, "evaluate_external_guardrail", _fake_ext)

    class _FakeCfg:
        async def get_setting(self, session, key, default=""):
            if key == "ENABLE_GUARDRAILS":
                return "true"
            if key == "GUARDRAIL_PACKS":
                return ""
            return default

    import importlib

    cfg_mod = importlib.import_module("llm_gateway.services.config_service")
    monkeypatch.setattr(cfg_mod, "get_config_service", lambda: _FakeCfg())
    data = {"model": "m1", "messages": [{"role": "user", "content": "probe ext"}]}

    async def _body():
        return json.dumps(data).encode()

    async def _json():
        return data

    req = SimpleNamespace(
        method="POST",
        headers={"content-type": "application/json"},
        url=SimpleNamespace(path="/direct/b1/v1/chat/completions", query=""),
        state=SimpleNamespace(owner_id="own-1", api_key_hash="k-1", is_admin_ui=False),
        body=_body,
        json=_json,
    )

    with pytest.raises(HTTPException) as exc:
        await v2_proxy.direct_proxy(
            "b1",
            "v1/chat/completions",
            req,
            config_service=_FakeCfg(),
            session=object(),
        )
    assert exc.value.status_code == 400
    assert "ml_classifier_block" in str(exc.value.detail)
    assert called["text"] == "probe ext"
