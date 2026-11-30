"""Poller: one overall deadline per tick, DB closed before I/O, backoff, circuit skip, GPU agent."""
import asyncio
import time

import httpx
import pytest

from llm_gateway.observability.collect import gpu, poller, servers

VLLM_TEXT = """vllm:num_requests_running{model_name="qwen"} 3
vllm:num_requests_waiting{model_name="qwen"} 1
vllm:kv_cache_usage_perc{model_name="qwen"} 0.42
vllm:generation_tokens_total{model_name="qwen"} 1000
vllm:prompt_tokens_total{model_name="qwen"} 500
"""


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    poller._servers.clear()
    poller._hosts.clear()
    poller._backoff.clear()
    poller._targets.clear()
    monkeypatch.setenv("OBS_POLL_INTERVAL", "1")
    monkeypatch.delenv("GPU_AGENT_TOKEN", raising=False)
    yield


def _server(name, url, gpu_host=None, models=("m",), stype="vllm"):
    return {"name": name, "server_type": stype, "base_url": url, "api_key": None,
            "models": list(models), "gpu_host": gpu_host, "gpu_indices": None}


def _config(targets, hosts=(), state=None):
    async def fake_read():
        if state is not None:
            state["config_done"] = True
        return list(targets), list(hosts), {}
    return fake_read


async def test_black_holed_targets_cannot_stall_the_tick(monkeypatch):
    """Three backends that never answer: the tick must end at the 0.8 x interval deadline."""
    state = {"config_done": False, "io_before_config": False}

    async def blackhole(request):
        if not state["config_done"]:
            state["io_before_config"] = True  # DB session must be closed before any I/O
        await asyncio.sleep(30)

    targets = [_server(f"slow-{i}", f"http://blackhole-{i}.invalid:8000") for i in range(3)]
    monkeypatch.setattr(poller, "_read_config", _config(targets, state=state))
    client = httpx.AsyncClient(transport=httpx.MockTransport(blackhole))

    t0 = time.monotonic()
    await poller.poll_once(interval=1.0, client=client)
    elapsed = time.monotonic() - t0
    await client.aclose()

    assert elapsed < 1.5, f"tick took {elapsed:.2f}s, deadline is 0.8s"
    assert state["io_before_config"] is False
    snap = {s["name"]: s for s in poller.get_snapshot()["servers"]}
    assert set(snap) == {"slow-0", "slow-1", "slow-2"}
    assert all(s["status"] == "unreachable" and "deadline" in s["error"] for s in snap.values())
    assert all(f"server:slow-{i}" in poller._backoff for i in range(3))


async def test_backoff_skips_target_until_next_attempt(monkeypatch):
    clock = {"now": 100.0}
    monkeypatch.setattr(poller, "_clock", lambda: clock["now"])
    calls = {"n": 0}

    async def failing(request):
        calls["n"] += 1
        return httpx.Response(500)

    monkeypatch.setattr(poller, "_read_config", _config([_server("flaky", "http://flaky.invalid:8000")]))
    client = httpx.AsyncClient(transport=httpx.MockTransport(failing))

    await poller.poll_once(interval=1.0, client=client)          # attempt 1 -> fails, next_at = 101
    assert calls["n"] == 1
    assert poller.get_snapshot()["servers"][0]["status"] == "unreachable"

    clock["now"] = 100.5
    await poller.poll_once(interval=1.0, client=client)          # still backing off: no request
    assert calls["n"] == 1
    assert poller.get_snapshot()["servers"][0]["status"] == "backoff"

    clock["now"] = 101.5
    await poller.poll_once(interval=1.0, client=client)          # attempt 2 -> next delay 2 s
    assert calls["n"] == 2
    clock["now"] = 102.5
    await poller.poll_once(interval=1.0, client=client)          # 102.5 < 103.5: skipped
    assert calls["n"] == 2
    await client.aclose()


