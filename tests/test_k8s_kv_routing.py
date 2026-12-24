"""Tests for Kubernetes / llm-d KV-event sync and health-aware prefix routing."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from llm_gateway.routers import kv_events as kv_events_router
from llm_gateway.routing.k8s_kv_sync import build_pod_backend_index, normalize_vllm_kv_events
from llm_gateway.routing.kv_events import KvBlockEvent, get_kv_event_store
from llm_gateway.routing.prefix_aware import PrefixKeys, select_prefix_aware


def test_build_pod_backend_index_and_normalize_vllm_events():
    snapshot = {
        "servers": [
            {
                "name": "vllm-160",
                "url": "http://10.7.10.26:13313/v1",
                "k8s": {"pod_name": "vllm-160-0", "pod_ip": "10.244.1.12", "service": "vllm-svc"},
            }
        ]
    }
    idx = build_pod_backend_index(snapshot)
    assert idx["10.244.1.12"] == "vllm-160"
    assert idx["vllm-160-0"] == "vllm-160"
    assert idx["10.7.10.26"] == "vllm-160"

    events = normalize_vllm_kv_events(
        {
            "events": [
                {"type": "BlockStored", "pod_ip": "10.244.1.12", "model": "qwen3", "block_hashes": ["h1", "h2"]},
                {"type": "BlockRemoved", "pod_name": "vllm-160-0", "model": "qwen3", "block_hashes": ["h1"]},
                {"type": "AllBlocksCleared", "backend": "vllm-160", "model": "qwen3"},
            ]
        },
        pod_index=idx,
    )
    assert [(e.backend, e.event, e.block_hash) for e in events] == [
        ("vllm-160", "stored", "h1"),
        ("vllm-160", "stored", "h2"),
        ("vllm-160", "evicted", "h1"),
        ("vllm-160", "cleared", ""),
    ]


@pytest.mark.asyncio
async def test_vllm_k8s_webhook_token_auth_and_ingest(monkeypatch):
    monkeypatch.delenv("KV_EVENTS_INGEST_TOKEN", raising=False)
    unconfigured_req = SimpleNamespace(headers={})
    with pytest.raises(HTTPException) as exc_403:
        await kv_events_router.ingest_vllm_k8s_kv_events(unconfigured_req, {"events": []})
    assert exc_403.value.status_code == 403

    monkeypatch.setenv("KV_EVENTS_INGEST_TOKEN", "k8s-secret-token")
    bad_req = SimpleNamespace(headers={"authorization": "Bearer wrong"})
    with pytest.raises(HTTPException) as exc_401:
        await kv_events_router.ingest_vllm_k8s_kv_events(bad_req, {"events": []})
    assert exc_401.value.status_code == 401

    ok_req = SimpleNamespace(headers={"authorization": "Bearer k8s-secret-token"})
    res = await kv_events_router.ingest_vllm_k8s_kv_events(
        ok_req,
        {"events": [{"type": "BlockStored", "backend": "k8s-b1", "model": "m1", "block_hashes": ["kh1"]}]},
    )
    assert res == {"applied": 1, "normalized": 1}

    get_kv_event_store().ingest_event(
        KvBlockEvent(backend="k8s-b1", model="m1", block_hash="", event="cleared")
    )


def test_prefix_aware_skips_unhealthy_backend_even_with_kv_hit():
    store = get_kv_event_store()
    store.ingest_event(KvBlockEvent(backend="b-unhealthy", model="m1", block_hash="ph1", event="stored"))

    b_bad = SimpleNamespace(name="b-unhealthy", backend_type="vllm", weight=100)
    b_ok = SimpleNamespace(name="b-healthy", backend_type="vllm", weight=100)
    snapshot = {
        "servers": [
            {"name": "b-unhealthy", "status": "error"},
            {"name": "b-healthy", "status": "ok"},
        ]
    }
    keys = PrefixKeys(h0="root", checkpoints={1: "ph1"})
    choice = select_prefix_aware(
        [b_bad, b_ok],
        "m1",
        keys,
        snapshot=snapshot,
        get_inflight=lambda _b: 0,
        gpu_fallback=lambda cands: cands[0],
        learned=("ph1", "b-unhealthy"),
    )
    assert choice.backend.name == "b-healthy"

    store.ingest_event(KvBlockEvent(backend="b-unhealthy", model="m1", block_hash="", event="cleared"))
