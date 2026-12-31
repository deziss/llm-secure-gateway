"""Docker-deployed model discovery: which inference containers run here, and how they are doing.

Engine discovery (:mod:`engines`) sees a container's process only through the host process
table. That answers "which engine serves which model" but not "which container, image, GPU
request and restart history owns it". This module asks the Docker Engine API, read-only, for
the containers that look like inference servers and reports the operator-facing facts.

Opt-in and read-only. ``GPU_AGENT_DOCKER=auto`` (default) uses the socket only when it exists;
``on`` reports a missing socket as an error; ``off`` never touches it. Only ``GET`` requests
are sent. The socket is root-equivalent, which is why mounting it is a deliberate operator step
(see agent/README.md).

Rules, in the same spirit as :mod:`engines`:

*read-only.* ``GET /containers/json`` and ``GET /containers/{id}/json`` only. Nothing is
started, stopped, or exec'd.
*no secrets.* An inspect document holds every environment variable and the full command line.
Only ``MODEL_ID`` and ``NVIDIA_VISIBLE_DEVICES`` are read from the environment, and argv is used
for classification and the model name. Neither is copied into the output.
*bounded.* At most MAX_INSPECT containers are inspected, each call has CALL_TIMEOUT_SECONDS,
and one refresh stops at a wall-clock budget. Responses are size-capped.
*never raises.* Problems become the ``error`` string ("socket_absent", "timeout", an exception
class name, ...). The poller cannot die here.
*cached.* A refresh runs every CONTAINERS_INTERVAL_SECONDS on a background thread.
*loopback only for TCP.* ``DOCKER_HOST=tcp://`` is accepted only for a loopback address.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import shlex
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import urlsplit

from .engines import (LMDEPLOY, LLAMACPP, LOCALAI, OLLAMA, OPENAI_COMPATIBLE, RAY, SGLANG, TGI,
                      TRITON, VLLM, XINFERENCE, classify)
from .loopback import is_container_address
from .procs import model_hints

logger = logging.getLogger(__name__)

MODE_ENV = "GPU_AGENT_DOCKER"
MODES = ("auto", "on", "off")
DOCKER_HOST_ENV = "DOCKER_HOST"
DEFAULT_SOCKET = "/var/run/docker.sock"
CONTAINERS_INTERVAL_SECONDS = 20.0
CONTAINERS_INTERVAL_ENV = "GPU_AGENT_DOCKER_INTERVAL"
CONTAINERS_BUDGET_MS = 2500.0  # one refresh's wall-clock ceiling, all calls together
CALL_TIMEOUT_SECONDS = 1.5  # per Docker API call
MAX_INSPECT = 64  # containers inspected per refresh (only inference candidates are inspected)
MAX_LIST_BYTES = 4 * 1024 * 1024
MAX_INSPECT_BYTES = 2 * 1024 * 1024
MAX_PORTS = 32
MAX_GPU_IDS = 16
MAX_TEXT = 200
ANCESTOR_DEPTH = 8  # GPU child -> ... -> container init; same order of magnitude as engines
ENV_KEEP = frozenset(("MODEL_ID", "NVIDIA_VISIBLE_DEVICES"))
MODEL_FLAGS = ("--model", "--model-path", "--model-id")
COMPOSE_PROJECT = "com.docker.compose.project"
COMPOSE_SERVICE = "com.docker.compose.service"

# Where an engine listens when neither its command line nor its image says.
_DEFAULT_PORTS = {VLLM: 8000, SGLANG: 30000, TGI: 80, LLAMACPP: 8080, OLLAMA: 11434}
MAX_PROBE_PORTS = 3
MAX_PROBE_IPS = 3

# Image repository prefixes (without tag). Checked after argv: a command line that names an
# engine is more specific than the image it runs in.
_IMAGE_KINDS: tuple[tuple[str, str], ...] = (
    ("vllm/vllm-openai", VLLM),
    ("lmsysorg/sglang", SGLANG),
    ("ghcr.io/huggingface/text-generation-inference", TGI),
    ("nvcr.io/nvidia/tritonserver", TRITON),
    ("openmmlab/lmdeploy", LMDEPLOY),
    ("ollama/ollama", OLLAMA),
    ("nvcr.io/nim/", OPENAI_COMPATIBLE),  # NIM runs its own engine; no process rule exists for it
    ("ghcr.io/ggml-org/llama.cpp", LLAMACPP),
    ("xprobe/xinference", XINFERENCE),
    ("localai/localai", LOCALAI),
    ("rayproject/ray", RAY),
    ("kserve/kserve-container", OPENAI_COMPATIBLE),
    ("kserve/huggingfaceserver", OPENAI_COMPATIBLE),
)


class DockerError(Exception):
    """A short, operator-readable failure code (str(exc) is the code)."""


# ------------------------------------------------------------ endpoint ----
@dataclass(frozen=True)
class Endpoint:
    kind: str  # "unix" or "tcp"
    path: str = ""
    host: str = ""
    port: int = 0


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_endpoint(env: Mapping[str, str]) -> Endpoint:
    """Where the Docker daemon is: DOCKER_HOST (unix://, a bare path, or loopback tcp://), else the socket."""
    raw = (env.get(DOCKER_HOST_ENV) or "").strip()
    if not raw:
        return Endpoint("unix", path=DEFAULT_SOCKET)
    if raw.startswith("unix://"):
        path = raw[len("unix://"):]
        if not path.startswith("/"):
            raise DockerError("unsupported_docker_host")
        return Endpoint("unix", path=path)
    if raw.startswith("/"):
        return Endpoint("unix", path=raw)
    if raw.startswith("tcp://"):
        try:
            parts = urlsplit(raw)
            host = parts.hostname or ""
            port = parts.port or 2375
        except ValueError:
            raise DockerError("unsupported_docker_host") from None
        if not _is_loopback_host(host):
            raise DockerError("docker_host_not_loopback")  # the agent never dials a non-local address
        return Endpoint("tcp", host=host, port=port)
    raise DockerError("unsupported_docker_host")


class _UnixConnection(http.client.HTTPConnection):
    """HTTPConnection over an AF_UNIX socket (stdlib only)."""

    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._unix_path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._unix_path)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def permission_hint(endpoint: "Endpoint") -> str:
    """Actionable text for EACCES on the Docker socket (the usual cause: wrong DOCKER_GID)."""
    if endpoint.kind != "unix":
        return "PermissionError"
    try:
        gid = os.stat(endpoint.path).st_gid
    except OSError:
        return f"PermissionError on {endpoint.path}"
    groups = getattr(os, "getgroups", lambda: [])()
    own = getattr(os, "getgid", lambda: None)()
    if gid in groups or gid == own:
        # Group matches, still denied: SELinux/AppArmor label or socket mode.
        return (f"PermissionError on {endpoint.path} (group {gid} already granted; "
                "check SELinux/AppArmor, e.g. security_opt: label=disable)")
    return (f"PermissionError on {endpoint.path}: socket group is {gid}, agent is not in it; "
            f"set DOCKER_GID={gid} and recreate the agent")


