"""Targeted tests for egress probe, Redis URL ledger, socket peers, and unattributed GPU load."""
import asyncio
import json
import socket
import time
from types import SimpleNamespace

import pytest

from llm_gateway.observability.collect import poller
from llm_gateway.services import port_access_service as svc
from llm_gateway.services import url_ledger as ledger_mod
from llm_gateway.services.url_ledger import UrlLedger, get_url_ledger, record_routed_url


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    for env in (
        "REDIS_URL",
        "URL_LEDGER_ENABLED",
        "URL_LEDGER_REDIS_KEY",
        "TRUSTED_PROXY_CIDRS",
        "PORT_ACCESS_TRUSTED_PROXY_CIDRS",
        "PORT_ACCESS_ENABLED",
        "PORT_ACCESS_CACHE_TTL",
    ):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(svc, "local_interface_ips", lambda: {"10.0.0.5"})
    monkeypatch.setattr(poller, "get_snapshot", lambda: {"gpu_hosts": [], "servers": []})
    ledger_mod.reset_redis_client()
    get_url_ledger().clear()
    svc.clear_cache()
    yield
    ledger_mod.reset_redis_client()
    get_url_ledger().clear()
    svc.clear_cache()


# --------------------------------------------------------------------------- #
# 1. egress_ip_for()
# --------------------------------------------------------------------------- #
def test_egress_ip_for_uses_getsockname(monkeypatch):
    calls = []

    class _FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def getsockname(self):
            calls.append("getsockname")
            return ("10.20.30.40", 54321)

    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout=None: _FakeSock())
    ip = svc.egress_ip_for("10.0.0.160", 8000)
    assert ip == "10.20.30.40"
    assert calls == ["getsockname"]


