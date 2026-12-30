"""Docker container discovery contracts: endpoint, classification, record shape, secrets, budgets.

The Docker socket is replaced by an injected transport that serves canned JSON per API path.
No test touches a real socket, a real daemon or wall-clock sleeps.
"""
import json
import socket
import sys
from types import SimpleNamespace

import pytest

from llm_gpu_agent import app, containers
from llm_gpu_agent.containers import (DockerDiscovery, DockerError, Endpoint, classify_container,
                                      host_pid_index, item_from_inspect, model_of, resolve_endpoint)
from llm_gpu_agent.procs import ancestor_pids

CID = "ab" * 32
CID2 = "cd" * 32
SECRET = "hf_SECRET_TOKEN_123"


class Clock:
    def __init__(self, t=1000.0, step=0.0):
        self.t, self.step = t, step

    def __call__(self):
        self.t += self.step
        return self.t


class FakeDocker:
    """Transport stand-in: path -> (status, JSON body), an exception to raise, or a missing 404."""

    def __init__(self, routes):
        self.routes, self.paths = routes, []

    def __call__(self, endpoint, path, timeout, max_bytes):
        self.paths.append(path)
        hit = self.routes.get(path)
        if hit is None:
            return 404, b'{"message": "not found"}'
        if isinstance(hit, BaseException):
            raise hit
        status, body = hit if isinstance(hit, tuple) else (200, hit)
        return status, json.dumps(body).encode()


def row(cid, image, command="", labels=None):
    return {"Id": cid, "Image": image, "Command": command, "Names": ["/x"], "Labels": labels or {}}


def inspect_doc(cid=CID, name="/vllm-qwen", image="vllm/vllm-openai:v0.6.3", entrypoint=None,
                cmd=None, env=None, pid=4242, running=True, restart=0, oom=False, exit_code=0,
                health=None, device_requests=None, ports=None, labels=None):
    return {
        "Id": cid, "Name": name, "RestartCount": restart,
        "State": {"Status": "running" if running else "exited", "Running": running, "Pid": pid,
                  "OOMKilled": oom, "ExitCode": exit_code, "StartedAt": "2026-12-01T10:00:00Z",
                  **({"Health": {"Status": health}} if health else {})},
        "Config": {"Image": image, "Entrypoint": entrypoint or [], "Cmd": cmd or [],
                   "Env": env or ["PATH=/usr/bin", "HF_TOKEN=" + SECRET, "MODEL_ID=meta/llama-3",
                                  "NVIDIA_VISIBLE_DEVICES=0,1"],
                   "Labels": labels or {"com.docker.compose.project": "llm",
                                        "com.docker.compose.service": "vllm"}},
        "HostConfig": {"DeviceRequests": device_requests or []},
        "NetworkSettings": {"Ports": ports or {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8000"}],
                                               "9000/tcp": None}},
    }


def make(routes, mode="on", env=None, clock=None, exists=lambda p: True, **kw):
    fake = FakeDocker(routes)
    kw.setdefault("budget_ms", 5000.0)
    d = DockerDiscovery(mode=mode, env=env or {}, transport=fake, exists=exists,
                        clock=clock or Clock(), **kw)
    return d, fake


# ------------------------------------------------------------- endpoint ----
def test_endpoint_default_socket_and_docker_host_forms():
    assert resolve_endpoint({}) == Endpoint("unix", path="/var/run/docker.sock")
    assert resolve_endpoint({"DOCKER_HOST": "unix:///run/user/1000/docker.sock"}).path == "/run/user/1000/docker.sock"
    assert resolve_endpoint({"DOCKER_HOST": "/custom.sock"}).path == "/custom.sock"
    tcp = resolve_endpoint({"DOCKER_HOST": "tcp://127.0.0.1:2375"})
    assert tcp == Endpoint("tcp", host="127.0.0.1", port=2375)


@pytest.mark.parametrize("raw", ["tcp://10.0.0.5:2375", "tcp://docker.internal:2375",
                                 "tcp://127.evil.com:2375",
                                 "ssh://user@host", "npipe:////./pipe/docker", "unix://relative"])
def test_non_loopback_or_unknown_docker_host_is_refused(raw):
    with pytest.raises(DockerError):
        resolve_endpoint({"DOCKER_HOST": raw})


