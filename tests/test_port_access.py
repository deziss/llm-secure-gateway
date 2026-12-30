"""Port-access bypass detection: url ledger, peer attribution, report, endpoint.

The feature: the GPU agent reports connections it observed on the ports its
models actually serve. The gateway joins that with its own memory of the
upstream URLs it routed, so an operator can tell "the gateway called the model"
apart from "somebody hit the model port directly (or through nginx)".
"""
import hashlib
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.observability import api
from llm_gateway.observability.collect import poller
from llm_gateway.services import port_access_service as svc
from llm_gateway.services import url_ledger as ledger_mod
from llm_gateway.services.url_ledger import UrlLedger, get_url_ledger, record_routed_url

LOCAL = {"10.0.0.5"}  # the model machine, as the gateway sees its own interfaces
EGRESS = "10.0.0.5"   # gateway egress address toward that machine


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """No socket probes, no real interface enumeration, no env leakage."""
    monkeypatch.setattr(svc, "local_interface_ips", lambda: set(LOCAL))
    monkeypatch.setattr(svc, "egress_ip_for", lambda host, port: EGRESS)
    for env in ("TRUSTED_PROXY_CIDRS", "PORT_ACCESS_TRUSTED_PROXY_CIDRS",
                "RATE_LIMIT_EXCLUDE_IPS", "URL_LEDGER_ENABLED",
                "PORT_ACCESS_ENABLED", "PORT_ACCESS_CACHE_TTL"):
        monkeypatch.delenv(env, raising=False)
    # default: an empty fleet, so tests that exercise get_report see only
    # the hosts they register themselves.
    monkeypatch.setattr(poller, "get_snapshot", lambda: {"gpu_hosts": []})
    get_url_ledger().clear()
    svc.clear_cache()
    yield
    get_url_ledger().clear()
    svc.clear_cache()


def agent_snapshot(**overrides):
    """A GPU host whose agent saw two peers on the serving port 8111."""
    port = {
        "port": 8111,
        "source": "configured",
        "kind": "serving",
        "engines": ["vllm"],
        "models": ["llama-3"],
        "listening": True,
        "hits": 4,
        "hits_unapproved": 2,
        "peers": [
            {"ip": "10.0.0.9", "hits": 3, "first_seen": "2026-12-05T10:00:00+00:00",
             "last_seen": "2026-12-05T10:05:00+00:00", "connections": 3, "trusted": False},
            {"ip": "203.0.113.7", "hits": 1, "first_seen": "2026-12-05T10:03:00+00:00",
             "last_seen": "2026-12-05T10:03:00+00:00", "connections": 1, "trusted": False},
        ],
    }
    port.update(overrides.pop("port_overrides", {}))
    doc = {
        "observed_at": time.time(),
        "ports": [port],
        "totals": {"ports_watched": 1, "hits_total": port["hits"],
                   "hits_unapproved": port["hits_unapproved"], "peers": len(port["peers"]),
                   "approved_configured": True, "hits_cumulative": 42},
        "trusted_ips": [],
    }
    doc.update(overrides.pop("doc_overrides", {}))
    host = {"name": "node-a", "url": "http://10.0.0.5:9882", "status": "ok",
            "port_access": doc}
    host.update(overrides.pop("host_overrides", {}))
    return {"gpu_hosts": [host]}


def routed_ledger(client_ip="10.0.0.9", host="10.0.0.5", port=8111, **kw):
    record_routed_url(
        f"http://{host}:{port}/v1/chat/completions",
        api_key_hash=kw.pop("api_key_hash", "a" * 64),
        owner_id=kw.pop("owner_id", "user:1"),
        model=kw.pop("model", "llama-3"),
        client_ip=client_ip,
        **kw,
    )