async def test_open_circuit_is_skipped_without_request(monkeypatch):
    class Open:
        def is_open(self, url):
            return True

    hit = {"n": 0}

    async def handler(request):
        hit["n"] += 1
        return httpx.Response(200, text=VLLM_TEXT)

    monkeypatch.setattr(poller, "get_circuit_breaker", lambda: Open())
    monkeypatch.setattr(poller, "_read_config", _config([_server("tripped", "http://tripped.invalid:8000")]))
    await poller.poll_once(interval=1.0, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert hit["n"] == 0
    assert poller.get_snapshot()["servers"][0]["status"] == "circuit_open"


async def test_vllm_scrape_and_counter_rate(monkeypatch):
    counter = {"gen": 1000.0}

    def text():
        return VLLM_TEXT.replace("1000", str(int(counter["gen"])))

    async def handler(request):
        assert request.url.path == "/metrics"
        return httpx.Response(200, text=text())

    target = _server("vllm-rate", "http://vllm-rate.invalid:8000/v1")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    first = await servers.scrape_server(client, target, now=100.0)
    assert first["status"] == "ok" and first["running"] == 3 and first["waiting"] == 1
    assert first["kv_cache_pct"] == pytest.approx(42.0)
    assert first["gen_tok_s"] is None  # no previous sample yet

    counter["gen"] = 1600.0
    second = await servers.scrape_server(client, target, now=110.0)
    assert second["gen_tok_s"] == pytest.approx(60.0)  # (1600-1000)/10 s
    await client.aclose()


async def test_unsupported_and_unknown_types_do_not_error(monkeypatch):
    async def handler(request):
        return httpx.Response(200, text="<html>no metrics here</html>")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = await servers.scrape_server(client, _server("openai-x", "http://x", stype="openai"), now=1.0)
    assert out["status"] == "unsupported"
    out = await servers.scrape_server(client, _server("vllm-html", "http://y"), now=1.0)
    assert out["status"] == "unsupported" and "vllm" in out["error"]
    await client.aclose()


async def test_agent_host_is_read_with_token_and_processes_attributed(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_TOKEN", "tok-123")
    seen = {}

    async def handler(request):
        if request.url.path == "/v1/gpu":
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(200, json={"gpus": [{
                "index": 0, "uuid": "GPU-0", "name": "A100", "vendor": "nvidia", "util_pct": 90,
                "mem_used_mib": 20000, "mem_total_mib": 81920,
                "processes": [{"pid": 11, "name": "VLLM::Worker", "used_mib": 19000,
                               "model_hint": "Qwen/Qwen2.5-7B", "container_id": None}],
            }]})
        if request.url.host == "vllm-a.invalid":
            return httpx.Response(200, text=VLLM_TEXT)
        return httpx.Response(404)

    targets = [_server("vllm-a", "http://vllm-a.invalid:8000", gpu_host="gpu-a", models=["Qwen/Qwen2.5-7B"])]
    hosts = [{"name": "gpu-a", "url": "http://gpu-a.invalid:9400", "source": "agent", "enabled": True}]
    monkeypatch.setattr(poller, "_read_config", _config(targets, hosts))
    await poller.poll_once(interval=1.0, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    assert seen["auth"] == "Bearer tok-123"
    snap = poller.get_snapshot()
    host = snap["gpu_hosts"][0]
    assert host["status"] == "ok" and host["gpus"][0]["processes"][0]["server"] == "vllm-a"
    srv = snap["servers"][0]
    gpus, how = gpu.server_gpus(srv, snap["gpu_hosts"])
    assert how == "process" and gpus[0]["index"] == 0


async def test_agent_engines_block_is_stored_and_survives_backoff(monkeypatch):
    """The engines block is what credits an opaque runner's VRAM to a model, so it must be
    stored per host and kept while the host is backed off (else model rows go blank on any
    transient agent hiccup)."""
    monkeypatch.setenv("GPU_AGENT_TOKEN", "tok-123")
    payload = {"gpus": [{"index": 0, "uuid": "GPU-0", "name": "A", "vendor": "nvidia",
                         "util_pct": 1.0, "mem_used_mib": 10, "mem_total_mib": 100,
                         "processes": [{"pid": 41, "name": "ollama_llama_server",
                                        "used_mib": 9, "engine": "ollama",
                                        "model_hints": []}]}],
               "engines": [{"kind": "ollama", "name": "ollama-11434", "pids": [41],
                            "ports": [11434], "urls": ["http://127.0.0.1:11434"],
                            "models": ["qwen2.5:7b"], "model_source": "api",
                            "runtime": None, "metrics_path": None}],
               "engines_error": None}
    state = {"fail": False}

    async def handler(request):
        if state["fail"]:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json=payload)

    hosts = [{"name": "gpu-eng", "url": "http://gpu-eng.invalid:9835", "source": "agent",
              "enabled": True}]
    monkeypatch.setattr(poller, "_read_config", _config([], hosts))
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    await poller.poll_once(interval=1.0, client=client, kinds={"gpu"}, reuse_config=False)
    host = poller.get_snapshot()["gpu_hosts"][0]
    assert host["status"] == "ok"
    assert [e["kind"] for e in host["engines"]] == ["ollama"]
    assert host["engines"][0]["models"] == ["qwen2.5:7b"]

    state["fail"] = True
    await poller.poll_once(interval=1.0, client=client, kinds={"gpu"}, reuse_config=False)
    host = poller.get_snapshot()["gpu_hosts"][0]
    assert host["status"] != "ok"
    assert [e["kind"] for e in host.get("engines") or []] == ["ollama"]
    # the carried engines block still attributes the process to the model's server
    gpu.attribute_processes([{"name": "ollama-a", "models": ["Qwen2.5:7B"],
                              "gpu_host": "gpu-eng"}], [host])
    proc = host["gpus"][0]["processes"][0]
    assert proc["engine"] == "ollama" and proc["server"] == "ollama-a"
    await client.aclose()


async def test_agent_without_token_is_unsupported_not_a_crash(monkeypatch):
    hosts = [{"name": "gpu-b", "url": "http://gpu-b.invalid:9400", "source": "agent", "enabled": True}]
    monkeypatch.setattr(poller, "_read_config", _config([], hosts))
    await poller.poll_once(interval=1.0, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: None)))
    assert poller.get_snapshot()["gpu_hosts"][0]["status"] == "unsupported"