# -------------------------------------------------------- classification ----
@pytest.mark.parametrize("image,argv,expected", [
    ("vllm/vllm-openai:v0.6.3", [], "vllm"),
    ("docker.io/vllm/vllm-openai:latest@sha256:abc", [], "vllm"),
    ("lmsysorg/sglang:latest", [], "sglang"),
    ("ghcr.io/huggingface/text-generation-inference:2.0", [], "tgi"),
    ("nvcr.io/nvidia/tritonserver:24.05-py3", [], "triton"),
    ("openmmlab/lmdeploy:latest", [], "lmdeploy"),
    ("ollama/ollama:0.5", [], "ollama"),
    ("nvcr.io/nim/meta/llama3-8b-instruct:1.0", [], "openai-compatible"),
    ("ghcr.io/ggml-org/llama.cpp:server-cuda", [], "llamacpp"),
    ("xprobe/xinference:v0.14", [], "xinference"),
    ("localai/localai:latest", [], "localai"),
    ("rayproject/ray-ml:2.9", [], "ray"),
    ("kserve/kserve-container:v0.12", [], "openai-compatible"),
    # argv names a specific engine: it wins over a generic (ray) image
    ("rayproject/ray-ml:2.9", ["vllm", "serve", "/models/x"], "vllm"),
    # a plain image running an engine's command line is classified by that command line
    ("python:3.12", ["python", "-m", "lmdeploy.serve.openai.api_server"], "lmdeploy"),
    # unknown images without an engine argv are not inference containers
    ("postgres:18", ["postgres"], None),
    ("ubuntu", ["sleep", "infinity"], None),
])
def test_classify_container_by_image_then_argv(image, argv, expected):
    assert classify_container(image, argv) == expected


def test_split_image_handles_registry_port_tag_and_digest():
    assert containers._split_image("localhost:5000/team/vllm:v1") == ("localhost:5000/team/vllm", "v1")
    assert containers._split_image("ollama/ollama") == ("ollama/ollama", None)
    assert containers._split_image("docker.io/ollama/ollama:0.5@sha256:ff") == ("ollama/ollama", "0.5")


# ------------------------------------------------------------ model name ----
def test_model_priority_flags_then_model_id_env_then_hints():
    assert model_of(["--model", "org/a", "--model-id", "org/b"], {"MODEL_ID": "org/c"}) == "org/a"
    assert model_of(["--model-path=/models/qwen3-8b/"], {}) == "qwen3-8b"
    assert model_of(["--model-id", "meta/llama"], {}) == "meta/llama"
    assert model_of([], {"MODEL_ID": "env/model"}) == "env/model"
    assert model_of(["vllm", "serve", "/models/q"], {}) == "q"
    assert model_of(["python", "-m", "server"], {}) is None


# --------------------------------------------------------- record content ----
def test_record_fields_and_no_secret_or_argv_leaks():
    doc = inspect_doc(oom=True, restart=3, exit_code=137, health="unhealthy",
                      cmd=["--model", "meta/llama-3", "--api-key", SECRET],
                      device_requests=[{"Driver": "nvidia", "Count": -1, "DeviceIDs": None,
                                        "Capabilities": [["gpu"]]}])
    item = item_from_inspect(doc, "vllm")
    assert item["id"] == CID[:12] and len(item["id"]) == 12
    assert item["name"] == "vllm-qwen" and item["engine"] == "vllm"
    assert item["image"] == "vllm/vllm-openai" and item["image_tag"] == "v0.6.3"
    assert item["model"] == "meta/llama-3"
    assert item["oom_killed"] is True and item["restart_count"] == 3 and item["exit_code"] == 137
    assert item["health"] == "unhealthy" and item["state"] == "running"
    assert item["started_at"] == "2026-12-01T10:00:00Z"
    assert item["compose_project"] == "llm" and item["compose_service"] == "vllm"
    assert item["host_pid"] == 4242
    assert item["gpus"] == {"driver": "nvidia", "count": None, "all": True, "device_ids": [],
                            "nvidia_visible_devices": "0,1"}
    assert item["ports"] == [{"container_port": "8000/tcp", "host_ip": "0.0.0.0", "host_port": 8000}]
    dumped = json.dumps(item)
    assert SECRET not in dumped and "HF_TOKEN" not in dumped and "PATH=" not in dumped
    assert "--api-key" not in dumped and "/usr/bin" not in dumped


def test_env_values_never_leak_into_the_payload_block():
    rows = [row(CID, "vllm/vllm-openai:v0.6.3", "vllm serve /m")]
    d, _ = make({"/containers/json?all=1": rows, f"/containers/{CID}/json": inspect_doc()})
    block = d.discover()
    assert block["enabled"] is True and block["error"] is None and len(block["items"]) == 1
    assert SECRET not in json.dumps(block)


def test_gpu_count_ids_and_absence_of_any_gpu_request():
    req = [{"Driver": "nvidia", "Count": 2, "DeviceIDs": ["GPU-a", "GPU-b"]}]
    item = item_from_inspect(inspect_doc(device_requests=req, env=["MODEL_ID=x"]), "vllm")
    assert item["gpus"]["count"] == 2 and item["gpus"]["device_ids"] == ["GPU-a", "GPU-b"]
    assert item["gpus"]["nvidia_visible_devices"] is None and item["gpus"]["all"] is False
    assert item_from_inspect(inspect_doc(env=["MODEL_ID=x"]), "vllm")["gpus"] is None


