"""Engine scrapers beyond vLLM/llama.cpp/Ollama: SGLang, LMDeploy, TGI, Triton, TRT-LLM, Ray Serve.

Metric bodies follow the exposition each engine documents (names checked 2026-12, see
observability/collect/engines.py). Every scrape goes through httpx.MockTransport, so the
real fetch/fallback/error paths run.
"""
from __future__ import annotations

import httpx
import pytest

from llm_gateway.models import BackendType
from llm_gateway.observability.collect import engines, servers

SGLANG = """\
# HELP sglang:num_running_reqs The number of running requests.
# TYPE sglang:num_running_reqs gauge
sglang:num_running_reqs{engine_type="unified",model_name="qwen",tp_rank="0",pp_rank="0"} 3
sglang:num_running_reqs{engine_type="unified",model_name="qwen",tp_rank="1",pp_rank="0"} 3
sglang:num_queue_reqs{engine_type="unified",model_name="qwen",tp_rank="0",pp_rank="0"} 2
sglang:token_usage{engine_type="unified",model_name="qwen",tp_rank="0",pp_rank="0"} 0.42
sglang:gen_throughput{engine_type="unified",model_name="qwen",tp_rank="0",pp_rank="0"} 88.5
sglang:cache_hit_rate{engine_type="unified",model_name="qwen",tp_rank="0",pp_rank="0"} 0.6
sglang:prompt_tokens_total{engine_type="unified",is_streaming="false",model_name="qwen"} 1000
sglang:generation_tokens_total{engine_type="unified",is_streaming="false",model_name="qwen"} %GEN%
"""

LMDEPLOY = """\
lmdeploy:num_requests_running{model_name="internlm",engine="0"} 4
lmdeploy:num_requests_running{model_name="internlm",engine="1"} 1
lmdeploy:num_requests_waiting{model_name="internlm",engine="0"} 7
lmdeploy:gpu_cache_usage_perc{model_name="internlm",engine="0"} 0.5
lmdeploy:gpu_cache_usage_perc{model_name="internlm",engine="1"} 0.3
lmdeploy:prompt_tokens_total{model_name="internlm",engine="0"} 10
lmdeploy:generation_tokens_total{model_name="internlm",engine="0"} 20
lmdeploy:prefix_cache_hit_rate{model_name="internlm",engine="0"} 0.25
lmdeploy:spec_decode_num_drafts_total{model_name="internlm",engine="0"} 10
lmdeploy:spec_decode_num_draft_tokens_total{model_name="internlm",engine="0"} 40
lmdeploy:spec_decode_num_accepted_tokens_total{model_name="internlm",engine="0"} 30
"""

TGI = """\
tgi_batch_current_size 5
tgi_queue_size 9
tgi_request_generated_tokens_sum 500
tgi_request_generated_tokens_count 10
tgi_request_input_length_sum 1000
tgi_request_mean_time_per_token_duration_sum 0.5
tgi_request_mean_time_per_token_duration_count 10
"""

TRITON = """\
nv_inference_request_success{model="ensemble",version="1"} 100
nv_inference_request_success{model="tensorrt_llm",version="1"} 100
nv_inference_pending_request_count{model="ensemble",version="1"} 2
nv_inference_queue_duration_us{model="ensemble",version="1"} 5000
nv_trt_llm_request_metrics{model="tensorrt_llm",request_type="active",version="1"} 6
nv_trt_llm_request_metrics{model="tensorrt_llm",request_type="waiting",version="1"} 1
nv_trt_llm_kv_cache_block_metrics{kv_cache_block_type="used",model="tensorrt_llm",version="1"} 30
nv_trt_llm_kv_cache_block_metrics{kv_cache_block_type="max",model="tensorrt_llm",version="1"} 120
"""

TRTLLM = """\
trtllm_request_success_total{model_name="llama"} 7
trtllm_kv_cache_utilization{model_name="llama"} 0.25
trtllm_kv_cache_hit_rate{model_name="llama"} 0.5
"""

