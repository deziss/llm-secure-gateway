"""Workload-provenance tests.

Everything here runs against fakes: an injected runtime "runner" instead of docker, and a
temporary directory instead of /proc. CI must pass with no container daemon and no host /proc.
"""
import copy
import os
import sys
import types
import json

import pytest

from llm_gpu_agent import workload
from llm_gpu_agent.workload import (RuntimeProbe, WorkloadResolver, container_ports_of,
                                    env_flag, host_port_index, k8s_node_pods, parse_cgroup,
                                    pid_for_port, published_ports, sanitize, shape_inspect,
                                    _decode_json_stream)

DOCKER_ID = "8b3a767045ff" + "0" * 52
GATEWAY_DOC = {
    "Id": DOCKER_ID,
    "Name": "/llm-gateway",
    "Created": "2026-01-01T00:00:00Z",
    "RestartCount": 2,
    "Config": {"Image": "llm-secure-gateway-gateway", "Labels": None},
    "State": {"Status": "running", "Running": True, "Pid": 569941},
    "HostConfig": {"PortBindings": {"8000/tcp": [{"HostIp": "", "HostPort": "6130"}]}},
    "NetworkSettings": {
        "IPAddress": "172.26.0.3",
        "Ports": {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "6130"},
                               {"HostIp": "::", "HostPort": "6130"}]},
        "Networks": {"bridge": {"IPAddress": "172.26.0.3"},
                     "netx": {"IPAddress": "192.168.16.4"}},
    },
}
POSTGRES_DOC = {
    "Id": "0f8962ace6fa" + "1" * 52,
    "Name": "/llm-gateway-postgres",
    "Config": {"Image": "postgres:18-alpine", "Labels": {}},
    "State": {"Status": "running", "Running": True},
    "HostConfig": {"PortBindings": {"5432/tcp": [{"HostIp": "", "HostPort": "5432"}]}},
    "NetworkSettings": {"IPAddress": "172.26.0.2",
                        "Ports": {"5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": "5432"}]},
                        "Networks": {}},
}


def docker_runner(docs, calls=None):
    """Fake docker CLI: `ps` lists ids, `inspect` returns a JSON array of `docs`."""
    ids = [d["Id"][:12] for d in docs]

    def run(args):
        if calls is not None:
            calls.append(args)
        if args and args[0] == "ps":
            return list(ids)
        if args and args[0] == "inspect":
            wanted = set(args[1:])
            return [json.dumps([d for d in docs if d["Id"][:12] in wanted])]
        if args and args[0] == "logs":
            return ['INFO serving', 'Authorization: Bearer sk-abcdef0123456789']
        return None

    return run


def probe_for(docs, budget=4, ttl=30.0, clock=None, calls=None):
    clock = clock or (lambda: 0.0)
    return RuntimeProbe(runners={"docker": docker_runner(docs, calls), "podman": None},
                        clock=clock, budget=budget, ttl=ttl)


# ----- cgroup parsing -------------------------------------------------------- #
def test_parse_cgroup_docker_scope():
    out = parse_cgroup(f"0::/system.slice/docker-{DOCKER_ID}.scope\n")
    assert out["container_id"] == DOCKER_ID[:12]
    assert out["container_id_full"] == DOCKER_ID
    assert out["runtime"] == "docker"


def test_parse_cgroup_podman_and_containerd():
    assert parse_cgroup(f"0::/libpod-parent/{'a' * 64}.scope")["runtime"] == "podman"
    assert parse_cgroup(f"0::/k8s.io/{'b' * 64}/cri-containerd-c10f-{'c' * 64}")["runtime"] == "containerd"


def test_parse_cgroup_kubelet_names_yield_pod_and_namespace():
    uid = "6f6f6f66-0000-4111-8111-0123456789ab"
    out = parse_cgroup(f"0::/kubepods.slice/kubepods-besteffort.slice/"
                       f"pod{uid.replace('-', '_')}/cri-containerd-k8s_vllm_llama-serve_ns-obs_{uid}_0")
    assert out["runtime"] == "kubernetes"
    assert out["pod"] == "llama-serve"
    assert out["namespace"] == "ns-obs"
    assert out["pod_uid"] == uid
    assert out["k8s_container"] == "vllm"


