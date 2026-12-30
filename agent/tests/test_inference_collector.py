"""Tests for standalone zero-dependency inference collector in llm-gpu-agent."""
from __future__ import annotations

import json
import threading
import urllib.request

from llm_gpu_agent import app as agent_app
from llm_gpu_agent.inference import collect_inference_snapshots, parse_engine_metrics


VLLM_PROM = """
# HELP vllm:kv_cache_usage_perc KV cache usage
vllm:kv_cache_usage_perc{model_name="Qwen/Qwen3-32B"} 0.87
vllm:prefix_cache_queries_total{model_name="Qwen/Qwen3-32B"} 100
vllm:prefix_cache_hits_total{model_name="Qwen/Qwen3-32B"} 40
vllm:prompt_tokens_total{model_name="Qwen/Qwen3-32B"} 10000
vllm:prefix_cache_hit_tokens_total{model_name="Qwen/Qwen3-32B"} 7500
vllm:num_preemptions_total{model_name="Qwen/Qwen3-32B"} 3
vllm:num_requests_running{model_name="Qwen/Qwen3-32B"} 6
vllm:num_requests_waiting{model_name="Qwen/Qwen3-32B"} 2
vllm:kv_block_lifetime_seconds_count{model_name="Qwen/Qwen3-32B"} 12
"""

SGLANG_PROM = """
sglang_token_usage{model_name="llama-3.1-8b"} 0.65
sglang_prefix_cache_queries_total{model_name="llama-3.1-8b"} 50
sglang_prefix_cache_hits_total{model_name="llama-3.1-8b"} 25
sglang_prompt_tokens_total{model_name="llama-3.1-8b"} 20000
sglang_cached_tokens_total{model_name="llama-3.1-8b"} 12000
sglang_hicache_host_used_tokens{model_name="llama-3.1-8b"} 4096
sglang_hicache_load_back_seconds_sum{model_name="llama-3.1-8b"} 1.5
sglang_hicache_load_back_seconds_count{model_name="llama-3.1-8b"} 3
"""


def test_vllm_separates_query_hit_ratio_from_token_reuse_ratio():
    snaps = parse_engine_metrics("vllm", VLLM_PROM, host_id="gpu-01")
    assert len(snaps) == 1
    s = snaps[0]
    assert s["engine"] == "vllm"
    assert s["model"] == "Qwen/Qwen3-32B"
    assert s["collection"]["method"] == "prometheus_scrape"
    assert s["collection"]["confidence"] == "direct"
    assert s["cache"]["utilization"] == 0.87
    assert s["cache"]["preemption_count"] == 3
    assert s["cache"]["residency_available"] is True
    assert s["prefix_cache"]["hit_ratio"] == 0.4
    assert s["prefix_cache"]["token_reuse_ratio"] == 0.75
    assert s["scheduler"]["running_requests"] == 6
    assert s["scheduler"]["waiting_requests"] == 2


def test_sglang_hicache_metrics_and_cpu_tier():
    snaps = parse_engine_metrics("sglang", SGLANG_PROM, host_id="gpu-02")
    assert len(snaps) == 1
    s = snaps[0]
    assert s["engine"] == "sglang"
    assert s["cache"]["tier"] == "cpu"
    assert s["cache"]["residency_available"] is True
    assert s["prefix_cache"]["hit_ratio"] == 0.5
    assert s["prefix_cache"]["token_reuse_ratio"] == 0.6
    assert s["scheduler"]["queue_latency_ms"] == 500.0


def test_ollama_ps_marked_inferred():
    payload = {"models": [{"name": "llama3:8b", "size": 8000, "size_vram": 6000}]}
    snaps = parse_engine_metrics("ollama", payload, host_id="gpu-03")
    assert len(snaps) == 1
    s = snaps[0]
    assert s["collection"]["confidence"] == "inferred"
    # Share of the model in VRAM is not KV-cache fill: an idle, fully loaded model is not at 100%.
    assert s["cache"]["utilization"] is None
    assert s["cache"]["used_bytes"] == 6000
    assert s["cache"]["offload_bytes"] == 2000


def test_collect_inference_snapshots_probes_loopback_only():
    seen_urls: list[str] = []

    def fake_fetch(url: str, _timeout: float) -> str:
        seen_urls.append(url)
        return VLLM_PROM

    engines = [{"kind": "vllm", "ports": [13313], "models": ["fallback"], "url": "http://evil.example:9999"}]
    snaps = collect_inference_snapshots(engines, "gpu-01", fetcher=fake_fetch)
    assert seen_urls == ["http://127.0.0.1:13313/metrics"]
    assert len(snaps) == 1


def test_agent_http_v1_inference_endpoint_requires_auth():
    state = agent_app.AgentState("secret-tok", "gpu-01", poll_interval=2.0)
    doc = agent_app.collect_once(
        None,
        None,
        "gpu-01",
        engines=[{"kind": "vllm", "ports": [13313], "models": ["m1"]}],
        inference_collector=lambda _e, h: parse_engine_metrics("vllm", VLLM_PROM, host_id=h),
    )
    assert len(doc["inference"]) == 1
    state.set(doc)

    srv = agent_app.make_server("127.0.0.1", 0, state)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Unauthenticated must return 401
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/inference", timeout=3)
            raise AssertionError("expected 401")
        except urllib.error.HTTPError as e:
            assert e.code == 401

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/inference",
            headers={"Authorization": "Bearer secret-tok"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode())
            assert body["host"] == "gpu-01"
            assert len(body["snapshots"]) == 1
            assert body["snapshots"][0]["prefix_cache"]["token_reuse_ratio"] == 0.75
    finally:
        srv.shutdown()
        srv.server_close()
