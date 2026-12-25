"""Tests for AI Infrastructure Control Center (Fleet Control) snapshot & API."""
from __future__ import annotations

from types import SimpleNamespace
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from llm_gateway.auth.models import Role, User
from llm_gateway.licensing.client import get_licencia_client
from llm_gateway.licensing.models import LicenseState, LicenseTier
from llm_gateway.models import BackendType, ModelServer
from llm_gateway.observability import api as obs_api
from llm_gateway.observability import store as store_mod
from llm_gateway.observability.collect import k8s as k8s_mod
from llm_gateway.observability.collect import poller
from llm_gateway.observability.fleet_control import (
    DEFAULT_SINGLE_STREAM_TPS,
    build_fleet_control_snapshot,
)
from llm_gateway.observability.store import TTFT_HIST_LEN
from llm_gateway.services.config_service import _backends_cache


def _set_plan(tier: LicenseTier, features: dict | None = None) -> None:
    get_licencia_client().state = LicenseState(
        tier=tier,
        is_valid=True,
        is_community=(tier == LicenseTier.COMMUNITY),
        features=features or {},
        limits={},
    )


@pytest.fixture(autouse=True)
def _reset_caches():
    _backends_cache.clear()
    yield
    _backends_cache.clear()


# --------------------------------------------------------------------------- #
# 1. GPU inventory + VRAM headroom + Process-to-model VRAM allocations
# --------------------------------------------------------------------------- #
def test_gpu_inventory_and_process_to_model_vram_allocation():
    snapshot = {
        "gpu_hosts": [
            {
                "name": "node-a100",
                "status": "ok",
                "source": "agent",
                "gpus": [
                    {
                        "index": 0,
                        "name": "NVIDIA A100-SXM4-80GB",
                        "vendor": "nvidia",
                        "uuid": "GPU-0000",
                        "util_pct": 80.0,
                        "mem_used_mib": 40960.0,
                        "mem_total_mib": 81920.0,
                        "temp_c": 64.0,
                        "power_w": 250.0,
                        "processes": [
                            {
                                "pid": 1001,
                                "name": "vllm.entrypoints.openai.api_server",
                                "engine": "vllm",
                                "server": "vllm-primary",
                                "model_hint": "llama3-70b",
                                "used_mib": 32768.0,
                            },
                            {
                                "pid": 1002,
                                "name": "ray::ServeReplica:default:qwen-7b",
                                "engine": "ray",
                                "used_mib": 6144.0,
                            },
                        ],
                    },
                    {
                        "index": 1,
                        "name": "NVIDIA A100-SXM4-80GB",
                        "vendor": "nvidia",
                        "uuid": "GPU-0001",
                        "util_pct": 20.0,
                        "mem_used_mib": 20480.0,
                        "mem_total_mib": 81920.0,
                        "temp_c": 52.0,
                        "power_w": 120.0,
                        "processes": [
                            {
                                "pid": 1003,
                                "name": "python3",
                                "server": "vllm-primary",
                                "used_mib": 16384.0,
                            },
                        ],
                    },
                ],
            }
        ],
        "servers": [
            {
                "name": "vllm-primary",
                "server_type": "vllm",
                "url": "http://vllm-primary:8000",
                "status": "ok",
                "models": ["Llama3-70B"],
                "gpu_host": "node-a100",
            },
            {
                "name": "ollama-pinned",
                "server_type": "ollama",
                "url": "http://ollama-pinned:11434",
                "status": "ok",
                "models": ["mistral-7b"],
                "gpu_host": "dcgm-host",
                "gpu_indices": [0],
            },
        ],
    }
    # Add a DCGM-style host without per-process list to verify pinned VRAM fallback.
    snapshot["gpu_hosts"].append(
        {
            "name": "dcgm-host",
            "status": "ok",
            "source": "dcgm",
            "gpus": [
                {
                    "index": 0,
                    "name": "NVIDIA L40S",
                    "vendor": "nvidia",
                    "util_pct": 30.0,
                    "mem_used_mib": 10240.0,
                    "mem_total_mib": 49152.0,
                    "temp_c": 58.0,
                }
            ],
        }
    )

    out = build_fleet_control_snapshot(None, snapshot)

    summary = out["summary"]
    assert summary["hosts"] == 2
    assert summary["gpus_total"] == 3
    # (81920 + 81920 + 49152) / 1024 = 208.0 GiB
    assert summary["vram_total_gib"] == pytest.approx(208.0, abs=0.05)
    # (40960 + 20480 + 10240) / 1024 = 70.0 GiB
    assert summary["vram_used_gib"] == pytest.approx(70.0, abs=0.05)
    assert summary["vram_free_gib"] == pytest.approx(138.0, abs=0.05)

    host_a = next(h for h in out["gpu_hosts"] if h["name"] == "node-a100")
    assert host_a["gpu_count"] == 2
    assert host_a["vram_used_gib"] == pytest.approx(60.0, abs=0.05)
    assert host_a["vram_total_gib"] == pytest.approx(160.0, abs=0.05)
    # (163840 - 61440) / 163840 * 100 = 62.5%
    assert host_a["vram_headroom_pct"] == pytest.approx(62.5, abs=0.1)
    assert host_a["avg_util_pct"] == pytest.approx(50.0, abs=0.1)

    allocs = {a["model"]: a for a in out["process_allocations"]}
    # Case/punctuation hint "llama3-70b" + single-model server fallback (pid 1003) merge onto "Llama3-70B".
    assert allocs["Llama3-70B"]["vram_mb"] == pytest.approx(32768.0 + 16384.0)
    assert allocs["Llama3-70B"]["worker_pids"] == [1001, 1003]
    assert allocs["Llama3-70B"]["gpu_indices"] == [0, 1]
    assert allocs["Llama3-70B"]["hosts"] == ["node-a100"]
    assert "vllm" in allocs["Llama3-70B"]["engines"]

    # Ray Serve replica name extracted as model "qwen-7b".
    assert allocs["qwen-7b"]["vram_mb"] == pytest.approx(6144.0)
    assert allocs["qwen-7b"]["worker_pids"] == [1002]

    models = {m["model"]: m for m in out["models"]}
    assert models["Llama3-70B"]["vram_allocated_mb"] == pytest.approx(49152.0)
    assert models["mistral-7b"]["vram_allocated_mb"] == pytest.approx(10240.0)