# --------------------------------------------------------------------------- #
# url ledger
# --------------------------------------------------------------------------- #
def test_host_port_of_normalizes_host_and_scheme_ports():
    assert ledger_mod.host_port_of("http://10.0.0.5:8111/v1/chat") == "10.0.0.5:8111"
    assert ledger_mod.host_port_of("https://model.example/v1") == "model.example:443"
    assert ledger_mod.host_port_of("http://model.example/v1") == "model.example:80"
    assert ledger_mod.host_port_of("not a url") is None
    assert ledger_mod.host_port_of(None) is None


def test_ledger_records_client_ip_and_groups_by_host_port():
    routed_ledger(client_ip="203.0.113.9")
    grouped = get_url_ledger().by_host_port(window_seconds=60)
    assert set(grouped) == {"10.0.0.5:8111"}
    entry = grouped["10.0.0.5:8111"][0]
    assert entry["client_ip"] == "203.0.113.9"
    assert entry["model"] == "llama-3"
    assert entry["api_key_hash"] == "a" * 64


def test_ledger_record_never_raises_on_junk():
    ledger = UrlLedger()
    ledger.record(None)
    ledger.record("")
    ledger.record("http:///no-host")
    assert ledger.snapshot(window_seconds=60) == []


def test_ledger_is_bounded_and_windowed():
    ledger = UrlLedger(max_entries=16)
    for i in range(30):
        ledger.record(f"http://10.0.0.5:{8000 + i}")
    assert len(ledger.snapshot(window_seconds=60)) == 16
    ledger._entries[0]["ts"] = time.time() - 3600
    assert all(r["ts"] > time.time() - 60 for r in ledger.snapshot(window_seconds=60))


def test_record_routed_url_is_noop_when_disabled(monkeypatch):
    monkeypatch.setenv("URL_LEDGER_ENABLED", "false")
    record_routed_url("http://10.0.0.5:8111/v1", client_ip="10.0.0.9")
    assert get_url_ledger().snapshot() == []


def test_record_routed_url_pulls_identity_from_request():
    class User:
        key_hash = "b" * 64
        owner_id = "user:7"

    class State:
        user = User()

    class URL:
        path = "/v1/chat/completions"

    class Request:
        state = State()
        url = URL()
        method = "POST"
        client = type("C", (), {"host": "198.51.100.4"})()

    record_routed_url("http://10.0.0.5:8111/v1", request=Request, model="llama-3")
    entry = get_url_ledger().snapshot()[0]
    assert entry["api_key_hash"] == "b" * 64
    assert entry["owner_id"] == "user:7"
    assert entry["identity"] == "apikey:user:7"
    assert entry["client_ip"] == "198.51.100.4"


# --------------------------------------------------------------------------- #
# classify_peer
# --------------------------------------------------------------------------- #
def _classify(ip, **kw):
    kw.setdefault("local_ips", set(LOCAL))
    kw.setdefault("allowlist", {"trusted_proxy_cidrs": [], "rate_limit_exclude_ips": []})
    return svc.classify_peer(ip, **kw)


def test_classify_peer_matrix():
    assert _classify("203.0.113.7")["verdict"] == "unexplained"
    assert _classify("203.0.113.7")["reasons"] == ["no_rule_matched"]
    assert _classify("10.0.0.9", gateway_routed=True)["verdict"] == "gateway"
    assert _classify("10.0.0.9", agent_trusted=True)["verdict"] == "trusted_by_agent"
    assert _classify("10.0.0.5")["verdict"] == "local"  # gateway's own interface
    assert "self" in _classify("10.0.0.5", egress_ip="10.0.0.5")["reasons"]


def test_port_level_routing_never_explains_a_peer():
    """The whole point of the feature: a routed *port* is not a routed *caller*."""
    verdict = _classify("203.0.113.7", port_routed=True)
    assert verdict["verdict"] == "unexplained"
    assert verdict["explained"] is False
    assert verdict["reasons"] == ["gateway_routed_port"]
    # an explicit ledger match for this address does explain it
    assert _classify("203.0.113.7", port_routed=True, gateway_routed=True)["explained"] is True


