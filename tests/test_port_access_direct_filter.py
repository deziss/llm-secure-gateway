"""Tests for excluding gateway self/egress traces and surfacing external direct IPs."""
import time

from llm_gateway.services.port_access_service import (
    DirectPortTraceStore,
    VERDICT_GATEWAY,
    VERDICT_UNEXPLAINED,
    get_direct_trace_store,
)
from llm_gateway import tracking


def _sample_report() -> dict:
    return {
        "deployed_servers": [
            {
                "server": "160",
                "host": "10.7.10.26",
                "port": 13313,
                "access_mode": "direct",
                "models": ["qwen3.8-flash-next"],
            }
        ],
        "hosts": [
            {
                "host": "Neysa160",
                "url": "http://10.7.10.26:9835",
                "reporting": True,
                "egress_ip": "192.168.48.7",
                "ports": [
                    {
                        "port": 13313,
                        "listening": True,
                        "gateway_routed": False,
                        "models": ["qwen3.8-flash-next"],
                        "peers": [
                            {
                                "ip": "192.168.48.7",
                                "hits": 12,
                                "verdict": VERDICT_UNEXPLAINED,
                                "explained": False,
                                "reasons": [],
                            },
                            {
                                "ip": "10.9.0.10",
                                "hits": 5,
                                "verdict": VERDICT_GATEWAY,
                                "explained": True,
                                "reasons": [],
                            },
                            {
                                "ip": "10.9.0.11",
                                "hits": 3,
                                "verdict": VERDICT_UNEXPLAINED,
                                "explained": False,
                                "reasons": ["self"],
                            },
                            {
                                "ip": "10.20.30.40",
                                "hits": 7,
                                "active_connections": 2,
                                "verdict": VERDICT_UNEXPLAINED,
                                "explained": False,
                                "reasons": ["unknown_peer"],
                            },
                        ],
                    }
                ],
            }
        ],
        "unattributed_gpu_load": [
            {
                "host": "Neysa160",
                "server": "160",
                "model": "qwen3.8-flash-next",
                "pids": [2798017],
                "gpu_indices": [0, 1],
                "max_util_pct": 99.0,
                "active_peers": [{"ip": "192.168.48.7", "connections": 1}],
                "reason": "pegged with gateway egress only",
            }
        ],
    }


def test_excludes_gateway_self_and_registered_server_gpu_noise():
    store = DirectPortTraceStore()
    now = time.time()
    recorded = store.record_from_report(_sample_report(), now_ts=now)
    # Only the external direct caller (10.20.30.40) should be recorded.
    assert len(recorded) == 1
    assert recorded[0]["peer_ip"] == "10.20.30.40"

    listed = store.list_traces()
    assert len(listed) == 1
    assert listed[0]["peer_ip"] == "10.20.30.40"

    direct_ips = store.get_direct_caller_ips(window_seconds=300, now_ts=now)
    assert len(direct_ips) == 1
    assert direct_ips[0]["ip_display"] == "10.20.30.40"
    assert direct_ips[0]["direct"] is True


def test_tracking_get_active_ips_merges_external_direct_caller_with_direct_flag():
    store = get_direct_trace_store()
    store.clear()
    tracking._active_ips.clear()
    try:
        store.record_from_report(_sample_report(), now_ts=time.time())
        ips = tracking.get_active_ips()
        assert len(ips) == 1
        assert ips[0]["ip_display"] == "10.20.30.40"
        assert ips[0]["direct"] is True
        assert "Neysa160:13313" in (ips[0]["client_tool"] or "")
    finally:
        store.clear()
        tracking._active_ips.clear()