def _http_get(endpoint: Endpoint, path: str, timeout: float, max_bytes: int) -> tuple[int, bytes]:
    """One GET. Raises OSError/TimeoutError/DockerError; never leaves the connection open."""
    if endpoint.kind == "unix":
        conn: http.client.HTTPConnection = _UnixConnection(endpoint.path, timeout)
    else:
        conn = http.client.HTTPConnection(endpoint.host, endpoint.port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "User-Agent": "llm-gpu-agent"})
        resp = conn.getresponse()
        body = resp.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise DockerError("response_too_large")
        return resp.status, body
    finally:
        conn.close()


# ------------------------------------------------------------ classify ----
def _split_image(image: Any) -> tuple[str, Optional[str]]:
    """(repository, tag) from 'registry/repo:tag@sha256:...'. Digest-only refs give tag None."""
    ref = str(image or "").strip()
    if "@" in ref:
        ref = ref.split("@", 1)[0]
    slash, colon = ref.rfind("/"), ref.rfind(":")
    tag: Optional[str] = None
    if colon > slash:
        ref, tag = ref[:colon], ref[colon + 1:] or None
    if ref.lower().startswith("docker.io/"):
        ref = ref[len("docker.io/"):]
    if ref.lower().startswith("index.docker.io/"):
        ref = ref[len("index.docker.io/"):]
    return ref, tag


def _image_kind(repo: str) -> Optional[str]:
    low = repo.lower()
    for prefix, kind in _IMAGE_KINDS:
        if low.startswith(prefix):
            return kind
    return None


def classify_container(image: Any, argv: Optional[list[str]]) -> Optional[str]:
    """Engine kind for a container, or None when it does not look like an inference server.

    Order: a specific engine named by argv, then a specific image, then argv's generic Ray
    runtime. The generic kinds (ray, openai-compatible) never override a specific match.
    """
    repo, _ = _split_image(image)
    arg_kind = classify(argv) if argv else None
    if arg_kind and arg_kind != RAY:
        return arg_kind
    img_kind = _image_kind(repo)
    if img_kind:
        return img_kind
    return arg_kind