def test_classify_peer_trusted_proxy_records_provenance():
    allowlist = {
        "trusted_proxy_cidrs": [
            {"ip": "203.0.113.0/24", "source": "TRUSTED_PROXY_CIDRS"},
            {"ip": "203.0.113.7", "source": "PORT_ACCESS_TRUSTED_PROXY_CIDRS"},
        ],
        "rate_limit_exclude_ips": [],
    }
    verdict = _classify("203.0.113.7", allowlist=allowlist)
    assert verdict["verdict"] == "trusted_proxy"
    assert verdict["explained"] is True
    assert verdict["matched_env"] == [
        "PORT_ACCESS_TRUSTED_PROXY_CIDRS",
        "TRUSTED_PROXY_CIDRS",
    ]


def test_classify_peer_normalizes_addresses():
    v6mapped = _classify("::ffff:10.0.0.9", gateway_routed=True)
    assert v6mapped["verdict"] == "gateway"
    assert _classify("::ffff:127.0.0.1")["verdict"] == "unexplained"
    for junk in ("", "not-an-ip", "999.1.1.1"):
        assert _classify(junk)["reasons"] == ["unknown_address"]


def test_in_cidrs_accepts_bare_ips_and_ignores_junk():
    assert svc.in_cidrs("203.0.113.7", ["203.0.113.7"]) is True
    assert svc.in_cidrs("203.0.113.7", ["203.0.113.0/24"]) is True
    assert svc.in_cidrs("203.0.114.7", ["203.0.113.0/24"]) is False
    assert svc.in_cidrs("203.0.113.7", ["garbage", ""]) is False
    assert svc.in_cidrs("2001:db8::5", ["203.0.113.0/24"]) is False  # family must match


def test_gateway_allowlist_merges_duplicate_cidrs(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "203.0.113.7, bad ,203.0.114.0/24")
    monkeypatch.setenv("PORT_ACCESS_TRUSTED_PROXY_CIDRS", "203.0.113.7")
    monkeypatch.setenv("RATE_LIMIT_EXCLUDE_IPS", "198.51.100.2")
    allow = svc.gateway_allowlist()
    merged = svc._entries_by_ip(allow["trusted_proxy_cidrs"])
    assert {e["ip"] for e in merged} == {"203.0.113.7", "203.0.114.0/24"}
    both = next(e for e in merged if e["ip"] == "203.0.113.7")
    assert both["sources"] == [
        "PORT_ACCESS_TRUSTED_PROXY_CIDRS",
        "TRUSTED_PROXY_CIDRS",
    ]
    assert allow["rate_limit_exclude_ips"] == [
        {"ip": "198.51.100.2", "source": "RATE_LIMIT_EXCLUDE_IPS"}
    ]


# --------------------------------------------------------------------------- #
# build_report
# --------------------------------------------------------------------------- #
def _report(**kw):
    kw.setdefault("allowlist", {"trusted_proxy_cidrs": [], "rate_limit_exclude_ips": []})
    return svc.build_report(kw.pop("snapshot", None), **kw)


def test_build_report_without_any_agent_data():
    report = _report(snapshot={"gpu_hosts": []})
    assert report["severity"] == "empty"
    assert report["totals"]["hosts"] == 0
    assert report["ledger"]["entries"] == 0

    report = _report(snapshot=None)
    assert report["severity"] == "empty"


def test_build_report_flag_off_hosts_are_reported_not_dropped():
    snapshot = {"gpu_hosts": [{"name": "node-b", "url": "http://10.0.0.6:9882",
                               "status": "unreachable", "error": "connection refused"}]}
    report = _report(snapshot=snapshot)
    assert report["severity"] == "no_agent_data"
    assert report["hosts"][0]["reporting"] is False
    assert report["hosts"][0]["error"] == "connection refused"