# --------------------------------------------------------------------------- #
# 2. Model/server KV, queue, TTFT (p50/p95 histogram), tok/s merge
# --------------------------------------------------------------------------- #
def test_model_server_metrics_and_ttft_merge():
    hist = [0] * TTFT_HIST_LEN
    # Put 19 samples in fast bucket (index 2 => 50ms) and 1 sample in slow bucket (index 10 => 2500ms)
    hist[2] = 19
    hist[10] = 1

    snapshot = {
        "gpu_hosts": [],
        "servers": [
            {
                "name": "vllm-1",
                "server_type": "vllm",
                "url": "http://vllm-1:8000",
                "status": "ok",
                "models": ["qwen-32b", "embed-small"],
                "running": 5,
                "waiting": 2,
                "kv_cache_pct": 40.0,
                "model_stats": {
                    "qwen-32b": {
                        "running": 3,
                        "waiting": 2,
                        "kv_cache_pct": 45.0,
                        "out_tok_s": 140.0,
                        "rps": 2.5,
                        "engines": 2,
                    }
                },
            }
        ],
    }
    live_stats = [
        {
            "server": "vllm-1",
            "model": "qwen-32b",
            "generating": 2,
            "waiting": 1,
            "tok_s_throughput_live": 110.0,
            "tok_s_decode_live": 38.0,
            "ttft_p50_ms": 95.0,
            "ttft_hist": hist,
            "requests_60s": 120,
        },
        {
            "server": "vllm-1",
            "model": "embed-small",
            "generating": 1,
            "waiting": 0,
            "tok_s_throughput_live": 80.0,
            "ttft_p50_ms": 18.0,
            "ttft_p95_ms": 42.0,
            "requests_60s": 60,
        },
    ]

    out = build_fleet_control_snapshot(None, snapshot, live_stats=live_stats)
    models = {m["model"]: m for m in out["models"]}

    q = models["qwen-32b"]
    assert q["replicas"] == 2
    assert q["healthy_replicas"] == 2
    assert q["kv_cache_pct"] == pytest.approx(45.0)
    assert q["running"] == 3
    assert q["waiting"] == 2
    assert q["queue_depth"] == 5
    # Server per-model out_tok_s (140.0) & rps (2.5) win over gateway live values.
    assert q["tok_s"] == pytest.approx(140.0)
    assert q["tps"] == pytest.approx(38.0)
    assert q["rps"] == pytest.approx(2.5)
    assert q["ttft_p50_ms"] == pytest.approx(95.0)
    assert q["ttft_p95_ms"] is not None and q["ttft_p95_ms"] >= 50.0

    e = models["embed-small"]
    assert e["tok_s"] == pytest.approx(80.0)
    assert e["ttft_p95_ms"] == pytest.approx(42.0)

    # Fleet totals: 3+1 running, 2+0 waiting
    assert out["summary"]["total_running"] == 4
    assert out["summary"]["total_waiting"] == 2
    assert out["summary"]["total_tok_s"] == pytest.approx(220.0)


