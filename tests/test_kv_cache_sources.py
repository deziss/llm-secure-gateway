"""KV-cache usage: the gateway's own scrape first, the GPU agent's reading as a fallback."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from llm_gateway.observability import api
from llm_gateway.observability.collect import gpu, poller, servers


def _snap(util, model="qwen", port=8000, confidence="direct"):
    return {"engine": "vllm", "model": model, "port": port,
            "cache": {"utilization": util}, "collection": {"confidence": confidence}}


def _host(*rows, name="gpu-a", status="ok", age_s=0, url="http://10.0.0.5:9835"):
    fetched = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    return {"name": name, "url": url, "status": status, "fetched_at": fetched.isoformat(),
            "inference": gpu.parse_inference({"inference": list(rows)})}


def _srv(name="a", url="https://proxy.example.com/v1", models=("qwen",), kv=None, **extra):
    return {"name": name, "url": url, "models": list(models), "gpu_host": "gpu-a",
            "kv_cache_pct": kv, "model_stats": {}, **extra}


def test_parse_inference_keeps_only_direct_ratios():
    rows = gpu.parse_inference({"inference": [
        _snap(0.374), _snap(1.7), _snap(None), _snap(0.5, confidence="inferred"), "junk", {}]})
    assert [r["kv_cache_pct"] for r in rows] == [37.4]
    assert gpu.parse_inference({}) == gpu.parse_inference({"inference": None}) == []


def test_agent_fills_a_missing_value_and_the_scrape_wins():
    blank, scraped = _srv(), _srv(name="b", models=["llama"], kv=12.0)
    gpu.apply_agent_kv([blank, scraped], [_host(_snap(0.374), _snap(0.9, "llama", 8001))])
    assert (blank["kv_cache_pct"], blank["kv_cache_source"]) == (37.4, "agent")
    assert scraped["kv_cache_pct"] == 12.0 and "kv_cache_source" not in scraped


def test_zero_percent_is_a_reading_not_a_blank():
    srv = _srv()
    gpu.apply_agent_kv([srv], [_host(_snap(0.0))])
    assert srv["kv_cache_pct"] == 0.0


def test_agent_value_disappears_with_its_source():
    srv = _srv(model_stats={"qwen": {"kv_cache_pct": None, "running": 1}})
    gpu.apply_agent_kv([srv], [_host(_snap(0.4))])
    assert srv["model_stats"]["qwen"]["kv_cache_pct"] == 40.0
    gpu.apply_agent_kv([srv], [_host(_snap(0.4), status="unreachable")])
    assert srv["kv_cache_pct"] is None and srv["model_stats"]["qwen"]["kv_cache_pct"] is None
    gpu.apply_agent_kv([srv], [_host(_snap(0.4), age_s=600)])  # push host gone silent
    assert srv["kv_cache_pct"] is None


def test_same_model_twice_needs_a_port_to_tell_apart():
    host = _host(_snap(0.2, port=8000), _snap(0.8, port=8001))
    a, b = _srv("a"), _srv("b")
    gpu.apply_agent_kv([a, b], [host])
    assert a["kv_cache_pct"] is None and b["kv_cache_pct"] is None
    a, b = _srv("a", "http://10.0.0.5:8000/v1"), _srv("b", "http://10.0.0.5:8001/v1")
    gpu.apply_agent_kv([a, b], [host])
    assert (a["kv_cache_pct"], b["kv_cache_pct"]) == (20.0, 80.0)


def test_unrelated_engine_is_not_borrowed():
    srv, other = _srv(models=["llama"]), _srv("b", models=["mistral"])
    gpu.apply_agent_kv([srv, other], [_host(_snap(0.4))])
    assert srv["kv_cache_pct"] is None and other["kv_cache_pct"] is None


def test_note_is_dropped_once_there_is_a_value():
    srv = _srv(metric_notes={"kv_cache_pct": "why it is blank", "itl_ms": "x"}, kv=5.0)
    assert api._notes_with_deploy(srv) == {"itl_ms": "x"}
    assert srv["metric_notes"]["kv_cache_pct"]  # the stored notes are not mutated


async def _scrape(server_type, handler):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await servers.scrape_server(client, {
            "name": "s", "base_url": "http://s.invalid:8000/v1", "server_type": server_type, "models": ["m"]})


async def test_data_parallel_ranks_are_averaged_not_summed():
    text = "".join(f'vllm:kv_cache_usage_perc{{model_name="m",engine="{i}"}} {v}\n'
                   f'vllm:num_requests_running{{model_name="m",engine="{i}"}} 2\n'
                   for i, v in enumerate((0.7, 0.5)))
    stat = await _scrape("vllm", lambda r: httpx.Response(200, text=text))
    assert stat["kv_cache_pct"] == pytest.approx(60.0)
    assert stat["model_stats"]["m"]["kv_cache_pct"] == pytest.approx(60.0)
    assert stat["running"] == 4


async def test_llamacpp_ratio_is_used_when_the_build_exports_it():
    stat = await _scrape("llamacpp", lambda r: httpx.Response(
        200, text="llamacpp:requests_processing 1\nllamacpp:kv_cache_usage_ratio 0.25\n"))
    assert stat["kv_cache_pct"] == 25.0 and "kv_cache_pct" not in stat["metric_notes"]


@pytest.mark.parametrize("code,status", [(404, "unsupported"), (405, "unsupported"), (500, "unreachable")])
async def test_missing_metrics_endpoint_is_not_an_outage(code, status):
    stat = await _scrape("vllm", lambda r: httpx.Response(code))
    assert stat["status"] == status and str(code) in stat["error"]


async def test_poll_uses_the_agent_when_metrics_are_hidden(monkeypatch):
    for store in (poller._servers, poller._hosts, poller._backoff):
        store.clear()
    monkeypatch.setenv("GPU_AGENT_TOKEN", "t")

    async def config():
        return ([{"name": "a", "server_type": "vllm", "base_url": "http://vllm.invalid/v1", "api_key": None,
                  "models": ["qwen"], "gpu_host": "gpu-a", "gpu_indices": None}],
                [{"name": "gpu-a", "url": "http://agent.invalid:9835", "source": "agent", "enabled": True}], {})

    def handler(request):
        if request.url.path == "/v1/gpu":
            return httpx.Response(200, json={"gpus": [], "engines": [], "inference": [_snap(0.374)]})
        return httpx.Response(404)

    monkeypatch.setattr(poller, "_read_config", config)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await poller.poll_once(interval=1.0, client=client)
    row = api.with_server_rows([], poller.get_snapshot()["servers"])[0]
    assert row["kv_cache_pct"] == 37.4 and row["server_status"] == "unsupported"