def test_running_false_has_no_host_pid_and_unpublished_ports_are_skipped():
    item = item_from_inspect(inspect_doc(running=False, pid=0), "vllm")
    assert item["host_pid"] is None and item["state"] == "exited"
    assert all(p["container_port"] != "9000/tcp" for p in item["ports"])


# --------------------------------------------------------- budgets & errors ----
def test_socket_absent_is_silent_in_auto_and_an_error_in_on():
    d, fake = make({}, mode="auto", exists=lambda p: False)
    assert d.discover() == {"enabled": False, "error": None, "items": []} and fake.paths == []
    d, fake = make({}, mode="on", exists=lambda p: False)
    assert d.discover() == {"enabled": True, "error": "socket_absent", "items": []} and fake.paths == []


def test_mode_off_never_touches_the_socket_and_bad_mode_means_auto():
    d, fake = make({"/containers/json?all=1": []}, mode="off")
    assert d.discover() == {"enabled": False, "error": None, "items": []} and fake.paths == []
    assert containers._mode_from("bogus") == "auto" and containers._mode_from("ON") == "on"
    assert DockerDiscovery(mode=None, env={"GPU_AGENT_DOCKER": "off"}).mode == "off"


def test_timeout_on_inspect_keeps_the_error_and_no_item():
    rows = [row(CID, "vllm/vllm-openai:v0.6.3")]
    d, _ = make({"/containers/json?all=1": rows, f"/containers/{CID}/json": socket.timeout("slow")})
    block = d.discover()
    assert block["error"] == "timeout" and block["items"] == []
    d, _ = make({"/containers/json?all=1": TimeoutError("list")})
    assert d.discover()["error"] == "timeout"


def test_socket_error_and_http_error_become_short_codes_not_exceptions():
    d, _ = make({"/containers/json?all=1": ConnectionRefusedError("refused")})
    assert d.discover()["error"] == "ConnectionRefusedError"
    d, _ = make({"/containers/json?all=1": (500, {"message": "boom"})})
    assert d.discover()["error"] == "docker_http_500"
    d, _ = make({"/containers/json?all=1": (200, None)})  # bare null is not a list: nothing to report
    assert d.discover() == {"enabled": True, "error": None, "items": []}


def test_budget_expiry_stops_inspection_and_reports_timeout():
    rows = [row(f"{i:064x}", "vllm/vllm-openai:v0.6.3") for i in range(10)]
    routes = {"/containers/json?all=1": rows}
    for r in rows:
        routes[f"/containers/{r['Id']}/json"] = inspect_doc(cid=r["Id"])
    clock = Clock(step=0.6)  # every clock read advances 0.6 s: a 2 s budget runs out after a few calls
    d, fake = make(routes, clock=clock, budget_ms=2000.0)
    block = d.discover()
    assert block["error"] == "timeout"
    assert 0 < len(block["items"]) < 10
    assert sum(1 for p in fake.paths if p.startswith("/containers/") and p.endswith("/json")) < 10


def test_inspection_is_capped_at_max_inspect():
    n = containers.MAX_INSPECT + 6
    rows = [row(f"{i:064x}", "vllm/vllm-openai:v0.6.3") for i in range(n)]
    routes = {"/containers/json?all=1": rows}
    for r in rows:
        routes[f"/containers/{r['Id']}/json"] = inspect_doc(cid=r["Id"])
    d, fake = make(routes, budget_ms=60000.0)
    block = d.discover()
    inspected = [p for p in fake.paths if p.endswith("/json") and p.startswith("/containers/") and "?" not in p]
    assert len(inspected) == containers.MAX_INSPECT and len(block["items"]) == containers.MAX_INSPECT


def test_non_inference_containers_are_never_inspected():
    rows = [row(CID2, "postgres:18", "postgres"), row(CID, "vllm/vllm-openai:v0.6.3", "vllm serve m")]
    d, fake = make({"/containers/json?all=1": rows, f"/containers/{CID}/json": inspect_doc()})
    d.discover()
    assert f"/containers/{CID2}/json" not in fake.paths and f"/containers/{CID}/json" in fake.paths


def test_refresh_is_cached_and_snapshot_returns_a_copy():
    clock = Clock()
    rows = [row(CID, "vllm/vllm-openai:v0.6.3", "vllm serve m")]
    d, fake = make({"/containers/json?all=1": rows, f"/containers/{CID}/json": inspect_doc()}, clock=clock)
    first = d.snapshot()
    first["items"].append({"junk": True})
    assert len(d.snapshot()["items"]) == 1  # the copy was private
    assert fake.paths.count("/containers/json?all=1") == 1  # no refresh before interval