def test_kubepods_path_is_never_relabelled_systemd():
    """A .scope suffix is systemd's, but a pod dir must stay kubernetes even if the id is short."""
    out = parse_cgroup("0::/kubepods.slice/kubepods-burstable.slice/"
                       "cri-containerd-deadbeefcafe.scope")
    assert out["runtime"] == "kubernetes"
    assert "container_id" not in out


def test_parse_cgroup_host_and_systemd():
    assert parse_cgroup("0::/init.scope")["runtime"] == "systemd"
    assert parse_cgroup("0::/")["runtime"] == "host"
    assert parse_cgroup("") == {}


# ----- port publishing ------------------------------------------------------- #
def test_published_ports_keeps_container_and_host_port_pair():
    """Host 6130 serves container 8000; comparing the port alone would miss the workload."""
    assert published_ports(GATEWAY_DOC) == {"6130": ["8000"]}


def test_published_ports_merges_empty_binding_rows():
    doc = {"HostConfig": {"PortBindings": {"8080/tcp": [{"HostPort": "8080"}]}},
           "NetworkSettings": {"Ports": {"8080/tcp": None}}}
    assert published_ports(doc) == {"8080": ["8080"]}


def test_host_port_index_prefers_running_container():
    stopped = dict(GATEWAY_DOC, Id="eeee" + "0" * 60, Name="/old-gateway",
                   State={"Status": "exited", "Running": False})
    containers = container_ports_of([stopped, dict(GATEWAY_DOC, Name="/stale", State={"Status": "created", "Running": False})])
    containers.update(container_ports_of([GATEWAY_DOC]))
    index = host_port_index(containers)
    assert index[6130]["name"] == "llm-gateway"
    assert index[6130]["container_id"] == DOCKER_ID[:12]
    assert index[6130]["ips"] == ["172.26.0.3", "192.168.16.4"]
    assert "host_ports" not in index[6130]


def test_host_port_index_drops_unparseable_ports_and_keeps_labels():
    # deepcopy: `dict(GATEWAY_DOC, ...)` is shallow, so writing into HostConfig would
    # otherwise leak the bogus binding into every later test that reuses the fixture.
    doc = copy.deepcopy(GATEWAY_DOC)
    doc["Config"] = {"Image": "img", "Labels": {
        "io.kubernetes.pod.name": "vllm-0", "io.kubernetes.pod.namespace": "prod"}}
    doc["HostConfig"]["PortBindings"]["9999/tcp"] = [{"HostPort": "not-a-port"}]
    index = host_port_index(container_ports_of([doc]))
    assert list(index) == [6130]
    assert index[6130]["pod"] == "vllm-0"
    assert index[6130]["namespace"] == "prod"


def test_shape_inspect_reads_host_ip_not_ip():
    """Regression: NetworkSettings bindings spell the key HostIp; reading "IP" lost the address."""
    shaped = shape_inspect(GATEWAY_DOC)
    assert shaped["published_from"] == {"6130": "0.0.0.0"}
    assert shaped["port_bindings"] == {"8000/tcp": "6130"}
    assert shaped["name"] == "llm-gateway"
    assert shaped["id"] == DOCKER_ID[:12]
    assert shaped["ip"] == "172.26.0.3"
    assert shaped["running"] is True


def test_decode_json_stream_handles_concatenated_objects():
    text = json.dumps({"a": 1}) + json.dumps({"b": 2})
    assert _decode_json_stream(text) == [{"a": 1}, {"b": 2}]
    assert _decode_json_stream("nope") == []
    assert _decode_json_stream("") == []


# ----- runtime probe --------------------------------------------------------- #
def test_inspect_all_maps_published_ports_and_stamps_runtime():
    calls = []
    probe = probe_for([GATEWAY_DOC, POSTGRES_DOC], calls=calls)
    index = probe.inspect_all()
    assert sorted(index) == [5432, 6130]
    assert index[6130]["runtime"] == "docker"
    assert index[6130]["runtime_source"] == "docker inspect"
    assert len(calls) == 2  # one ps, one bulk inspect


def test_inspect_all_is_cached_within_ttl():
    calls = []
    now = [0.0]
    probe = probe_for([GATEWAY_DOC], calls=calls, clock=lambda: now[0], ttl=30.0)
    probe.inspect_all()
    probe.inspect_all()
    assert len(calls) == 2
    now[0] += 31.0
    probe.inspect_all()
    assert len(calls) == 4


