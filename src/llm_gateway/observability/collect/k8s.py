"""Inference workloads running on Kubernetes: discovery, health and engine metrics.

The gateway does not run on, or deploy to, these clusters. It reads them with a read-only
service-account token and tracks the models deployed there:

* **Discovery** lists pods (plus Deployments / StatefulSets for desired replicas and Services
  for routing hosts) and the inference CRDs when installed: KServe ``InferenceService``, KubeRay
  ``RayService``, NVIDIA ``NIMService`` and ``LeaderWorkerSet``. Plain pods count when a container
  image or command line names an inference engine (vLLM, SGLang, TGI, Triton, TensorRT-LLM,
  LMDeploy, Ollama, NIM, llama.cpp, Xinference, LocalAI, Ray).
* **Health** per workload: desired vs ready replicas, pod phase, restarts (and restarts since the
  previous refresh), last termination reason (OOMKilled...), waiting reason (CrashLoopBackOff,
  ImagePullBackOff), unschedulable pods, GPU requests, CR conditions, Ray Serve app status.
* **Metrics** of each ready engine pod through the API-server pod proxy
  (``/api/v1/namespaces/<ns>/pods/<pod>:<port>/proxy/metrics``), parsed by the same engine
  parsers as directly configured model servers.

Rules shared with the rest of the poller: one refresh has an overall deadline, failures become a
status (never an exception), no DB session is held during network I/O, and every list is bounded.
"""
from __future__ import annotations

import asyncio
import logging
import os
import ssl
import time
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import httpx

from . import promtext

logger = logging.getLogger(__name__)

IN_CLUSTER = "in-cluster"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

REQUEST_TIMEOUT_S = 6.0
CONNECT_TIMEOUT_S = 3.0
LIST_LIMIT = 2000             # items per list call (one page; truncation is reported)
MAX_NAMESPACES = 32
MAX_WORKLOADS = 300
MAX_PODS_PER_WORKLOAD = 64
MAX_SCRAPES_PER_REFRESH = 32
SCRAPE_TIMEOUT_S = 3.0
SCRAPE_CONCURRENCY = 6

GPU_RESOURCES = ("nvidia.com/gpu", "amd.com/gpu", "gpu.intel.com/i915", "habana.ai/gaudi")

# (engine, image substrings). First hit wins, so specific images come before generic ones.
IMAGE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("nim", ("nvcr.io/nim/",)),
    ("vllm", ("vllm/vllm-openai", "vllm-openai", "/vllm:", "/vllm-", "vllm/vllm", "production-stack")),
    ("sglang", ("lmsysorg/sglang", "/sglang")),
    ("tgi", ("text-generation-inference",)),
    # Triton images carry "trtllm" in their tag when they bundle the TensorRT-LLM backend;
    # they still serve Triton's metrics, so tritonserver must win.
    ("triton", ("tritonserver",)),
    ("trtllm", ("tensorrt-llm", "tensorrt_llm", "trtllm")),
    ("lmdeploy", ("openmmlab/lmdeploy", "/lmdeploy")),
    ("ollama", ("ollama/ollama", "/ollama")),
    ("llamacpp", ("llama.cpp", "llama-cpp", "llamacpp")),
    ("xinference", ("xprobe/xinference", "/xinference")),
    ("localai", ("localai/localai", "/local-ai", "/localai")),
    ("ray", ("rayproject/ray", "anyscale/ray", "/ray-ml", "/ray:")),
)

# Command-line tokens (exact argv entries or adjacent pairs).
ARG_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("vllm", ("vllm serve", "vllm.entrypoints.openai.api_server")),
    ("sglang", ("sglang.launch_server", "sglang.srt.entrypoints.http_server")),
    ("tgi", ("text-generation-launcher",)),
    ("trtllm", ("trtllm-serve",)),
    ("triton", ("tritonserver",)),
    ("lmdeploy", ("lmdeploy serve",)),
    ("ollama", ("ollama serve",)),
    ("llamacpp", ("llama-server",)),
    ("xinference", ("xinference-local", "xinference-supervisor", "xinference-worker")),
    ("localai", ("local-ai",)),
    ("ray", ("ray start", "serve run", "serve deploy")),
)

