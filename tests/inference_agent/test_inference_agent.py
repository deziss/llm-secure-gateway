"""Unit and router tests for Universal Inference Intelligence Agent."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from llm_gateway.inference_agent import (
    CustomAdapter,
    EngineAdapter,
    EngineAdapterRegistry,
    InferenceTelemetrySnapshot,
    InferenceTelemetryStore,
    KvCacheMetrics,
    LlamaCppAdapter,
    OllamaAdapter,
    PrefixCacheMetrics,
    SglangAdapter,
    TgiAdapter,
    TritonAdapter,
    VllmAdapter,
    set_inference_store,
)
from llm_gateway.inference_agent.models import CollectionMeta
from llm_gateway.observability.collect import promtext
from llm_gateway.routers import admin as admin_router
from llm_gateway.routers import inference_kv


VLLM_SAMPLE = """
# HELP vllm:kv_cache_usage_perc KV-cache usage.
# TYPE vllm:kv_cache_usage_perc gauge
vllm:kv_cache_usage_perc{model_name="llama-3-8b"} 0.88
vllm:kv_cache_num_free_blocks{model_name="llama-3-8b"} 120
vllm:kv_cache_num_used_blocks{model_name="llama-3-8b"} 880
vllm:kv_cache_num_evictable_blocks{model_name="llama-3-8b"} 64
vllm:kv_cache_evictions_total{model_name="llama-3-8b"} 5
vllm:prefix_cache_queries_total{model_name="llama-3-8b"} 100
vllm:prefix_cache_hits_total{model_name="llama-3-8b"} 40
vllm:prompt_tokens_total{model_name="llama-3-8b"} 10000
vllm:prefix_cache_cached_tokens_total{model_name="llama-3-8b"} 7500
vllm:num_preemptions_total{model_name="llama-3-8b"} 3
vllm:num_requests_running{model_name="llama-3-8b"} 12
vllm:num_requests_waiting{model_name="llama-3-8b"} 4
vllm:time_to_first_token_seconds_sum{model_name="llama-3-8b"} 2.5
vllm:time_to_first_token_seconds_count{model_name="llama-3-8b"} 10
vllm:inter_token_latency_seconds_sum{model_name="llama-3-8b"} 0.25
vllm:inter_token_latency_seconds_count{model_name="llama-3-8b"} 10
vllm:kv_cache_residency_seconds_bucket{model_name="llama-3-8b",le="1.0"} 10
vllm:kv_cache_residency_seconds_bucket{model_name="llama-3-8b",le="10.0"} 45
vllm:kv_cache_residency_seconds_bucket{model_name="llama-3-8b",le="+Inf"} 50
"""

VLLM_QUERY_ONLY_SAMPLE = """
vllm:kv_cache_usage_perc{model_name="qwen2-7b"} 0.42
vllm:prefix_cache_queries{model_name="qwen2-7b"} 200
vllm:prefix_cache_hits{model_name="qwen2-7b"} 150
vllm:prompt_tokens_total{model_name="qwen2-7b"} 5000
vllm:num_preemptions{model_name="qwen2-7b"} 1
vllm:num_requests_running{model_name="qwen2-7b"} 2
vllm:num_requests_waiting{model_name="qwen2-7b"} 0
"""

SGLANG_HICACHE_SAMPLE = """
sglang_token_usage{model_name="deepseek-r1"} 0.72
sglang_num_running_reqs{model_name="deepseek-r1"} 6
sglang_num_queue_reqs{model_name="deepseek-r1"} 2
sglang_prompt_tokens_total{model_name="deepseek-r1"} 20000
sglang_cached_tokens_total{model_name="deepseek-r1"} 16000
sglang_prefix_cache_queries_total{model_name="deepseek-r1"} 50
sglang_prefix_cache_hits_total{model_name="deepseek-r1"} 15
sglang_hicache_host_used_tokens{model_name="deepseek-r1"} 65536
sglang_hicache_host_capacity_tokens{model_name="deepseek-r1"} 131072
sglang_hicache_write_through_bytes_total{model_name="deepseek-r1"} 104857600
sglang_hicache_load_back_bytes_total{model_name="deepseek-r1"} 52428800
sglang_hicache_load_back_seconds_sum{model_name="deepseek-r1"} 1.25
sglang_hicache_load_back_seconds_count{model_name="deepseek-r1"} 5
"""

SGLANG_COLON_SAMPLE = """
sglang:token_usage{model_name="llama-3.1-8b"} 0.55
sglang:num_running_reqs{model_name="llama-3.1-8b"} 4
sglang:num_queue_reqs{model_name="llama-3.1-8b"} 1
sglang:prompt_tokens_total{model_name="llama-3.1-8b"} 1000
sglang:cached_tokens_total{model_name="llama-3.1-8b"} 600
sglang:cache_hit_rate{model_name="llama-3.1-8b"} 0.25
sglang:hicache_host_used_tokens{model_name="llama-3.1-8b"} 4096
sglang:hicache_load_back_seconds{model_name="llama-3.1-8b"} 0.12
"""

OLLAMA_PS_SAMPLE = {
    "models": [
        {
            "name": "llama3:8b",
            "model": "llama3:8b",
            "size": 8_000_000_000,
            "size_vram": 6_000_000_000,
            "context_length": 4096,
        }
    ]
}

TRITON_SAMPLE = """
nv_trt_llm_request_metrics{model="gpt-j",request_type="active"} 5
nv_trt_llm_request_metrics{model="gpt-j",request_type="waiting"} 2
nv_trt_llm_kv_cache_block_metrics{model="gpt-j",kv_cache_block_type="used"} 300
nv_trt_llm_kv_cache_block_metrics{model="gpt-j",kv_cache_block_type="free"} 700
nv_trt_llm_kv_cache_block_metrics{model="gpt-j",kv_cache_block_type="max"} 1000
nv_trt_llm_kv_cache_eviction_count{model="gpt-j"} 4
nv_trt_llm_kv_cache_hit_rate{model="gpt-j"} 0.65
"""

TGI_SAMPLE = """
tgi_batch_current_size 8
tgi_queue_size 3
tgi_request_input_length_sum 12000
tgi_request_mean_time_per_token_duration_sum 0.4
tgi_request_mean_time_per_token_duration_count 20
tgi_request_queue_duration_sum 1.5
tgi_request_queue_duration_count 10
"""

LLAMACPP_PROM_SAMPLE = """
llamacpp:kv_cache_usage_ratio 0.35
llamacpp:kv_cache_tokens 1024
llamacpp:requests_processing 2
llamacpp:requests_deferred 1
llamacpp:prompt_tokens_total 4096
llamacpp:predicted_tokens_seconds 42.5
llamacpp:prompt_tokens_seconds 310.0
"""


def test_vllm_adapter_parses_metrics_and_separates_ratios():
    adapter = VllmAdapter()
    assert adapter.can_parse(VLLM_SAMPLE)

    snaps = adapter.parse(VLLM_SAMPLE, host_id="gpu-node-1", runtime="docker", timestamp=1700000000.0)
    assert len(snaps) == 1
    snap = snaps[0]

    assert snap.host_id == "gpu-node-1"
    assert snap.runtime == "docker"
    assert snap.engine == "vllm"
    assert snap.model == "llama-3-8b"
    assert snap.collection.method == "prometheus_scrape"
    assert snap.collection.confidence == "direct"
    assert snap.collection.level == "L1"
    assert snap.collection.timestamp == 1700000000.0

    gpu = snap.cache[0]
    assert gpu.tier == "gpu"
    assert gpu.utilization == pytest.approx(0.88)
    assert gpu.free_blocks == 120
    assert gpu.active_blocks == 880
    assert gpu.evictable_blocks == 64
    assert gpu.eviction_count == 5
    assert gpu.preemption_count == 3
    assert gpu.residency_available is True

    # Crucial: query hit_ratio (40/100=0.4) MUST stay distinct from token_reuse_ratio (7500/10000=0.75)
    assert snap.prefix_cache.queries == 100
    assert snap.prefix_cache.hits == 40
    assert snap.prefix_cache.misses == 60
    assert snap.prefix_cache.hit_ratio == pytest.approx(0.4)
    assert snap.prefix_cache.queried_tokens == 10000
    assert snap.prefix_cache.cached_tokens == 7500
    assert snap.prefix_cache.uncached_tokens == 2500
    assert snap.prefix_cache.token_reuse_ratio == pytest.approx(0.75)
    assert snap.prefix_cache.hit_ratio != snap.prefix_cache.token_reuse_ratio

    assert snap.scheduler.running_requests == 12
    assert snap.scheduler.waiting_requests == 4
    assert snap.scheduler.preemption_count == 3
    assert snap.scheduler.ttft_ms == pytest.approx(250.0)
    assert snap.scheduler.itl_ms == pytest.approx(25.0)

    residency = adapter.extract_residency(VLLM_SAMPLE, host_id="gpu-node-1", timestamp=1700000000.0)
    assert len(residency) == 1
    assert residency[0].residency_available is True
    assert residency[0].histogram_buckets["10.0"] == 45.0


def test_vllm_query_counters_do_not_fabricate_token_reuse_ratio():
    snaps = VllmAdapter().parse(VLLM_QUERY_ONLY_SAMPLE)
    assert len(snaps) == 1
    pc = snaps[0].prefix_cache
    assert pc.hit_ratio == pytest.approx(0.75)
    assert pc.token_reuse_ratio is None
    assert pc.cached_tokens is None
    assert pc.queried_tokens == 5000
    assert snaps[0].cache[0].residency_available is False


def test_sglang_hicache_underscore_and_colon_parsing():
    adapter = SglangAdapter()
    assert adapter.can_parse(SGLANG_HICACHE_SAMPLE)
    assert adapter.can_parse(SGLANG_COLON_SAMPLE)

    snaps = adapter.parse(SGLANG_HICACHE_SAMPLE, host_id="sg-1", timestamp=1700000010.0)
    assert len(snaps) == 1
    snap = snaps[0]
    assert snap.engine == "sglang"
    assert snap.model == "deepseek-r1"
    assert snap.collection.method == "prometheus_scrape"
    assert snap.collection.confidence == "direct"

    # Separate hit_ratio (15/50=0.3) vs token_reuse_ratio (16000/20000=0.8)
    assert snap.prefix_cache.hit_ratio == pytest.approx(0.3)
    assert snap.prefix_cache.token_reuse_ratio == pytest.approx(0.8)
    assert snap.prefix_cache.queried_tokens == 20000
    assert snap.prefix_cache.cached_tokens == 16000
    assert snap.prefix_cache.uncached_tokens == 4000
    assert snap.prefix_cache.cache_source == "cpu"

    assert snap.scheduler.running_requests == 6
    assert snap.scheduler.waiting_requests == 2

    tiers = {p.tier: p for p in snap.cache}
    assert tiers["gpu"].utilization == pytest.approx(0.72)
    assert tiers["cpu"].active_blocks == 65536
    assert tiers["cpu"].free_blocks == 65536
    assert tiers["cpu"].utilization == pytest.approx(0.5)
    assert tiers["cpu"].offload_bytes == 104857600
    assert tiers["cpu"].restore_bytes == 52428800
    assert tiers["cpu"].transfer_bytes == 157286400

    transfers = adapter.extract_transfers(SGLANG_HICACHE_SAMPLE, host_id="sg-1", timestamp=1700000010.0)
    assert len(transfers) == 1
    assert transfers[0].load_back_seconds == pytest.approx(0.25)
    assert transfers[0].offload_bytes == 104857600
    assert transfers[0].restore_bytes == 52428800

    colon_snaps = adapter.parse(SGLANG_COLON_SAMPLE)
    assert len(colon_snaps) == 1
    cs = colon_snaps[0]
    assert cs.prefix_cache.hit_ratio == pytest.approx(0.25)
    assert cs.prefix_cache.token_reuse_ratio == pytest.approx(0.6)
    assert cs.cache[0].utilization == pytest.approx(0.55)
    assert cs.cache[1].tier == "cpu"
    assert cs.cache[1].active_blocks == 4096


def test_ollama_adapter_marks_inferred_confidence_and_cpu_spill():
    adapter = OllamaAdapter()
    assert adapter.can_parse(OLLAMA_PS_SAMPLE)

    snaps = adapter.parse(json.dumps(OLLAMA_PS_SAMPLE), host_id="mac-mini")
    assert len(snaps) == 1
    snap = snaps[0]
    assert snap.engine == "ollama"
    assert snap.model == "llama3:8b"
    assert snap.collection.confidence == "inferred"
    assert snap.collection.method == "inferred"
    assert snap.collection.level == "L1"

    tiers = {p.tier: p for p in snap.cache}
    assert tiers["gpu"].used_bytes == 6_000_000_000
    assert tiers["gpu"].capacity_bytes == 8_000_000_000
    assert tiers["gpu"].utilization == pytest.approx(0.75)
    assert tiers["gpu"].residency_available is False
    assert tiers["cpu"].used_bytes == 2_000_000_000
    assert tiers["cpu"].utilization == pytest.approx(0.25)
    assert "size_vram" in snap.raw_metrics_present


def test_triton_tgi_llamacpp_and_custom_adapters():
    triton_snaps = TritonAdapter().parse(TRITON_SAMPLE)
    assert len(triton_snaps) == 1
    assert triton_snaps[0].engine == "triton"
    assert triton_snaps[0].cache[0].active_blocks == 300
    assert triton_snaps[0].cache[0].free_blocks == 700
    assert triton_snaps[0].cache[0].utilization == pytest.approx(0.3)
    assert triton_snaps[0].cache[0].eviction_count == 4
    assert triton_snaps[0].scheduler.running_requests == 5
    assert triton_snaps[0].scheduler.waiting_requests == 2

    tgi_snaps = TgiAdapter().parse(TGI_SAMPLE, model="mistral-7b")
    assert len(tgi_snaps) == 1
    assert tgi_snaps[0].engine == "tgi"
    assert tgi_snaps[0].scheduler.batch_size == 8
    assert tgi_snaps[0].scheduler.waiting_requests == 3
    assert tgi_snaps[0].scheduler.itl_ms == pytest.approx(20.0)
    assert tgi_snaps[0].scheduler.queue_latency_ms == pytest.approx(150.0)

    llama_snaps = LlamaCppAdapter().parse(LLAMACPP_PROM_SAMPLE, model="qwen-gguf")
    assert len(llama_snaps) == 1
    assert llama_snaps[0].cache[0].utilization == pytest.approx(0.35)
    assert llama_snaps[0].cache[0].active_blocks == 1024
    assert llama_snaps[0].scheduler.decode_tok_s == pytest.approx(42.5)
    assert llama_snaps[0].collection.confidence == "direct"

    slots = [
        {"id": 0, "n_ctx": 4096, "n_past": 1024, "is_processing": True},
        {"id": 1, "n_ctx": 4096, "n_past": 0, "is_processing": False},
    ]
    slot_snaps = LlamaCppAdapter().parse(slots, model="qwen-gguf")
    assert len(slot_snaps) == 1
    assert slot_snaps[0].collection.confidence == "inferred"
    assert slot_snaps[0].collection.method == "runtime_introspection"
    assert slot_snaps[0].scheduler.running_requests == 1
    assert slot_snaps[0].cache[0].utilization == pytest.approx(0.125)

    custom_snaps = CustomAdapter().parse(
        {
            "model": "my-model",
            "kv_cache_utilization": 0.5,
            "prefix_cache_queries": 10,
            "prefix_cache_hits": 2,
            "prompt_tokens": 1000,
            "cached_tokens": 800,
            "running_requests": 3,
        }
    )
    assert custom_snaps[0].prefix_cache.hit_ratio == pytest.approx(0.2)
    assert custom_snaps[0].prefix_cache.token_reuse_ratio == pytest.approx(0.8)


def test_plugin_registry_extensibility():
    class MockEngineAdapter(EngineAdapter):
        engine_name = "mock_engine"

        def can_parse(self, payload: str | dict[str, Any] | list[Any]) -> bool:
            return isinstance(payload, dict) and payload.get("kind") == "mock_engine"

        def parse(
            self,
            payload: str | dict[str, Any] | list[Any],
            *,
            host_id: str = "local",
            runtime: str = "native",
            container_id: str | None = None,
            model: str | None = None,
            timestamp: float | None = None,
        ) -> list[InferenceTelemetrySnapshot]:
            assert isinstance(payload, dict)
            return [
                InferenceTelemetrySnapshot(
                    host_id=host_id,
                    runtime=runtime,
                    engine=self.engine_name,
                    model=str(payload.get("model") or model or "unknown"),
                    cache=[KvCacheMetrics(tier="gpu", utilization=float(payload["util"]))],
                    prefix_cache=PrefixCacheMetrics(hit_ratio=0.5, token_reuse_ratio=0.9),
                    collection=CollectionMeta(method="engine_native", confidence="direct", level="L2"),
                )
            ]

    reg = EngineAdapterRegistry(load_builtins=True)
    for builtin in ("vllm", "sglang", "ollama", "triton", "tgi", "llamacpp", "custom"):
        assert reg.get(builtin) is not None

    reg.register(MockEngineAdapter(), replace=False)
    assert "mock_engine" in reg.list_engines()

    with pytest.raises(ValueError, match="already registered"):
        reg.register(MockEngineAdapter(), replace=False)

    detected = reg.detect({"kind": "mock_engine", "model": "m1", "util": 0.6})
    assert detected is not None and detected.engine_name == "mock_engine"

    snaps = reg.parse(None, {"kind": "mock_engine", "model": "m1", "util": 0.6}, host_id="h1")
    assert len(snaps) == 1
    assert snaps[0].collection.level == "L2"

    assert reg.unregister("mock_engine") is True
    assert reg.get("mock_engine") is None


def test_store_events_ring_buffer_and_prometheus_export():
    store = InferenceTelemetryStore(max_history=2, max_events=50)
    store.ingest_payload("vllm", VLLM_SAMPLE, host_id="h1", timestamp=100.0)
    store.ingest_payload("sglang", SGLANG_HICACHE_SAMPLE, host_id="h2", timestamp=101.0)
    store.ingest_payload("ollama", OLLAMA_PS_SAMPLE, host_id="h3", timestamp=102.0)

    diag = store.get_diagnostics()
    assert diag["total_snapshots"] == 3
    assert diag["history_size"] == 2  # ring buffer capped at 2
    assert diag["confidence_breakdown"] == {"direct": 2, "inferred": 1}
    assert diag["engines_covered"] == ["ollama", "sglang", "vllm"]
    assert diag["residency_engines"] == ["vllm"]

    events = store.get_events(engine="vllm")
    event_types = {e["event_type"] for e in events}
    assert {"eviction", "preemption", "pressure"} <= event_types

    residency = store.get_residency(engine="vllm")
    assert residency["residency_available"] is True
    assert residency["count"] == 1

    transfers = store.get_transfers(engine="sglang")
    assert len(transfers) == 1
    assert transfers[0]["load_back_seconds"] == pytest.approx(0.25)

    exported_json = store.export_json()
    assert "snapshots" in exported_json
    assert "tensors" not in json.dumps(exported_json).lower()

    prom_text = store.export_prometheus()
    samples = promtext.parse(prom_text)
    hit_vllm = promtext.select(samples, "inference_prefix_cache_hit_ratio", engine="vllm")
    reuse_vllm = promtext.select(samples, "inference_prefix_cache_token_reuse_ratio", engine="vllm")
    assert len(hit_vllm) == 1 and hit_vllm[0].value == pytest.approx(0.4)
    assert len(reuse_vllm) == 1 and reuse_vllm[0].value == pytest.approx(0.75)

    hit_sg = promtext.select(samples, "inference_prefix_cache_hit_ratio", engine="sglang")
    reuse_sg = promtext.select(samples, "inference_prefix_cache_token_reuse_ratio", engine="sglang")
    assert len(hit_sg) == 1 and hit_sg[0].value == pytest.approx(0.3)
    assert len(reuse_sg) == 1 and reuse_sg[0].value == pytest.approx(0.8)


def _make_app(role: str) -> FastAPI:
    app = FastAPI()
    app.include_router(inference_kv.router)

    fake_user = SimpleNamespace(role=role, is_superuser=(role == "admin"))

    def _override_manager():
        if role not in ("admin", "manager"):
            raise HTTPException(status_code=403, detail="Manager or Admin privileges required")
        return fake_user

    def _override_admin():
        if role != "admin":
            raise HTTPException(status_code=403, detail="Admin privileges required")
        return fake_user

    app.dependency_overrides[admin_router.require_manager] = _override_manager
    app.dependency_overrides[admin_router.require_admin] = _override_admin
    return app


def test_router_read_endpoints_and_rbac(monkeypatch: pytest.MonkeyPatch):
    store = InferenceTelemetryStore()
    store.ingest_payload("vllm", VLLM_SAMPLE, host_id="node-a", timestamp=200.0)
    store.ingest_payload("sglang", SGLANG_HICACHE_SAMPLE, host_id="node-b", timestamp=201.0)
    store.ingest_payload("ollama", OLLAMA_PS_SAMPLE, host_id="node-c", timestamp=202.0)
    set_inference_store(store)

    # Non-manager blocked from reads
    user_client = TestClient(_make_app("user"))
    assert user_client.get("/api/v1/inference/kv-cache").status_code == 403
    assert user_client.get("/api/v1/inference/kv-cache/diagnostics").status_code == 403

    # Manager allowed on all read endpoints
    mgr = TestClient(_make_app("manager"))
    base = "/api/v1/inference/kv-cache"

    r_list = mgr.get(base)
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 3

    r_filtered = mgr.get(f"{base}?engine=vllm&host_id=node-a")
    assert r_filtered.status_code == 200
    assert r_filtered.json()["count"] == 1
    assert r_filtered.json()["snapshots"][0]["model"] == "llama-3-8b"

    assert mgr.get(f"{base}/pools").json()["count"] >= 4
    blocks = mgr.get(f"{base}/blocks").json()
    assert blocks["count"] >= 4
    assert "raw_tensors" not in json.dumps(blocks)

    res = mgr.get(f"{base}/residency?engine=vllm").json()
    assert res["residency_available"] is True
    assert res["count"] == 1

    ev = mgr.get(f"{base}/events?engine=vllm").json()
    assert ev["count"] >= 3

    tr = mgr.get(f"{base}/transfers?engine=sglang").json()
    assert tr["count"] == 1
    assert tr["transfers"][0]["load_back_seconds"] == pytest.approx(0.25)

    diag = mgr.get(f"{base}/diagnostics").json()
    assert diag["confidence_breakdown"] == {"direct": 2, "inferred": 1}


def test_router_snapshot_disabled_by_default_and_gated(monkeypatch: pytest.MonkeyPatch):
    store = InferenceTelemetryStore()
    set_inference_store(store)

    monkeypatch.delenv("INFERENCE_KV_SNAPSHOT_ENABLED", raising=False)
    admin_client = TestClient(_make_app("admin"))
    url = "/api/v1/inference/kv-cache/snapshot"

    # Disabled by default -> 403 even for admin
    r_disabled = admin_client.post(url, json={"engine": "vllm", "payload": VLLM_SAMPLE})
    assert r_disabled.status_code == 403
    assert "INFERENCE_KV_SNAPSHOT_ENABLED" in r_disabled.json()["detail"]

    # Enabled, but non-admin manager -> still 403
    monkeypatch.setenv("INFERENCE_KV_SNAPSHOT_ENABLED", "true")
    mgr_client = TestClient(_make_app("manager"))
    r_mgr = mgr_client.post(url, json={"engine": "vllm", "payload": VLLM_SAMPLE})
    assert r_mgr.status_code == 403

    # Enabled + admin + raw tensor payload -> 400 rejected
    r_tensor = admin_client.post(
        url,
        json={"engine": "custom", "payload": {"kv_cache_utilization": 0.5, "raw_tensors": [1, 2, 3]}},
    )
    assert r_tensor.status_code == 400
    assert "forbidden" in r_tensor.json()["detail"].lower()

    # Enabled + admin + valid metadata payload -> 200 ingested
    r_ok = admin_client.post(
        url,
        json={"host_id": "node-x", "engine": "vllm", "payload": VLLM_SAMPLE},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["ingested"] == 1
    assert len(store.list_snapshots(host_id="node-x")) == 1