# --------------------------------------------------------------------------- #
# 3. Capacity status levels (optimal, constrained, saturated, degraded) & estimates
# --------------------------------------------------------------------------- #
def test_capacity_statuses_and_concurrent_agent_estimates():
    snapshot = {
        "gpu_hosts": [],
        "servers": [
            {
                "name": "srv-opt",
                "server_type": "vllm",
                "url": "http://opt:8000",
                "status": "ok",
                "models": ["model-optimal"],
                "running": 1,
                "waiting": 0,
                "kv_cache_pct": 25.0,
                "gen_tok_s": 35.0,
            },
            {
                "name": "srv-con",
                "server_type": "vllm",
                "url": "http://con:8000",
                "status": "ok",
                "models": ["model-constrained"],
                "running": 4,
                "waiting": 2,
                "kv_cache_pct": 75.0,
                "gen_tok_s": 90.0,
            },
            {
                "name": "srv-sat",
                "server_type": "vllm",
                "url": "http://sat:8000",
                "status": "ok",
                "models": ["model-saturated"],
                "running": 6,
                "waiting": 5,
                "kv_cache_pct": 91.0,
                "gen_tok_s": 80.0,
            },
            {
                "name": "srv-deg",
                "server_type": "vllm",
                "url": "http://deg:8000",
                "status": "unreachable",
                "error": "connection refused",
                "kv_cache_pct": 20.0,
                "models": ["model-degraded"],
            },
            {
                "name": "srv-deg-notelem",
                "server_type": "vllm",
                "url": "http://deg2:8000",
                "status": "unreachable",
                "error": "timeout",
                "models": ["model-degraded-notelem"],
            },
        ],
    }

    # Also test a model discovered only via a configured backend with no telemetry yet
    backends = [
        SimpleNamespace(
            name="srv-notelem",
            backend_type=BackendType.VLLM,
            base_url="http://notelem:8000",
            fallback_urls=[],
            models=["model-unknown"],
            gpu_host=None,
            gpu_indices=None,
        )
    ]
    # Force srv-notelem status to something non-ok via snapshot override? No, backend defaults to ok,
    # so instead test a k8s workload with 0 ready and 0 desired / no telemetry for None estimate.
    out = build_fleet_control_snapshot(None, snapshot, backends=backends)
    models = {m["model"]: m for m in out["models"]}

    assert models["model-optimal"]["capacity_status"] == "optimal"
    assert models["model-optimal"]["estimated_max_concurrent_agents"] is not None
    assert models["model-optimal"]["estimated_max_concurrent_agents"] > 1
    assert models["model-optimal"]["headroom_pct"] == pytest.approx(75.0)

    assert models["model-constrained"]["capacity_status"] == "constrained"
    assert models["model-constrained"]["estimated_max_concurrent_agents"] >= 4

    assert models["model-saturated"]["capacity_status"] == "saturated"
    assert out["summary"]["models_saturated"] == 1

    assert models["model-degraded"]["capacity_status"] == "degraded"
    assert models["model-degraded"]["estimated_max_concurrent_agents"] == 0
    assert models["model-degraded"]["headroom_pct"] == 0.0

    assert models["model-degraded-notelem"]["capacity_status"] == "degraded"
    assert models["model-degraded-notelem"]["estimated_max_concurrent_agents"] is None

    # srv-notelem had healthy backend ("ok") so has_telemetry is True; verify default TPS projection.
    assert models["model-unknown"]["estimated_max_concurrent_agents"] == pytest.approx(
        round((DEFAULT_SINGLE_STREAM_TPS * 4.0) / (DEFAULT_SINGLE_STREAM_TPS * 0.5))
    )


def test_capacity_estimate_is_none_without_telemetry_or_healthy_server():
    out = build_fleet_control_snapshot(
        None,
        {"gpu_hosts": [], "servers": []},
        k8s_workloads=[
            {
                "name": "cluster-a",
                "workloads": [
                    {
                        "name": "idle-deploy",
                        "model": "cold-model",
                        "replicas_ready": 0,
                        "replicas_desired": 0,
                    }
                ],
            }
        ],
    )
    m = out["models"][0]
    assert m["model"] == "cold-model"
    assert m["estimated_max_concurrent_agents"] is None