RAY = """\
ray_serve_replica_processing_queries{application="llm",deployment="LLMServer",replica="r1"} 2
ray_serve_replica_processing_queries{application="llm",deployment="LLMServer",replica="r2"} 1
ray_serve_deployment_queued_queries{application="llm",deployment="LLMServer",handle="h",actor_id="a"} 4
ray_serve_deployment_request_counter_total{application="llm",deployment="LLMServer",replica="r1",route="/"} %REQ%
ray_serve_deployment_error_counter_total{application="llm",deployment="LLMServer",replica="r1",route="/",exception_type="X"} 0
ray_serve_deployment_processing_latency_ms_sum{application="llm",deployment="LLMServer",replica="r1",route="/"} %LSUM%
ray_serve_deployment_processing_latency_ms_count{application="llm",deployment="LLMServer",replica="r1",route="/"} %LCNT%
ray_serve_deployment_replica_healthy{application="llm",deployment="LLMServer",replica="r1"} 1
ray_serve_deployment_replica_healthy{application="llm",deployment="LLMServer",replica="r2"} 1
ray_serve_deployment_status{application="llm",deployment="LLMServer"} 6
ray_serve_deployment_status{application="llm",deployment="Router"} 2
ray_serve_application_status{application="llm"} 6
ray_vllm_num_requests_running{model_name="llama-3",WorkerId="w"} 3
ray_vllm_num_requests_waiting{model_name="llama-3",WorkerId="w"} 0
ray_vllm_kv_cache_usage_perc{model_name="llama-3",WorkerId="w"} 0.4
ray_vllm_generation_tokens_total{model_name="llama-3",WorkerId="w"} 100
ray_vllm_prompt_tokens_total{model_name="llama-3",WorkerId="w"} 50
"""

DASHBOARD = {
    "proxies": {"n1": "HEALTHY"},
    "applications": {
        "llm": {
            "status": "RUNNING", "message": "", "route_prefix": "/",
            "deployments": {
                "LLMServer": {"status": "HEALTHY", "replica_states": {"RUNNING": 2}, "message": ""},
                "Router": {"status": "UNHEALTHY", "replica_states": {"RUNNING": 0, "STARTING": 1},
                           "message": "replica failed health check"},
            },
        }
    },
}


def _client(routes: dict[str, object]) -> httpx.AsyncClient:
    """routes: url -> body (str -> text, dict -> json, int -> status code)."""
    def handler(request: httpx.Request) -> httpx.Response:
        body = routes.get(str(request.url).split("?")[0])
        if body is None:
            return httpx.Response(404)
        if isinstance(body, int):
            return httpx.Response(body)
        if isinstance(body, (dict, list)):
            return httpx.Response(200, json=body)
        return httpx.Response(200, text=body)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _target(name: str, stype: str, base="http://eng:8000/v1", **kw) -> dict:
    return {"name": name, "server_type": stype, "base_url": base, "api_key": None, "models": [], **kw}


async def _scrape(target: dict, routes: dict, now: float = 1000.0) -> dict:
    async with _client(routes) as c:
        return await servers.scrape_server(c, target, now=now)


# --------------------------------------------------------------------- types ----
def test_new_backend_types_and_aliases():
    assert BackendType("ray-serve") is BackendType.RAY_SERVE
    assert BackendType("Ray_Serve") is BackendType.RAY_SERVE
    assert BackendType("text-generation-inference") is BackendType.TGI
    assert BackendType("TensorRT-LLM") is BackendType.TRITON
    assert BackendType("llama.cpp") is BackendType.LLAMACPP
    with pytest.raises(ValueError):
        BackendType("not-an-engine")


def test_every_self_hosted_type_has_a_scraper():
    servers._register_engine_scrapers()
    for t in ("ray-serve", "sglang", "tgi", "triton", "lmdeploy", "nim", "kserve", "xinference",
              "localai", "custom", "vllm", "llamacpp", "ollama"):
        assert t in servers._SCRAPERS, t
    for cloud in ("openai", "anthropic", "google", "groq"):
        assert cloud not in servers._SCRAPERS


# -------------------------------------------------------------------- SGLang ----
async def test_sglang_rank0_gauges_rates_and_kv():
    t = _target("sg1", "sglang")
    first = await _scrape(t, {"http://eng:8000/metrics": SGLANG.replace("%GEN%", "100")}, now=1000.0)
    assert first["status"] == "ok" and first["kind"] == "sglang"
    assert first["running"] == 3            # tp_rank 1 repeats rank 0 and is not double counted
    assert first["waiting"] == 2
    assert first["kv_cache_pct"] == 42.0
    assert first["gen_tok_s"] is None       # counter exists: no rate before a second scrape
    assert first["eff_prefix_hit_pct"] == 60.0
    second = await _scrape(t, {"http://eng:8000/metrics": SGLANG.replace("%GEN%", "300")}, now=1010.0)
    assert second["gen_tok_s"] == pytest.approx(20.0)
    assert second["model_stats"]["qwen"]["out_tok_s"] == pytest.approx(20.0)