def test_build_report_separates_gateway_traffic_from_direct_hits():
    """The exact case the user asked for: gateway caller + an uninvited IP."""
    routed_ledger(client_ip="10.0.0.9")
    report = _report(snapshot=agent_snapshot())
    totals = report["totals"]
    assert totals["hosts_reporting"] == 1
    assert totals["ports_watched"] == 1 and totals["ports_listening"] == 1
    assert totals["hits"] == 4
    assert totals["hits_unapproved"] == 2
    assert totals["hits_cumulative"] == 42
    assert totals["routed_requests"] == 1
    # 1 hit from the unexplained peer, not 4: the gateway-routed peer is accounted for
    assert totals["hits_unexplained"] == 1
    assert totals["peers"] == 2 and totals["peers_unexplained"] == 1
    assert totals["by_verdict"]["gateway"] == 1
    assert totals["by_verdict"]["unexplained"] == 1
    assert report["severity"] == "unexplained_hits"

    host = report["hosts"][0]
    assert host["reporting"] is True
    assert host["egress_ip"] == EGRESS
    assert host["approved_configured"] is True
    assert host["hits_unexplained"] == 1 and host["outside_hits"] == 1
    port = host["ports"][0]
    assert port["port"] == 8111 and port["gateway_routed"] is True
    assert port["models"] == ["llama-3"] and port["engines"] == ["vllm"]
    assert port["routed"]["requests"] == 1

    by_ip = {p["ip"]: p for p in port["peers"]}
    caller = by_ip["10.0.0.9"]
    assert caller["verdict"] == "gateway" and caller["explained"] is True
    assert caller["gateway_routed"] is True
    assert caller["token_attribution"] == "ip"
    assert caller["tokens"][0]["key_prefix"] == ("a" * 64)[:12]
    assert caller["tokens"][0]["owner_id"] == "user:1"
    assert caller["tokens"][0]["model"] == "llama-3"
    assert caller["tokens"][0]["count"] == 1
    assert "api_key_hash" not in caller["tokens"][0] or caller["tokens"][0]["api_key_hash"]

    intruder = by_ip["203.0.113.7"]
    assert intruder["verdict"] == "unexplained"
    assert intruder["reasons"] == ["gateway_routed_port"]
    assert intruder["gateway_routed"] is False
    # candidates only, and the report says so instead of implying a match
    assert intruder["token_attribution"] == "port"

    # the honest caveat belongs in the payload the UI renders
    assert "per-process" in report["ledger"]["note"]
    assert "without going through this gateway" in report["explanation"]


def test_build_report_without_ledger_evidence_calls_everything_unexplained():
    report = _report(snapshot=agent_snapshot())
    assert report["totals"]["routed_requests"] == 0
    assert report["totals"]["hits_unexplained"] == 4
    assert all(p["token_attribution"] == "none"
               for port in report["hosts"][0]["ports"] for p in port["peers"])
    assert report["ledger"]["entries"] == 0


def test_build_report_agent_allowlist_and_proxy_trust_explain_hits():
    snapshot = agent_snapshot(
        doc_overrides={"trusted_ips": ["10.0.0.9"]},
        port_overrides={"peers": [{"ip": "10.0.0.9", "hits": 3, "trusted": True},
                                  {"ip": "203.0.113.7", "hits": 1, "trusted": False}]},
    )
    allowlist = {"trusted_proxy_cidrs": [{"ip": "203.0.113.7", "source": "TRUSTED_PROXY_CIDRS"}],
                 "rate_limit_exclude_ips": []}
    report = _report(snapshot=snapshot, allowlist=allowlist)
    assert report["totals"]["hits_unexplained"] == 0
    verdicts = [p["verdict"] for p in report["hosts"][0]["ports"][0]["peers"]]
    assert sorted(verdicts) == ["trusted_by_agent", "trusted_proxy"]
    assert report["allowlist"]["sources"] == ["TRUSTED_PROXY_CIDRS"]
    assert report["severity"] == "clean"


def test_build_report_warns_when_agent_has_no_allowlist():
    snapshot = agent_snapshot(doc_overrides={
        "trusted_ips": [],
        "totals": {"ports_watched": 1, "hits_total": 0, "hits_unapproved": 0,
                   "peers": 0, "approved_configured": False, "hits_cumulative": 0},
    })
    snapshot["gpu_hosts"][0]["port_access"]["ports"][0].update(
        {"hits": 0, "hits_unapproved": 0, "peers": []}
    )
    report = _report(snapshot=snapshot)
    assert report["severity"] == "no_allowlist"
    assert report["hosts"][0]["approved_configured"] is False