# --------------------------------------------------------------------------- #
# 4. K8s replicas, active quarantines, and open circuit breakers
# --------------------------------------------------------------------------- #
def test_k8s_replicas_quarantines_and_circuit_breakers():
    snapshot = {
        "gpu_hosts": [],
        "servers": [
            {
                "name": "vllm-a",
                "server_type": "vllm",
                "url": "http://vllm-a:8000",
                "status": "ok",
                "models": ["llama-8b"],
                "running": 1,
                "waiting": 0,
                "kv_cache_pct": 20.0,
            },
            {
                "name": "vllm-b",
                "server_type": "vllm",
                "url": "http://vllm-b:8000",
                "status": "ok",
                "models": ["qwen-14b"],
                "running": 0,
                "waiting": 0,
            },
        ],
    }
    k8s_workloads = [
        {
            "name": "prod-cluster",
            "workloads": [
                {
                    "name": "llama-8b-vllm",
                    "model": "llama-8b",
                    "replicas_ready": 1,
                    "replicas_desired": 3,
                },
                {
                    "name": "k8s-only-embed",
                    "model": "bge-large",
                    "replicas_ready": 2,
                    "replicas_desired": 2,
                    "metrics": {
                        "kv_cache_pct": 30.0,
                        "gen_tok_s": 55.0,
                        "running": 1,
                        "waiting": 0,
                    },
                },
            ],
        }
    ]
    active_quarantines = [
        {
            "backend_name": "vllm-a",
            "model_name": "llama-8b",
            "remaining_seconds": 45,
            "reason": "Upstream 429 rate limit",
        }
    ]
    breaker_states = {
        "http://vllm-b:8000": "open",
        "http://vllm-b:8000/": "open",  # trailing-slash duplicate should count once
        "http://vllm-a:8000": "closed",
    }

    out = build_fleet_control_snapshot(
        None,
        snapshot,
        k8s_workloads=k8s_workloads,
        active_quarantines=active_quarantines,
        breaker_states=breaker_states,
    )

    assert out["summary"]["active_quarantines"] == 1
    assert out["summary"]["open_circuits"] == 1
    assert out["summary"]["servers_total"] == 2
    assert out["summary"]["servers_healthy"] == 1

    models = {m["model"]: m for m in out["models"]}

    llama = models["llama-8b"]
    assert llama["quarantined"] is True
    assert llama["quarantine_remaining_s"] == 45
    assert "Upstream 429 rate limit" in (llama["quarantine_reason"] or "")
    assert llama["k8s_ready_replicas"] == 1
    assert llama["k8s_desired_replicas"] == 3
    assert llama["capacity_status"] == "degraded"
    assert llama["healthy_replicas"] == 0

    qwen = models["qwen-14b"]
    assert qwen["servers"][0]["circuit_state"] == "open"
    assert qwen["servers"][0]["status"] == "circuit_open"
    assert qwen["capacity_status"] == "degraded"

    bge = models["bge-large"]
    assert bge["k8s_ready_replicas"] == 2
    assert bge["k8s_desired_replicas"] == 2
    assert bge["tok_s"] == pytest.approx(55.0)
    assert bge["capacity_status"] == "optimal"

    rec_codes = {r["code"] for r in out["recommendations"]}
    assert "circuit_breaker_open" in rec_codes
    assert "model_quarantined" in rec_codes