async def test_disabled_host_is_not_polled(monkeypatch):
    hits = {"n": 0}

    async def handler(request):
        hits["n"] += 1
        return httpx.Response(200, text="")

    hosts = [{"name": "off", "url": "http://off.invalid:9400", "source": "dcgm", "enabled": False}]
    monkeypatch.setattr(poller, "_read_config", _config([], hosts))
    await poller.poll_once(interval=1.0, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert hits["n"] == 0
    assert poller.get_snapshot()["gpu_hosts"][0]["status"] == "disabled"


async def test_gpu_host_preserves_previous_gpus_on_failure(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_TOKEN", "tok-123")
    state = {"fail": False}

    async def handler(request):
        if state["fail"]:
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(200, json={"gpus": [{
            "index": 0, "uuid": "GPU-0", "name": "H100", "vendor": "nvidia", "util_pct": 50,
            "mem_used_mib": 40000, "mem_total_mib": 81920,
            "processes": [],
        }]})

    hosts = [{"name": "wardha-test", "url": "http://wardha-test.invalid:9835", "source": "agent", "enabled": True}]
    monkeypatch.setattr(poller, "_read_config", _config([], hosts))
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    # Tick 1: Success
    await poller.poll_once(interval=1.0, client=client)
    snap1 = poller.get_snapshot()["gpu_hosts"][0]
    assert snap1["status"] == "ok"
    assert len(snap1["gpus"]) == 1
    orig_fetched_at = snap1["fetched_at"]

    # Tick 2: Transient failure (timeout)
    state["fail"] = True
    await poller.poll_once(interval=1.0, client=client)
    snap2 = poller.get_snapshot()["gpu_hosts"][0]
    assert snap2["status"] == "unreachable"
    assert snap2["error"] == "timeout"
    assert len(snap2["gpus"]) == 1  # GPUs are preserved!
    assert snap2["fetched_at"] == orig_fetched_at  # Last successful fetched_at is preserved!
    await client.aclose()


async def test_gpu_fast_tick_does_not_touch_model_servers(monkeypatch):
    """poll_once(kinds={"gpu"}) refreshes hosts only. The agent answers from its
    cache, so the fast cadence must never cost a request to a model server."""
    monkeypatch.setenv("GPU_AGENT_TOKEN", "tok-123")
    seen = []

    async def handler(request):
        seen.append(str(request.url))
        if str(request.url).endswith("/v1/gpu"):
            return httpx.Response(200, json={"gpus": []})
        return httpx.Response(200, text=VLLM_TEXT)

    targets = [_server("busy", "http://busy.invalid:8000")]
    hosts = [{"name": "wardha-test", "url": "http://wardha-test.invalid:9835", "source": "agent", "enabled": True}]
    monkeypatch.setattr(poller, "_read_config", _config(targets, hosts))
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    await poller.poll_once(interval=5.0, client=client)          # full tick: both probed
    seen.clear()
    await poller.poll_once(interval=2.0, client=client, kinds=frozenset({"gpu"}))
    assert seen == ["http://wardha-test.invalid:9835/v1/gpu"]
    await client.aclose()


async def test_gpu_fast_tick_reuses_config_without_a_db_read(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_TOKEN", "tok-123")
    calls = {"n": 0}
    real = _config([], [{"name": "h", "url": "http://h.invalid:9835", "source": "agent", "enabled": True}])

    async def counting_read():
        calls["n"] += 1
        return await real()

    monkeypatch.setattr(poller, "_read_config", counting_read)
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"gpus": []})))

    await poller.poll_once(interval=5.0, client=client)
    await poller.poll_once(interval=2.0, client=client, kinds=frozenset({"gpu"}), reuse_config=True)
    await poller.poll_once(interval=2.0, client=client, kinds=frozenset({"gpu"}), reuse_config=True)
    assert calls["n"] == 1                       # only the full tick read the DB
    await client.aclose()


