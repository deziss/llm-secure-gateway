"""Tests for llm-gpu-agent 2.1.0 push mode, batching, backoff, and bounded disk spool."""
from __future__ import annotations

import gzip
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

import llm_gpu_agent
from llm_gpu_agent import app
from llm_gpu_agent.push import DEFAULT_SPOOL_MAX_BYTES, DiskSpool, _PushWorker


def _sample_doc(idx: int) -> dict:
    return {
        "host": "gpu-node-1",
        "agent_version": llm_gpu_agent.__version__,
        "generated_at": f"2026-12-08T00:00:{idx % 60:02d}+00:00",
        "gpus": [{"index": 0, "util_pct": float(idx), "mem_used_mib": 1024.0, "processes": []}],
        "engines": [{"kind": "vllm", "name": "vllm-8000", "models": ["qwen"], "pids": [100]}],
        "containers": {"enabled": True, "error": None, "items": [{"id": "c1", "name": "vllm"}]},
        "port_access": {"observed_at": "2026-12-08T00:00:00+00:00", "ports": [], "totals": {}, "trusted_ips": []},
    }


def test_version_matches_gateway_and_pyproject():
    root_pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    agent_pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    ver = llm_gpu_agent.__version__
    assert f'version = "{ver}"' in agent_pyproject.read_text(encoding="utf-8")
    if root_pyproject.exists():
        assert f'version = "{ver}"' in root_pyproject.read_text(encoding="utf-8")


def test_agent_state_queues_samples_with_monotonic_seq():
    state = app.AgentState("pull-tok", "gpu-node-1", seq_start=0)
    for i in range(1, 5):
        state.set(_sample_doc(i))

    first_two = state.drain_samples(2)
    assert [s["seq"] for s in first_two] == [1, 2]
    for s in first_two:
        assert set(s.keys()) == {"seq", "ts", "gpus", "engines", "containers", "port_access"}

    rest = state.drain_samples(10)
    assert [s["seq"] for s in rest] == [3, 4]
    assert state.drain_samples(10) == []


def test_push_payload_format_gzip_headers_and_ack(tmp_path):
    state = app.AgentState("pull-tok", "gpu-node-1", seq_start=0)
    state.set(_sample_doc(1))
    state.set(_sample_doc(2))

    captured = []

    def fake_sender(url: str, body: bytes, headers: dict[str, str]):
        captured.append((url, body, headers))
        ack = json.dumps({"ack_seq": 2, "next_interval_s": 12}).encode("utf-8")
        return 200, ack

    worker = _PushWorker(
        state,
        "https://gw.example/api/v1/agents/ingest",
        "push-secret-token",
        "gpu-node-1",
        interval=5.0,
        spool_dir=tmp_path / "spool",
        sender=fake_sender,
    )
    worker.flush_once()

    assert len(captured) == 1
    url, raw_body, headers = captured[0]
    assert url == "https://gw.example/api/v1/agents/ingest"
    assert headers["Content-Encoding"] == "gzip"
    assert headers["Content-Type"] == "application/json"
    assert headers["Authorization"] == "Bearer push-secret-token"
    assert headers["X-Agent-Version"] == llm_gpu_agent.__version__

    payload = json.loads(gzip.decompress(raw_body).decode("utf-8"))
    assert payload["host"] == "gpu-node-1"
    assert payload["agent_version"] == llm_gpu_agent.__version__
    assert payload["seq"] == 2
    assert isinstance(payload["sent_at"], str) and payload["sent_at"]
    assert [s["seq"] for s in payload["samples"]] == [1, 2]

    assert worker.last_ack_seq == 2
    assert worker.interval == 12.0


def test_push_batches_max_30_samples(tmp_path):
    state = app.AgentState("pull-tok", "gpu-node-1", max_queue=200, seq_start=0)
    for i in range(1, 66):
        state.set(_sample_doc(i))

    batches = []

    def fake_sender(url: str, body: bytes, headers: dict[str, str]):
        payload = json.loads(gzip.decompress(body).decode("utf-8"))
        batches.append(payload)
        return 200, json.dumps({"ack_seq": payload["seq"], "next_interval_s": 5}).encode()

    worker = _PushWorker(
        state,
        "https://gw.example/api/v1/agents/ingest",
        "tok",
        "gpu-node-1",
        batch_max=30,
        spool_dir=tmp_path / "spool",
        sender=fake_sender,
    )
    worker.flush_once()

    assert [len(b["samples"]) for b in batches] == [30, 30, 5]
    assert [b["seq"] for b in batches] == [30, 60, 65]