def _argv_from_command(command: Any) -> list[str]:
    """The list endpoint's Command is one string; split it like a shell would, never raise."""
    if not isinstance(command, str) or not command.strip():
        return []
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


# ---------------------------------------------------------- item shape ----
def _text(value: Any, limit: int = MAX_TEXT) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _env_subset(env_list: Any) -> dict:
    """Only the variables this module is allowed to read; everything else is dropped unread."""
    out: dict = {}
    for entry in env_list if isinstance(env_list, list) else []:
        if not isinstance(entry, str) or "=" not in entry:
            continue
        key, value = entry.split("=", 1)
        if key in ENV_KEEP:
            out[key] = value
    return out


def _flag_value(argv: list[str], flag: str) -> Optional[str]:
    for i, entry in enumerate(argv):
        if entry == flag and i + 1 < len(argv):
            return argv[i + 1]
        if entry.startswith(flag + "="):
            return entry.split("=", 1)[1]
    return None


def model_of(argv: list[str], env: Mapping[str, str]) -> Optional[str]:
    """Model name from --model / --model-path / --model-id, then MODEL_ID, then argv hints."""
    value: Optional[str] = None
    for flag in MODEL_FLAGS:
        value = _flag_value(argv, flag)
        if value:
            break
    if not value:
        value = env.get("MODEL_ID") or None
    if not value:
        hints = model_hints(argv)
        value = hints[0] if hints else None
    if not value:
        return None
    value = value.strip()
    if value.startswith("/"):  # a local path names the model by its last component
        value = value.rstrip("/").rsplit("/", 1)[-1]
    return _text(value)


def _ports(network_settings: Any) -> list[dict]:
    raw = network_settings.get("Ports") if isinstance(network_settings, dict) else None
    out: list[dict] = []
    for container_port, bindings in (raw or {}).items():
        for binding in bindings or []:  # None means exposed but not published
            if not isinstance(binding, dict):
                continue
            out.append({"container_port": _text(container_port, 32),
                        "host_ip": _text(binding.get("HostIp") or "0.0.0.0", 64),
                        "host_port": _int(binding.get("HostPort"))})
            if len(out) >= MAX_PORTS:
                return out
    return out


def _gpus(host_config: Any, env: Mapping[str, str]) -> Optional[dict]:
    """Requested GPUs, from DeviceRequests and the NVIDIA_VISIBLE_DEVICES value. None when none."""
    requests = host_config.get("DeviceRequests") if isinstance(host_config, dict) else None
    visible = env.get("NVIDIA_VISIBLE_DEVICES") or None
    if not requests and not visible:
        return None
    driver: Optional[str] = None
    count, everything = 0, False
    device_ids: list[str] = []
    for req in requests or []:
        if not isinstance(req, dict):
            continue
        driver = driver or _text(req.get("Driver"), 32)
        n = _int(req.get("Count"))
        if n == -1:  # docker's spelling for "all"
            everything = True
        elif n is not None:
            count += max(0, n)
        for dev in req.get("DeviceIDs") or []:
            text = _text(dev, 64)
            if text and text not in device_ids and len(device_ids) < MAX_GPU_IDS:
                device_ids.append(text)
    return {"driver": driver, "count": None if everything else (count or len(device_ids) or None),
            "all": everything, "device_ids": device_ids,
            "nvidia_visible_devices": _text(visible, 200)}


def item_from_inspect(doc: dict, kind: str, list_labels: Optional[dict] = None) -> dict:
    """Operator-facing record for one container. Builds a fresh dict: nothing raw is kept."""
    config = doc.get("Config") if isinstance(doc.get("Config"), dict) else {}
    state = doc.get("State") if isinstance(doc.get("State"), dict) else {}
    host_config = doc.get("HostConfig") if isinstance(doc.get("HostConfig"), dict) else {}
    argv = [str(a) for a in (config.get("Entrypoint") or []) + (config.get("Cmd") or [])
            if isinstance(a, (str, int))]
    env = _env_subset(config.get("Env"))
    labels = config.get("Labels") if isinstance(config.get("Labels"), dict) else (list_labels or {})
    health = state.get("Health") if isinstance(state.get("Health"), dict) else {}
    pid = _int(state.get("Pid"))
    repo, tag = _split_image(config.get("Image") or doc.get("Image"))
    name = _text(doc.get("Name"), 128) or ""
    return {
        "id": str(doc.get("Id") or "")[:12],
        "name": name.lstrip("/") or None,
        "engine": kind,
        "image": _text(repo, 256),
        "image_tag": _text(tag, 128),
        "model": model_of(argv, env),
        "state": _text(state.get("Status"), 32),
        "health": _text(health.get("Status"), 32),
        "restart_count": _int(doc.get("RestartCount")) or 0,
        "oom_killed": bool(state.get("OOMKilled")),
        "exit_code": _int(state.get("ExitCode")),
        "started_at": _text(state.get("StartedAt"), 64),
        "ports": _ports(doc.get("NetworkSettings")),
        "gpus": _gpus(host_config, env),
        "compose_project": _text(labels.get(COMPOSE_PROJECT), 128),
        "compose_service": _text(labels.get(COMPOSE_SERVICE), 128),
        # host pid of the container's init: GPU processes under it belong to this container
        "host_pid": pid if pid and pid > 0 and state.get("Running", True) else None,
    }


