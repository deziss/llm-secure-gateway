"""Tests for active keep-alive peers, TIME_WAIT tracking, IPv4-mapped IPv6, and engine hints."""
import datetime as dt

import pytest

from llm_gpu_agent import engines, portwatch, procs
from llm_gpu_agent.portwatch import Connection, PortWatcher

T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
ENGINES = [{"name": "vllm-8000", "kind": "vllm", "urls": ["http://127.0.0.1:8000"],
            "models": ["llama-3"]}]


class Clock:
    def __init__(self, start=T0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += dt.timedelta(seconds=seconds)


def test_normalize_ip_unwraps_ipv4_mapped_ipv6():
    assert portwatch.normalize_ip("::ffff:10.7.10.25") == "10.7.10.25"
    assert portwatch.normalize_ip("[::ffff:10.7.10.25]") == "10.7.10.25"
    nets = portwatch.as_networks(["10.7.10.25/32"])
    assert portwatch.is_trusted(portwatch.normalize_ip("::ffff:10.7.10.25"), nets) is True
    assert portwatch.is_trusted("::ffff:10.7.10.25", nets) is True


def test_active_peers_and_connections_visible_on_first_poll_when_hits_zero():
    rows = [
        Connection(("::", 8000, 0, 0), ("::ffff:10.7.10.25", 51000, 0, 0), "ESTABLISHED"),
        Connection(("::", 8000, 0, 0), ("::ffff:10.7.10.25", 51001, 0, 0), "ESTABLISHED"),
        Connection(("0.0.0.0", 8000, 0, 0), ("203.0.113.9", 52000, 0, 0), "ESTABLISHED"),
    ]
    w = PortWatcher(trusted=["10.7.10.25/32"], connections=lambda: (list(rows), None), clock=Clock())
    doc = w.observe(ENGINES)
    assert doc["totals"]["hits_total"] == 0
    assert doc["totals"]["active_connections"] == 3
    assert doc["totals"]["time_wait_total"] == 0

    port = doc["ports"][0]
    assert port["hits"] == 0
    assert port["active_connections"] == 3
    by_ip = {p["ip"]: p for p in port["active_peers"]}
    assert by_ip["10.7.10.25"] == {
        "ip": "10.7.10.25",
        "connections": 2,
        "trusted": True,
        "last_seen": T0.isoformat(),
    }
    assert by_ip["203.0.113.9"] == {
        "ip": "203.0.113.9",
        "connections": 1,
        "trusted": False,
        "last_seen": T0.isoformat(),
    }


def test_time_wait_and_syn_recv_peers_reported_immediately_and_on_updates():
    rows = [
        Connection(("0.0.0.0", 8000, 0, 0), ("203.0.113.50", 40001, 0, 0), "TIME_WAIT"),
        Connection(("0.0.0.0", 8000, 0, 0), ("203.0.113.50", 40002, 0, 0), "SYN_RECV"),
        Connection(("::", 8000, 0, 0), ("::ffff:10.7.10.25", 40003, 0, 0), "TIME_WAIT"),
    ]
    clock = Clock()
    w = PortWatcher(trusted=["10.7.10.25/32"], connections=lambda: (list(rows), None), clock=clock)
    first = w.observe(ENGINES)
    assert first["totals"]["hits_total"] == 0
    assert first["totals"]["time_wait_total"] == 3
    assert first["ports"][0]["recent_time_wait"] == 3
    tw = {p["ip"]: p for p in first["ports"][0]["time_wait_peers"]}
    assert tw["203.0.113.50"] == {
        "ip": "203.0.113.50",
        "connections": 2,
        "trusted": False,
        "last_seen": T0.isoformat(),
    }
    assert tw["10.7.10.25"]["trusted"] is True
    assert tw["10.7.10.25"]["connections"] == 1

    clock.advance(2)
    rows.append(Connection(("0.0.0.0", 8000, 0, 0), ("198.51.100.7", 40004, 0, 0), "TIME_WAIT"))
    second = w.observe(ENGINES)
    assert second["totals"]["hits_total"] == 1
    assert second["totals"]["time_wait_total"] == 4
    assert second["ports"][0]["recent_time_wait"] == 4


def test_listen6_row_sets_listening_flag():
    rows = [Connection(("::", 8000, 0, 0), None, "LISTEN6")]
    w = PortWatcher(trusted=[], connections=lambda: (list(rows), None), clock=Clock())
    doc = w.observe(ENGINES)
    assert doc["ports"][0]["listening"] is True


@pytest.mark.parametrize("name,argv,expected", [
    ("VLLM::Worker_TP0", ["VLLM::Worker_TP0"], "vllm"),
    ("VLLM::EngineCore", ["VLLM::EngineCore"], "vllm"),
    ("VLLM::StageEngineCore", ["VLLM::StageEngineCore"], "vllm"),
    ("python3", ["sglang.launch_server", "--model-path", "m"], "sglang"),
    ("ollama", ["ollama", "serve"], "ollama"),
    ("ray::ProxyActor", ["ray::ProxyActor"], "ray"),
    ("ray::VLLMHttpServer", ["ray::VLLMHttpServer"], "vllm"),
    ("llama-server", ["/usr/bin/llama-server", "-m", "x.gguf"], "llamacpp"),
    ("tritonserver", ["/opt/tritonserver/bin/tritonserver"], "triton"),
    ("python3", ["python3", "plain_script.py"], None),
])
def test_procs_engine_hint_labels_known_engines(name, argv, expected):
    assert procs.engine_hint(name, argv) == expected


def test_ray_serve_start_classified_and_internal_ports_skipped_from_probe():
    assert engines.classify_proc(["serve", "start", "--http-port", "8002"]) == ("ray", "ray")
    assert engines.MAX_PROBES_PER_REFRESH >= len(engines._PORT_KINDS)
    assert engines.MAX_WALK_PIDS >= 1000