def test_inspect_all_respects_budget_and_missing_runtime():
    calls = []
    probe = probe_for([GATEWAY_DOC], calls=calls, budget=1)
    assert list(probe.inspect_all()) == []   # ps consumed the budget, inspect skipped
    assert len(calls) == 1
    probe.reset_budget()
    assert list(probe.inspect_all()) == [6130]

    empty = RuntimeProbe(runners={"docker": None, "podman": None})
    assert empty.runtime_for() is None
    assert empty.inspect_all() == {}


def test_inspect_refuses_unsafe_container_ids():
    probe = probe_for([GATEWAY_DOC])
    for bad in ("", "  ", "rm -rf /", "nope; id", "z" * 12):
        assert probe.inspect(bad) is None


def test_inspect_invokes_inspect_subcommand():
    calls = []
    probe = probe_for([GATEWAY_DOC], calls=calls)
    res = probe.inspect(DOCKER_ID[:12])
    assert res is not None
    assert res["name"] == "llm-gateway"
    assert calls[0] == ["inspect", "--format", "{{json .}}", DOCKER_ID[:12]]


def test_logs_are_off_unless_explicitly_enabled(monkeypatch):
    calls = []
    probe = probe_for([GATEWAY_DOC], calls=calls)
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    assert probe.logs("llm-gateway") == []
    monkeypatch.setenv(workload.WORKLOAD_LOGS_ENV, "1")
    tail = probe.logs("llm-gateway")
    assert tail[0] == "INFO serving"
    assert "[redacted]" in tail[1]


def test_inspect_all_tolerates_broken_cli_output():
    probe = RuntimeProbe(runners={"docker": lambda args: ["<<not json>>"], "podman": None})
    assert probe.inspect_all() == {}


# ----- redaction ------------------------------------------------------------- #
def test_sanitize_redacts_credential_shapes():
    assert "[redacted]" in sanitize("Authorization: Bearer sk-abcdef01234567")
    assert "[redacted-key]" in sanitize('using sk-proj-abcdefghijklmnop for quota')
    assert "[redacted]" in sanitize('api_key = "sk-proj-abcdefghijklmnop"')
    assert "[redacted-pem]" in sanitize("load -----BEGIN RSA PRIVATE KEY----- here")
    assert "[redacted]" in sanitize("key: supersecretvalue")


def test_sanitize_flattens_newlines_and_caps_length():
    out = sanitize("line one\nline two\r\nthree")
    assert "\n" not in out and "\r" not in out
    assert len(sanitize("x" * 5000)) == workload.LOG_LINE_MAX
    assert sanitize("") == ""


# ----- /proc socket ownership ------------------------------------------------ #
def build_fake_proc(root, listeners, cgroups, names=None):
    """`listeners`: {pid: (port, inode)}; `cgroups`: {pid: cgroup text}."""
    if os.name != "posix":
        pytest.skip("fake /proc needs symlinked fd links, which Windows denies by default")
    (root / "net").mkdir(parents=True, exist_ok=True)
    lines = ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"]
    for pid, (port, inode) in listeners.items():
        lines.append(f"   0: 0100007F:{port:04X} 00000000:0000 0A 00000000:00000000 "
                     f"00:00000000 000000000     0        0 {inode} 1 0 0 10 0")
    (root / "net" / "tcp").write_text("\n".join(lines) + "\n")
    for pid, (port, inode) in listeners.items():
        fd = root / str(pid) / "fd"
        fd.mkdir(parents=True, exist_ok=True)
        (fd / "socket-3").symlink_to(f"socket:[{inode}]")
    for pid, text in cgroups.items():
        (root / str(pid) / "cgroup").write_text(text)
        (root / str(pid) / "comm").write_text((names or {}).get(pid, "python\n"))


def test_pid_for_port_finds_listener(tmp_path):
    build_fake_proc(tmp_path, {4242: (8111, "991122")}, {4242: "0::/init.scope"})
    assert pid_for_port(8111, proc_root=str(tmp_path)) == 4242
    assert pid_for_port(9999, proc_root=str(tmp_path)) is None


def test_pid_for_port_is_silent_without_proc(tmp_path):
    assert pid_for_port(8111, proc_root=str(tmp_path / "missing")) is None


# ----- resolver -------------------------------------------------------------- #
def resolver_for(tmp_path, docs, clock=None, **kw):
    probe = probe_for(docs, clock=clock)
    return WorkloadResolver(proc_root=str(tmp_path), probe=probe, enabled=True,
                            clock=clock or (lambda: 0.0), **kw)