def test_egress_ip_for_falls_back_on_oserror(monkeypatch):
    def _refused(addr, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(socket, "create_connection", _refused)
    monkeypatch.setattr(svc, "_local_source_for", lambda dest: "10.99.0.1")
    assert svc.egress_ip_for("10.0.0.161", 8000) == "10.99.0.1"


# --------------------------------------------------------------------------- #
# 2. active_peers, time_wait_peers, active_connections & port_watch_hint
# --------------------------------------------------------------------------- #
def test_socket_peers_classified_even_when_hits_zero(monkeypatch):
    monkeypatch.setattr(svc, "egress_ip_for", lambda host, port: "10.0.0.5")
    record_routed_url(
        "http://10.0.0.160:8000/v1/chat/completions",
        api_key_hash="c" * 64,
        owner_id="owner-1",
        model="qwen3.8-flash-next",
        client_ip="10.0.0.9",
    )
    snapshot = {
        "gpu_hosts": [
            {
                "name": "Neysa160",
                "url": "http://10.0.0.160:9882",
                "status": "ok",
                "port_access": {
                    "observed_at": "2026-12-23T06:00:00+00:00",
                    "trusted_ips": ["10.0.0.50"],
                    "totals": {
                        "ports_watched": 1,
                        "hits_total": 0,
                        "hits_unapproved": 0,
                        "peers": 0,
                        "approved_configured": True,
                        "hits_cumulative": 0,
                    },
                    "ports": [
                        {
                            "port": 8000,
                            "source": "engine",
                            "kind": "serving",
                            "engines": ["vllm"],
                            "models": ["qwen3.8-flash-next"],
                            "listening": True,
                            "hits": 0,
                            "hits_unapproved": 0,
                            "peers": [],
                            "active_connections": 5,
                            "active_peers": [
                                {"ip": "10.0.0.9", "connections": 3, "trusted": False},
                                {"ip": "203.0.113.42", "connections": 2, "trusted": False},
                            ],
                            "time_wait_peers": [
                                {"ip": "10.0.0.50", "connections": 1},
                                {"ip": "198.51.100.77", "connections": 4, "trusted": False},
                            ],
                        }
                    ],
                },
            }
        ],
        "servers": [],
    }
    report = svc.build_report(
        snapshot,
        allowlist={"trusted_proxy_cidrs": [], "rate_limit_exclude_ips": []},
    )
    port = report["hosts"][0]["ports"][0]
    assert port["hits"] == 0
    assert port["peers"] == []
    assert port["active_connections"] == 5

    active_by_ip = {p["ip"]: p for p in port["active_peers"]}
    assert active_by_ip["10.0.0.9"]["verdict"] == "gateway"
    assert active_by_ip["10.0.0.9"]["explained"] is True
    assert active_by_ip["10.0.0.9"]["state"] == "ESTABLISHED"
    assert active_by_ip["10.0.0.9"]["token_attribution"] == "ip"
    assert active_by_ip["203.0.113.42"]["verdict"] == "unexplained"
    assert active_by_ip["203.0.113.42"]["explained"] is False

    tw_by_ip = {p["ip"]: p for p in port["time_wait_peers"]}
    assert tw_by_ip["10.0.0.50"]["verdict"] == "trusted_by_agent"
    assert tw_by_ip["10.0.0.50"]["explained"] is True
    assert tw_by_ip["10.0.0.50"]["state"] == "TIME_WAIT"
    assert tw_by_ip["198.51.100.77"]["verdict"] == "unexplained"
    assert tw_by_ip["198.51.100.77"]["explained"] is False


def test_deployed_servers_sets_port_watch_hint_for_unwatched_port(monkeypatch):
    monkeypatch.setattr(svc, "egress_ip_for", lambda host, port: "10.0.0.5")
    snapshot = {
        "servers": [
            {
                "name": "Kokoro159",
                "url": "http://10.0.0.159:8002/v1",
                "server_type": "vllm",
                "status": "serving",
                "gpu_host": "host-159",
                "loaded_models": ["kokoro"],
            },
            {
                "name": "Watched8000",
                "url": "http://10.0.0.160:8000/v1",
                "server_type": "vllm",
                "status": "serving",
                "loaded_models": ["llama-3"],
            },
        ],
        "gpu_hosts": [
            {
                "name": "host-160",
                "url": "http://10.0.0.160:9882",
                "status": "ok",
                "port_access": {
                    "observed_at": "2026-12-23T06:00:00+00:00",
                    "trusted_ips": ["10.0.0.5"],
                    "totals": {"ports_watched": 1, "approved_configured": True},
                    "ports": [
                        {
                            "port": 8000,
                            "listening": True,
                            "hits": 0,
                            "hits_unapproved": 0,
                            "peers": [],
                        }
                    ],
                },
            }
        ],
    }
    report = svc.build_report(snapshot)
    deployed = {d["server"]: d for d in report["deployed_servers"]}
    assert deployed["Kokoro159"]["port_watched"] is False
    assert "GPU_AGENT_WATCH_PORTS=8002" in deployed["Kokoro159"]["port_watch_hint"]
    assert deployed["Watched8000"]["port_watched"] is True
    assert deployed["Watched8000"]["port_watch_hint"] is None


# --------------------------------------------------------------------------- #
# 3. unattributed_gpu_load detector
# --------------------------------------------------------------------------- #
def _neysa_snapshot(*, util=99.0, live_stats=None, engine_out_tok_s=120.0, hits_unexplained=0):
    peers = []
    if hits_unexplained:
        peers = [{"ip": "203.0.113.9", "hits": hits_unexplained, "trusted": False}]
    return {
        "gpu_hosts": [
            {
                "name": "Neysa160",
                "url": "http://10.0.0.160:9882",
                "status": "ok",
                "gpus": [
                    {
                        "index": 0,
                        "util_pct": util,
                        "power_w": 360.0,
                        "mem_used_mib": 72000,
                        "mem_total_mib": 81920,
                    },
                    {
                        "index": 1,
                        "util_pct": util,
                        "power_w": 340.0,
                        "mem_used_mib": 71000,
                        "mem_total_mib": 81920,
                    },
                ],
                "procs": [
                    {"pid": 1111, "model": "qwen3.8-flash-next", "server": "160", "gpu_index": 0},
                    {"pid": 2222, "model": "qwen3.8-flash-next", "server": "160", "gpu_index": 1},
                ],
                "port_access": {
                    "observed_at": "2026-12-23T06:00:00+00:00",
                    "trusted_ips": [],
                    "totals": {
                        "ports_watched": 1,
                        "hits_total": hits_unexplained,
                        "hits_unapproved": hits_unexplained,
                        "peers": len(peers),
                        "approved_configured": True,
                        "hits_cumulative": hits_unexplained,
                    },
                    "ports": [
                        {
                            "port": 8000,
                            "listening": True,
                            "hits": hits_unexplained,
                            "hits_unapproved": hits_unexplained,
                            "models": ["qwen3.8-flash-next"],
                            "peers": peers,
                            "active_peers": [{"ip": "203.0.113.9", "connections": 2, "trusted": False}],
                        }
                    ],
                },
            }
        ],
        "servers": [
            {
                "name": "160",
                "url": "http://10.0.0.160:8000/v1",
                "gpu_host": "Neysa160",
                "gpu_indices": [0, 1],
                "loaded_models": ["qwen3.8-flash-next"],
                "gen_tok_s": engine_out_tok_s,
                "model_stats": {
                    "qwen3.8-flash-next": {
                        "running": 4,
                        "waiting": 0,
                        "out_tok_s": engine_out_tok_s,
                    }
                },
            }
        ],
        "live_stats": live_stats if live_stats is not None else [],
    }


def test_unattributed_gpu_load_detects_pegged_neysa160(monkeypatch):
    monkeypatch.setattr(svc, "egress_ip_for", lambda host, port: "10.0.0.5")
    report = svc.build_report(_neysa_snapshot(util=99.0))
    assert report["severity"] == "unattributed_gpu_load"
    assert "high utilization" in report["explanation"]
    assert report["totals"]["unattributed_gpu_load"] == 1

    finding = report["unattributed_gpu_load"][0]
    assert finding["host"] == "Neysa160"
    assert finding["server"] == "160"
    assert finding["model"] == "qwen3.8-flash-next"
    assert finding["gpu_indices"] == [0, 1]
    assert finding["max_util_pct"] == 99.0
    assert finding["avg_power_w"] == 350.0
    assert finding["pids"] == [1111, 2222]
    assert finding["gateway_in_flight"] == 0
    assert finding["gateway_tok_s"] == 0.0
    assert finding["routed_requests"] == 0
    assert finding["active_peers"][0]["ip"] == "203.0.113.9"
    assert finding["active_peers"][0]["verdict"] == "unexplained"
    assert "qwen3.8-flash-next" in finding["reason"]


def test_unattributed_gpu_load_keeps_unexplained_hits_severity(monkeypatch):
    monkeypatch.setattr(svc, "egress_ip_for", lambda host, port: "10.0.0.5")
    report = svc.build_report(_neysa_snapshot(util=99.0, hits_unexplained=3))
    assert len(report["unattributed_gpu_load"]) == 1
    assert report["severity"] == "unexplained_hits"


def test_unattributed_gpu_load_does_not_fire_with_active_gateway_traffic(monkeypatch):
    monkeypatch.setattr(svc, "egress_ip_for", lambda host, port: "10.0.0.5")

    # Case A: in_flight > 0 via waiting/generating in live_stats
    snap_inflight = _neysa_snapshot(
        util=99.0,
        live_stats=[
            {
                "server": "160",
                "model": "qwen3.8-flash-next",
                "waiting": 0,
                "generating": 2,
                "tok_s_throughput": 0.0,
                "tok_s_throughput_live": 0.0,
            }
        ],
    )
    report_a = svc.build_report(snap_inflight)
    assert report_a["unattributed_gpu_load"] == []
    assert report_a["severity"] == "clean"

    # Case B: tok_s_throughput_live >= 5
    snap_toks = _neysa_snapshot(
        util=99.0,
        live_stats=[
            {
                "server": "160",
                "model": "qwen3.8-flash-next",
                "waiting": 0,
                "generating": 0,
                "tok_s_throughput": 3.0,
                "tok_s_throughput_live": 18.5,
            }
        ],
    )
    report_b = svc.build_report(snap_toks)
    assert report_b["unattributed_gpu_load"] == []
    assert report_b["severity"] == "clean"

    # Case C: url_ledger has routed requests for this model in window
    record_routed_url(
        "http://10.0.0.160:8000/v1/chat/completions",
        model="qwen3.8-flash-next",
        client_ip="10.0.0.9",
    )
    report_c = svc.build_report(_neysa_snapshot(util=99.0))
    assert report_c["unattributed_gpu_load"] == []
    assert report_c["severity"] == "clean"


def test_unattributed_gpu_load_ignores_other_model_ledger_hits(monkeypatch):
    monkeypatch.setattr(svc, "egress_ip_for", lambda host, port: "10.0.0.5")
    # Gateway routed a different co-located model on the same host
    record_routed_url(
        "http://10.0.0.160:8001/v1/chat/completions",
        model="small-embed-model",
        client_ip="10.0.0.9",
    )
    report = svc.build_report(_neysa_snapshot(util=99.0))
    assert len(report["unattributed_gpu_load"]) == 1
    assert report["severity"] == "unattributed_gpu_load"


# --------------------------------------------------------------------------- #
# 4. Redis URL ledger merge, dedupe, async publish, and fail-open
# --------------------------------------------------------------------------- #
def test_merge_entries_deduplicates_windows_and_orders():
    now = time.time()
    dup = {
        "ts": now - 10,
        "host_port": "10.0.0.160:8000",
        "url": "http://10.0.0.160:8000/v1",
        "api_key_hash": "a" * 64,
        "owner_id": "u1",
        "model": "qwen3.8-flash-next",
        "client_ip": "10.0.0.9",
        "path": "/v1/chat/completions",
        "method": "POST",
    }
    remote_only = {
        **dup,
        "ts": now - 2,
        "client_ip": "10.0.0.11",
    }
    expired = {
        **dup,
        "ts": now - 3600,
        "client_ip": "10.0.0.12",
    }
    merged = ledger_mod.merge_entries(
        [dup],
        [dict(dup), remote_only, expired],
        window_seconds=300,
        max_entries=10,
    )
    assert len(merged) == 2
    assert [m["client_ip"] for m in merged] == ["10.0.0.11", "10.0.0.9"]


@pytest.mark.asyncio
async def test_url_ledger_redis_publish_merge_and_fail_open(monkeypatch):
    class _FakePipeline:
        def __init__(self, store):
            self.store = store
            self.ops = []

        def zadd(self, key, mapping):
            self.ops.append(("zadd", key, mapping))

        def zremrangebyscore(self, key, min_s, max_s):
            self.ops.append(("zremrangebyscore", key, min_s, max_s))

        def zremrangebyrank(self, key, start, end):
            self.ops.append(("zremrangebyrank", key, start, end))

        def expire(self, key, ttl):
            self.ops.append(("expire", key, ttl))

        async def execute(self):
            for op in self.ops:
                if op[0] == "zadd":
                    _, key, mapping = op
                    bucket = self.store.setdefault(key, [])
                    for member, score in mapping.items():
                        bucket.append((float(score), member))
            return [True] * len(self.ops)

    class _FakeRedis:
        def __init__(self, fail_read=False):
            self.store = {}
            self.fail_read = fail_read

        def pipeline(self, transaction=False):
            return _FakePipeline(self.store)

        async def zrevrangebyscore(self, key, max_s, min_s, start=0, num=100):
            if self.fail_read:
                raise ConnectionError("redis down")
            items = [(s, m) for s, m in self.store.get(key, []) if s >= float(min_s)]
            items.sort(key=lambda pair: pair[0], reverse=True)
            return [m for _, m in items[start : start + num]]

    fake = _FakeRedis()
    monkeypatch.setenv("REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setattr(ledger_mod, "_get_async_redis", lambda: fake)

    ledger = UrlLedger(max_entries=16)
    ledger.record(
        "http://10.0.0.160:8000/v1/chat/completions",
        api_key_hash="d" * 64,
        owner_id="owner-r1",
        model="qwen3.8-flash-next",
        client_ip="10.0.0.9",
    )
    # Wait briefly for scheduled background publish task
    if ledger_mod._pending_tasks:
        await asyncio.gather(*list(ledger_mod._pending_tasks))

    # Inject a second replica's entry directly into fake Redis
    other_entry = {
        "ts": time.time(),
        "iso": "2026-12-23T06:00:00+00:00",
        "host_port": "10.0.0.160:8000",
        "url": "http://10.0.0.160:8000/v1/chat/completions",
        "identity": "apikey:owner-r2",
        "api_key_hash": "e" * 64,
        "owner_id": "owner-r2",
        "model": "qwen3.8-flash-next",
        "path": "/v1/chat/completions",
        "method": "POST",
        "client_ip": "10.0.0.22",
    }
    fake.store.setdefault(ledger_mod.REDIS_KEY, []).append(
        (other_entry["ts"], json.dumps(other_entry))
    )

    grouped, source = await ledger.merged_by_host_port(window_seconds=300)
    assert source == "redis+memory"
    ips = {r["client_ip"] for r in grouped["10.0.0.160:8000"]}
    assert ips == {"10.0.0.9", "10.0.0.22"}

    # Fail-open when Redis raises on read
    fake.fail_read = True
    grouped_fb, source_fb = await ledger.merged_by_host_port(window_seconds=300)
    assert source_fb == "memory"
    assert [r["client_ip"] for r in grouped_fb["10.0.0.160:8000"]] == ["10.0.0.9"]


@pytest.mark.asyncio
async def test_get_report_uses_merged_redis_ledger_and_live_stats(monkeypatch):
    monkeypatch.setattr(svc, "egress_ip_for", lambda host, port: "10.0.0.5")
    monkeypatch.setattr(poller, "get_snapshot", lambda: _neysa_snapshot(util=99.0))

    async def _fake_merged(window_seconds=900.0):
        return (
            {
                "10.0.0.160:8000": [
                    {
                        "ts": time.time(),
                        "host_port": "10.0.0.160:8000",
                        "model": "qwen3.8-flash-next",
                        "client_ip": "10.0.0.9",
                    }
                ]
            },
            "redis+memory",
        )

    monkeypatch.setattr(get_url_ledger(), "merged_by_host_port", _fake_merged)

    async def _no_db(report):
        return report

    monkeypatch.setattr(svc, "enrich_identities", _no_db)

    report = await svc.get_report(use_cache=False)
    assert report["ledger"]["source"] == "redis+memory"
    assert report["ledger"]["shared"] is True
    assert report["unattributed_gpu_load"] == []
    assert report["severity"] == "clean"