# --------------------------------------------------------------------------- #
# 5. Recommendations coverage
# --------------------------------------------------------------------------- #
def test_recommendations_all_conditions():
    snapshot = {
        "gpu_hosts": [
            {
                "name": "gpu-hot",
                "status": "ok",
                "gpus": [
                    {
                        "index": 0,
                        "name": "H100",
                        "util_pct": 85.0,
                        "mem_used_mib": 70000.0,
                        "mem_total_mib": 81920.0,
                        "temp_c": 91.0,
                        "xid_errors": 2,
                        "processes": [
                            {
                                "pid": 555,
                                "name": "rogue-training-job",
                                "used_mib": 30000.0,
                            }
                        ],
                    },
                    {
                        "index": 1,
                        "name": "H100",
                        "util_pct": 50.0,
                        "mem_used_mib": 16384.0,
                        "mem_total_mib": 81920.0,
                        "temp_c": 85.0,
                        "processes": [
                            {
                                "pid": 556,
                                "name": "vllm",
                                "model_hint": "idle-big-model",
                                "used_mib": 16384.0,
                            }
                        ],
                    },
                ],
            }
        ],
        "servers": [
            {
                "name": "srv-sat",
                "server_type": "vllm",
                "url": "http://sat:8000",
                "status": "ok",
                "models": ["busy-model"],
                "running": 8,
                "waiting": 14,
                "kv_cache_pct": 96.0,
                "gen_tok_s": 50.0,
            },
            {
                "name": "srv-idle",
                "server_type": "vllm",
                "url": "http://idle:8000",
                "status": "ok",
                "models": ["idle-big-model"],
                "running": 0,
                "waiting": 0,
                "kv_cache_pct": 10.0,
                "gen_tok_s": 0.0,
            },
        ],
    }

    out = build_fleet_control_snapshot(None, snapshot)
    recs = out["recommendations"]
    by_code = {r["code"]: r for r in recs}

    # Saturated KV cache (>= 95% => critical)
    assert "kv_cache_saturated" in by_code
    assert by_code["kv_cache_saturated"]["severity"] == "critical"
    assert by_code["kv_cache_saturated"]["target"] == "busy-model"

    # High queue depth (>= 12 => critical)
    assert "high_queue_depth" in by_code
    assert by_code["high_queue_depth"]["severity"] == "critical"
    assert by_code["high_queue_depth"]["target"] == "busy-model"

    # GPU XID error
    assert "gpu_xid_error" in by_code
    assert by_code["gpu_xid_error"]["severity"] == "critical"
    assert by_code["gpu_xid_error"]["target"] == "gpu-hot:gpu0"

    # GPU high temperature (critical on gpu0 >=90C, warn on gpu1 >=83C)
    temp_recs = [r for r in recs if r["code"] == "gpu_high_temperature"]
    assert len(temp_recs) == 2
    temp_by_target = {r["target"]: r for r in temp_recs}
    assert temp_by_target["gpu-hot:gpu0"]["severity"] == "critical"
    assert temp_by_target["gpu-hot:gpu1"]["severity"] == "warn"

    # High unattributed GPU load
    assert "high_unattributed_gpu_load" in by_code
    assert by_code["high_unattributed_gpu_load"]["severity"] == "warn"
    assert by_code["high_unattributed_gpu_load"]["target"] == "gpu-hot:gpu0"

    # Idle large VRAM consolidation candidate
    assert "consolidation_candidate" in by_code
    assert by_code["consolidation_candidate"]["severity"] == "info"
    assert by_code["consolidation_candidate"]["target"] == "idle-big-model"

    # Recommendations are sorted critical -> warn -> info
    sev_rank = {"critical": 0, "warn": 1, "info": 2}
    ranks = [sev_rank[r["severity"]] for r in recs]
    assert ranks == sorted(ranks)