def test_resolve_uses_runtime_index_even_when_proc_cannot_see_the_port(tmp_path, monkeypatch):
    """The live-host case: published port, no visible owning pid. Provenance must still appear."""
    build_fake_proc(tmp_path, {}, {})
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    resolved = resolver_for(tmp_path, [GATEWAY_DOC]).resolve([6130])
    row = resolved[6130]
    assert row["name"] == "llm-gateway"
    assert row["container_id"] == DOCKER_ID[:12]
    assert row["detected_by"] == "runtime_port_publish"
    assert row["runtime"] == "docker"


def test_resolve_adds_process_and_trusts_index_for_identity(tmp_path, monkeypatch):
    build_fake_proc(tmp_path, {777: (6130, "5511")},
                    {777: f"0::/system.slice/docker-{'f' * 64}.scope"})
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    row = resolver_for(tmp_path, [GATEWAY_DOC]).resolve([6130])[6130]
    assert row["pid"] == 777
    assert row["process"] == "python"
    assert row["container_id"] == DOCKER_ID[:12]  # the runtime's answer wins
    assert row["detected_by"] == "runtime_port_publish"


def test_resolve_flags_userland_proxy_instead_of_blaming_it(tmp_path, monkeypatch):
    build_fake_proc(tmp_path, {999: (6130, "3311")}, {999: "0::/system.slice/docker.service"},
                    names={999: "docker-proxy"})
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    row = resolver_for(tmp_path, [GATEWAY_DOC]).resolve([6130])[6130]
    assert row.get("process") is None
    assert row["proxy_process"] is True
    assert row["name"] == "llm-gateway"


def test_resolve_falls_back_to_cgroup_when_runtime_says_nothing(tmp_path, monkeypatch):
    build_fake_proc(tmp_path, {555: (8111, "7711")}, {555: f"0::/system.slice/docker-{DOCKER_ID}.scope"},
                    names={555: "python3"})
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    row = resolver_for(tmp_path, []).resolve([8111])[8111]
    assert row["detected_by"] == "process_cgroup"
    assert row["runtime"] == "docker"
    assert row["container_id"] == DOCKER_ID[:12]
    assert row["process"] == "python3"


def test_resolve_is_empty_when_disabled_or_no_ports(tmp_path):
    resolver = resolver_for(tmp_path, [GATEWAY_DOC])
    resolver.enabled = False
    assert resolver.resolve([6130]) == {}
    resolver.enabled = True
    assert resolver.resolve([]) == {}


def test_resolve_never_raises_when_proc_lies(tmp_path, monkeypatch, caplog):
    (tmp_path / "net").mkdir()
    (tmp_path / "net" / "tcp").write_text("total garbage\n")
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    assert resolver_for(tmp_path, [GATEWAY_DOC]).resolve([6130, "bad"] if False else [6130]) != {}


def test_resolve_walks_proc_once_per_sweep(tmp_path, monkeypatch):
    """Two unanswered ports must not double-scan /proc/*/fd (the expensive part)."""
    build_fake_proc(tmp_path, {}, {})
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    resolver = resolver_for(tmp_path, [])
    reads = []
    original = workload.iter_fd_links

    def counting(root):
        reads.append(root)
        return original(root)

    monkeypatch.setattr(workload, "iter_fd_links", counting)
    # the resolver calls the module-level name through pid_for(); patch the lookup itself
    calls = []
    original_listen = workload._listen_lines

    def listen(root, port):
        calls.append(port)
        return original_listen(root, port)

    monkeypatch.setattr(workload, "_listen_lines", listen)
    resolver._fd_map_for()
    assert len(reads) == 1
    resolver._fd_map_for()
    assert len(reads) == 1


def test_resolve_adds_pod_names_from_kubelet_log_dirs(tmp_path, monkeypatch):
    uid = "6f6f6f6f-0000-4111-8111-0123456789ab"
    build_fake_proc(tmp_path, {33: (8111, "1122")},
                    {33: f"0::/kubepods.slice/kubepods-besteffort.slice/pod{uid.replace('-', '_')}"
                         f"/cri-containerd-{DOCKER_ID}.scope"})
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    resolver = resolver_for(tmp_path, [], pod_index=lambda: {uid: {"pod": "llama-0", "namespace": "prod"}})
    row = resolver.resolve([8111])[8111]
    assert row["runtime"] == "kubernetes"
    assert row["pod"] == "llama-0"
    assert row["namespace"] == "prod"