def test_build_report_honours_window_and_skips_malformed_rows():
    routed_ledger(client_ip="10.0.0.9")
    snapshot = agent_snapshot(port_overrides={"peers": [
        {"ip": "10.0.0.9", "hits": 3}, "junk", {"nport": 99}, {"ip": "", "hits": 1},
    ]})
    snapshot["gpu_hosts"][0]["port_access"]["ports"].append({"source": "configured"})
    report = _report(snapshot=snapshot, window=30.0)
    assert report["ledger"]["window_seconds"] == 30.0
    assert len(report["hosts"][0]["ports"]) == 1  # the port-less row is dropped
    # "junk" is not a peer record at all; the other two non-address rows
    # survive as explicit unknown_address so the operator still sees them.
    assert len(report["hosts"][0]["ports"][0]["peers"]) == 3
    assert sum(1 for p in report["hosts"][0]["ports"][0]["peers"]
               if "unknown_address" in p["reasons"]) == 2

    # the same report, built outside the window, no longer explains the caller
    get_url_ledger()._entries[0]["ts"] = time.time() - 7200
    stale = _report(snapshot=agent_snapshot(), window=30.0)
    assert stale["totals"]["routed_requests"] == 0
    assert stale["totals"]["hits_unexplained"] == 4


def test_build_report_host_level_ledger_fallback_for_proxies():
    """nginx fronting :80 and routing to :8111 still shows up as a candidate."""
    # The gateway routed to this host's front door (:80) for a *different*
    # client address than the one the agent saw on :8111.
    record_routed_url("http://10.0.0.5:80/v1/chat/completions", client_ip="203.0.113.99")
    report = _report(snapshot=agent_snapshot())
    port_row = report["hosts"][0]["ports"][0]
    intruder = next(p for p in port_row["peers"] if p["ip"] == "203.0.113.7")
    assert port_row["gateway_routed"] is True       # we do route to this host
    assert intruder["token_attribution"] == "port"  # candidates, not proof
    assert intruder["verdict"] == "unexplained"
    assert intruder["reasons"] == ["gateway_routed_port"]


# --------------------------------------------------------------------------- #
# get_report / explain
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_get_report_disabled_short_circuits(monkeypatch):
    monkeypatch.setenv("PORT_ACCESS_ENABLED", "false")
    report = await svc.get_report()
    assert report["disabled"] is True and report["severity"] == "disabled"


@pytest.mark.asyncio
async def test_get_report_uses_and_bypasses_cache(monkeypatch):
    routed_ledger(client_ip="10.0.0.9")
    monkeypatch.setattr(poller, "get_snapshot", agent_snapshot)
    calls = []

    async def _no_db(report):
        calls.append(1)
        return report

    monkeypatch.setattr(svc, "enrich_identities", _no_db)

    first = await svc.get_report()
    assert first["cached"] is False
    assert first["severity"] == "unexplained_hits"
    second = await svc.get_report()
    assert second["cached"] is True
    assert len(calls) == 1
    # refresh=True skips the stored copy and sees the current ledger
    third = await svc.get_report(use_cache=False)
    assert third["cached"] is False
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_get_report_survives_a_broken_poller(monkeypatch):
    def _boom():
        raise RuntimeError("poller down")

    monkeypatch.setattr(poller, "get_snapshot", _boom)
    report = await svc.get_report(use_cache=False)
    assert report["severity"] == "empty"


def test_explain_key_hash_matches_the_stored_hash():
    assert svc.explain_key_hash("sk-test-123") == hashlib.sha256(b"sk-test-123").hexdigest()


