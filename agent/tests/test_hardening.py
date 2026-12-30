"""Regression tests: loopback-only HTTP, poll-thread stalls, shutdown, and odd driver values."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from llm_gpu_agent import loopback
from llm_gpu_agent.app import AgentState, metrics_text
from llm_gpu_agent.collect import AmdCollector, NvidiaCollector
from llm_gpu_agent.inference import collector as inf
from llm_gpu_agent.push import DiskSpool, _default_http_sender, _PushWorker
from llm_gpu_agent.workload import RuntimeProbe


@pytest.fixture
def serve():
    """serve(handler) -> (base_url, seen); seen holds (method, path, Authorization) per request."""
    servers = []

    def start(respond):
        seen: list = []

        class Handler(BaseHTTPRequestHandler):
            def _any(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                code, headers, body = respond(self.path)
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _any

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}", seen

    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def wait_for(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return False


# ------------------------------------------------------------ outbound HTTP --
def test_loopback_get_does_not_follow_redirects(serve):
    target, target_seen = serve(lambda _p: (200, {}, b"secret"))
    base, _ = serve(lambda _p: (302, {"Location": target + "/x"}, b""))
    with pytest.raises(OSError):
        loopback.get(base + "/metrics", 2.0)
    assert target_seen == []


def test_loopback_get_rejects_remote_hosts_and_large_bodies(serve):
    with pytest.raises(ValueError):
        loopback.get("http://169.254.169.254/latest", 1.0)
    base, _ = serve(lambda _p: (200, {}, b"x" * 100))
    with pytest.raises(ValueError):
        loopback.get(base, 2.0, max_bytes=99)


def test_loopback_get_ignores_http_proxy(serve):
    base, _ = serve(lambda _p: (200, {}, b"direct"))
    code = f"from llm_gpu_agent import loopback; print(loopback.get({base!r}, 2.0).decode())"
    env = {**os.environ, "http_proxy": "http://127.0.0.1:1", "no_proxy": "", "NO_PROXY": ""}
    res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert res.stdout.strip() == "direct", res.stderr


def test_push_does_not_forward_the_token_on_redirect(serve):
    other, other_seen = serve(lambda _p: (200, {}, b"{}"))
    base, _ = serve(lambda _p: (302, {"Location": other + "/steal"}, b""))
    status, _body = _default_http_sender(2.0)(base + "/ingest", b"{}", {"Authorization": "Bearer tok"})
    assert status == 302  # the worker treats this as "retry", so the batch is kept
    assert other_seen == []


# ---------------------------------------------------------------- push/spool --
def _worker(tmp_path, sender=None, samples=0):
    state = AgentState("t", "h", seq_start=0)
    for _ in range(samples):
        state.set({"gpus": []})
    return _PushWorker(state, "http://gw/ingest", "tok", "h", spool_dir=tmp_path / "spool",
                       sender=sender or (lambda *_a: (200, b"{}")))


def test_batch_too_large_is_split_not_dropped(tmp_path):
    import gzip
    import json
    delivered = []

    def sender(_url, body, _headers):
        doc = json.loads(gzip.decompress(body))
        if len(doc["samples"]) > 2:
            return 413, b""
        delivered.append((doc["seq"], [s["seq"] for s in doc["samples"]]))
        return 200, b"{}"

    worker = _worker(tmp_path, sender, samples=5)
    worker.flush_once()
    assert [s for _, seqs in delivered for s in seqs] == [1, 2, 3, 4, 5]
    assert all(seq == max(seqs) for seq, seqs in delivered)
    assert worker.spool.count() == 0


def test_stop_spools_samples_still_in_memory(tmp_path):
    sent = []
    worker = _worker(tmp_path, lambda *a: sent.append(a) or (200, b"{}"), samples=3)
    worker.stop()
    worker.run()
    assert sent == [] and worker.spool.count() == 1


def test_spool_survives_leftover_tmp_and_write_errors(tmp_path, monkeypatch):
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir(mode=0o700)
    (spool_dir / f".tmp_{os.getpid()}_1.json").write_text("half")
    spool = DiskSpool(spool_dir)
    assert spool.enqueue({"seq": 1}) is True

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("llm_gpu_agent.push.os.replace", full)
    assert spool.enqueue({"seq": 2}) is False
    assert not list(spool_dir.glob(".tmp_*"))


# ---------------------------------------------------------------- app state --
def test_pull_only_state_keeps_no_history():
    state = AgentState("t", "h", max_queue=0)
    state.set({"gpus": []})
    assert state.samples == 1 and state.drain_samples() == []


def test_readyz_body_agrees_with_its_status():
    state = AgentState("t", "h", poll_interval=0.1)
    state.set({"gpus": []})
    state._last_sample -= 60
    ok, body = state.readiness()
    assert ok is False and body["ok"] is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_sigterm_exits_cleanly():
    env = {**os.environ, "GPU_AGENT_TOKEN": "t", "GPU_AGENT_DOCKER": "off", "LOG_LEVEL": "INFO"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "llm_gpu_agent", "--host", "127.0.0.1", "--port", "0",
         "--no-nvidia", "--no-amd"],
        env=env, stderr=subprocess.PIPE, text=True)
    try:
        for line in proc.stderr:
            if " on 127.0.0.1:" in line:
                break
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
    finally:
        proc.kill()
        proc.stderr.close()


# ---------------------------------------------------------------- inference --
def test_inference_refresh_never_blocks_the_poll_loop():
    release = threading.Event()
    calls = []

    def slow(engines, host):
        calls.append(host)
        release.wait(5)
        return [{"engine": "vllm"}]

    cached = inf.CachedInferenceCollector(collect=slow)
    started = time.monotonic()
    for _ in range(3):
        assert cached.collect([], "h") == []
    assert time.monotonic() - started < 1.0
    release.set()
    assert wait_for(lambda: cached.collect([], "h") == [{"engine": "vllm"}])
    assert calls == ["h"]  # one refresh in flight, and the result is cached


def test_empty_inference_result_is_cached_too():
    calls = []
    cached = inf.CachedInferenceCollector(collect=lambda *_a: calls.append(1) or [])
    cached.collect([], "h")
    assert wait_for(lambda: not cached._refreshing)
    cached.collect([], "h")
    assert len(calls) == 1


def test_metrics_are_found_on_a_later_port():
    def fetch(url, _timeout):
        if ":5000/" in url:
            raise OSError("not http")
        return "vllm:num_requests_running 2\n"

    snaps = inf.collect_inference_snapshots([{"kind": "vllm", "ports": [5000, 8000]}], "h", fetcher=fetch)
    assert snaps[0]["scheduler"]["running_requests"] == 2


def test_vllm_real_metric_names_and_data_parallel_engines():
    text = "\n".join([
        'vllm:num_requests_running{engine="0",model_name="m"} 3',
        'vllm:num_requests_running{engine="1",model_name="m"} 4',
        'vllm:kv_cache_usage_perc{engine="0",model_name="m"} 0.2',
        'vllm:kv_cache_usage_perc{engine="1",model_name="m"} 0.6',
        'vllm:prompt_tokens_total{model_name="m"} 100',
        'vllm:prompt_tokens_cached_total{model_name="m"} 25',
        'vllm:num_preemptions_total{model_name="m"} 2',
        'vllm:num_preemptions{model_name="m"} 2',
        'vllm:num_requests_waiting{model_name="m"} +Inf',
    ])
    snap = inf.parse_engine_metrics("vllm", text, host_id="h")[0]
    assert snap["scheduler"]["running_requests"] == 7
    assert snap["scheduler"]["waiting_requests"] is None
    assert snap["cache"]["utilization"] == pytest.approx(0.4)
    assert snap["cache"]["preemption_count"] == 2
    assert snap["prefix_cache"]["token_reuse_ratio"] == 0.25


def test_label_values_may_contain_braces():
    samples = inf.parse_prom_text('m{cfg="{a:1}",model_name="x"} 5')
    assert samples == [("m", {"cfg": "{a:1}", "model_name": "x"}, 5.0)]


# ------------------------------------------------------------- GPU backends --
class _Amdsmi:
    class AmdSmiTemperatureMetric:
        CURRENT = 0

    class AmdSmiTemperatureType:
        HOTSPOT, EDGE = 1, 0

    def amdsmi_init(self): pass
    def amdsmi_get_processor_handles(self): return ["h0"]
    def amdsmi_get_gpu_activity(self, h): return {"gfx_activity": "N/A"}
    def amdsmi_get_gpu_vram_usage(self, h): return {"vram_total": 1000, "vram_used": "N/A"}
    def amdsmi_get_power_info(self, h):
        return {"current_socket_power": 420, "average_socket_power": "N/A"}
    def amdsmi_get_temp_metric(self, h, sensor, metric): return 61 if sensor == 1 else "N/A"
    def amdsmi_get_gpu_process_list(self, h):
        return [{"name": "N/A", "pid": 42, "mem": 1, "memory_usage": {"vram_mem": 512 * 1024 * 1024}}]


def test_amdsmi_not_available_strings_and_current_fields():
    gpu = AmdCollector(amdsmi=_Amdsmi()).sample()[0]
    assert gpu["util_pct"] is None and gpu["mem_used_mib"] is None
    assert gpu["power_w"] == 420 and gpu["temp_c"] == 61
    assert gpu["processes"] == [{"pid": 42, "used_mib": 512.0}]
    metrics_text({"host": "h", "gpus": [gpu]})  # used to raise on "N/A" / 100


def test_nvml_session_is_restarted_after_a_driver_reload():
    class Nvml:
        inits = 0
        broken = False

        def nvmlInit(self):
            self.inits += 1
            self.broken = False

        def nvmlShutdown(self): pass
        def nvmlDeviceGetCount(self): return 1

        def nvmlDeviceGetHandleByIndex(self, i):
            if self.broken:
                raise RuntimeError("Driver/library version mismatch")
            return i

    nvml = Nvml()
    now = [100.0]
    collector = NvidiaCollector(nvml, clock=lambda: now[0])
    assert len(collector.sample()) == 1
    nvml.broken = True
    assert len(collector.sample()) == 1 and nvml.inits == 2
    nvml.broken = True
    assert collector.sample() == [] and nvml.inits == 2  # not on every poll
    now[0] += 61
    assert len(collector.sample()) == 1 and nvml.inits == 3


def test_failing_container_cli_is_not_retried_every_poll():
    calls = []
    now = [0.0]
    probe = RuntimeProbe(runners={"docker": lambda args: calls.append(args)}, clock=lambda: now[0], ttl=30)
    for _ in range(5):
        probe.reset_budget()
        assert probe.inspect_all() == {}
        now[0] += 2
    assert len(calls) == 1
    now[0] += 30
    probe.reset_budget()
    probe.inspect_all()
    assert len(calls) == 2
