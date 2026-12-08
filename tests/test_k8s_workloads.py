"""Kubernetes inference-workload tracking: classification, health, CRDs, pod-proxy metrics.

The API server is an httpx.MockTransport serving recorded-shape JSON, so the real list /
RBAC / CRD-absent / proxy paths run without a cluster.
"""
from __future__ import annotations

import httpx
import pytest

from llm_gateway.observability.collect import k8s


def _pod(name, ns="ml", image="vllm/vllm-openai:v0.11.0", args=None, labels=None, owner=None,
         ready=True, restarts=0, waiting=None, terminated=None, gpus=1, phase="Running",
         ports=None, unschedulable=None):
    cs = {"name": "c", "ready": ready, "restartCount": restarts, "state": {}, "lastState": {}}
    if waiting:
        cs["state"] = {"waiting": {"reason": waiting}}
    if terminated:
        cs["lastState"] = {"terminated": {"reason": terminated, "exitCode": 137}}
    conds = []
    if unschedulable:
        conds.append({"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": unschedulable})
    return {
        "metadata": {"name": name, "namespace": ns, "labels": labels or {},
                     "ownerReferences": [owner] if owner else []},
        "spec": {"nodeName": "gpu-node-1", "containers": [{
            "name": "c", "image": image, "args": args or [],
            "ports": ports if ports is not None else [{"containerPort": 8000, "name": "http"}],
            "resources": {"limits": {"nvidia.com/gpu": str(gpus)}} if gpus else {},
        }]},
        "status": {"phase": phase, "containerStatuses": [cs], "conditions": conds,
                   "startTime": "2026-12-01T00:00:00Z"},
    }


def _rs_owner(deploy, h="7d9f"):
    return {"kind": "ReplicaSet", "name": f"{deploy}-{h}"}


# --------------------------------------------------------------- classify ----
@pytest.mark.parametrize("image,args,kind", [
    ("vllm/vllm-openai:v0.11.0", ["--model", "meta-llama/Llama-3.1-8B"], "vllm"),
    ("python:3.12", ["vllm", "serve", "Qwen/Qwen3-8B"], "vllm"),
    ("lmsysorg/sglang:v0.5", [], "sglang"),
    ("custom:1", ["python3", "-m", "sglang.launch_server"], "sglang"),
    ("ghcr.io/huggingface/text-generation-inference:3.3", [], "tgi"),
    ("nvcr.io/nvidia/tritonserver:25.01-trtllm-python-py3", [], "triton"),
    ("openmmlab/lmdeploy:latest", [], "lmdeploy"),
    ("ollama/ollama:0.12", [], "ollama"),
    ("nvcr.io/nim/meta/llama-3.1-8b-instruct:1.8", [], "nim"),
    ("rayproject/ray-ml:2.51.0-gpu", [], "ray"),
    ("ghcr.io/ggml-org/llama.cpp:server", [], "llamacpp"),
    ("postgres:18", [], None),
    ("nginx:1.29", ["nginx", "-g", "daemon off;"], None),
])
def test_classify_container(image, args, kind):
    assert k8s.classify_container(image, args) == kind


def test_model_from_args_prefers_served_name_and_never_reads_env():
    assert k8s.model_from_args(["--model", "/models/llama", "--served-model-name", "llama-8b"]) == "llama-8b"
    assert k8s.model_from_args(["--model=Qwen/Qwen3-8B"]) == "Qwen/Qwen3-8B"
    assert k8s.model_from_args(["vllm", "serve", "mistral-7b", "--port", "8000"]) == "mistral-7b"
    assert k8s.model_from_args([], "nvcr.io/nim/meta/llama-3.1-8b-instruct:1.8", "nim") == "meta/llama-3.1-8b-instruct"
    assert k8s.model_from_args(["--port", "8000"]) is None