def test_key_for_builds_ledger_join_keys():
    assert svc.key_for("10.0.0.5", 8111) == "10.0.0.5:8111"
    assert svc.key_for("2001:db8::1", "8111") == "[2001:db8::1]:8111"
    assert svc.key_for(None, 8111) is None
    assert svc.key_for("10.0.0.5", "not-a-port") is None
    assert svc.key_for("10.0.0.5", 0) is None


# --------------------------------------------------------------------------- #
# HTTP surface
# --------------------------------------------------------------------------- #
def _app(role):
    from llm_gateway.database import get_session

    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[current_active_user] = lambda: SimpleNamespace(
        id="u1", role=role, is_superuser=False
    )

    async def _sess():
        yield None

    app.dependency_overrides[get_session] = _sess
    return app


@pytest.mark.asyncio
async def test_port_access_endpoint_requires_manager():
    async with AsyncClient(transport=ASGITransport(app=_app(Role.VIEWER)),
                           base_url="http://test") as client:
        assert (await client.get("/admin/observability/port-access")).status_code == 403


@pytest.mark.asyncio
async def test_port_access_endpoint_returns_report_and_honours_refresh(monkeypatch):
    seen = []

    async def _report_impl(*, use_cache=True, window=None):
        seen.append(use_cache)
        return {"severity": "clean", "hosts": [], "totals": {"hits": 0}}

    monkeypatch.setattr(svc, "get_report", _report_impl)
    async with AsyncClient(transport=ASGITransport(app=_app(Role.MANAGER)),
                           base_url="http://test") as client:
        ok = await client.get("/admin/observability/port-access")
        assert ok.status_code == 200
        assert ok.json()["severity"] == "clean"
        assert await client.get("/admin/observability/port-access?refresh=true")
    assert seen == [True, False]


@pytest.mark.asyncio
async def test_port_access_explain_endpoint(monkeypatch):
    async with AsyncClient(transport=ASGITransport(app=_app(Role.ADMIN)),
                           base_url="http://test") as client:
        missing = await client.post("/admin/observability/port-access/explain", json={})
        assert missing.status_code == 422
        resp = await client.post("/admin/observability/port-access/explain", json={"key": "sk-test-123"})
    assert resp.status_code == 200
    assert resp.json()["key_hash"] == hashlib.sha256(b"sk-test-123").hexdigest()


def test_build_report_passes_workload_metadata_through():
    snapshot = agent_snapshot(port_overrides={"workload": {
        "runtime": "kubernetes", "pod": "llm-a-0", "namespace": "serving",
        "container_id": "abc123def456",
    }})
    report = _report(snapshot=snapshot)
    wl = report["hosts"][0]["ports"][0]["workload"]
    assert wl["runtime"] == "kubernetes" and wl["pod"] == "llm-a-0"

    snapshot = agent_snapshot(port_overrides={"workload": "not-a-dict"})
    assert _report(snapshot=snapshot)["hosts"][0]["ports"][0]["workload"] is None


def test_deployed_servers_map_nginx_direct_and_docker_crosscheck():
    snapshot = {
        "servers": [
            {
                "name": "vllm-nginx",
                "url": "https://vllm.example.com/v1",
                "server_type": "vllm",
                "status": "serving",
                "loaded_models": ["qwen3-8b"],
            },
            {
                "name": "vllm-direct",
                "url": "http://10.0.0.5:8000/v1",
                "server_type": "vllm",
                "status": "serving",
                "loaded_models": ["llama-3"],
            },
            {
                "name": "vllm-unverified",
                "url": "http://10.0.0.9:8009/v1",
                "server_type": "vllm",
                "status": "serving",
                "loaded_models": ["mistral-7b"],
            },
        ],
        "gpu_hosts": [
            {
                "name": "gpu-box-1",
                "url": "http://10.0.0.5:9101",
                "containers": {
                    "enabled": True,
                    "error": None,
                    "items": [
                        {
                            "name": "vllm-qwen",
                            "image": "vllm/vllm-openai:latest",
                            "engine": "vllm",
                            "ports": [8000],
                            "models": ["qwen3-8b"],
                        }
                    ],
                },
            }
        ],
        "clusters": [],
    }
    report = _report(snapshot=snapshot)
    deployed = {row["server"]: row for row in report["deployed_servers"]}

    nginx_row = deployed["vllm-nginx"]
    assert nginx_row["port"] == 443
    assert nginx_row["access_mode"] == "nginx_proxy"
    assert nginx_row["docker_match"]["container"] == "vllm-qwen"
    assert nginx_row["cross_check_status"] == "matched"

    direct_row = deployed["vllm-direct"]
    assert direct_row["port"] == 8000
    assert direct_row["access_mode"] == "direct"
    assert direct_row["docker_match"]["container"] == "vllm-qwen"
    assert direct_row["cross_check_status"] == "matched"

    unverified_row = deployed["vllm-unverified"]
    assert unverified_row["port"] == 8009
    assert unverified_row["access_mode"] == "direct"
    assert unverified_row["docker_match"] is None
    assert unverified_row["cross_check_status"] == "unverified"