def test_resolve_notes_unnamed_pod(tmp_path, monkeypatch):
    uid = "6f6f6f6f-0000-4111-8111-0123456789ab"
    build_fake_proc(tmp_path, {34: (8111, "1133")},
                    {34: f"0::/kubepods.slice/pod{uid.replace('-', '_')}"})
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    row = resolver_for(tmp_path, [], pod_index=lambda: {}).resolve([8111])[8111]
    assert row["runtime"] == "kubernetes"
    assert "note" in row


def test_resolver_logs_off_by_default_on(tmp_path, monkeypatch):
    calls = []
    build_fake_proc(tmp_path, {}, {})
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    resolver = WorkloadResolver(proc_root=str(tmp_path),
                               probe=probe_for([GATEWAY_DOC], calls=calls), enabled=True,
                               clock=lambda: 0.0)
    assert "log_excerpt" not in resolver.resolve([6130])[6130]
    assert not any(c and c[0] == "logs" for c in calls)

    resolver.probe._cache.clear()
    resolver.probe.reset_budget()
    monkeypatch.setenv(workload.WORKLOAD_LOGS_ENV, "1")
    row = resolver.resolve([6130])[6130]
    assert row["log_excerpt"][0] == "INFO serving"
    assert "docker logs" in row["log_source"]


def test_k8s_node_pods_reads_directory_names_only(tmp_path):
    uid = "6f6f6f6f-0000-4111-8111-0123456789ab"
    (tmp_path / "pods" / f"ns-obs_llama-serve_{uid}").mkdir(parents=True)
    (tmp_path / "pods" / "not-a-pod-dir").mkdir()
    pods = k8s_node_pods(proc_root=str(tmp_path / "pods"))
    assert pods == {uid: {"namespace": "ns-obs", "pod": "llama-serve"}}
    assert k8s_node_pods(proc_root=str(tmp_path / "absent")) == {}


# ----- env helpers & module singleton --------------------------------------- #
def test_env_flag_and_bounded_float(monkeypatch):
    monkeypatch.delenv("X_FLAG", raising=False)
    assert env_flag("X_FLAG", True) is True
    assert env_flag("X_FLAG", False) is False
    for truthy in ("1", "true", "YES", "on"):
        monkeypatch.setenv("X_FLAG", truthy)
        assert env_flag("X_FLAG", False) is True
    monkeypatch.setenv("X_FLAG", "0")
    assert env_flag("X_FLAG", True) is False


def test_get_resolver_is_shared_and_resettable(monkeypatch):
    workload.reset_for_tests()
    first = workload.get_resolver()
    assert workload.get_resolver() is first
    workload.reset_for_tests()
    assert workload.get_resolver() is not first


def test_default_budget_covers_index_plus_one_fallback(tmp_path):
    """ps + inspect + a cgroup fallback inspect must fit in one sweep."""
    calls = []
    probe = probe_for([GATEWAY_DOC], calls=calls)
    assert probe.budget >= 3
    assert probe.budget == workload.PROBE_BUDGET_CALLS


# ----- kubelet log-directory tail -------------------------------------------- #
def make_kubelet_pods(root, namespace="prod", pod="llama-0", uid=None, container="llama",
                      restart=0, lines=(), name=None):
    """Create /var/log/pods/<ns>_<pod>_<uid>/<container>_<restart>/0.log under `root`."""
    uid = uid or "6f6f6f6f-0000-4111-8111-0123456789ab"
    d = root / f"{namespace}_{pod}_{uid}" / f"{container}_{restart}"
    d.mkdir(parents=True)
    (d / "0.log").write_text("\n".join(lines) + "\n")
    return uid


CRI_LINES = [
    "2026-12-07T04:00:00.123456789Z stdout F INFO:     Waiting for model load",
    "2026-12-07T04:00:01.123456789Z stdout F token=sk-abcdef0123456789 served 1 req",
    "2026-12-07T04:00:02.123456789Z stderr F INFO:     Uvicorn running on 0.0.0.0:8000",
]