# --------------------------------------------------------------------------- #
# 6. HTTP endpoint GET /admin/observability/fleet-control (Community + RBAC)
# --------------------------------------------------------------------------- #
async def test_fleet_control_http_community_tier_and_rbac(
    client: AsyncClient, db_session, monkeypatch
):
    from llm_gateway import proxy_helpers
    from llm_gateway.auth.users import current_active_user
    from llm_gateway.main import app

    # Community plan: observability_live enabled, full observability off.
    _set_plan(LicenseTier.COMMUNITY)

    # Seed a backend in DB so config_service.list_backends(session) returns it.
    backend = ModelServer(
        name="vllm-comm",
        base_url="http://vllm-comm:8000",
        backend_type=BackendType.VLLM,
        models=["qwen-7b"],
        gpu_host="comm-gpu",
    )
    db_session.add(backend)
    await db_session.commit()
    _backends_cache.clear()

    # Mock poller, live stats, k8s, quarantines, circuit breaker.
    monkeypatch.setattr(
        poller,
        "get_snapshot",
        lambda: {
            "servers": [
                {
                    "name": "vllm-comm",
                    "server_type": "vllm",
                    "url": "http://vllm-comm:8000",
                    "status": "ok",
                    "models": ["qwen-7b"],
                    "running": 2,
                    "waiting": 1,
                    "kv_cache_pct": 55.0,
                    "gen_tok_s": 72.0,
                    "gpu_host": "comm-gpu",
                }
            ],
            "gpu_hosts": [
                {
                    "name": "comm-gpu",
                    "status": "ok",
                    "source": "agent",
                    "gpus": [
                        {
                            "index": 0,
                            "name": "RTX 4090",
                            "util_pct": 65.0,
                            "mem_used_mib": 14000.0,
                            "mem_total_mib": 24576.0,
                            "temp_c": 68.0,
                            "processes": [
                                {
                                    "pid": 42,
                                    "name": "vllm",
                                    "model_hint": "qwen-7b",
                                    "used_mib": 12000.0,
                                }
                            ],
                        }
                    ],
                }
            ],
            "nodes": [],
        },
    )

    fake_live = SimpleNamespace(
        snapshot=lambda: [
            {
                "server": "vllm-comm",
                "model": "qwen-7b",
                "generating": 2,
                "waiting": 1,
                "tok_s_throughput_live": 72.0,
                "tok_s_decode_live": 36.0,
                "ttft_p50_ms": 80.0,
                "requests_60s": 40,
            }
        ]
    )
    monkeypatch.setattr(store_mod, "get_live_stats", lambda: fake_live)
    monkeypatch.setattr(
        k8s_mod,
        "get_snapshot",
        lambda: [
            {
                "name": "k8s-dev",
                "workloads": [
                    {
                        "name": "qwen-deploy",
                        "model": "qwen-7b",
                        "replicas_ready": 2,
                        "replicas_desired": 2,
                    }
                ],
            }
        ],
    )
    monkeypatch.setattr(
        proxy_helpers,
        "get_active_quarantines",
        lambda: [
            {
                "backend_name": "vllm-comm",
                "model_name": "qwen-7b",
                "remaining_seconds": 30,
            }
        ],
    )
    fake_cb = SimpleNamespace(get_status=lambda: {"http://vllm-comm:8000": "closed"})
    monkeypatch.setattr(proxy_helpers, "get_circuit_breaker", lambda: fake_cb)

    # Manager role succeeds on Community tier!
    manager = User(
        id=uuid.uuid4(),
        email="mgr@test.local",
        hashed_password="hash",
        is_active=True,
        is_superuser=False,
        role=Role.MANAGER,
        is_verified=True,
    )
    app.dependency_overrides[current_active_user] = lambda: manager

    resp = await client.get("/admin/observability/fleet-control")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    for key in (
        "generated_at",
        "summary",
        "gpu_hosts",
        "process_allocations",
        "models",
        "servers",
        "recommendations",
    ):
        assert key in body

    assert body["summary"]["hosts"] == 1
    assert body["summary"]["gpus_total"] == 1
    assert body["summary"]["active_quarantines"] == 1
    assert body["models"][0]["model"] == "qwen-7b"
    assert body["models"][0]["vram_allocated_mb"] == pytest.approx(12000.0)
    assert body["models"][0]["k8s_ready_replicas"] == 2
    assert body["models"][0]["quarantined"] is True

    # Viewer role is forbidden (requires require_manager).
    viewer = User(
        id=uuid.uuid4(),
        email="viewer@test.local",
        hashed_password="hash",
        is_active=True,
        is_superuser=False,
        role=Role.VIEWER,
        is_verified=True,
    )
    app.dependency_overrides[current_active_user] = lambda: viewer
    resp_viewer = await client.get("/admin/observability/fleet-control")
    assert resp_viewer.status_code == 403

    # Verify k8s failure falls back best-effort to [] without breaking endpoint.
    app.dependency_overrides[current_active_user] = lambda: manager
    monkeypatch.setattr(k8s_mod, "get_snapshot", lambda: (_ for _ in ()).throw(RuntimeError("k8s down")))
    resp_nok8s = await client.get("/admin/observability/fleet-control")
    assert resp_nok8s.status_code == 200
    assert resp_nok8s.json()["models"][0]["k8s_ready_replicas"] is None

    # Verify mount gate still blocks when observability_live is explicitly disabled on Community.
    _set_plan(LicenseTier.COMMUNITY, {"observability_live": False})
    resp_off = await client.get("/admin/observability/fleet-control")
    assert resp_off.status_code == 403


def test_fleet_control_route_has_no_pro_only_gate():
    route = next(
        r
        for r in obs_api.router.routes
        if r.path == f"{obs_api.router.prefix}/fleet-control" and "GET" in r.methods
    )
    gates = {n for d in route.dependencies for n in getattr(d.dependency, "gate_names", ())}
    assert "observability" not in gates
