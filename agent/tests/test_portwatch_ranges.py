"""GPU_AGENT_WATCH_PORTS accepts lists and inclusive ranges, capped at MAX_PORTS."""
from llm_gpu_agent import portwatch


def test_list_and_ranges(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_WATCH_PORTS", "13313, 8000-8003 9000")
    assert portwatch.ports_from_env() == [13313, 8000, 8001, 8002, 8003, 9000]


def test_bad_chunks_skipped(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_WATCH_PORTS", "abc 9000-8000 70000 8080")
    assert portwatch.ports_from_env() == [8080]


def test_cap(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_WATCH_PORTS", "1000-1100")
    ports = portwatch.ports_from_env()
    assert len(ports) == portwatch.MAX_PORTS
    assert ports[0] == 1000


def test_flag_default_parsed_same(monkeypatch):
    monkeypatch.delenv("GPU_AGENT_WATCH_PORTS", raising=False)
    assert portwatch.ports_from_env(["8000-8001"]) == [8000, 8001]