# Where an engine's Prometheus metrics live inside the pod: (port, path); None port = the
# container's own serving port.
METRICS_LOCATION: dict[str, tuple[Optional[int], str]] = {
    "vllm": (None, "/metrics"), "sglang": (None, "/metrics"), "tgi": (None, "/metrics"),
    "lmdeploy": (None, "/metrics"), "llamacpp": (None, "/metrics"), "nim": (None, "/metrics"),
    "xinference": (None, "/metrics"), "localai": (None, "/metrics"),
    "triton": (8002, "/metrics"), "trtllm": (None, "/prometheus/metrics"),
    "ray": (8080, "/metrics"),  # Ray metrics export port (KubeRay default)
}

MODEL_FLAGS = ("--served-model-name", "--model", "--model-path", "--model-id", "--model_name",
               "--model-name", "--model-repository")
WAITING_PROBLEMS = frozenset({"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull",
                              "CreateContainerConfigError", "CreateContainerError",
                              "InvalidImageName", "RunContainerError"})
TERMINATION_PROBLEMS = frozenset({"OOMKilled", "Error", "ContainerCannotRun", "DeadlineExceeded"})

CRDS: tuple[tuple[str, str], ...] = (
    ("InferenceService", "/apis/serving.kserve.io/v1beta1/{ns}inferenceservices"),
    ("RayService", "/apis/ray.io/v1/{ns}rayservices"),
    ("NIMService", "/apis/apps.nvidia.com/v1alpha1/{ns}nimservices"),
    ("LeaderWorkerSet", "/apis/leaderworkerset.x-k8s.io/v1/{ns}leaderworkersets"),
)

_clusters: dict[str, dict] = {}                 # cluster name -> last refresh result
_prev_restarts: dict[tuple[str, str, str], int] = {}  # (cluster, ns, pod) -> restart count


# ------------------------------------------------------------------- utils ----
def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc).isoformat()


def interval() -> float:
    try:
        return max(10.0, float(os.getenv("OBS_K8S_POLL_INTERVAL", "30")))
    except ValueError:
        return 30.0


def get_snapshot() -> list[dict]:
    return [dict(c) for c in _clusters.values()]


def forget(name: str) -> None:
    from .servers import drop_rate_state

    drop_rate_state(f"k8s:{name}/", set())
    _clusters.pop(name, None)
    for key in [k for k in _prev_restarts if k[0] == name]:
        _prev_restarts.pop(key, None)


def _tokens(argv: list[str]) -> set[str]:
    parts = [str(a).strip().lower() for a in argv if a and str(a).strip()]
    out = set(parts) | {p.rsplit("/", 1)[-1] for p in parts}
    out.update(f"{a} {b}" for a, b in zip(parts, parts[1:]))
    # "python3 -m sglang.launch_server" -> module token
    out.update(b for a, b in zip(parts, parts[1:]) if a == "-m")
    return out


def classify_container(image: str, argv: list[str]) -> Optional[str]:
    """Engine kind from argv (most specific) then image; None for non-inference containers."""
    toks = _tokens(argv)
    for kind, needles in ARG_RULES:
        if toks & set(needles):
            return kind
    low = (image or "").lower()
    for kind, needles in IMAGE_RULES:
        if any(n in low for n in needles):
            return kind
    return None


def split_image(image: str) -> tuple[str, Optional[str]]:
    image = image or ""
    if "@" in image:
        repo, digest = image.split("@", 1)
        return repo, digest[:19]
    last = image.rsplit("/", 1)[-1]
    if ":" in last:
        repo, tag = image.rsplit(":", 1)
        return repo, tag
    return image, None


def model_from_args(argv: list[str], image: str = "", engine: Optional[str] = None) -> Optional[str]:
    """Served model name from the command line (never from env, which may hold secrets)."""
    args = [str(a) for a in argv if a is not None]
    found: dict[str, str] = {}
    for i, a in enumerate(args):
        for flag in MODEL_FLAGS:
            if a == flag and i + 1 < len(args):
                found.setdefault(flag, args[i + 1])
            elif a.startswith(flag + "="):
                found.setdefault(flag, a.split("=", 1)[1])
    for flag in MODEL_FLAGS:
        if found.get(flag):
            value = found[flag].strip()
            if flag in ("--model-path", "--model-repository") and "/" in value:
                value = value.rstrip("/").rsplit("/", 1)[-1] if value.startswith("/") else value
            return value[:200]
    for i, a in enumerate(args[:-1]):  # `vllm serve <model>`
        if a.rsplit("/", 1)[-1] == "vllm" and args[i + 1] == "serve" and i + 2 < len(args):
            cand = args[i + 2]
            if not cand.startswith("-"):
                return cand[:200]
    if engine == "nim" and "nvcr.io/nim/" in (image or ""):
        repo, _ = split_image(image)
        return repo.split("nvcr.io/nim/", 1)[1][:200]
    return None