def test_exponential_backoff_capped_at_60s(tmp_path):
    now = [100.0]
    state = app.AgentState("pull-tok", "gpu-node-1", seq_start=0)

    def failing_sender(url: str, body: bytes, headers: dict[str, str]):
        return 503, b"service unavailable"

    worker = _PushWorker(
        state,
        "https://gw.example/api/v1/agents/ingest",
        "tok",
        "gpu-node-1",
        backoff_base=2.0,
        backoff_max=60.0,
        spool_dir=tmp_path / "spool",
        sender=failing_sender,
        clock=lambda: now[0],
    )

    expected_delays = [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
    for idx, delay in enumerate(expected_delays, start=1):
        state.set(_sample_doc(idx))
        worker.flush_once()
        assert worker._failures == idx
        assert worker._next_attempt_at == pytest.approx(now[0] + delay)
        now[0] = worker._next_attempt_at  # advance clock to allow next retry

    # While still before next_attempt_at, new samples go straight to spool without calling sender
    calls = 0

    def counting_sender(url, body, headers):
        nonlocal calls
        calls += 1
        return 200, b"{}"

    worker._sender = counting_sender
    now[0] -= 10.0  # move back inside backoff window
    state.set(_sample_doc(99))
    worker.flush_once()
    assert calls == 0
    assert worker.spool.count() == len(expected_delays) + 1


def test_disk_spool_fifo_eviction_never_exceeds_cap(tmp_path):
    assert DEFAULT_SPOOL_MAX_BYTES == 10 * 1024 * 1024
    # Cap at 500 bytes to test FIFO eviction deterministically
    spool = DiskSpool(tmp_path / "spool", max_bytes=500)

    seqs_written = []
    for seq in range(1, 20):
        payload = {"host": "gpu-a", "seq": seq, "samples": [{"seq": seq, "pad": "x" * 60}]}
        ok = spool.enqueue(payload)
        assert ok is True
        seqs_written.append(seq)
        assert spool.total_bytes() <= 500

    # Oldest entries must have been evicted FIFO, leaving only the newest entries
    remaining_seqs = []
    while True:
        entry = spool.peek_oldest()
        if entry is None:
            break
        path, data = entry
        remaining_seqs.append(data["seq"])
        spool.remove(path)

    assert len(remaining_seqs) >= 1
    assert remaining_seqs == sorted(remaining_seqs)
    assert remaining_seqs[-1] == 19
    assert 1 not in remaining_seqs  # earliest seqs were evicted FIFO


def test_disk_spool_recovery_drains_oldest_first(tmp_path):
    now = [0.0]
    state = app.AgentState("pull-tok", "gpu-node-1", seq_start=0)
    mode = {"fail": True}
    received_seqs = []

    def sender(url: str, body: bytes, headers: dict[str, str]):
        if mode["fail"]:
            raise OSError("connection refused")
        payload = json.loads(gzip.decompress(body).decode("utf-8"))
        received_seqs.append(payload["seq"])
        return 200, json.dumps({"ack_seq": payload["seq"], "next_interval_s": 5}).encode()

    worker = _PushWorker(
        state,
        "https://gw.example/api/v1/agents/ingest",
        "tok",
        "gpu-node-1",
        spool_dir=tmp_path / "spool",
        sender=sender,
        clock=lambda: now[0],
    )

    # First two ticks fail -> spooled on disk
    state.set(_sample_doc(1))
    worker.flush_once()
    now[0] += 5.0
    state.set(_sample_doc(2))
    worker.flush_once()
    assert worker.spool.count() == 2
    assert received_seqs == []

    # Gateway recovers; third tick has sample 3 and must drain 1, 2, then 3 in order!
    mode["fail"] = False
    now[0] += 10.0
    state.set(_sample_doc(3))
    worker.flush_once()

    assert received_seqs == [1, 2, 3]
    assert worker.spool.count() == 0
    assert worker._failures == 0
    assert worker.last_ack_seq == 3


def test_push_real_http_server_and_permanent_422_drop(tmp_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            received.append((dict(self.headers), json.loads(raw.decode("utf-8"))))
            resp = json.dumps({"ack_seq": received[-1][1]["seq"], "next_interval_s": 7}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        state = app.AgentState("pull-tok", "gpu-real", seq_start=0)
        state.set(_sample_doc(10))
        worker = _PushWorker(
            state,
            f"http://127.0.0.1:{srv.server_address[1]}/api/v1/agents/ingest",
            "real-push-tok",
            "gpu-real",
            spool_dir=tmp_path / "spool",
        )
        # Pre-seed a bad batch in spool that receives 422 from a temporary override -> gets dropped
        worker.spool.enqueue({"host": "gpu-real", "seq": 0, "samples": []})
        orig_sender = worker._sender
        calls = 0

        def wrapped_sender(url, body, headers):
            nonlocal calls
            calls += 1
            if calls == 1:
                return 422, b'{"detail":"bad"}'
            return orig_sender(url, body, headers)

        worker._sender = wrapped_sender
        worker.flush_once()

        assert worker.spool.count() == 0
        assert len(received) == 1
        hdrs, body = received[0]
        assert hdrs.get("Authorization") == "Bearer real-push-tok"
        assert hdrs.get("X-Agent-Version") == llm_gpu_agent.__version__
        assert body["host"] == "gpu-real"
        assert body["seq"] == 1
        assert worker.interval == 7.0
    finally:
        srv.shutdown()
        srv.server_close()


def test_main_starts_and_stops_push_worker_cleanly(monkeypatch, tmp_path):
    monkeypatch.setenv("GPU_AGENT_TOKEN", "pull-secret")
    monkeypatch.setattr(app, "build_collectors", lambda *a, **k: (None, None))

    started = []
    stopped = []

    class FakeServer:
        def serve_forever(self):
            raise KeyboardInterrupt()

        def server_close(self):
            pass

    monkeypatch.setattr(app, "make_server", lambda *a, **k: FakeServer())

    orig_start = _PushWorker.start
    orig_stop = _PushWorker.stop

    def spy_start(self):
        started.append((self.push_url, self.push_token, self.interval, self.batch_max))
        orig_start(self)

    def spy_stop(self):
        stopped.append(True)
        orig_stop(self)

    monkeypatch.setattr(_PushWorker, "start", spy_start)
    monkeypatch.setattr(_PushWorker, "stop", spy_stop)

    rc = app.main([
        "--no-nvidia", "--no-amd",
        "--push-url", "http://127.0.0.1:9999/api/v1/agents/ingest",
        "--push-token", "push-tok",
        "--push-interval", "3.5",
        "--push-batch-max", "15",
        "--spool-dir", str(tmp_path / "spool"),
    ])
    assert rc == 0
    assert started == [("http://127.0.0.1:9999/api/v1/agents/ingest", "push-tok", 3.5, 15)]
    assert stopped == [True]


def test_seq_keeps_rising_across_agent_restart(monkeypatch):
    """A restarted agent must not reuse seqs the gateway already acked (it dedupes seq <= last ack)."""
    clock = [1_765_000_000_000]
    monkeypatch.setattr(app, "_seq_seed", lambda: clock[0])
    first = app.AgentState("pull-tok", "gpu-node-1")
    for i in range(5):
        first.set(_sample_doc(i))
    last_acked = first.drain_samples(10)[-1]["seq"]

    clock[0] += 3_000  # process restart a few seconds later
    restarted = app.AgentState("pull-tok", "gpu-node-1")
    restarted.set(_sample_doc(0))
    assert restarted.drain_samples(1)[0]["seq"] > last_acked


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions/symlinks")
def test_spool_dir_and_files_are_private(tmp_path):
    import os
    import stat
    shared = tmp_path / "spool"
    shared.mkdir(mode=0o777)
    os.chmod(shared, 0o777)
    spool = DiskSpool(shared)
    assert stat.S_IMODE(os.stat(spool.directory).st_mode) == 0o700
    assert spool.enqueue({"host": "h", "seq": 1, "samples": [{"seq": 1}]})
    path, _ = spool.peek_oldest()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions/symlinks")
def test_spool_refuses_symlinked_dir(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "spool"
    link.symlink_to(target)
    spool = DiskSpool(link)
    assert spool.directory != link
    assert spool.enqueue({"host": "h", "seq": 1, "samples": [{"seq": 1}]})
    assert list(target.iterdir()) == []