async def test_sglang_without_metrics_flag_says_how_to_fix():
    out = await _scrape(_target("sg2", "sglang"), {})
    assert out["status"] == "unsupported"
    assert "--enable-metrics" in out["error"]


# ------------------------------------------------------------------ LMDeploy ----
async def test_lmdeploy_dp_ranks_sum_requests_and_average_kv():
    out = await _scrape(_target("lmd", "lmdeploy", base="http://lm:23333"), {"http://lm:23333/metrics": LMDEPLOY})
    assert out["kind"] == "lmdeploy"
    assert out["running"] == 5
    assert out["waiting"] == 7
    assert out["kv_cache_pct"] == 40.0
    assert out["eff_prefix_hit_pct"] == 25.0
    assert out["eff_spec_enabled"] is True
    assert out["eff_spec_accept_pct"] == 75.0
    assert "internlm" in out["model_stats"]


# ----------------------------------------------------------------------- TGI ----
async def test_tgi_batch_queue_and_notes():
    out = await _scrape(_target("tgi", "tgi", base="http://tgi:8080"), {"http://tgi:8080/metrics": TGI})
    assert (out["running"], out["waiting"]) == (5, 9)
    assert out["kv_cache_pct"] is None
    assert "KV-cache" in out["metric_notes"]["kv_cache_pct"]


# -------------------------------------------------------------------- Triton ----
async def test_triton_reads_port_8002_and_trtllm_backend_gauges():
    out = await _scrape(_target("tr", "triton", base="http://triton:8000"),
                        {"http://triton:8002/metrics": TRITON})
    assert out["status"] == "ok" and out["kind"] == "triton"
    assert out["running"] == 6
    assert out["waiting"] == 1
    assert out["kv_cache_pct"] == 25.0
    assert set(out["model_stats"]) == {"ensemble", "tensorrt_llm"}
    assert out["model_stats"]["ensemble"]["waiting"] == 2


async def test_trtllm_serve_prometheus_path_fallback():
    out = await _scrape(_target("trt", "triton", base="http://trt:8000"),
                        {"http://trt:8000/prometheus/metrics": TRTLLM})
    assert out["kind"] == "trtllm"
    assert out["kv_cache_pct"] == 25.0
    assert out["eff_prefix_hit_pct"] == 50.0


async def test_explicit_metrics_url_wins_over_defaults():
    t = _target("tr2", "triton", base="http://triton:8000", metrics_url="triton-metrics:9002")
    out = await _scrape(t, {"http://triton-metrics:9002/metrics": TRITON})
    assert out["status"] == "ok"


# ----------------------------------------------------- custom / autodetect ----
async def test_custom_server_autodetects_engine_family():
    out = await _scrape(_target("anything", "custom", base="http://x:9000/v1"),
                        {"http://x:9000/metrics": SGLANG.replace("%GEN%", "1")})
    assert out["kind"] == "sglang"


async def test_nim_wrapping_vllm_parses_as_vllm():
    body = 'vllm:num_requests_running{model_name="m"} 2\nvllm:num_requests_waiting{model_name="m"} 1\n'
    out = await _scrape(_target("nim", "nim", base="http://nim:8000/v1"), {"http://nim:8000/metrics": body})
    assert out["kind"] == "vllm" and out["running"] == 2


async def test_unrecognised_metrics_are_unsupported_not_errors():
    out = await _scrape(_target("loc", "localai", base="http://la:8080"),
                        {"http://la:8080/metrics": "go_goroutines 12\n"})
    assert out["status"] == "unsupported"
    assert "no recognised" in out["error"]


async def test_unreachable_engine_is_unreachable():
    def boom(request):
        raise httpx.ConnectError("refused")
    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as c:
        out = await servers.scrape_server(c, _target("dead", "sglang"), now=1.0)
    assert out["status"] == "unreachable"


# ----------------------------------------------------------------- Ray Serve ----
def _ray_body(req: int, lsum: float, lcnt: int) -> str:
    return RAY.replace("%REQ%", str(req)).replace("%LSUM%", str(lsum)).replace("%LCNT%", str(lcnt))


async def test_ray_serve_needs_metrics_or_dashboard_url():
    out = await _scrape(_target("ray0", "ray-serve"), {})
    assert out["status"] == "unsupported"
    assert "metrics URL" in out["error"]


