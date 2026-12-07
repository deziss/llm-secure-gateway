"""Port-access watcher tests — fake socket rows, injected clock. No GPU, no network."""
import datetime as dt

import pytest

from llm_gpu_agent import app, portwatch
from llm_gpu_agent.portwatch import Connection, PortWatcher

T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


class Clock:
    def __init__(self, start=T0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += dt.timedelta(seconds=seconds)


def watcher(rows, trusted=("10.0.0.5",), extra=None, clock=None):
    """Trustlist None means "not configured" and must reach the watcher untouched."""
    clock = clock or Clock()
    w = PortWatcher(extra_ports=extra or [],
                    trusted=None if trusted is None else list(trusted),
                    connections=lambda: (list(rows), None), clock=clock)
    return w, clock


ENGINES = [{"name": "vllm-a", "kind": "vLLM", "urls": ["http://127.0.0.1:8000"],
            "models": ["llama-3"]}]


def peer(port, ip, rport, status="ESTABLISHED"):
    return Connection(("0.0.0.0", port, 0, 0), (ip, rport, 0, 0), status)


# ----- env parsing ----------------------------------------------------------- #
def test_ports_from_env_accepts_commas_and_spaces(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_WATCH_PORTS", "8001, 8002 8001 , abc ")
    assert portwatch.ports_from_env() == [8001, 8002]


def test_ports_from_env_rejects_out_of_range(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_WATCH_PORTS", "0 70000 8001")
    assert portwatch.ports_from_env() == [8001]


def test_ports_from_env_falls_back_to_default(monkeypatch):
    monkeypatch.delenv("GPU_AGENT_WATCH_PORTS", raising=False)
    assert portwatch.ports_from_env([9, 8]) == [9, 8]


def test_trusted_from_env(monkeypatch):
    monkeypatch.setenv("GPU_AGENT_TRUSTED_IPS", "10.0.0.5 192.168.0.0/16 nope")
    nets = portwatch.trusted_ips_from_env()
    assert [str(n) for n in nets] == ["10.0.0.5/32", "192.168.0.0/16"]


def test_trusted_empty_means_nothing_is_cleared(monkeypatch):
    monkeypatch.delenv("GPU_AGENT_TRUSTED_IPS", raising=False)
    assert portwatch.trusted_ips_from_env() == []
    assert portwatch.is_trusted("10.0.0.5", []) is None


def test_is_trusted_matches_cidr_and_v6():
    nets = portwatch.as_networks(["10.0.0.0/8", "fd00::1"])
    assert portwatch.is_trusted("10.1.2.3", nets) is True
    assert portwatch.is_trusted("11.1.2.3", nets) is False
    assert portwatch.is_trusted("fd00::1", nets) is True
    assert portwatch.is_trusted(None, nets) is False


def test_normalize_ip_strips_scope_and_brackets():
    assert portwatch.normalize_ip("fe80::1%eth0") == "fe80::1"
    assert portwatch.normalize_ip("[::1]") == "::1"
    assert portwatch.normalize_ip("not-an-ip") is None
    assert portwatch.normalize_ip(None) is None


# ----- port discovery -------------------------------------------------------- #
def test_ports_from_engines_uses_engine_urls_and_config_extras():
    ports = portwatch.ports_from_engines(ENGINES, extra=[8001, 8001, None])
    assert list(ports) == [8000, 8001]
    assert ports[8000]["source"] == "engine"
    assert ports[8000]["engines"] == ["vllm-a"]
    assert ports[8000]["models"] == ["llama-3"]
    assert ports[8001]["source"] == "config"


def test_ports_from_engines_merges_two_engines_on_one_port():
    engines = [{"name": "a", "urls": ["http://h:8000"], "models": ["m1"]},
               {"name": "b", "urls": ["http://h:8000"], "models": ["m2"]}]
    ports = portwatch.ports_from_engines(engines)
    assert ports[8000]["engines"] == ["a", "b"]
    assert ports[8000]["models"] == ["m1", "m2"]


def test_ports_from_engines_caps_port_count():
    engines = [{"name": f"e{p}", "urls": [f"http://h:{p}"]} for p in range(8100, 8200)]
    assert len(portwatch.ports_from_engines(engines)) == portwatch.MAX_PORTS


def test_ports_from_engines_skips_unparsable_urls():
    ports = portwatch.ports_from_engines([{"name": "x", "urls": ["not a url", "", None]},
                                         {"name": "y", "urls": ["http://h:8010"]}], extra=[8011])
    assert list(ports) == [8010, 8011]


# ----- hit counting ---------------------------------------------------------- #
def test_first_sight_of_a_port_does_not_invent_hits():
    w, _ = watcher([peer(8000, "10.0.0.9", 51000)])
    doc = w.observe(ENGINES)
    assert doc["totals"]["hits_total"] == 0
    assert doc["totals"]["ports_watched"] == 1
    # the peer is still recorded so the operator sees who is on the port now
    assert doc["ports"][0]["peers"][0]["ip"] == "10.0.0.9"


def test_unchanged_connection_counts_once_not_every_poll():
    rows = [peer(8000, "10.0.0.9", 51000)]
    w, clock = watcher(rows)
    w.observe(ENGINES)
    for _ in range(5):
        clock.advance(2)
        doc = w.observe(ENGINES)
    assert doc["totals"]["hits_total"] == 0


def test_new_connection_is_one_hit_and_records_time_and_ip():
    rows = [peer(8000, "10.0.0.9", 51000), peer(8000, "10.0.0.9", 51001), peer(8001, "10.0.0.5", 400)]
    w, clock = watcher(rows, extra=[8001])
    w.observe(ENGINES)
    rows.append(peer(8000, "10.0.0.7", 52000))
    clock.advance(4)
    doc = w.observe(ENGINES)
    port = next(p for p in doc["ports"] if p["port"] == 8000)
    assert port["hits"] == 1
    offender = next(p for p in port["peers"] if p["ip"] == "10.0.0.7")
    assert offender["hits"] == 1
    assert offender["recent"] == ["2026-01-01T00:00:04+00:00"]
    assert offender["first_seen"] == offender["last_seen"] == "2026-01-01T00:00:04+00:00"
    assert offender["connections"] == 1


def test_trusted_vs_unapproved_split():
    rows = []
    w, clock = watcher(rows, trusted=("10.0.0.5",), extra=[8001])
    w.observe(ENGINES)
    rows.extend([peer(8000, "10.0.0.5", 1000), peer(8000, "203.0.113.9", 1001)])
    clock.advance(1)
    doc = w.observe(ENGINES)
    port = next(p for p in doc["ports"] if p["port"] == 8000)
    assert port["hits"] == 2 and port["hits_unapproved"] == 1
    by_ip = {p["ip"]: p for p in port["peers"]}
    assert by_ip["10.0.0.5"]["trusted"] is True
    assert by_ip["203.0.113.9"]["trusted"] is False


def test_no_allowlist_marks_trusted_unknown_and_adds_note():
    rows = []
    w, clock = watcher(rows, trusted=None, extra=[8001])
    w.observe(ENGINES)
    rows.append(peer(8001, "10.0.0.5", 400))
    clock.advance(1)
    doc = w.observe(ENGINES)
    assert doc["totals"]["approved_configured"] is False
    assert doc["totals"]["hits_unapproved"] == 0  # unknown, not "unapproved"
    port = next(p for p in doc["ports"] if p["port"] == 8001)
    assert port["peers"][0]["trusted"] is None
    assert "GPU_AGENT_TRUSTED_IPS" in doc["note"]


def test_closed_connection_frees_the_slot_but_keeps_the_count():
    rows = [peer(8000, "10.0.0.9", 51000)]
    w, clock = watcher(rows, extra=[8001])
    w.observe(ENGINES)
    rows.pop()                # socket closed
    clock.advance(1)
    doc = w.observe(ENGINES)
    assert doc["totals"]["hits_total"] == 0
    assert doc["ports"][0]["peers"][0]["hits"] == 0  # port 8000, recorded but never a hit
    rows.append(peer(8000, "10.0.0.9", 51000))  # same ip+port reconnect
    clock.advance(1)
    doc = w.observe(ENGINES)
    assert doc["ports"][0]["hits"] == 1


def test_recent_timestamps_are_capped():
    rows = []
    w, clock = watcher(rows, extra=[8001])
    w.observe(ENGINES)
    for i in range(portwatch.MAX_PEERS_PER_PORT + 5):
        rows.append(peer(8001, f"10.9.{i // 250}.{i % 250}", 6000 + i))
        clock.advance(1)
        w.observe(ENGINES)
    doc = w.observe(ENGINES)
    port = next(p for p in doc["ports"] if p["port"] == 8001)
    assert len(port["peers"]) <= portwatch.MAX_PEERS_PER_PORT
    assert max(len(p["recent"]) for p in port["peers"]) <= w.keep_recent
    # 55 counted hits, even though only the newest 50 peers are still listed
    assert port["hits"] == portwatch.MAX_PEERS_PER_PORT + 5
    assert w.total_hits == portwatch.MAX_PEERS_PER_PORT + 5


def test_cumulative_counter_survives_reset_of_window():
    rows = []
    w, clock = watcher(rows, extra=[8001])
    w.observe(ENGINES)
    rows.append(peer(8001, "1.1.1.1", 700))
    clock.advance(1)
    doc = w.observe(ENGINES)
    assert doc["totals"]["hits_cumulative"] == 1
    rows.pop()
    clock.advance(1)
    doc = w.observe(ENGINES)
    assert doc["totals"]["hits_total"] == 1 and doc["totals"]["hits_cumulative"] == 1


def test_connection_source_error_is_reported_without_losing_ports():
    w = PortWatcher(extra_ports=[8001], trusted=[], connections=lambda: (None, "AccessDenied"))
    doc = w.observe(ENGINES)
    assert doc["error"] == "AccessDenied"
    assert doc["totals"]["ports_watched"] == 2


def test_snapshot_without_engines_only_reports_configured_ports():
    w, _ = watcher([], trusted=(), extra=[8001])
    doc = w.observe([])
    assert [p["port"] for p in doc["ports"]] == [8001]


def test_snapshot_method_returns_last_observation():
    rows = [peer(8001, "10.0.0.9", 900)]
    w, clock = watcher(rows, extra=[8001])
    w.observe(ENGINES)
    clock.advance(3)
    snap = w.snapshot()
    assert snap["observed_at"] == "2026-01-01T00:00:00+00:00"
    assert snap["totals"]["ports_watched"] == 2


def test_listen_row_sets_listening_flag():
    rows = [Connection(("0.0.0.0", 8001, 0, 0), None, "LISTEN")]
    w, _ = watcher(rows, extra=[8001])
    doc = w.observe(ENGINES)
    port = next(p for p in doc["ports"] if p["port"] == 8001)
    assert port["listening"] is True


def test_ipv6_and_scope_addresses_are_attributed():
    rows = [Connection(("::", 8001, 0, 0), ("fe80::7%eth0", 5000, 0, 0))]
    w, clock = watcher(rows, extra=[8001])
    w.observe(ENGINES)
    rows.append(Connection(("::", 8001, 0, 0), ("::1", 5001, 0, 0)))
    clock.advance(1)
    doc = w.observe(ENGINES)
    port = next(p for p in doc["ports"] if p["port"] == 8001)
    ips = {p["ip"] for p in port["peers"]}
    assert "fe80::7" in ips and "::1" in ips
    assert port["hits"] == 1


def test_default_connections_without_psutil_reports_error(monkeypatch):
    """The whole GPU/engine payload must survive a host without psutil."""
    monkeypatch.setitem(__import__("sys").modules, "psutil", None)
    conns, err = portwatch.default_connections()
    assert conns is None and err == "psutil unavailable"


def test_default_connections_reports_socket_errors(monkeypatch):
    import psutil

    def boom(kind=None):
        raise PermissionError("denied")

    monkeypatch.setattr(psutil, "net_connections", boom)
    conns, err = portwatch.default_connections()
    assert conns is None and err == "PermissionError"


# ----- payload + metrics integration ---------------------------------------- #
def test_collect_once_omits_port_access_when_watcher_absent():
    doc = app.collect_once(None, None, "h", engines=[])
    assert "port_access" not in doc


def test_collect_once_includes_port_access_block():
    w, _ = watcher([peer(8001, "10.0.0.9", 500)], extra=[8001])
    doc = app.collect_once(None, None, "h", engines=ENGINES, port_watcher=w)
    assert doc["port_access"]["totals"]["ports_watched"] == 2


def test_metrics_text_emits_port_series():
    w, clock = watcher([], extra=[8001])
    w.observe(ENGINES)
    w._connections = lambda: ([peer(8001, "203.0.113.7", 4444)], None)
    clock.advance(1)
    doc = app.collect_once(None, None, "host-1", engines=ENGINES, port_watcher=w)
    text = app.metrics_text(doc)
    assert 'llm_gpu_port_info{host="host-1",port="8001"' in text
    assert 'llm_gpu_port_hits{host="host-1",port="8001",engine="",model=""} 1' in text
    assert 'llm_gpu_port_hits_unapproved{host="host-1",port="8001",engine="",model=""} 1' in text
    assert 'llm_gpu_port_peer_hits{host="host-1",port="8001",engine="",model="",ip="203.0.113.7"} 1' in text


def test_agent_state_starts_with_empty_port_access():
    state = app.AgentState("t", "h")
    doc = state.get()
    assert doc["port_access"]["ports"] == []
    assert doc["port_access"]["totals"]["hits_total"] == 0


def test_port_metric_rows_handles_missing_block():
    assert portwatch.port_metric_rows({"host": "h"}) == ([], [], [], [])


def test_configured_ports_may_be_strings():
    """A "8000" from the CLI must still match sockets, not silently report zero hits."""
    rows_in = [portwatch.Connection(("127.0.0.1", 8001), None, "LISTEN"),
               peer(8001, "203.0.113.1", 500)]
    w = PortWatcher(extra_ports=["8001", "not-a-port", 8002], trusted=[],
                    connections=lambda: (list(rows_in), None))
    w.observe([])                      # first sight: nothing counts as a hit
    rows_in.append(peer(8001, "203.0.113.2", 501))
    rows = w.observe([])["ports"]
    assert [p["port"] for p in rows] == [8001, 8002]
    port = rows[0]
    assert port["listening"] is True
    assert port["hits"] == 1
    # No allowlist configured, so peers are "unknown", not proven unapproved.
    assert port["hits_unapproved"] == 0
    assert port["peers"][0]["trusted"] is None


# ----- workload annotation wiring -------------------------------------------- #
class FakeResolver:
    def __init__(self, found):
        self.found = found
        self.seen = None

    def resolve(self, ports):
        self.seen = sorted(ports)
        return self.found


def test_attach_workload_stamps_matching_port_rows():
    w, _ = watcher([], extra=[8001])
    doc_port = w.observe(ENGINES)
    resolver = FakeResolver({8001: {"runtime": "docker", "name": "vllm-serve"}})
    app.attach_workload(doc_port, resolver=resolver)
    assert resolver.seen == [8000, 8001]
    rows = {p["port"]: p for p in doc_port["ports"]}
    assert rows[8001]["workload"]["name"] == "vllm-serve"
    assert "workload" not in rows[8000]


def test_attach_workload_survives_resolver_failure():
    class Boom:
        def resolve(self, ports):
            raise RuntimeError("no /proc here")

    w, _ = watcher([], extra=[8001])
    doc_port = w.observe(ENGINES)
    app.attach_workload(doc_port, resolver=Boom())  # must not raise
    assert all("workload" not in p for p in doc_port["ports"])


def test_collect_once_attaches_workload_only_when_resolver_given():
    w, _ = watcher([], extra=[8001])
    resolver = FakeResolver({8001: {"runtime": "kubernetes", "pod": "llm-0"}})
    doc = app.collect_once(None, None, "h", engines=ENGINES, port_watcher=w,
                           workload_resolver=resolver)
    rows = {p["port"]: p for p in doc["port_access"]["ports"]}
    assert rows[8001]["workload"]["pod"] == "llm-0"
    doc2 = app.collect_once(None, None, "h", engines=ENGINES, port_watcher=w)
    assert all("workload" not in p for p in doc2["port_access"]["ports"])