def test_direct_port_trace_recording_dedupe_and_delta(monkeypatch):
    svc.clear_traces()
    monkeypatch.setenv("PORT_ACCESS_TRACE_COOLDOWN_S", "60")
    try:
        snapshot = {
            "servers": [
                {
                    "name": "160",
                    "url": "http://10.7.10.26:13313/v1",
                    "server_type": "vllm",
                    "status": "serving",
                    "loaded_models": ["qwen3.8-flash-next"],
                }
            ],
            "gpu_hosts": [
                {
                    "name": "Neysa160",
                    "url": "http://10.7.10.26:9835",
                    "port_access": {
                        "observed_at": "2026-12-24T12:00:00+00:00",
                        "trusted_ips": ["10.7.10.25/32"],
                        "totals": {"hits_total": 4, "hits_unapproved": 4, "approved_configured": True},
                        "ports": [
                            {
                                "port": 13313,
                                "kind": "vllm",
                                "engines": ["vllm"],
                                "models": ["qwen3.8-flash-next"],
                                "listening": True,
                                "hits": 4,
                                "hits_unapproved": 4,
                                "peers": [
                                    {
                                        "ip": "10.7.10.99",
                                        "hits": 4,
                                        "connections": 4,
                                        "trusted": False,
                                        "last_seen": "2026-12-24T12:00:00+00:00",
                                    }
                                ],
                                "active_peers": [
                                    {"ip": "10.7.10.99", "connections": 2, "last_seen": "2026-12-24T12:00:00+00:00"}
                                ],
                                "time_wait_peers": [
                                    {"ip": "10.7.10.99", "connections": 1, "last_seen": "2026-12-24T12:00:00+00:00"}
                                ],
                            }
                        ],
                    },
                }
            ],
            "clusters": [],
        }

        report = _report(snapshot=snapshot)
        recorded = svc.record_traces_from_report(report)
        assert len(recorded) == 1
        t = recorded[0]
        assert t["host"] == "Neysa160"
        assert t["port"] == 13313
        assert t["server"] == "160"
        assert t["models"] == ["qwen3.8-flash-next"]
        assert t["peer_ip"] == "10.7.10.99"
        assert t["verdict"] == svc.VERDICT_UNEXPLAINED
        assert t["explained"] is False
        assert t["hits_delta"] == 4
        assert t["total_hits"] == 4
        assert t["active_connections"] == 2
        assert t["recent_time_wait"] == 1

        # Unchanged poll within cooldown should not duplicate the trace.
        assert svc.record_traces_from_report(report) == []

        # Increasing hits records a new delta trace.
        snapshot["gpu_hosts"][0]["port_access"]["ports"][0]["hits"] = 7
        snapshot["gpu_hosts"][0]["port_access"]["ports"][0]["peers"][0]["hits"] = 7
        report2 = _report(snapshot=snapshot)
        recorded2 = svc.record_traces_from_report(report2)
        assert len(recorded2) == 1
        assert recorded2[0]["hits_delta"] == 3
        assert recorded2[0]["total_hits"] == 7
        assert len(svc.get_direct_traces()) == 2
    finally:
        svc.clear_traces()