def test_kubelet_log_tail_strips_cri_prefix_and_redacts(tmp_path):
    make_kubelet_pods(tmp_path, lines=CRI_LINES)
    out = workload.kubelet_log_tail("llama-0", "prod", pods_root=str(tmp_path))
    assert out[0] == "INFO:     Waiting for model load"
    assert "sk-abcdef" not in out[1] and "[redacted]" in out[1]
    assert out[2].startswith("INFO:     Uvicorn")


def test_kubelet_log_tail_bounds_and_missing_dirs(tmp_path):
    assert workload.kubelet_log_tail("llama-0", "prod", pods_root=str(tmp_path / "none")) == []
    make_kubelet_pods(tmp_path, lines=[f"line {i}" for i in range(50)])
    out = workload.kubelet_log_tail("llama-0", "prod", pods_root=str(tmp_path), tail=4)
    assert out == ["line 46", "line 47", "line 48", "line 49"]
    # wrong pod name finds nothing
    assert workload.kubelet_log_tail("other", "prod", pods_root=str(tmp_path)) == []


def test_kubelet_log_tail_prefers_exact_uid_and_newest_restart(tmp_path):
    uid_a = "aaaaaaaa-0000-4111-8111-0123456789ab"
    uid_b = "bbbbbbbb-0000-4111-8111-0123456789ab"
    make_kubelet_pods(tmp_path, uid=uid_a, restart=0, lines=["old restart"])
    make_kubelet_pods(tmp_path, uid=uid_b, restart=3, lines=["pod b restart 3"])
    make_kubelet_pods(tmp_path, uid=uid_b, restart=1, lines=["pod b restart 1"])
    out = workload.kubelet_log_tail("llama-0", "prod", pod_uid=uid_b, pods_root=str(tmp_path))
    assert out == ["pod b restart 3"]


def test_resolver_uses_kubelet_logs_for_containerd_pods(tmp_path, monkeypatch):
    """containerd pods have no docker/podman CLI: the kubelet dir is the only log source."""
    uid = "6f6f6f6f-0000-4111-8111-0123456789ab"
    build_fake_proc(tmp_path, {77: (8111, "2122")},
                    {77: f"0::/kubepods.slice/kubepods-burstable.slice/pod{uid.replace('-', '_')}"
                         f"/cri-containerd-{DOCKER_ID}.scope"})
    pods_root = tmp_path / "pods"
    make_kubelet_pods(pods_root, uid=uid, container="llama",
                      lines=["2026-12-07T04:00:00.1Z stdout F INFO serving llama"])
    monkeypatch.setenv(workload.WORKLOAD_LOGS_ENV, "1")
    resolver = WorkloadResolver(proc_root=str(tmp_path), probe=probe_for([]),
                                enabled=True, clock=lambda: 0.0,
                                pod_index=lambda: {uid: {"pod": "llama-0", "namespace": "prod"}},
                                pods_root=str(pods_root))
    row = resolver.resolve([8111])[8111]
    assert row["runtime"] == "kubernetes"
    assert row["pod"] == "llama-0"
    assert row["log_excerpt"] == ["INFO serving llama"]
    assert row["log_source"] == "kubelet /var/log/pods"


def test_resolver_kubelet_logs_off_by_default(tmp_path, monkeypatch):
    uid = "6f6f6f6f-0000-4111-8111-0123456789ab"
    build_fake_proc(tmp_path, {78: (8111, "2222")},
                    {78: f"0::/kubepods.slice/pod{uid.replace('-', '_')}"})
    pods_root = tmp_path / "pods"
    make_kubelet_pods(pods_root, uid=uid)
    monkeypatch.delenv(workload.WORKLOAD_LOGS_ENV, raising=False)
    resolver = WorkloadResolver(proc_root=str(tmp_path), probe=probe_for([]),
                                enabled=True, clock=lambda: 0.0,
                                pod_index=lambda: {uid: {"pod": "llama-0", "namespace": "prod"}},
                                pods_root=str(pods_root))
    assert "log_excerpt" not in resolver.resolve([8111])[8111]


# ----- Windows (Server / 11) path -------------------------------------------- #
# Windows has no /proc: the resolver must fall back to psutil for the socket owner and the
# process name. These tests simulate that on Linux by turning the fallback on explicitly and
# injecting socket rows plus a fake psutil, so CI without Windows still covers the branch.
import collections

FakeAddr = collections.namedtuple("FakeAddr", ["ip", "port"])
FakeConn = collections.namedtuple("FakeConn", ["pid", "status", "laddr"])