def probe_target(doc: dict, item: dict) -> Optional[dict]:
    """Where the agent can read this container's metrics, or None when it is not running.

    An engine behind a router usually publishes no port, so loopback never reaches it, but the
    host can reach the container's own address on a Docker bridge network. Internal to the
    agent: none of this is part of the payload.
    """
    state = doc.get("State") if isinstance(doc.get("State"), dict) else {}
    if not state.get("Running"):
        return None
    config = doc.get("Config") if isinstance(doc.get("Config"), dict) else {}
    host_config = doc.get("HostConfig") if isinstance(doc.get("HostConfig"), dict) else {}
    net = doc.get("NetworkSettings") if isinstance(doc.get("NetworkSettings"), dict) else {}
    argv = [str(a) for a in (config.get("Entrypoint") or []) + (config.get("Cmd") or [])
            if isinstance(a, (str, int))]
    exposed = [*(net.get("Ports") or {}), *(config.get("ExposedPorts") or {})]
    ports: list[int] = []
    for raw in [_flag_value(argv, "--port"), _DEFAULT_PORTS.get(item["engine"]),
                *(str(p).split("/", 1)[0] for p in exposed if not str(p).endswith("/udp"))]:
        port = _int(raw)
        if port and 0 < port < 65536 and port not in ports:
            ports.append(port)
    host_network = host_config.get("NetworkMode") == "host"
    if host_network:
        ips = ["127.0.0.1"]
    else:
        networks = net.get("Networks") if isinstance(net.get("Networks"), dict) else {}
        found = [str(n.get("IPAddress") or "") for n in networks.values() if isinstance(n, dict)]
        ips = [ip for ip in dict.fromkeys(found) if is_container_address(ip)][:MAX_PROBE_IPS]
    if not ips or not ports:
        return None
    published = {_int(str(p["container_port"]).split("/", 1)[0]): p["host_port"] for p in item["ports"]}
    return {"id": item["id"], "engine": item["engine"], "model": item["model"], "ips": ips,
            "ports": ports[:MAX_PROBE_PORTS],
            # container port -> the port it has on the host, when it has one
            "host_ports": {p: p if host_network else published.get(p) for p in ports[:MAX_PROBE_PORTS]}}