# ----------------------------------------------------------------- health ----
def test_deployment_grouping_health_and_problems():
    k8s._prev_restarts.clear()
    pods = [
        _pod("llama-7d9f-a", owner=_rs_owner("llama"), labels={"app": "llama", "pod-template-hash": "7d9f"},
             args=["--model", "meta-llama/Llama-3.1-8B"]),
        _pod("llama-7d9f-b", owner=_rs_owner("llama"), labels={"app": "llama", "pod-template-hash": "7d9f"},
             ready=False, waiting="CrashLoopBackOff", terminated="OOMKilled", restarts=4),
        _pod("db-0", image="postgres:18", owner={"kind": "StatefulSet", "name": "db"}),  # not inference
    ]
    deps = [{"metadata": {"name": "llama", "namespace": "ml"}, "spec": {"replicas": 2}}]
    svcs = [{"metadata": {"name": "llama-svc", "namespace": "ml"}, "spec": {"selector": {"app": "llama"}}}]
    wl = k8s.build_workloads("prod", pods, deps, [], svcs, {})
    assert len(wl) == 1
    w = wl[0]
    assert (w["kind"], w["name"], w["engine"], w["model"]) == ("Deployment", "llama", "vllm", "meta-llama/Llama-3.1-8B")
    assert (w["replicas_desired"], w["replicas_ready"]) == (2, 1)
    assert w["status"] == "degraded"
    assert any("CrashLoopBackOff" in p for p in w["problems"])
    assert any("OOMKilled" in p for p in w["problems"])
    assert w["gpus_requested"] == 2
    assert "llama-svc.ml.svc.cluster.local" in w["services"]
    assert all("labels" not in p for p in w["pods"])

    # Restart since the previous refresh is reported as a delta.
    pods[1]["status"]["containerStatuses"][0]["restartCount"] = 6
    w2 = k8s.build_workloads("prod", pods, deps, [], svcs, {})[0]
    assert w2["restarts_delta"] == 2


def test_all_replicas_down_and_unschedulable():
    k8s._prev_restarts.clear()
    pods = [_pod("sg-1", image="lmsysorg/sglang:v0.5", owner={"kind": "StatefulSet", "name": "sg"},
                 ready=False, phase="Pending", unschedulable="0/3 nodes: insufficient nvidia.com/gpu")]
    sts = [{"metadata": {"name": "sg", "namespace": "ml"}, "spec": {"replicas": 1}}]
    w = k8s.build_workloads("c", pods, [], sts, [], {})[0]
    assert w["status"] == "down"
    assert any("insufficient nvidia.com/gpu" in p for p in w["problems"])


def test_kserve_and_rayservice_crds():
    k8s._prev_restarts.clear()
    isvc = {"metadata": {"name": "llama-isvc", "namespace": "kserve"},
            "spec": {"predictor": {"minReplicas": 1, "model": {"modelFormat": {"name": "huggingface"},
                                                               "storageUri": "hf://meta-llama/Llama-3.1-8B"}}},
            "status": {"url": "http://llama-isvc.kserve.example.com",
                       "conditions": [{"type": "Ready", "status": "False", "message": "predictor not ready"}]}}
    rays = {"metadata": {"name": "llm-svc", "namespace": "ray"},
            "status": {"serviceStatus": "Running",
                       "activeServiceStatus": {"rayClusterName": "llm-svc-raycluster-x",
                                               "applicationStatuses": {"llm": {"status": "RUNNING",
                                                                               "serveDeploymentStatuses": {"LLMServer": {"status": "HEALTHY"}}}}}}}
    ray_pod = _pod("llm-svc-raycluster-x-head", ns="ray", image="rayproject/ray-ml:2.51.0-gpu",
                   labels={"ray.io/cluster": "llm-svc-raycluster-x", "ray.io/node-type": "head"}, gpus=0)
    wl = {(w["kind"], w["name"]): w for w in k8s.build_workloads(
        "c", [ray_pod], [], [], [], {"InferenceService": [isvc], "RayService": [rays]})}
    i = wl[("InferenceService", "llama-isvc")]
    assert i["status"] == "down" and i["cr_ready"] is False
    assert i["engine"] == "vllm" and i["model"] == "Llama-3.1-8B"
    assert i["status_message"] == "predictor not ready"
    r = wl[("RayService", "llm-svc")]
    assert r["cr_ready"] is True and r["replicas_ready"] == 1
    assert r["ray_apps"][0]["deployments"][0]["status"] == "HEALTHY"