def test_direct_port_trace_records_unattributed_gpu_load_background():
    svc.clear_traces()
    try:
        gpu_hosts = [
            {
                "name": "Neysa160",
                "url": "http://10.7.10.26:9835",
                "gpus": [
                    {
                        "index": 0,
                        "util_pct": 99.0,
                        "power_w": 293.0,
                        "processes": [
                            {"pid": 2798020, "model": "qwen3.8-flash-next", "server": "160"}
                        ],
                    }
                ],
                "port_access": {
                    "observed_at": "2026-12-24T12:00:00+00:00",
                    "trusted_ips": [],
                    "totals": {"hits_total": 0},
                    "ports": [
                        {
                            "port": 13313,
                            "models": ["qwen3.8-flash-next"],
                            "listening": True,
                            "hits": 0,
                            "peers": [],
                            "active_peers": [{"ip": "127.0.0.1", "connections": 1}],
                        }
                    ],
                },
            }
        ]
        servers = [
            {
                "name": "160",
                "url": "http://10.7.10.26:13313/v1",
                "models": ["qwen3.8-flash-next"],
            }
        ]
        recorded = svc.record_background_snapshot(gpu_hosts, servers)
        assert recorded
        kinds = {r["event_type"] for r in svc.get_direct_traces()}
        assert "unattributed_gpu_load" in kinds
        assert "active_socket" in kinds
        gpu_trace = next(r for r in svc.get_direct_traces() if r["event_type"] == "unattributed_gpu_load")
        assert gpu_trace["worker_pids"] == [2798020]
        assert gpu_trace["gpu_indices"] == [0]
        assert gpu_trace["util_pct"] == 99.0
    finally:
        svc.clear_traces()


@pytest.mark.asyncio
async def test_port_access_traces_endpoint_and_filtering():
    svc.clear_traces()
    try:
        report = {
            "hosts": [
                {
                    "host": "Neysa160",
                    "url": "http://10.7.10.26:9835",
                    "reporting": True,
                    "egress_ip": "192.168.48.6",
                    "ports": [
                        {
                            "port": 13313,
                            "models": ["qwen3.8-flash-next"],
                            "gateway_routed": False,
                            "routed": {"requests": 0},
                            "peers": [
                                {
                                    "ip": "10.7.10.77",
                                    "hits": 2,
                                    "connections": 2,
                                    "verdict": svc.VERDICT_UNEXPLAINED,
                                    "explained": False,
                                    "gateway_routed": False,
                                    "reasons": ["no_rule_matched"],
                                },
                                {
                                    "ip": "127.0.0.1",
                                    "hits": 1,
                                    "connections": 1,
                                    "verdict": svc.VERDICT_LOCAL,
                                    "explained": True,
                                    "gateway_routed": False,
                                    "reasons": ["local_interface"],
                                },
                            ],
                        }
                    ],
                }
            ],
            "deployed_servers": [],
            "unattributed_gpu_load": [],
        }
        svc.record_traces_from_report(report)

        async with AsyncClient(transport=ASGITransport(app=_app(Role.VIEWER)), base_url="http://test") as client:
            assert (await client.get("/admin/observability/port-access/traces")).status_code == 403

        async with AsyncClient(transport=ASGITransport(app=_app(Role.MANAGER)), base_url="http://test") as client:
            all_resp = await client.get("/admin/observability/port-access/traces")
            assert all_resp.status_code == 200
            assert all_resp.json()["total"] == 2

            unexp_resp = await client.get("/admin/observability/port-access/traces?unexplained_only=true")
            assert unexp_resp.status_code == 200
            assert unexp_resp.json()["total"] == 1
            assert unexp_resp.json()["traces"][0]["peer_ip"] == "10.7.10.77"

            other_host = await client.get("/admin/observability/port-access/traces?host=OtherHost")
            assert other_host.status_code == 200
            assert other_host.json()["total"] == 0
    finally:
        svc.clear_traces()