def _gpu_count(resources: dict) -> int:
    total = 0
    for section in ("limits", "requests"):
        values = (resources or {}).get(section) or {}
        n = 0
        for res in GPU_RESOURCES:
            try:
                n += int(str(values.get(res, 0)))
            except ValueError:
                continue
        total = max(total, n)
    return total


def _cond(obj: dict, ctype: str = "Ready") -> Optional[dict]:
    for c in ((obj.get("status") or {}).get("conditions") or []):
        if isinstance(c, dict) and c.get("type") == ctype:
            return c
    return None


# ------------------------------------------------------------------ client ----
def _ssl_verify(cluster: dict) -> Any:
    ca = (cluster.get("ca_cert") or "").strip()
    if ca:
        return ssl.create_default_context(cadata=ca)
    return bool(cluster.get("verify_tls", True))


def resolve_connection(cluster: dict) -> tuple[str, Optional[str], Any]:
    """(api base URL, bearer token, httpx verify) for a cluster row."""
    api = (cluster.get("api_url") or "").strip().rstrip("/")
    if api == IN_CLUSTER:
        host = os.getenv("KUBERNETES_SERVICE_HOST")
        port = os.getenv("KUBERNETES_SERVICE_PORT", "443")
        if not host:
            raise RuntimeError("in-cluster requested but KUBERNETES_SERVICE_HOST is not set")
        if ":" in host:
            host = f"[{host}]"
        token = None
        try:
            with open(os.path.join(SA_DIR, "token"), encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError as e:
            raise RuntimeError(f"service account token unreadable: {e}") from e
        ca_path = os.path.join(SA_DIR, "ca.crt")
        verify: Any = ssl.create_default_context(cafile=ca_path) if os.path.exists(ca_path) else True
        return f"https://{host}:{port}", token, verify
    return api, (cluster.get("token") or None), _ssl_verify(cluster)


class _Api:
    """Thin read-only k8s REST client. Every call returns (status, json|None)."""

    def __init__(self, client: httpx.AsyncClient, base: str):
        self.client = client
        self.base = base

    async def get(self, path: str, params: Optional[dict] = None) -> tuple[int, Any]:
        r = await self.client.get(self.base + path, params=params)
        if r.status_code != 200:
            return r.status_code, None
        try:
            return 200, r.json()
        except ValueError:
            return 599, None

    async def get_text(self, path: str, timeout: float) -> tuple[int, str]:
        r = await self.client.get(self.base + path, timeout=timeout)
        return r.status_code, (r.text if r.status_code == 200 else "")


def _ns_paths(template: str, namespaces: list[str]) -> list[str]:
    if not namespaces:
        return [template.format(ns="")]
    return [template.format(ns=f"namespaces/{quote(ns, safe='')}/") for ns in namespaces[:MAX_NAMESPACES]]


async def _list(api: _Api, template: str, namespaces: list[str], warnings: list[str],
                what: str, optional: bool = False) -> list[dict]:
    items: list[dict] = []
    for path in _ns_paths(template, namespaces):
        status, body = await api.get(path, {"limit": str(LIST_LIMIT)})
        if status == 200 and isinstance(body, dict):
            items.extend(i for i in body.get("items") or [] if isinstance(i, dict))
            if (body.get("metadata") or {}).get("continue"):
                warnings.append(f"{what}: more than {LIST_LIMIT} objects, list truncated")
        elif status == 404 and optional:
            return []  # CRD not installed
        elif status in (401, 403):
            if status == 401:
                raise PermissionError("API server rejected the token (HTTP 401)")
            warnings.append(f"{what}: forbidden by RBAC (HTTP 403)")
            return items
        elif status != 404:
            warnings.append(f"{what}: HTTP {status}")
    return items


# ----------------------------------------------------------------- workloads ----
def _pod_owner(pod: dict) -> tuple[str, str]:
    """(kind, name) of the workload a pod belongs to, collapsing ReplicaSet -> Deployment."""
    meta = pod.get("metadata") or {}
    labels = meta.get("labels") or {}
    if labels.get("serving.kserve.io/inferenceservice"):
        return "InferenceService", labels["serving.kserve.io/inferenceservice"]
    if labels.get("ray.io/cluster"):
        return "RayCluster", labels["ray.io/cluster"]
    if labels.get("leaderworkerset.sigs.k8s.io/name"):
        return "LeaderWorkerSet", labels["leaderworkerset.sigs.k8s.io/name"]
    for ref in meta.get("ownerReferences") or []:
        kind, name = ref.get("kind"), ref.get("name") or ""
        if kind == "ReplicaSet":
            tmpl = labels.get("pod-template-hash")
            if tmpl and name.endswith("-" + tmpl):
                return "Deployment", name[: -len(tmpl) - 1]
            return "Deployment", name.rsplit("-", 1)[0]
        if kind in ("StatefulSet", "DaemonSet", "Job", "NIMService"):
            return kind, name
    return "Pod", meta.get("name") or "?"


def _container_argv(c: dict) -> list[str]:
    return [str(x) for x in (c.get("command") or []) + (c.get("args") or [])]


def _serving_port(c: dict) -> Optional[int]:
    ports = [p for p in c.get("ports") or [] if isinstance(p, dict) and p.get("containerPort")]
    for p in ports:
        if (p.get("name") or "").lower() in ("metrics", "http-metrics", "prometheus"):
            return int(p["containerPort"])
    for p in ports:
        if (p.get("name") or "").lower() in ("http", "http1", "openai", "api", "serve", "h2c"):
            return int(p["containerPort"])
    return int(ports[0]["containerPort"]) if ports else None


def summarize_pod(cluster: str, pod: dict) -> dict:
    """Per-pod facts; engine/model come from the first inference container."""
    meta, spec, status = pod.get("metadata") or {}, pod.get("spec") or {}, pod.get("status") or {}
    ns, name = meta.get("namespace") or "default", meta.get("name") or "?"
    engine = model = image = None
    port = None
    gpus = 0
    for c in spec.get("containers") or []:
        gpus += _gpu_count(c.get("resources") or {})
        kind = classify_container(c.get("image") or "", _container_argv(c))
        if kind and engine is None:
            engine, image = kind, c.get("image")
            model = model_from_args(_container_argv(c), c.get("image") or "", kind)
            port = _serving_port(c)
    restarts = 0
    waiting_reason = term_reason = None
    ready = True
    statuses = status.get("containerStatuses") or []
    for cs in statuses:
        restarts += int(cs.get("restartCount") or 0)
        ready = ready and bool(cs.get("ready"))
        w = (cs.get("state") or {}).get("waiting") or {}
        if w.get("reason") and not waiting_reason:
            waiting_reason = w["reason"]
        t = (cs.get("lastState") or {}).get("terminated") or (cs.get("state") or {}).get("terminated") or {}
        if t.get("reason") and not term_reason:
            term_reason = t["reason"]
    if not statuses:
        ready = False
    sched = _cond(pod, "PodScheduled")
    unschedulable = None
    if sched and sched.get("status") == "False":
        unschedulable = (sched.get("message") or sched.get("reason") or "Unschedulable")[:240]
    key = (cluster, ns, name)
    prev = _prev_restarts.get(key)
    _prev_restarts[key] = restarts
    return {
        "name": name,
        "namespace": ns,
        "phase": status.get("phase"),
        "ready": ready and status.get("phase") == "Running",
        "restarts": restarts,
        "restarts_delta": (restarts - prev) if prev is not None and restarts >= prev else 0,
        "waiting_reason": waiting_reason,
        "last_termination_reason": term_reason,
        "unschedulable": unschedulable,
        "node": spec.get("nodeName"),
        "gpus": gpus,
        "started_at": status.get("startTime"),
        "engine": engine,
        "model": model,
        "image": image,
        "port": port,
        "ray_node_type": (meta.get("labels") or {}).get("ray.io/node-type"),
        "labels": meta.get("labels") or {},
    }


def _problems(pods: list[dict]) -> list[str]:
    out: list[str] = []
    for p in pods:
        if p["waiting_reason"] in WAITING_PROBLEMS:
            out.append(f"{p['waiting_reason']}: {p['name']}")
        if p["last_termination_reason"] in TERMINATION_PROBLEMS and (p["restarts_delta"] or not p["ready"]):
            out.append(f"{p['last_termination_reason']}: {p['name']}")
        if p["unschedulable"]:
            out.append(f"Unschedulable: {p['name']} ({p['unschedulable']})")
        if p["restarts_delta"] and p["restarts_delta"] > 0:
            out.append(f"restarted {p['restarts_delta']}x since last check: {p['name']}")
    return out[:20]


def _health(desired: Optional[int], ready: int, problems: list[str], cr_ready: Optional[bool]) -> str:
    if desired == 0:
        return "scaled-to-zero"
    if cr_ready is False and ready == 0:
        return "down"
    if desired is not None and desired > 0 and ready == 0:
        return "down"
    if (desired is not None and ready < desired) or problems or cr_ready is False:
        return "degraded"
    return "healthy"


def build_workloads(cluster: str, pods: list[dict], deployments: list[dict], statefulsets: list[dict],
                    services: list[dict], crs: dict[str, list[dict]]) -> list[dict]:
    """Group inference pods into workloads and attach controller / CR state."""
    desired: dict[tuple[str, str, str], int] = {}
    for kind, objs in (("Deployment", deployments), ("StatefulSet", statefulsets)):
        for o in objs:
            m = o.get("metadata") or {}
            desired[(m.get("namespace") or "default", kind, m.get("name") or "")] = \
                int((o.get("spec") or {}).get("replicas", 1) or 0)

    # KubeRay: RayCluster pods belong to the RayService that owns the active cluster.
    ray_owner: dict[tuple[str, str], str] = {}
    for rs in crs.get("RayService", []):
        m, st = rs.get("metadata") or {}, rs.get("status") or {}
        for key in ("activeServiceStatus", "pendingServiceStatus"):
            rc = (st.get(key) or {}).get("rayClusterName")
            if rc:
                ray_owner[(m.get("namespace") or "default", rc)] = m.get("name") or rc

    groups: dict[tuple[str, str, str], dict] = {}
    for raw in pods:
        summary = summarize_pod(cluster, raw)
        kind, wname = _pod_owner(raw)
        ns = summary["namespace"]
        if kind == "RayCluster" and (ns, wname) in ray_owner:
            kind, wname = "RayService", ray_owner[(ns, wname)]
        in_cr = kind in ("InferenceService", "RayService", "LeaderWorkerSet", "NIMService")
        if summary["engine"] is None and not in_cr:
            continue
        g = groups.setdefault((ns, kind, wname), {"namespace": ns, "kind": kind, "name": wname, "pods": []})
        if len(g["pods"]) < MAX_PODS_PER_WORKLOAD:
            g["pods"].append(summary)
        if len(groups) >= MAX_WORKLOADS:
            break

    # CRs with no pods yet (pending, scaled to zero, failed) still deserve a row.
    for kind, objs in crs.items():
        for o in objs:
            m = o.get("metadata") or {}
            groups.setdefault((m.get("namespace") or "default", kind, m.get("name") or "?"),
                              {"namespace": m.get("namespace") or "default", "kind": kind,
                               "name": m.get("name") or "?", "pods": []})

    cr_index = {(k, (o.get("metadata") or {}).get("namespace") or "default", (o.get("metadata") or {}).get("name")): o
                for k, objs in crs.items() for o in objs}
    out: list[dict] = []
    for (ns, kind, wname), g in sorted(groups.items()):
        pods_ = g["pods"]
        engine = next((p["engine"] for p in pods_ if p["engine"] and p["engine"] != "ray"), None) or \
            next((p["engine"] for p in pods_ if p["engine"]), None)
        model = next((p["model"] for p in pods_ if p["model"]), None)
        image = next((p["image"] for p in pods_ if p["image"]), None)
        ready = sum(1 for p in pods_ if p["ready"])
        want = desired.get((ns, kind, wname))
        cr = cr_index.get((kind, ns, wname))
        cr_ready: Optional[bool] = None
        extra: dict[str, Any] = {}
        if cr is not None:
            cr_ready, want_cr, extra = _cr_state(kind, cr)
            if want_cr is not None:
                want = want_cr
            model = model or extra.pop("model", None)
            engine = engine or extra.pop("engine", None)
        extra.pop("model", None)
        extra.pop("engine", None)
        if want is None:
            want = len(pods_) if kind not in ("InferenceService", "RayService") else None
        problems = _problems(pods_)
        repo, tag = split_image(image or "")
        selectors = _service_hosts(ns, pods_, services)
        out.append({
            "cluster": cluster,
            "namespace": ns,
            "kind": kind,
            "name": wname,
            "engine": engine or ("ray" if kind == "RayService" else None),
            "model": model,
            "image": repo or None,
            "image_tag": tag,
            "replicas_desired": want,
            "replicas_ready": ready,
            "restarts": sum(p["restarts"] for p in pods_),
            "restarts_delta": sum(p["restarts_delta"] for p in pods_),
            "gpus_requested": sum(p["gpus"] for p in pods_),
            "nodes": sorted({p["node"] for p in pods_ if p["node"]}),
            "cr_ready": cr_ready,
            "status": _health(want, ready, problems, cr_ready),
            "problems": problems,
            "services": selectors,
            "pods": [{k: v for k, v in p.items() if k != "labels"} for p in pods_],
            "metrics": None,
            **extra,
        })
    return out


def _cr_state(kind: str, cr: dict) -> tuple[Optional[bool], Optional[int], dict]:
    """(ready?, desired replicas, extra fields) for an inference custom resource."""
    spec, st = cr.get("spec") or {}, cr.get("status") or {}
    ready_c = _cond(cr, "Ready")
    ready = None if ready_c is None else ready_c.get("status") == "True"
    extra: dict[str, Any] = {}
    if ready_c is not None and ready is False and ready_c.get("message"):
        extra["status_message"] = str(ready_c["message"])[:300]
    desired = None
    if kind == "InferenceService":
        pred = spec.get("predictor") or {}
        mdl = pred.get("model") or {}
        extra["url"] = st.get("url")
        fmt = (mdl.get("modelFormat") or {}).get("name")
        if fmt:
            extra["engine"] = {"huggingface": "vllm", "triton": "triton"}.get(fmt.lower(), fmt.lower())
        if mdl.get("storageUri"):
            extra["model"] = str(mdl["storageUri"]).rstrip("/").rsplit("/", 1)[-1]
        if pred.get("minReplicas") is not None:
            desired = int(pred["minReplicas"])
    elif kind == "RayService":
        svc = st.get("serviceStatus")
        if svc and ready is None:
            ready = svc == "Running"
        apps = []
        for app_name, app in ((st.get("activeServiceStatus") or {}).get("applicationStatuses") or {}).items():
            if not isinstance(app, dict):
                continue
            deps = [{"name": dn, "status": (d or {}).get("status"), "message": ((d or {}).get("message") or "")[:200]}
                    for dn, d in (app.get("serveDeploymentStatuses") or {}).items()]
            apps.append({"name": app_name, "status": app.get("status"),
                         "message": (app.get("message") or "")[:300], "deployments": deps})
        extra["ray_apps"] = apps
        bad = [a for a in apps if a.get("status") in ("DEPLOY_FAILED", "UNHEALTHY")]
        if bad and ready is not False:
            ready = False
    elif kind == "NIMService":
        state = st.get("state")
        if state:
            extra["cr_state"] = state
            if ready is None:
                ready = state.lower() == "ready"
        if spec.get("replicas") is not None:
            desired = int(spec["replicas"])
        extra["engine"] = "nim"
        img = spec.get("image") or {}
        if isinstance(img, dict) and img.get("repository"):
            extra["model"] = str(img["repository"]).split("nvcr.io/nim/", 1)[-1]
    elif kind == "LeaderWorkerSet":
        if spec.get("replicas") is not None:
            desired = int(spec["replicas"])
        size = ((spec.get("leaderWorkerTemplate") or {}).get("size"))
        if size:
            extra["group_size"] = int(size)
            desired = desired * int(size) if desired is not None else None
    return ready, desired, extra


def _service_hosts(ns: str, pods: list[dict], services: list[dict]) -> list[str]:
    """In-cluster DNS names of Services whose selector matches one of these pods."""
    hosts: list[str] = []
    labels_list = [p.get("labels") or {} for p in pods]
    for svc in services:
        m, spec = svc.get("metadata") or {}, svc.get("spec") or {}
        if (m.get("namespace") or "default") != ns:
            continue
        sel = spec.get("selector") or {}
        if not sel:
            continue
        if any(all(lbl.get(k) == v for k, v in sel.items()) for lbl in labels_list):
            name = m.get("name") or ""
            hosts.extend([f"{name}.{ns}.svc.cluster.local", f"{name}.{ns}.svc", f"{name}.{ns}", name])
    return hosts[:24]


# ----------------------------------------------------------------- metrics ----
async def scrape_workload_metrics(api: _Api, cluster: str, w: dict, budget: list[int]) -> None:
    """Read each ready engine pod's /metrics through the API-server proxy and aggregate."""
    from .engines import parse_detected
    from .servers import ScrapeUnsupported

    engine = w.get("engine")
    if engine not in METRICS_LOCATION:
        return
    pods = [p for p in w["pods"] if p["ready"]]
    if engine == "ray" or w["kind"] == "RayService":
        pods = [p for p in pods if p.get("ray_node_type") in ("head", "worker", None)]
    per_pod: list[dict] = []
    errors: list[str] = []
    for p in pods:
        if budget[0] <= 0:
            errors.append("scrape budget reached")
            break
        port, path = METRICS_LOCATION.get(p.get("engine") or engine, METRICS_LOCATION[engine])
        port = port or p.get("port")
        if not port:
            errors.append(f"{p['name']}: no container port to scrape")
            continue
        budget[0] -= 1
        proxy = (f"/api/v1/namespaces/{quote(p['namespace'], safe='')}/pods/"
                 f"{quote(p['name'], safe='')}:{port}/proxy{path}")
        try:
            status, text = await api.get_text(proxy, SCRAPE_TIMEOUT_S)
        except httpx.HTTPError as e:
            errors.append(f"{p['name']}: {type(e).__name__}")
            continue
        if status != 200:
            errors.append(f"{p['name']}: HTTP {status}" + (" (needs pods/proxy RBAC)" if status == 403 else ""))
            continue
        target = {"name": f"k8s:{cluster}/{p['namespace']}/{p['name']}", "models": [w.get("model")] if w.get("model") else []}
        try:
            stat = parse_detected(target, promtext.parse(text), time.time())
        except ScrapeUnsupported as e:
            errors.append(f"{p['name']}: {e}")
            continue
        p["metrics_kind"] = stat.get("kind")
        per_pod.append(stat)
        if stat.get("ray_apps") and not w.get("ray_apps"):
            w["ray_apps"] = stat["ray_apps"]
    w["metrics"] = aggregate(per_pod) if per_pod else None
    w["metrics_error"] = "; ".join(errors[:4]) or None


def aggregate(stats: list[dict]) -> dict:
    def total(field: str) -> Optional[float]:
        vals = [s.get(field) for s in stats if isinstance(s.get(field), (int, float))]
        return round(sum(vals), 2) if vals else None

    def mean(field: str) -> Optional[float]:
        vals = [s.get(field) for s in stats if isinstance(s.get(field), (int, float))]
        return round(sum(vals) / len(vals), 1) if vals else None

    return {
        "kind": next((s.get("kind") for s in stats if s.get("kind")), None),
        "pods_scraped": len(stats),
        "running": total("running"),
        "waiting": total("waiting"),
        "gen_tok_s": total("gen_tok_s"),
        "prompt_tok_s": total("prompt_tok_s"),
        "kv_cache_pct": mean("kv_cache_pct"),
        "itl_ms": mean("itl_ms"),
        "eff_prefix_hit_pct": mean("eff_prefix_hit_pct"),
        "models": sorted({m for s in stats for m in (s.get("model_stats") or {})})[:32],
    }


# ----------------------------------------------------------------- refresh ----
async def fetch_cluster(cluster: dict, deadline_s: float = 25.0,
                        transport: Optional[httpx.AsyncBaseTransport] = None) -> dict:
    """One refresh of one cluster. Never raises."""
    name = cluster["name"]
    base = {"name": name, "api_url": cluster.get("api_url"), "enabled": bool(cluster.get("enabled", True)),
            "namespaces": list(cluster.get("namespaces") or []), "fetched_at": _iso(),
            "status": "unreachable", "error": None, "warnings": [], "workloads": [], "crds": []}
    if not base["enabled"]:
        return {**base, "status": "disabled"}
    try:
        api_base, token, verify = resolve_connection(cluster)
    except (RuntimeError, ssl.SSLError, ValueError) as e:
        return {**base, "status": "unsupported", "error": str(e)[:240]}
    if not urlsplit(api_base).scheme:
        return {**base, "status": "unsupported", "error": "api_url must be http(s) or 'in-cluster'"}
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    warnings: list[str] = []

    async def work() -> dict:
        async with httpx.AsyncClient(
            headers=headers, verify=verify, transport=transport,
            timeout=httpx.Timeout(REQUEST_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
        ) as client:
            api = _Api(client, api_base)
            nss = list(cluster.get("namespaces") or [])
            pods = await _list(api, "/api/v1/{ns}pods", nss, warnings, "pods")
            deps = await _list(api, "/apis/apps/v1/{ns}deployments", nss, warnings, "deployments")
            sts = await _list(api, "/apis/apps/v1/{ns}statefulsets", nss, warnings, "statefulsets")
            svcs = await _list(api, "/api/v1/{ns}services", nss, warnings, "services")
            crs: dict[str, list[dict]] = {}
            for kind, template in CRDS:
                objs = await _list(api, template, nss, warnings, kind, optional=True)
                if objs:
                    crs[kind] = objs
            workloads = build_workloads(name, pods, deps, sts, svcs, crs)
            if cluster.get("scrape_metrics", True):
                budget = [MAX_SCRAPES_PER_REFRESH]
                sem = asyncio.Semaphore(SCRAPE_CONCURRENCY)

                async def one(w: dict) -> None:
                    async with sem:
                        await scrape_workload_metrics(api, name, w, budget)

                await asyncio.gather(*(one(w) for w in workloads if w["replicas_ready"]),
                                     return_exceptions=True)
            return {**base, "status": "ok", "warnings": warnings[:20], "workloads": workloads,
                    "crds": sorted(crs), "fetched_at": _iso()}

    try:
        return await asyncio.wait_for(work(), timeout=deadline_s)
    except asyncio.TimeoutError:
        return {**base, "error": "refresh deadline exceeded", "warnings": warnings[:20]}
    except PermissionError as e:
        return {**base, "error": str(e)}
    except httpx.TimeoutException:
        return {**base, "error": "timeout"}
    except httpx.HTTPError as e:
        return {**base, "error": (str(e)[:200] or type(e).__name__)}
    except Exception as e:  # a parser bug must not kill the loop
        logger.warning("k8s: refresh of %s failed: %s", name, e)
        return {**base, "error": f"{type(e).__name__}: {str(e)[:160]}"}


async def _read_clusters() -> list[dict]:
    from sqlmodel import select

    from ...database import get_session_context
    from ...models import K8sCluster

    async with get_session_context() as session:
        try:
            rows = (await session.execute(select(K8sCluster))).scalars().all()
        except Exception:  # table missing until migration 022 is applied
            await session.rollback()
            return []
        return [cluster_dict(r) for r in rows]


def cluster_dict(row: Any) -> dict:
    return {"name": row.name, "api_url": row.api_url, "token": row.token, "ca_cert": row.ca_cert,
            "verify_tls": bool(row.verify_tls), "namespaces": list(row.namespaces or []),
            "scrape_metrics": bool(row.scrape_metrics), "enabled": bool(row.enabled)}


async def refresh_all() -> None:
    clusters = await _read_clusters()  # DB session closed before any network I/O
    live = {c["name"] for c in clusters}
    for gone in [n for n in _clusters if n not in live]:
        forget(gone)
    if not clusters:
        return
    deadline = min(25.0, 0.8 * interval())
    results = await asyncio.gather(*(fetch_cluster(c, deadline) for c in clusters))
    from .servers import drop_rate_state

    for c, res in zip(clusters, results):
        if res.get("status") == "ok":
            live_pods = {f"k8s:{c['name']}/{p['namespace']}/{p['name']}"
                         for w in res.get("workloads") or [] for p in w.get("pods") or []}
            drop_rate_state(f"k8s:{c['name']}/", live_pods)
            for key in [k for k in _prev_restarts if k[0] == c["name"]
                        and f"k8s:{k[0]}/{k[1]}/{k[2]}" not in live_pods]:
                _prev_restarts.pop(key, None)
        prev = _clusters.get(c["name"])
        if res["status"] == "unreachable" and prev and prev.get("workloads"):
            # Keep the last known workloads visible (marked stale) through a blip.
            res = {**res, "workloads": prev["workloads"], "stale_since": prev.get("fetched_at")}
        _clusters[c["name"]] = res


async def k8s_loop() -> None:
    """Forever; started from the app lifespan next to the observability poller."""
    try:
        from ...licensing.gate import capability
    except Exception:  # pragma: no cover
        def capability(_name: str) -> bool:
            return True
    while True:
        started = time.monotonic()
        if capability("observability"):
            try:
                await refresh_all()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("k8s: refresh failed")
        await asyncio.sleep(max(1.0, interval() - (time.monotonic() - started)))


# ------------------------------------------------------------------ linking ----
def link_servers(servers: list[dict], clusters: list[dict]) -> dict[str, dict]:
    """model_server name -> {cluster, namespace, kind, name, status} when its base_url host is
    one of a workload's Service DNS names or its KServe URL host."""
    index: dict[str, dict] = {}
    for c in clusters:
        for w in c.get("workloads") or []:
            ref = {"cluster": c["name"], "namespace": w["namespace"], "kind": w["kind"],
                   "name": w["name"], "status": w["status"]}
            for host in w.get("services") or []:
                index.setdefault(host.lower(), ref)
            if w.get("url"):
                h = urlsplit(w["url"]).hostname
                if h:
                    index.setdefault(h.lower(), ref)
    out: dict[str, dict] = {}
    for s in servers:
        host = (urlsplit(s.get("url") or s.get("base_url") or "").hostname or "").lower()
        if host and host in index:
            out[s["name"]] = index[host]
    return out