def test_link_servers_by_service_dns_and_kserve_url():
    clusters = [{"name": "prod", "workloads": [
        {"namespace": "ml", "kind": "Deployment", "name": "llama", "status": "healthy",
         "services": ["llama-svc.ml.svc.cluster.local", "llama-svc.ml.svc"]},
        {"namespace": "kserve", "kind": "InferenceService", "name": "q", "status": "degraded",
         "services": [], "url": "http://q.kserve.example.com"},
    ]}]
    servers = [{"name": "a", "url": "http://llama-svc.ml.svc:8000/v1"},
               {"name": "b", "url": "https://q.kserve.example.com/v1"},
               {"name": "c", "url": "http://elsewhere:8000"}]
    links = k8s.link_servers(servers, clusters)
    assert links["a"]["name"] == "llama" and links["b"]["status"] == "degraded"
    assert "c" not in links


# ------------------------------------------------------------ API refresh ----
VLLM_METRICS = ('vllm:num_requests_running{model_name="llama"} 3\n'
                'vllm:num_requests_waiting{model_name="llama"} 1\n'
                'vllm:kv_cache_usage_perc{model_name="llama"} 0.5\n')


def _api(routes: dict, seen: list | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.url.path, request.headers.get("authorization")))
        body = routes.get(request.url.path)
        if body is None:
            return httpx.Response(404)
        if isinstance(body, int):
            return httpx.Response(body)
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=body)
    return httpx.MockTransport(handler)


CLUSTER = {"name": "lab", "api_url": "https://k8s.lab:6443", "token": "tok-123", "ca_cert": None,
           "verify_tls": True, "namespaces": [], "scrape_metrics": True, "enabled": True}


async def test_fetch_cluster_end_to_end_with_rbac_gap_and_pod_proxy_metrics():
    k8s._prev_restarts.clear()
    pod = _pod("llama-7d9f-a", owner=_rs_owner("llama"), labels={"app": "llama", "pod-template-hash": "7d9f"},
               args=["--served-model-name", "llama"])
    seen: list = []
    routes = {
        "/api/v1/pods": {"items": [pod], "metadata": {}},
        "/apis/apps/v1/deployments": {"items": [{"metadata": {"name": "llama", "namespace": "ml"}, "spec": {"replicas": 1}}]},
        "/apis/apps/v1/statefulsets": 403,
        "/api/v1/services": {"items": []},
        "/api/v1/namespaces/ml/pods/llama-7d9f-a:8000/proxy/metrics": VLLM_METRICS,
    }
    res = await k8s.fetch_cluster(CLUSTER, transport=_api(routes, seen))
    assert res["status"] == "ok", res
    assert any("statefulsets: forbidden" in w for w in res["warnings"])
    assert res["crds"] == []   # every CRD path 404 -> not installed, no warning
    assert not any("InferenceService" in w for w in res["warnings"])
    w = res["workloads"][0]
    assert w["status"] == "healthy"
    assert w["metrics"]["running"] == 3 and w["metrics"]["kv_cache_pct"] == 50.0
    assert w["metrics"]["kind"] == "vllm"
    assert all(auth == "Bearer tok-123" for _, auth in seen)
    assert "token" not in res


async def test_fetch_cluster_namespaced_paths():
    seen: list = []
    cluster = {**CLUSTER, "namespaces": ["ml", "kserve"], "scrape_metrics": False}
    res = await k8s.fetch_cluster(cluster, transport=_api({}, seen))
    paths = {p for p, _ in seen}
    assert "/api/v1/namespaces/ml/pods" in paths and "/api/v1/namespaces/kserve/pods" in paths
    assert "/api/v1/pods" not in paths
    assert res["status"] == "ok"


async def test_fetch_cluster_bad_token_is_unreachable_with_reason():
    res = await k8s.fetch_cluster(CLUSTER, transport=_api({"/api/v1/pods": 401}))
    assert res["status"] == "unreachable"
    assert "401" in res["error"]