def test_background_thread_owned_by_start_and_stop_is_safe():
    d, _ = make({}, mode="off")
    d.start()
    d.stop()  # off mode never starts a thread; stop must still be harmless


# ---------------------------------------------------- pid attribution ----
class FakeLookupProc:
    def __init__(self, pid, ppid):
        self.pid, self._ppid = pid, ppid

    def ppid(self):
        return self._ppid


def test_ancestor_walk_stops_at_init_cycles_and_errors():
    parents = {500: 400, 400: 300, 300: 1}

    def lookup(pid):
        if pid not in parents:
            raise LookupError(pid)  # like psutil.NoSuchProcess
        return FakeLookupProc(pid, parents[pid])
    assert ancestor_pids(500, lookup, max_depth=8) == [500, 400, 300]
    assert ancestor_pids(500, lookup, max_depth=1) == [500, 400]
    loop = {7: 8, 8: 7}
    assert ancestor_pids(7, lambda p: FakeLookupProc(p, loop[p]), max_depth=8) == [7, 8]


def test_container_attribution_in_collect_once_by_pid_or_ancestor():
    items = [{"id": CID[:12], "name": "vllm-qwen", "host_pid": 4242},
             {"id": CID2[:12], "name": "other", "host_pid": None}]
    index = host_pid_index(items)
    assert index == {4242: {"id": CID[:12], "name": "vllm-qwen"}}
    tree = {4242: 1, 5000: 4242, 6000: 5000, 7000: 1}
    lookup = lambda pid: FakeLookupProc(pid, tree[pid])
    assert app._container_of(4242, index, lookup) == {"id": CID[:12], "name": "vllm-qwen"}
    assert app._container_of(6000, index, lookup) == {"id": CID[:12], "name": "vllm-qwen"}
    assert app._container_of(7000, index, lookup) is None
    assert app._container_of(6000, {}, lookup) is None


class _Gpu:
    def __init__(self, pids):
        self.pids = pids

    def sample(self):
        return [{"index": 0, "uuid": "GPU-0", "name": "g", "vendor": "nvidia", "util_pct": 1.0,
                 "mem_used_mib": 1, "mem_total_mib": 2, "temp_c": 40, "power_w": 10,
                 "processes": [{"pid": p, "used_mib": 100} for p in self.pids]}]


def test_collect_once_adds_container_block_and_per_process_container():
    tree = {4242: 1, 5000: 4242}
    lookup = lambda pid: _FakeLookupFull(pid, tree.get(pid, 1))
    block_source = SimpleNamespace(snapshot=lambda: {
        "enabled": True, "error": None,
        "items": [{"id": CID[:12], "name": "vllm-qwen", "host_pid": 4242, "engine": "vllm"}]})
    doc = app.collect_once(_Gpu([5000, 9999]), None, "h", lookup=lookup, proc_root="/nonexistent-x",
                           docker=block_source)
    assert doc["containers"] == {"enabled": True, "error": None,
                                 "items": [{"id": CID[:12], "name": "vllm-qwen", "host_pid": 4242,
                                            "engine": "vllm"}]}
    procs_out = {p["pid"]: p for p in doc["gpus"][0]["processes"]}
    assert procs_out[5000]["container"] == {"id": CID[:12], "name": "vllm-qwen"}
    assert procs_out[9999]["container"] is None


def test_collect_once_without_docker_reports_a_disabled_block():
    doc = app.collect_once(None, None, "h", proc_root="/nonexistent-x")
    assert doc["containers"] == {"enabled": False, "error": None, "items": []}
    broken = SimpleNamespace(snapshot=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    doc = app.collect_once(None, None, "h", proc_root="/nonexistent-x", docker=broken)
    assert doc["containers"] == {"enabled": False, "error": "RuntimeError", "items": []}


class _FakeLookupFull(FakeLookupProc):
    """psutil.Process stand-in with the methods enrich() calls: name, cmdline, ppid."""

    def name(self):
        return "proc"

    def cmdline(self):
        return ["python"]


@pytest.mark.skipif(sys.platform == "win32", reason="unix sockets and gids are POSIX-only")
def test_permission_hint_names_socket_gid(tmp_path, monkeypatch):
    from llm_gpu_agent import containers as c

    sock = tmp_path / "docker.sock"
    sock.write_text("")
    gid = sock.stat().st_gid
    ep = c.resolve_endpoint({"DOCKER_HOST": f"unix://{sock}"})
    monkeypatch.setattr(c.os, "getgroups", lambda: [], raising=False)
    monkeypatch.setattr(c.os, "getgid", lambda: gid + 1, raising=False)
    assert f"DOCKER_GID={gid}" in c.permission_hint(ep)
    monkeypatch.setattr(c.os, "getgroups", lambda: [gid], raising=False)
    assert "SELinux" in c.permission_hint(ep)