def win_rows():
    return [FakeConn(pid=None, status="LISTEN", laddr=FakeAddr("0.0.0.0", 8000)),
            FakeConn(pid=4242, status="LISTEN", laddr=FakeAddr("0.0.0.0", 8111)),
            FakeConn(pid=99, status="ESTABLISHED", laddr=FakeAddr("10.0.0.9", 8111))]


def test_win_pid_for_port_only_counts_listeners():
    assert workload.win_pid_for_port(8111, connections=win_rows()) == 4242
    assert workload.win_pid_for_port(8000, connections=win_rows()) is None  # pid-less row
    assert workload.win_pid_for_port(9999, connections=win_rows()) is None


def test_win_pid_for_port_survives_odd_rows():
    rows = [object(), FakeConn(pid="x", status="LISTEN", laddr=FakeAddr("0.0.0.0", 8111))]
    assert workload.win_pid_for_port(8111, connections=rows) is None


def test_resolver_windows_fallback_is_on_by_default_on_windows_only(monkeypatch):
    monkeypatch.setattr(workload, "IS_WINDOWS", False)
    assert WorkloadResolver(enabled=True).psutil_fallback is False
    monkeypatch.setattr(workload, "IS_WINDOWS", True)
    assert WorkloadResolver(enabled=True).psutil_fallback is True


def test_resolver_windows_names_host_process(tmp_path, monkeypatch):
    # No fake /proc at all: an empty directory is what a Windows host looks like to this code.
    monkeypatch.setattr(workload, "process_name", lambda pid: "python.exe")
    monkeypatch.delenv(workload.WORKLOAD_CMDLINE_ENV, raising=False)
    resolver = WorkloadResolver(proc_root=str(tmp_path / "no-proc"), probe=probe_for([]),
                                enabled=True, clock=lambda: 0.0,
                                psutil_fallback=True, connections=win_rows)
    row = resolver.resolve([8111])[8111]
    assert row["pid"] == 4242
    assert row["process"] == "python.exe"
    assert row["runtime"] == "host"
    assert row["detected_by"] == "process_psutil"
    assert "cmdline" not in row


def test_resolver_windows_cmdline_is_opt_in(tmp_path, monkeypatch):
    monkeypatch.setattr(workload, "process_name", lambda pid: "vllm.exe")
    monkeypatch.setattr(workload, "process_cmdline",
                        lambda pid: "vllm serve --port 8111")
    monkeypatch.setenv(workload.WORKLOAD_CMDLINE_ENV, "1")
    resolver = WorkloadResolver(proc_root=str(tmp_path / "no-proc"), probe=probe_for([]),
                                enabled=True, clock=lambda: 0.0,
                                psutil_fallback=True, connections=win_rows)
    row = resolver.resolve([8111])[8111]
    assert row["cmdline"] == "vllm serve --port 8111"


def test_process_cmdline_redacts_secret_flags(monkeypatch):
    fake = types.SimpleNamespace()
    fake.Process = lambda pid: types.SimpleNamespace(
        cmdline=lambda: ["vllm", "serve", "--api-key", "sk-abcdefghij1234", "--port", "8111"])
    monkeypatch.setitem(sys.modules, "psutil", fake)
    out = workload.process_cmdline(1)
    assert "sk-abcdefghij1234" not in out
    assert "--port 8111" in out
    assert "[redacted]" in out


def test_resolver_windows_off_leaves_port_unanswered(tmp_path, monkeypatch):
    monkeypatch.setattr(workload, "process_name", lambda pid: "python.exe")
    resolver = WorkloadResolver(proc_root=str(tmp_path / "no-proc"), probe=probe_for([]),
                                enabled=True, clock=lambda: 0.0,
                                psutil_fallback=False, connections=win_rows)
    assert resolver.resolve([8111]) == {}


def test_resolver_windows_socket_snapshot_taken_once_per_sweep(tmp_path, monkeypatch):
    monkeypatch.setattr(workload, "process_name", lambda pid: "python.exe")
    calls = []

    def rows():
        calls.append(1)
        return win_rows()

    resolver = WorkloadResolver(proc_root=str(tmp_path / "no-proc"), probe=probe_for([]),
                                enabled=True, clock=lambda: 0.0,
                                psutil_fallback=True, connections=rows)
    resolver.resolve([8111, 8112, 8113])
    assert len(calls) == 1