async def test_ray_serve_metrics_apps_deployments_and_serve_llm():
    t = _target("ray1", "ray-serve", metrics_url="http://head:8080")
    first = await _scrape(t, {"http://head:8080/metrics": _ray_body(100, 1000.0, 10)}, now=2000.0)
    assert first["status"] == "ok" and first["kind"] == "ray-serve"
    assert first["running"] == 3 and first["waiting"] == 4
    app = first["ray_apps"][0]
    assert app["name"] == "llm" and app["status"] == "RUNNING"
    deps = {d["name"]: d for d in app["deployments"]}
    assert deps["LLMServer"]["status"] == "HEALTHY"
    assert deps["LLMServer"]["replicas_healthy"] == 2
    assert deps["Router"]["status"] == "UNHEALTHY"
    assert first["ray_unhealthy_deployments"] == 1
    # Ray Serve LLM: vLLM engine metrics renamed back and parsed
    assert first["serve_llm"] is True
    assert first["kv_cache_pct"] == pytest.approx(40.0)
    assert "llama-3" in first["model_stats"]

    second = await _scrape(t, {"http://head:8080/metrics": _ray_body(160, 1600.0, 16)}, now=2010.0)
    dep = {d["name"]: d for d in second["ray_apps"][0]["deployments"]}["LLMServer"]
    assert dep["rps"] == pytest.approx(6.0)
    assert dep["latency_ms"] == pytest.approx(100.0)


async def test_ray_serve_multi_node_metrics_urls_are_merged():
    t = _target("ray2", "ray-serve", metrics_url="http://n1:8080, http://n2:8080")
    n1 = 'ray_serve_replica_processing_queries{application="a",deployment="D",replica="r1"} 2\n'
    n2 = 'ray_serve_replica_processing_queries{application="a",deployment="D",replica="r2"} 5\n'
    out = await _scrape(t, {"http://n1:8080/metrics": n1, "http://n2:8080/metrics": n2})
    assert out["running"] == 7


async def test_ray_serve_dashboard_status_overrides_and_survives_metrics_outage():
    t = _target("ray3", "ray-serve", metrics_url="http://head:8080", dashboard_url="head:8265")
    out = await _scrape(t, {"http://head:8265/api/serve/applications/": DASHBOARD})  # metrics 404
    assert out["status"] == "ok"
    assert out["ray_metrics_error"]
    deps = {d["name"]: d for d in out["ray_apps"][0]["deployments"]}
    assert deps["Router"]["status"] == "UNHEALTHY"
    assert deps["Router"]["replica_states"] == {"RUNNING": 0, "STARTING": 1}
    assert deps["Router"]["message"] == "replica failed health check"
    assert deps["LLMServer"]["replicas_healthy"] == 2
    assert out["ray_unhealthy_deployments"] == 1


async def test_ray_serve_dashboard_only():
    t = _target("ray4", "ray-serve", dashboard_url="http://head:8265")
    out = await _scrape(t, {"http://head:8265/api/serve/applications/": DASHBOARD})
    assert out["status"] == "ok" and out["ray_apps"][0]["status"] == "RUNNING"


def test_metrics_urls_parsing():
    t = {"metrics_url": "a:1, https://b:2/custom  c:3"}
    assert engines.metrics_urls(t, ["d"]) == ["http://a:1/metrics", "https://b:2/custom", "http://c:3/metrics"]
    assert engines.metrics_urls({"metrics_url": ""}, ["d"]) == ["d"]


def test_rate_state_cleanup_for_departed_pods():
    servers._prev_counters["k8s:c/ns/old"] = (1.0, 1.0, 1.0)
    servers._prev_counters["k8s:c/ns/live"] = (1.0, 1.0, 1.0)
    servers._eff_prev["k8s:c/ns/old:itl"] = {"hs": 1.0}
    servers._eff_prev["k8s:c/ns/live:itl"] = {"hs": 1.0}
    servers.drop_rate_state("k8s:c/", {"k8s:c/ns/live"})
    assert "k8s:c/ns/old" not in servers._prev_counters
    assert "k8s:c/ns/live" in servers._prev_counters
    assert "k8s:c/ns/old:itl" not in servers._eff_prev
    assert "k8s:c/ns/live:itl" in servers._eff_prev