def test_gpu_interval_defaults_shorter_than_server_interval(monkeypatch):
    monkeypatch.delenv("OBS_GPU_POLL_INTERVAL", raising=False)
    monkeypatch.setenv("OBS_POLL_INTERVAL", "5")
    assert poller._gpu_interval() == 2.0
    monkeypatch.setenv("OBS_POLL_INTERVAL", "1")   # never longer than the full tick
    assert poller._gpu_interval() == 1.0
    monkeypatch.setenv("OBS_POLL_INTERVAL", "10")
    monkeypatch.setenv("OBS_GPU_POLL_INTERVAL", "abc")
    assert poller._gpu_interval() == 2.0
    monkeypatch.setenv("OBS_GPU_POLL_INTERVAL", "4")
    assert poller._gpu_interval() == 4.0


def test_advance_never_accumulates_drift_or_busy_loops():
    assert poller._advance(10.0, 5.0, 10.4) == 15.0      # fixed grid, drift-free
    assert poller._advance(10.0, 5.0, 15.0) == 20.0
    assert poller._advance(10.0, 5.0, 47.0) == 52.0      # far behind: snap, do not catch up


async def test_revision_moves_when_new_data_is_written(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_TOKEN", "tok-123")
    hosts = [{"name": "h", "url": "http://h.invalid:9835", "source": "agent", "enabled": True}]
    monkeypatch.setattr(poller, "_read_config", _config([], hosts))
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"gpus": []})))
    start = poller.revision()
    await poller.poll_once(interval=5.0, client=client)
    after_first = poller.revision()
    assert after_first > start
    poller._backoff["gpu:h"] = {"failures": 1, "next_at": poller._clock() + 1e6, "error": "x"}
    await poller.poll_once(interval=5.0, client=client)   # carried data: nothing new
    assert poller.revision() == after_first
    await client.aclose()