# ----------------------------------------------------------- discovery ----
class DockerDiscovery:
    """Container snapshot served from cache; refreshes are budgeted and never raise.

    ``snapshot()`` returns the block the payload carries: ``{"enabled", "error", "items"}``.
    The first call refreshes synchronously so a caller never sees an unset cache; later calls
    serve the background thread's last result.
    """

    def __init__(
        self,
        mode: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        transport: Optional[Callable[[Endpoint, str, float, int], tuple[int, bytes]]] = None,
        exists: Callable[[str], bool] = os.path.exists,
        clock: Optional[Callable[[], float]] = None,
        interval: float = CONTAINERS_INTERVAL_SECONDS,
        budget_ms: float = CONTAINERS_BUDGET_MS,
        timeout: float = CALL_TIMEOUT_SECONDS,
    ) -> None:
        env = os.environ if env is None else env
        self.mode = _mode_from(mode if mode is not None else env.get(MODE_ENV))
        self._env = env
        self._transport = transport or _http_get
        self._exists = exists
        self._clock = clock or time.monotonic
        self._interval = max(5.0, float(interval))
        self._budget = max(0.0, float(budget_ms)) / 1000.0
        self._timeout = max(0.05, float(timeout))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._block: Optional[dict] = None
        self._targets: list[dict] = []
        self._last = 0.0

    # ----------------------------------------------------------- thread --
    def start(self, name: str = "containers-refresh") -> None:
        if self.mode == "off" or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:  # a refresh must never take the thread down
                logger.exception("container refresh loop failed")
            self._stop.wait(self._interval)

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    close = stop

    # ----------------------------------------------------------- public --
    def snapshot(self) -> dict:
        with self._lock:
            block = self._block
        if block is None:
            self.refresh()
            with self._lock:
                block = self._block
        return json.loads(json.dumps(block))  # a private copy; callers may annotate freely

    def probe_targets(self) -> list[dict]:
        """Metrics addresses of the running inference containers (see :func:`probe_target`)."""
        with self._lock:
            return list(self._targets)

    def refresh(self) -> dict:
        try:
            block = self.discover()
        except Exception as exc:  # discover() already maps expected failures; this is the net
            logger.warning("container discovery failed", exc_info=True)
            block = {"enabled": self.mode == "on", "error": type(exc).__name__, "items": []}
        with self._lock:
            self._block, self._last = block, self._clock()
            self._targets = self._found if block["items"] else []
        return block

    # ------------------------------------------------------- internals ---
    def discover(self) -> dict:
        """One pass. Returns the payload block; never raises for an expected failure."""
        self._found: list[dict] = []
        if self.mode == "off":
            return {"enabled": False, "error": None, "items": []}
        try:
            endpoint = resolve_endpoint(self._env)
        except DockerError as exc:
            return {"enabled": self.mode == "on", "error": str(exc), "items": []}
        if endpoint.kind == "unix" and not self._exists(endpoint.path):
            if self.mode == "on":
                return {"enabled": True, "error": "socket_absent", "items": []}
            return {"enabled": False, "error": None, "items": []}  # auto: no daemon here, say nothing
        deadline = self._clock() + (self._budget if self._budget else 1e9)
        items: list[dict] = []
        error: Optional[str] = None
        try:
            rows = self._get_json(endpoint, "/containers/json?all=1", MAX_LIST_BYTES, deadline)
            candidates = _candidates(rows)
            for cid, list_kind, labels in candidates[:MAX_INSPECT]:
                if self._clock() >= deadline:
                    error = "timeout"
                    break
                doc = self._get_json(endpoint, f"/containers/{cid}/json", MAX_INSPECT_BYTES, deadline)
                if not isinstance(doc, dict):
                    continue
                config = doc.get("Config") if isinstance(doc.get("Config"), dict) else {}
                argv = [str(a) for a in (config.get("Entrypoint") or []) + (config.get("Cmd") or [])
                        if isinstance(a, (str, int))]
                kind = classify_container(config.get("Image") or doc.get("Image"), argv) or list_kind
                item = item_from_inspect(doc, kind, labels)
                items.append(item)
                target = probe_target(doc, item)
                if target:
                    self._found.append(target)
            else:
                if len(candidates) > MAX_INSPECT:
                    logger.info("%d inference containers; inspected the first %d", len(candidates), MAX_INSPECT)
        except DockerError as exc:
            error = str(exc)
        except (TimeoutError, socket.timeout):
            error = "timeout"
        except PermissionError:
            error = permission_hint(endpoint)
        except OSError as exc:
            error = type(exc).__name__
        return {"enabled": True, "error": error, "items": items}

    def _get_json(self, endpoint: Endpoint, path: str, max_bytes: int, deadline: float) -> Any:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise TimeoutError("budget")
        status, body = self._transport(endpoint, path, min(self._timeout, remaining), max_bytes)
        if status != 200:
            raise DockerError(f"docker_http_{status}")
        try:
            return json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            raise DockerError("docker_bad_json") from None


def _mode_from(raw: Optional[str]) -> str:
    value = (raw or "auto").strip().lower() or "auto"
    if value not in MODES:
        logger.warning("%s=%r is not one of %s; using auto", MODE_ENV, raw, "/".join(MODES))
        return "auto"
    return value


def _candidates(rows: Any) -> list[tuple[str, str, dict]]:
    """(id, kind, labels) for list rows that classify as inference, from the cheap list call only."""
    out: list[tuple[str, str, dict]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("Id"), str):
            continue
        kind = classify_container(row.get("Image"), _argv_from_command(row.get("Command")))
        if kind is None:
            continue
        labels = row.get("Labels") if isinstance(row.get("Labels"), dict) else {}
        out.append((row["Id"], kind, labels))
    return out


# ----------------------------------------------------- pid attribution ----
def host_pid_index(items: Iterable[dict]) -> dict[int, dict]:
    """host pid of a container's init -> {"id", "name"} for per-process attribution."""
    index: dict[int, dict] = {}
    for item in items or []:
        pid = item.get("host_pid")
        if isinstance(pid, int) and pid > 0:
            index[pid] = {"id": item.get("id"), "name": item.get("name")}
    return index