# ---------------------------------------------------------------- federation ----
async def test_triton_model_list_falls_back_to_repository_index():
    from llm_gateway.services.federation_service import fetch_models_from_backend

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/repository/index" and request.method == "POST":
            return httpx.Response(200, json=[{"name": "ensemble", "state": "READY"}, {"name": "tensorrt_llm"}])
        return httpx.Response(404)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        models = await fetch_models_from_backend(c, "http://triton:8000", BackendType.TRITON)
    assert models == ["ensemble", "tensorrt_llm"]


async def test_new_openai_compatible_types_use_v1_models():
    from llm_gateway.services.federation_service import fetch_models_from_backend

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "m1"}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        for t in (BackendType.SGLANG, BackendType.RAY_SERVE, BackendType.LMDEPLOY, BackendType.NIM):
            assert await fetch_models_from_backend(c, "http://e:8000", t) == ["m1"]


async def test_ray_serve_and_other_engines_populate_loaded_models():
    t_ray_llm = _target("ray-llm", "ray-serve", metrics_url="http://head:8080")
    out_llm = await _scrape(t_ray_llm, {"http://head:8080/metrics": _ray_body(10, 100.0, 2)}, now=3000.0)
    assert out_llm["loaded_models"] == [{"name": "llama-3"}]

    dash_with_cfg = {
        "applications": {
            "kokoro": {
                "status": "RUNNING",
                "deployments": {
                    "KokoroTTS": {"status": "HEALTHY", "replica_states": {"RUNNING": 2}},
                },
            },
            "llm_app": {
                "status": "RUNNING",
                "deployments": {
                    "VLLMDeployment": {
                        "status": "HEALTHY",
                        "replica_states": {"RUNNING": 1},
                        "deployment_config": {"user_config": {"model_id": "meta-llama/Llama-3.1-8B"}},
                    },
                    "Router": {"status": "HEALTHY"},
                },
            },
        }
    }
    t_ray_dash = _target("ray-dash", "ray-serve", dashboard_url="http://head:8265")
    out_dash = await _scrape(t_ray_dash, {"http://head:8265/api/serve/applications/": dash_with_cfg}, now=3000.0)
    assert [m["name"] for m in out_dash["loaded_models"]] == ["KokoroTTS", "meta-llama/Llama-3.1-8B"]
    assert "Router" not in out_dash["model_stats"]

    t_tgi = _target("tgi-1", "tgi")
    tgi_metrics = "tgi_queue_size 1\ntgi_batch_current_size 2\n"
    out_tgi = await _scrape(t_tgi, {
        "http://eng:8000/metrics": tgi_metrics,
        "http://eng:8000/v1/models": {"data": [{"id": "mistral-7b"}]},
    }, now=3000.0)
    assert out_tgi["loaded_models"] == [{"name": "mistral-7b"}]


RAY_REPLICA_DASH = {"applications": {"kokoro": {"status": "RUNNING", "route_prefix": "/tts", "deployments": {
    "KokoroTTS": {"status": "HEALTHY", "target_num_replicas": 3, "replicas": [
        {"replica_id": "r1", "state": "RUNNING", "node_ip": "10.7.10.25", "pid": 101, "start_time_s": 1.0},
        {"replica_id": "r2", "state": "RUNNING", "node_ip": "10.7.10.26", "pid": 102, "start_time_s": 2.0},
        {"replica_id": "r3", "state": "STARTING", "node_ip": "10.7.10.26", "pid": 103, "start_time_s": 3.0},
    ]}}}}}


async def test_ray_serve_dashboard_auto_probe_and_replicas():
    t = _target("kokoro", "ray-serve", base="http://10.7.10.25:8002/tts")
    out = await _scrape(t, {"http://10.7.10.25:8265/api/serve/applications/": RAY_REPLICA_DASH})
    assert out["status"] == "ok" and out["ray_dashboard_url"] == "http://10.7.10.25:8265"
    dep = out["ray_apps"][0]["deployments"][0]
    assert dep["replicas_target"] == 3 and dep["replicas_healthy"] == 2
    assert dep["replica_states"] == {"RUNNING": 2, "STARTING": 1}
    assert [r["node_ip"] for r in dep["replicas"]] == ["10.7.10.25", "10.7.10.26", "10.7.10.26"]


async def test_ray_serve_without_dashboard_still_unsupported():
    out = await _scrape(_target("ray9", "ray-serve", base="http://h:8002"), {})
    assert out["status"] == "unsupported" and ":8265" in out["error"]