async def test_metrics_proxy_403_explains_rbac():
    k8s._prev_restarts.clear()
    pod = _pod("tgi-1", image="ghcr.io/huggingface/text-generation-inference:3", owner={"kind": "StatefulSet", "name": "tgi"})
    routes = {"/api/v1/pods": {"items": [pod]}, "/apis/apps/v1/statefulsets": {"items": []},
              "/apis/apps/v1/deployments": {"items": []}, "/api/v1/services": {"items": []},
              "/api/v1/namespaces/ml/pods/tgi-1:8000/proxy/metrics": 403}
    res = await k8s.fetch_cluster(CLUSTER, transport=_api(routes))
    w = res["workloads"][0]
    assert w["metrics"] is None
    assert "pods/proxy" in w["metrics_error"]


async def test_disabled_and_bad_in_cluster():
    assert (await k8s.fetch_cluster({**CLUSTER, "enabled": False}))["status"] == "disabled"
    res = await k8s.fetch_cluster({**CLUSTER, "api_url": "in-cluster"})
    assert res["status"] in ("unsupported", "ok", "unreachable")


# ------------------------------------------------------- deployments view ----
def test_build_deployments_hides_cluster_credentials_and_merges_containers():
    from llm_gateway.observability.api import build_deployments

    servers = [{"name": "a", "url": "http://llama-svc.ml.svc:8000", "server_type": "vllm", "kind": "vllm",
                "status": "ok"}]
    hosts = [{"name": "gpu1", "containers": {"enabled": True, "error": None,
                                             "items": [{"id": "abc", "name": "vllm1", "engine": "vllm"}]}},
             {"name": "gpu2", "containers": {"enabled": True, "error": "PermissionError", "items": []}}]
    clusters = [{"name": "prod", "status": "ok", "token": "SECRET", "ca_cert": "PEM",
                 "workloads": [{"namespace": "ml", "kind": "Deployment", "name": "llama", "status": "healthy",
                                "services": ["llama-svc.ml.svc"]}]}]
    out = build_deployments(servers, hosts, clusters)
    assert "SECRET" not in repr(out) and "PEM" not in repr(out)
    assert out["containers"][0]["host"] == "gpu1"
    assert out["docker_errors"] == [{"host": "gpu2", "error": "PermissionError"}]
    assert out["engines"][0]["k8s"]["name"] == "llama"


# ------------------------------------------------------------------ alerts ----
def test_deployment_alert_samples():
    from llm_gateway.alerts import incidents

    snap = {"servers": [{"name": "ray", "ray_apps": [{"name": "llm", "deployments": [{"name": "D", "status": "UNHEALTHY"}]}]}],
            "gpu_hosts": [{"name": "h", "containers": {"items": [
                {"name": "ok", "state": "exited", "exit_code": 0, "restart_count": 0},
                {"name": "bad", "state": "running", "health": "unhealthy", "restart_count": 1},
            ]}}]}
    k8s._clusters.clear()
    k8s._clusters["prod"] = {"name": "prod", "status": "ok", "workloads": [
        {"namespace": "ml", "kind": "Deployment", "name": "llama", "status": "down", "restarts_delta": 2,
         "pods": [{"last_termination_reason": "OOMKilled", "restarts_delta": 2}]}]}
    try:
        incidents._add_deployment_samples(snap, 100.0)
        s = incidents.live_series()
        assert s.series("deployment_unhealthy", "ray:ray/llm/D")[-1][1] == 1.0
        assert s.series("deployment_unhealthy", "docker:h/ok")[-1][1] == 0.0
        assert s.series("deployment_unhealthy", "docker:h/bad")[-1][1] == 1.0
        tgt = "k8s:prod/ml/Deployment/llama"
        assert s.series("deployment_unhealthy", tgt)[-1][1] == 1.0
        assert s.series("deployment_restarts", tgt)[-1][1] == 2.0
        assert s.series("deployment_oom", tgt)[-1][1] == 1.0
    finally:
        k8s._clusters.clear()


def test_default_rules_include_deployment_rules():
    from llm_gateway.alerts.rules import METRIC_REGISTRY, default_rules

    ids = {r.id for r in default_rules()}
    assert {"deployment_unhealthy", "deployment_restart_loop", "deployment_oom"} <= ids
    for r in default_rules():
        assert r.metric in METRIC_REGISTRY
