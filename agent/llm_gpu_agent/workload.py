"""Which workload owns a model port: the container or pod behind a listening socket.

:mod:`portwatch` counts *who* connects to a model port. This module answers the other
half of the operator's question: *what* is that port? A model server is very often not a
process the agent can see directly — it runs in a Docker container with a published port,
a podman container, a systemd unit, or a Kubernetes pod whose kubelet log directory lives
on the node. Without this, the Port-Access panel can say "10.0.0.5:8111 got 3 direct hits"
but cannot say "…and :8111 is the published port of container ``vllm-serve`` running image
``vllm/vllm-openpy:v0.6.4``, which restarted 4 times today".

How it resolves a port, cheapest first, with no new dependency:

1. **Socket owner.** The listening socket's inode comes from ``/proc/net/tcp`` and
   ``/proc/net/tcp6``; the inode is found in the ``/proc/<pid>/fd`` links, which gives the
   owning pid. (Nothing else is read from those paths: no memory, no file descriptors.)
2. **cgroup.** ``/proc/<pid>/cgroup`` names the runtime and the ids — docker/containerd/
   podman write a 64-hex container id, Kubernetes adds the pod uid (``pod<uid>``) and, for
   containerd/CRI-O, the ``k8s_<name>_<pod>_<namespace>_<uid>_N`` container name. This works
   for *containerd and k8s too*, not only docker, and needs no runtime API at all.
3. **Runtime metadata (opt-in).** If the ``docker`` or ``podman`` CLI is present and the
   socket is reachable, one ``inspect`` call adds image, container IP, published-port
   mapping, status and restart count.

Log evidence is deliberately off by default. Container stdout often contains prompts and
API keys; ``GPU_AGENT_WORKLOAD_LOGS=1`` turns on a bounded ``logs --tail`` excerpt
(:func:`sanitize` strips obvious secrets and truncates), and the excerpt is capped to
``LOG_EXCERPT_MAX_LINES`` lines regardless.

Three properties hold everywhere in this module:

* **Never raises.** Every probe is wrapped; a host without ``/proc`` access, without a
  docker socket, or without the CLI simply gets ``None`` and the port row loses metadata.
* **Never blocks a poll.** CLI calls are timeout-bounded (``PROBE_TIMEOUT_SECONDS``), the
  whole per-poll probe budget is ``PROBE_BUDGET_CALLS`` calls, and results are memoised
  (``PROBE_TTL_SECONDS``) so a steady state costs nothing.
* **Never invents a runtime.** Unknown cgroup paths yield ``{"runtime": "host"}`` or
  ``{}``, so the panel can distinguish "this port is a host process" from "we could not
  tell you" — which is a different, and honest, answer.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from typing import Callable, Iterable, Optional

logger = logging.getLogger("llm_gpu_agent")

WORKLOAD_ENV = "GPU_AGENT_WORKLOAD_METADATA"
WORKLOAD_LOGS_ENV = "GPU_AGENT_WORKLOAD_LOGS"
# Windows/host processes carry no container id, so "which exe and which command line" is the
# useful evidence. Off by default: a command line routinely contains API keys and file paths,
# and it is sanitized and length-capped when enabled.
WORKLOAD_CMDLINE_ENV = "GPU_AGENT_WORKLOAD_CMDLINE"

PROBE_TTL_SECONDS = 30.0     # container metadata barely changes; a poll interval is far too often
PROBE_TIMEOUT_SECONDS = 1.5  # a wedged docker daemon must never stall a GPU poll
# CLI calls allowed per probe sweep (one poll tick): a port index (ps + inspect) plus, if a
# pid was visible in a cgroup the index does not cover, one inspect and one log tail.
PROBE_BUDGET_CALLS = 4
MAX_INSPECT_IDS = 32         # bound the `docker inspect` argument list
LOG_TAIL_LINES = 20
LOG_LINE_MAX = 300
LOG_EXCERPT_MAX_LINES = 8
WORKLOAD_CACHE_MAX = 128

# 64-hex ids (docker/containerd/podman), and the k8s pod uid that sits next to them.
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_POD_UID_RE = re.compile(r"pod([0-9a-f]{8}[-_][0-9a-f]{4}[-_][0-9a-f]{4}[-_][0-9a-f]{4}[-_][0-9a-f]{12}|[0-9a-f]{64})")
# k8s_<container>_<pod>_<namespace>_<uid>_<attempt> as containerd/CRI-O name a sandbox dir
_K8S_NAME_RE = re.compile(r"k8s_([^_/]+)_([^_/]+)_([^_/]+)_([0-9a-f-]{36})_(\d+)")
_HEX12_RE = re.compile(r"[0-9a-f]{12,64}")

# Anything that looks like a credential in a log line. This is a redaction *aid*, not a
# guarantee: the excerpt is off by default and documented as untrusted operator data.
_SECRET_RES = (
    re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:bearer\s+)?\S+"),
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(api[-_ ]?key|apikey|api[-_ ]?token|access[-_ ]?token|token|secret|"
               r"password|passwd|credential|key)\b(\s*[:=]\s*)(\S+)"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
# Command-line flags whose *value* is a secret, in the `--flag value`/`--flag=value` shape
# argv actually uses. sanitize()'s generic rule needs `key: value`, so it misses these.
_SECRET_ARG_RE = re.compile(
    r"(?i)((?:-{1,2}|/)[\w.-]*(?:api[-_ ]?key|apikey|token|secret|password|passwd|credential)"
    r"[\w.-]*(?:\s*=\s*|\s+))(?!\[redacted\])(\S+)")
# Very long base64/hex blobs (serialised prompts, weights paths) add noise, not evidence.
# They are required to look like machine output (hex, or base64 carrying a digit), so that
# ordinary long words or operator-typed text survive sanitize() unchanged up to the cap.
_LONG_HEX_BLOB_RE = re.compile(r"[0-9a-f]{120,}")
_LONG_B64_BLOB_RE = re.compile(r"(?=\S{120,})(?=[A-Za-z0-9+/=]*\d)[A-Za-z0-9+/=]{120,}")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


# --------------------------------------------------------------------------- env
def env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def float_env(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(os.getenv(name, ""))
    except (TypeError, ValueError):
        return default
    return min(max(value, lo), hi)


# ------------------------------------------------------------- socket ownership
def _listen_lines(root: str, port: int) -> list[tuple[str, str]]:
    """``(inode, local_address)`` for LISTEN sockets on `port` from /proc/net/tcp{,6}.

    Pure text parsing so it is testable with a fake proc root. Returns [] when /proc is
    missing or unreadable, which is the normal answer inside a container without host /proc.
    """
    found: list[tuple[str, str]] = []
    for name in ("tcp", "tcp6"):
        path = os.path.join(root, "net", name)
        try:
            with open(path, encoding="ascii", errors="replace") as fh:
                lines = fh.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10:
                continue
            local, state, inode = fields[1], fields[3], fields[9]
            if state != "0A":  # TCP_LISTEN
                continue
            head, _, hex_port = local.rpartition(":")
            try:
                if int(hex_port, 16) != port:
                    continue
            except ValueError:
                continue
            found.append((inode, head))
    return found


def iter_fd_links(root: str) -> Iterable[tuple[int, str]]:
    """Yield ``(pid, link_target)`` for every socket fd link under `root`.

    One pass, deliberately shared by every port in a sweep: a second sweep of /proc for the
    next port would be the expensive part, not the matching.
    """
    try:
        pids = sorted(int(p) for p in os.listdir(root) if p.isdigit())
    except OSError:
        return
    for pid in pids:
        fd_dir = os.path.join(root, str(pid), "fd")
        try:
            names = os.listdir(fd_dir)
        except OSError:  # permission denied / process vanished: expected, not an error
            continue
        for fname in names:
            try:
                link = os.readlink(os.path.join(fd_dir, fname))
            except OSError:
                continue
            if link.startswith("socket:["):
                yield pid, link


def pid_for_port(port: int, proc_root: str = "/proc") -> Optional[int]:
    """pid owning a LISTEN socket on `port`, or None if it cannot be determined."""
    wanted = {inode for inode, _addr in _listen_lines(proc_root, port)}
    if not wanted:
        return None
    for pid, link in iter_fd_links(proc_root):
        inode = link[len("socket:["):-1] if link.endswith("]") else ""
        if inode in wanted:
            return pid
    return None


# ------------------------------------------------------------------- cgroup read
def parse_cgroup(text: str) -> dict:
    """What a cgroup file says about the workload. Pure, never raises.

    Recognises docker/containerd/podman ids, Kubernetes pod uids (which also tell us the
    port belongs to a pod even when the runtime CLI is nowhere to be found) and the
    containerd/CRI-O ``k8s_...`` name that carries pod name *and* namespace.
    """
    out: dict = {}
    if not text:
        return out
    m = _K8S_NAME_RE.search(text)
    if m:
        cname, pod, namespace, uid, _attempt = m.groups()
        out.update({"runtime": "kubernetes", "k8s_container": cname,
                    "pod": pod, "namespace": namespace, "pod_uid": uid})
    if "kubepods" in text or "kubepods" in text.lower():
        out.setdefault("runtime", "kubernetes")
        pm = _POD_UID_RE.search(text)
        if pm:
            uid = pm.group(1)
            out.setdefault("pod_uid", uid.replace("_", "-") if "_" in uid else uid)
    ids = _HEX64_RE.findall(text)
    if ids:
        # the first 64-hex id on the line closest to the leaf is the container's own id;
        # pods have several, so keep the last (deepest) one and note it is a guess.
        out["container_id"] = ids[-1][:12]
        out["container_id_full"] = ids[-1]
        if "docker" in text:
            out.setdefault("runtime", "docker")
        elif "podman" in text or "libpod" in text:
            out.setdefault("runtime", "podman")
        elif "cri-containerd" in text or "containerd" in text:
            out.setdefault("runtime", "containerd")
        elif "kubepods" in text:
            out.setdefault("runtime", "kubernetes")
        else:
            out.setdefault("runtime", "container")
    elif "/system.slice/" in text or text.strip().endswith(".scope"):
        # .scope is systemd's *unit* suffix; a kubelet sandbox dir ends in .scope too, so a
        # cgroup already recognised as a pod must not be relabelled "systemd" because an id
        # did not match the 64-hex shape (short ids are normal under some CRI configs).
        out.setdefault("runtime", "systemd")
    elif "kubepods" in text:
        out["runtime"] = "kubernetes"
    else:
        stripped = [ln for ln in text.splitlines() if ln.strip() and ln.strip() != "0::/"]
        if not stripped:
            out["runtime"] = "host"
    return out


def read_cgroup(pid: int, proc_root: str = "/proc") -> str:
    try:
        with open(os.path.join(proc_root, str(pid), "cgroup"), encoding="utf-8",
                  errors="replace") as fh:
            return fh.read(8192)
    except OSError:
        return ""


def proc_name(pid: int, proc_root: str = "/proc") -> Optional[str]:
    try:
        with open(os.path.join(proc_root, str(pid), "comm"), encoding="utf-8",
                  errors="replace") as fh:
            return fh.read(128).strip() or None
    except OSError:
        return None


# ----------------------------------------------------------- Windows (Server/11)
# Windows has no /proc, no cgroups and no /var/log/pods, so the /proc steps above answer
# "not visible" — which the module already treats as a normal, honest outcome. Rather than
# stopping there, psutil (already required by engines.py and portwatch.py) gives us the two
# facts that matter on that platform: which pid owns the listening socket, and what the
# process is called. Container and pod attribution stays unavailable unless the docker CLI
# is reachable (Docker Desktop), exactly as it is on a Linux host with no CLI installed.
IS_WINDOWS = os.name == "nt"

PROCESS_CMDLINE_MAX = 200


def _psutil_connections(connections=None) -> tuple[list, Optional[str]]:
    """``(rows, error)`` of live inet sockets; ``([], reason)`` when psutil cannot answer."""
    if connections is not None:
        return list(connections), None
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a declared dependency
        return [], "psutil unavailable"
    try:
        return list(psutil.net_connections(kind="inet")), None
    except Exception as exc:  # pragma: no cover - host-specific (permissions etc.)
        logger.debug("psutil.net_connections failed", exc_info=True)
        return [], type(exc).__name__


def win_pid_for_port(port: int, connections: Optional[list] = None) -> Optional[int]:
    """pid listening on `port` via psutil (Windows; also usable anywhere psutil is).

    `connections` lets a caller (or a test) hand in pre-fetched socket rows so one OS call
    serves every watched port.
    """
    rows, _err = _psutil_connections(connections)
    for conn in rows:
        try:
            if conn.status == "LISTEN" and conn.laddr and conn.laddr.port == port and conn.pid:
                return int(conn.pid)
        except (AttributeError, TypeError, ValueError):  # pragma: no cover - odd psutil builds
            continue
    return None


def process_name(pid: int) -> Optional[str]:
    """Process image name (`python.exe`, `vllm`) via psutil; None if not visible."""
    try:
        import psutil
        return (psutil.Process(pid).name() or "").strip()[:128] or None
    except Exception:
        logger.debug("process name unavailable for pid %s", pid, exc_info=True)
        return None


def process_cmdline(pid: int) -> Optional[str]:
    """Sanitized, bounded command line — opt-in evidence, may carry operator secrets."""
    try:
        import psutil
        parts = psutil.Process(pid).cmdline() or []
    except Exception:
        logger.debug("process cmdline unavailable for pid %s", pid, exc_info=True)
        return None
    text = " ".join(str(p) for p in parts).strip()
    if not text:
        return None
    # argv keeps secrets that config files hide (`serve --api-key sk-…`), so redact the
    # flag-and-value shape too before the generic sanitize pass.
    text = _SECRET_ARG_RE.sub(r"\1 [redacted]", text)
    out = sanitize(text, line_max=PROCESS_CMDLINE_MAX)
    return out or None


# ---------------------------------------------------------------- log redaction
def sanitize(text: str, line_max: int = LOG_LINE_MAX) -> str:
    """Redact obvious credentials and cap length. Best effort, never raises."""
    if not text:
        return ""
    cleaned = _CTRL_RE.sub(" ", text)
    # Authorize/Prompt-shaped secrets first, then long blobs (which may swallow a secret we
    # could not name); order matters because blob removal can create a new token boundary.
    for _ in range(2):
        cleaned = _SECRET_RES[0].sub(r"\1[redacted]", cleaned)
        cleaned = _SECRET_RES[1].sub(r"\1[redacted]", cleaned)
        cleaned = _SECRET_RES[2].sub(r"\1\2[redacted]", cleaned)
        cleaned = _SECRET_RES[3].sub("[redacted-key]", cleaned)
        cleaned = _SECRET_RES[4].sub("[redacted-pem]", cleaned)
        cleaned = _LONG_HEX_BLOB_RE.sub("[blob]", cleaned)
        cleaned = _LONG_B64_BLOB_RE.sub("[blob]", cleaned)
    cleaned = cleaned.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
    return cleaned[:line_max]


# ------------------------------------------------------------ runtime inspection
class RuntimeProbe:
    """Container/pod metadata for a container id, from whichever CLI is available.

    Availability is probed once and cached (a machine without docker should not pay a
    subprocess failure every poll). Every call is timeout-bounded and a per-sweep budget
    caps the total cost, so a wedged daemon costs one timeout and then nothing.
    """

    RUNTIMES = ("docker", "podman")
    _INSPECT = ("inspect", "--format", "{{json .}}")

    def __init__(self, runners: Optional[dict] = None, clock: Callable[[], float] = time.monotonic,
                 ttl: float = PROBE_TTL_SECONDS, budget: int = PROBE_BUDGET_CALLS,
                 timeout: float = PROBE_TIMEOUT_SECONDS) -> None:
        self._runners = runners or {name: self._default_runner(name) for name in self.RUNTIMES}
        self._clock = clock
        self.ttl = ttl
        self.budget = max(1, int(budget))
        self.timeout = timeout
        self._lock = threading.Lock()
        self._cache: "dict[str, tuple[float, Optional[dict]]]" = {}
        self._available: dict[str, bool] = {}
        self._budget_used = 0

    # -- availability
    def _default_runner(self, runtime: str) -> Optional[Callable[[list], Optional[list]]]:
        """Return ``fn(args) -> lines`` for an installed, usable runtime CLI, else None."""
        exe = shutil_which(runtime)
        if not exe:
            return None

        def run(args: list) -> Optional[list]:
            try:
                res = subprocess.run([exe, *args], capture_output=True, text=True,
                                     timeout=self.timeout)
            except (OSError, subprocess.SubprocessError):
                return None
            if res.returncode != 0:
                return None
            return res.stdout.splitlines()

        return run

    def runtime_for(self, preferred: Optional[str] = None) -> Optional[str]:
        for name in ((preferred,) if preferred else ()) + self.RUNTIMES:
            if name is None:
                continue
            with self._lock:
                known = name in self._available
                ok = self._available.get(name, False)
            if not known:
                ok = self._runners.get(name) is not None
                with self._lock:
                    self._available[name] = ok
            if ok:
                return name
        return None

    # -- inspection
    def inspect(self, container_id: str, runtime: Optional[str] = None) -> Optional[dict]:
        """Image/IP/ports/status/restarts for `container_id`, or None. Cached."""
        cid = (container_id or "").strip()
        if not _HEX12_RE.fullmatch(cid):
            return None  # never pass operator-unvalidated text to a CLI
        use = runtime or self.runtime_for()
        if not use:
            return None
        key = f"{use}:{cid}"
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] < self.ttl:
                return hit[1]
        if not self._take_budget():
            return None
        runner = self._runners.get(use)
        raw = None
        if runner is not None:
            lines = runner([*self._INSPECT, cid])
            if lines:
                raw = self._parse(lines)
        with self._lock:
            if len(self._cache) >= WORKLOAD_CACHE_MAX:
                self._cache.clear()
            self._cache[key] = (now, raw)
        return raw

    def inspect_all(self, runtime: Optional[str] = None) -> dict:
        """One CLI call: ``{host_port: container_row}`` for every published port.

        This exists because matching a *host* port to a container by walking /proc is
        unreliable on a normal docker host: with userland proxying the listener is
        ``docker-proxy`` (cgroup ``docker.service``, no container id), and a non-root agent
        cannot see the socket inodes owned by other users at all. Asking the runtime which
        ports it published is both cheaper (one call) and correct.
        """
        use = runtime or self.runtime_for()
        if not use:
            return {}
        now = self._clock()
        key = f"{use}:__all__"
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] < self.ttl:
                return dict(hit[1] or {})
        # Each CLI call charges its own budget unit (`ps` inside _running_ids, then the bulk
        # inspect), so a budget-starved sweep still gets `ps` cached and retries `inspect`
        # on the next sweep instead of starting over.
        ids = self._running_ids(use)
        if ids is None:
            return {}  # could not even list containers; nothing reliable to cache
        index: dict = {}
        complete = True
        if ids:
            runner = self._runners.get(use)
            if runner is not None and self._take_budget():
                docs = self._parse_list(runner(["inspect", *ids]) or [])
                index = host_port_index(container_ports_of(docs))
                # The CLI that answered *is* the runtime, so say so instead of guessing a
                # generic label; k8s label metadata (if any) still wins inside the resolver.
                for row in index.values():
                    row.setdefault("runtime", use)
                    row.setdefault("runtime_source", f"{use} inspect")
            else:
                complete = False  # a partially-built index must not be cached as the truth
        if complete:
            with self._lock:
                if len(self._cache) >= WORKLOAD_CACHE_MAX:
                    self._cache.clear()
                self._cache[key] = (now, dict(index))
        return dict(index)

    _PS_IDS = ("ps", "--all", "--format", "{{.ID}}")

    def _running_ids(self, runtime: str) -> Optional[list]:
        """Container ids from one `ps` call, cached for the sweep pair that needs them.

        Its own cache entry exists so a budget-starved sweep can retry the (expensive)
        `inspect` in the *next* sweep without paying for `ps` twice. Returns None when the
        runtime could not be asked at all, [] when it answered "no containers".
        """
        key = f"{runtime}:__ids__"
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] < self.ttl:
                return None if hit[1] is None else list(hit[1])
        runner = self._runners.get(runtime)
        if runner is None or not self._take_budget():
            return None
        lines = runner(list(self._PS_IDS))
        if lines is None:
            # Remember the failure too: a wedged daemon costs a full timeout per call, and this
            # runs on the GPU poll thread.
            with self._lock:
                self._cache[key] = (now, None)
            return None
        # only ids the CLI itself could have printed reach the next argument list
        ids = [c for c in (ln.strip() for ln in lines)
               if _HEX12_RE.fullmatch(c.strip())][:MAX_INSPECT_IDS]
        with self._lock:
            if len(self._cache) >= WORKLOAD_CACHE_MAX:
                self._cache.clear()
            self._cache[key] = (now, ids)
        return list(ids)

    @staticmethod
    def _parse_list(lines: list) -> list:
        """Parse the concatenated JSON objects that ``docker inspect id1 id2`` prints."""
        text = "".join(lines).strip()
        if not text:
            return []
        try:
            doc = json.loads(text)
        except ValueError:
            return _decode_json_stream(text)
        if isinstance(doc, list):
            return [d for d in doc if isinstance(d, dict)]
        return [doc] if isinstance(doc, dict) else []

    def logs(self, ref: str, runtime: Optional[str] = None,
             tail: int = LOG_TAIL_LINES) -> list[str]:
        """Redacted, capped log tail for `ref` (container id or name). Off unless enabled."""
        if not ref or not env_flag(WORKLOAD_LOGS_ENV, False):
            return []
        use = runtime or self.runtime_for()
        if not use:
            return []
        runner = self._runners.get(use)
        if runner is None or not self._take_budget():
            return []
        lines = runner(["logs", "--tail", str(max(1, int(tail))), "--", ref])
        if not lines:
            return []
        out = [sanitize(ln) for ln in lines[-LOG_EXCERPT_MAX_LINES:] if ln and ln.strip()]
        return [ln for ln in out if ln]

    def reset_budget(self) -> None:
        with self._lock:
            self._budget_used = 0

    def _take_budget(self) -> bool:
        with self._lock:
            used = getattr(self, "_budget_used", 0)
            if used >= self.budget:
                return False
            self._budget_used = used + 1
            return True

    @staticmethod
    def _parse(lines: list) -> Optional[dict]:
        text = "".join(lines).strip()
        try:
            doc = json.loads(text)
        except ValueError:
            return None
        if isinstance(doc, list):
            doc = doc[0] if doc else None
        if not isinstance(doc, dict):
            return None
        return shape_inspect(doc)


def published_ports(doc: dict) -> dict:
    """``{host_port: [container_port, ...]}`` a container publishes, as strings.

    Reads both ``HostConfig.PortBindings`` (the config, whose key is the *container* port)
    and ``NetworkSettings.Ports`` (what is actually bound), because they disagree when a
    container is up but its port mapping failed, and because a port can be published from a
    different container port (host 6130 -> container 8000). That mismatch is the reason a
    naive ``port == container port`` comparison misses the workload.
    """
    out: dict[str, list] = {}

    def record(host_port, container_port):
        if not host_port:
            return
        bucket = out.setdefault(str(host_port), [])
        if container_port and container_port not in bucket:
            bucket.append(str(container_port))

    host_cfg = doc.get("HostConfig") or {}
    for cport, mapping in (host_cfg.get("PortBindings") or {}).items():
        base = str(cport).split("/")[0]
        for b in mapping or []:
            if isinstance(b, dict):
                record(b.get("HostPort"), base)
    net = doc.get("NetworkSettings") or {}
    for cport, mapping in (net.get("Ports") or {}).items():
        base = str(cport).split("/")[0]
        for b in mapping or []:
            if isinstance(b, dict):
                record(b.get("HostPort"), base)
        if not mapping and cport:
            out.setdefault(str(base), [])
    return out


def container_ports_of(index_map: dict) -> dict:
    """``{container_id: {name, image, status, ips, host_ports}}`` from inspect docs."""
    out: dict = {}
    for doc in index_map:
        if not isinstance(doc, dict):
            continue
        cid = (doc.get("Id") or "")[:12]
        if not cid:
            continue
        net = doc.get("NetworkSettings") or {}
        ips = []
        own = net.get("IPAddress")
        if own:
            ips.append(own)
        for _name, info in sorted((net.get("Networks") or {}).items()):
            if isinstance(info, dict) and info.get("IPAddress") and info["IPAddress"] not in ips:
                ips.append(info["IPAddress"])
        state = doc.get("State") or {}
        labels = (doc.get("Config") or {}).get("Labels") or {}
        row = {
            "name": (doc.get("Name") or "").lstrip("/") or None,
            "image": ((doc.get("Config") or {}).get("Image")),
            "status": state.get("Status"),
            "running": bool(state.get("Running")),
            "ips": ips,
            "host_ports": published_ports(doc),
        }
        if isinstance(labels, dict):
            pod = labels.get("io.kubernetes.pod.name") or labels.get(" io.kubernetes.pod.name")
            namespace = labels.get("io.kubernetes.pod.namespace")
            if pod:
                row["pod"] = str(pod)
            if namespace:
                row["namespace"] = str(namespace)
        return_row = {k: v for k, v in row.items() if v not in (None, [], {})}
        out[cid] = return_row
    return out


def host_port_index(containers: dict) -> dict:
    """``{host_port: container_row}`` inverted from `container_ports_of` output.

    A port published by two containers (possible: one stopping, one starting) maps to the
    running one, falling back to the first seen, so the answer is deterministic.
    """
    index: dict = {}
    for cid, row in containers.items():
        for host_port in (row.get("host_ports") or {}):
            try:
                port = int(host_port)
            except (TypeError, ValueError):
                continue
            candidate = {k: v for k, v in row.items() if k != "host_ports"}
            candidate["container_id"] = cid
            prev = index.get(port)
            if prev is None or (candidate.get("running") and not prev.get("running")):
                index[port] = candidate
    return index


def shape_inspect(doc: dict) -> dict:
    """Reduce ``docker inspect`` JSON to the few fields an operator acts on."""
    net = doc.get("NetworkSettings") or {}
    container_ip = net.get("IPAddress") or ""
    if not container_ip:
        for _name, info in (net.get("Networks") or {}).items():
            if isinstance(info, dict) and info.get("IPAddress"):
                container_ip = info["IPAddress"]
                break
    published: dict[str, str] = {}
    for binding in (net.get("Ports") or {}).values():
        for b in binding or []:
            if isinstance(b, dict) and b.get("HostPort"):
                # docker spells "any address" three ways ("" / "0.0.0.0" for v4 and "::" for
                # the v6-mapped binding) and reports both for one port. Normalise to 0.0.0.0
                # so an operator reading "published on ::" does not hunt for an IPv6 route,
                # and never let the wildcard overwrite a genuinely bound address.
                host_ip = str(b.get("HostIp") or "").strip()
                if host_ip in ("", "0.0.0.0", "::", ":::", "[::]"):
                    host_ip = "0.0.0.0"
                port_key = str(b["HostPort"])
                prev = published.get(port_key)
                if prev is None or prev == "0.0.0.0":
                    published[port_key] = host_ip
    state = doc.get("State") or {}
    cfg = doc.get("Config") or {}
    host_cfg = doc.get("HostConfig") or {}
    binds: dict[str, str] = {}
    for _port, mapping in (host_cfg.get("PortBindings") or {}).items():
        for b in mapping or []:
            if isinstance(b, dict) and b.get("HostPort"):
                binds[str(_port)] = str(b["HostPort"])
    return {
        "name": (doc.get("Name") or "").lstrip("/") or None,
        "id": (doc.get("Id") or "")[:12] or None,
        "image": cfg.get("Image"),
        "status": state.get("Status"),
        "running": bool(state.get("Running")),
        "restart_count": doc.get("RestartCount"),
        "ip": container_ip or None,
        "published_from": published or None,
        "port_bindings": binds or None,
        "created": doc.get("Created"),
    }


def k8s_node_pods(proc_root: str = "/var/log/pods", containers_root: str = "/var/log/containers") -> dict:
    """Pod name/namespace revealed by kubelet's log directories on this node.

    ``/var/log/pods/<namespace>_<pod>_<uid>/`` and ``/var/log/containers/<pod>_<namespace>_<container>-<id>.log``
    exist on a node whose kubelet writes stdout there. Reading directory names is all this
    does — no log contents — which is how a containerd pod gets a human name without a
    cluster API. Returns {} on every machine that is not a k8s node.
    """
    out: dict = {}
    try:
        entries = sorted(os.listdir(proc_root))
    except OSError:
        return out
    for entry in entries:
        m = re.match(r"^([^_]+)_([^_]+)_([0-9a-f-]{36})$", entry)
        if m:
            namespace, pod, uid = m.groups()
            out[uid] = {"namespace": namespace, "pod": pod}
    return out


KUBELET_LOG_TAIL_BYTES = 65536  # bounded read of the current container log file


def kubelet_log_tail(pod: str, namespace: str, pod_uid: Optional[str] = None,
                     container: Optional[str] = None,
                     pods_root: str = "/var/log/pods",
                     tail: int = LOG_EXCERPT_MAX_LINES) -> list[str]:
    """Redacted tail of a pod's container log, read straight from the kubelet log dir.

    ``/var/log/pods/<namespace>_<pod>_<uid>/<container>_<restart>/0.log`` is what kubelet
    writes for every pod on this node, whatever the CRI. Reading it gives containerd pods
    the same log excerpt docker/podman get from their CLI, with no cluster API and no
    daemon. Lines carry the CRI prefix (``<ts> stdout F message``); it is stripped.
    """
    if not pod or not namespace or tail <= 0:
        return []
    try:
        entries = os.listdir(pods_root)
    except OSError:
        return []
    prefix = f"{namespace}_{pod}_"
    pod_dirs = [e for e in entries
                if e.startswith(prefix) and os.path.isdir(os.path.join(pods_root, e))]
    if pod_uid:
        exact = [e for e in pod_dirs if e == f"{namespace}_{pod}_{pod_uid}"]
        pod_dirs = exact or pod_dirs
    candidates: list[str] = []
    for pod_dir in pod_dirs:
        base = os.path.join(pods_root, pod_dir)
        try:
            subdirs = sorted(os.listdir(base), key=lambda d: _container_dir_restart(d))
        except OSError:
            continue
        if container:
            wanted = [d for d in subdirs if d.split("_", 1)[0] == container]
            if wanted:  # highest restart count of the named container sorts last
                subdirs = [wanted[-1]]
        for sub in reversed(subdirs):  # newest restart first
            d = os.path.join(base, sub)
            if not os.path.isdir(d):
                continue
            try:
                logs = sorted(f for f in os.listdir(d) if f.endswith(".log"))
            except OSError:
                continue
            if logs:
                candidates.append(os.path.join(d, logs[-1]))
    for path in candidates:  # first file with readable content wins
        lines = _tail_file(path, tail)
        if lines:
            return lines
    return []


def _container_dir_restart(name: str) -> int:
    head, _, rest = name.rpartition("_")
    return int(rest) if head and rest.isdigit() else 0


def _tail_file(path: str, tail: int) -> list[str]:
    """Last `tail` sanitized lines of a file, reading at most the last chunk of it."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > KUBELET_LOG_TAIL_BYTES:
                fh.seek(size - KUBELET_LOG_TAIL_BYTES)
                fh.readline()  # drop the fragment the seek cut in half
            raw = fh.read(KUBELET_LOG_TAIL_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return []
    out: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        # CRI format: "<timestamp> stdout|stderr F <message>"; keep the message.
        parts = line.split(" ", 3)
        if len(parts) == 4 and parts[1] in ("stdout", "stderr") and len(parts[2]) == 1:
            line = parts[3]
        line = sanitize(line)
        if line:
            out.append(line)
    return out[-tail:]


def shutil_which(name: str) -> Optional[str]:
    """Executable path for `name`; import inside so tests can monkeypatch the module."""
    import shutil

    return shutil.which(name)


def _decode_json_stream(text: str) -> list:
    """Decode ``}{"a":1}{`` style output: several JSON objects with no separator.

    ``docker inspect a b`` normally prints an array, but with `--format` it emits one
    object per container back to back. Decoding them individually keeps the parser honest
    instead of guessing with string surgery.
    """
    dec = json.JSONDecoder()
    out: list = []
    pos, size = 0, len(text)
    while pos < size:
        while pos < size and text[pos] in " \t\r\n":
            pos += 1
        if pos >= size:
            break
        try:
            obj, end = dec.raw_decode(text, pos)
        except ValueError:
            break
        if isinstance(obj, dict):
            out.append(obj)
        pos = end
    return out


# --------------------------------------------------------------- top-level entry
class WorkloadResolver:
    """port -> workload metadata, cached and budget-bounded, for the port watcher."""

    def __init__(self, proc_root: str = "/proc", probe: Optional[RuntimeProbe] = None,
                 enabled: Optional[bool] = None, clock: Callable[[], float] = time.monotonic,
                 pod_index: Optional[Callable[[], dict]] = None,
                 pods_root: str = "/var/log/pods",
                 psutil_fallback: Optional[bool] = None,
                 connections: Optional[Callable[[], list]] = None) -> None:
        self.proc_root = proc_root
        self.pods_root = pods_root
        # On Windows there is no /proc to walk, so psutil carries the socket-owner lookup.
        # Off by default elsewhere: a Linux host that cannot read /proc is telling us it has
        # no visibility, and quietly switching sources there would hide a permissions problem.
        self.psutil_fallback = IS_WINDOWS if psutil_fallback is None else bool(psutil_fallback)
        self._connections = connections
        self.probe = probe if probe is not None else RuntimeProbe(clock=clock)
        self.enabled = env_flag(WORKLOAD_ENV, True) if enabled is None else enabled
        self._pid_cache: dict[int, tuple[float, dict]] = {}
        self._pod_index = pod_index or k8s_node_pods
        self._pod_index_at: Optional[float] = None
        self._pods: dict = {}
        self._fd_map: Optional[dict] = None
        self._conn_rows: Optional[list] = None
        self._clock = clock
        self._lock = threading.Lock()

    def resolve(self, ports: Iterable[int]) -> dict:
        """``{port: {…}}`` for `ports`. Empty dict when disabled or nothing was found.

        Cheap path only: /proc reads plus at most `budget` CLI calls *in total* per sweep.
        """
        if not self.enabled:
            return {}
        self.probe.reset_budget()
        result: dict[int, dict] = {}
        want = {int(p) for p in ports if p}
        if not want:
            return {}
        pods = self._pods_for()
        try:
            port_index = self.probe.inspect_all()
        except Exception:  # pragma: no cover - defensive
            logger.debug("runtime port index unavailable", exc_info=True)
            port_index = {}
        self._fd_map = None  # /proc is only walked if the runtime index cannot answer a port
        # One socket snapshot per sweep, shared by every port (Windows path; see pid_for).
        self._conn_rows = None
        if self.psutil_fallback:
            rows, err = _psutil_connections(
                self._connections() if self._connections is not None else None)
            if err:
                logger.debug("workload socket snapshot unavailable: %s", err)
            self._conn_rows = rows
        for port in sorted(want):
            try:
                row = self._resolve_one(port, pods, port_index.get(port))
            except Exception:  # pragma: no cover - defensive: never cost the agent its poll
                logger.debug("workload probe failed for port %s", port, exc_info=True)
                row = None
            if row:
                result[port] = row
        self._fd_map = None
        self._conn_rows = None
        return result

    def _fd_map_for(self) -> dict:
        """``{socket inode: pid}`` built at most once per sweep and shared by every port."""
        if self._fd_map is None:
            mapping: dict = {}
            for pid, link in iter_fd_links(self.proc_root):
                inode = link[len("socket:["):-1] if link.endswith("]") else ""
                if inode and inode not in mapping:
                    mapping[inode] = pid
            self._fd_map = mapping
        return self._fd_map

    def pid_for(self, port: int) -> Optional[int]:
        """pid listening on `port`, using this sweep's shared fd map (None if not visible)."""
        wanted = {inode for inode, _addr in _listen_lines(self.proc_root, port)}
        if wanted:
            fd_map = self._fd_map_for()
            for inode in wanted:
                pid = fd_map.get(inode)
                if pid is not None:
                    return pid
            return None
        if self.psutil_fallback and self._conn_rows is not None:
            return win_pid_for_port(port, connections=self._conn_rows)
        return None

    def _proc_name(self, pid: int) -> Optional[str]:
        """Process name, from /proc where it exists and from psutil where it does not."""
        name = proc_name(pid, proc_root=self.proc_root)
        if name or self.psutil_fallback:
            return name or process_name(pid)
        return None

    def _pods_for(self) -> dict:
        now = self._clock()
        with self._lock:
            fresh = self._pod_index_at is not None and now - self._pod_index_at < self.ttl
        if fresh:
            return self._pods
        pods = self._pod_index() or {}
        with self._lock:
            self._pods = pods
            self._pod_index_at = now
        return pods

    @property
    def ttl(self) -> float:
        return self.probe.ttl

    def _resolve_one(self, port: int, pods: dict,
                     container: Optional[dict] = None) -> Optional[dict]:
        """Everything this machine says about who serves `port`; None when nothing does.

        `container` is the runtime's own answer (which container publishes this host port).
        When we also have a pid we add the process name plus anything the runtime index
        could not give us, but the port index wins on identity fields: the runtime, not
        guesswork, is what knows which container owns a published port.
        """
        # Always try to see the listener, even when the runtime index already answered: the
        # pid adds the process name and, on machines whose runtime does not publish the port
        # (host-process or compose-less deploys), is the only evidence there is. It costs one
        # read of /proc/net/tcp; the expensive fd walk happens only if a socket is visible.
        try:
            pid = self.pid_for(port)
        except Exception:  # pragma: no cover - defensive: /proc can disappear mid-sweep
            pid = None
        meta: dict = dict(container or {})
        if meta:
            meta["detected_by"] = "runtime_port_publish"
        if pid is not None:
            from_cgroup = self._pid_workload(pid)
            if not meta:
                meta = from_cgroup
                if meta:
                    # "socket-owner process" is the honest label when there was no cgroup to
                    # read (Windows); the cgroup path is a Linux-only claim.
                    meta["detected_by"] = ("process_cgroup" if "container_id" in meta or
                                           meta.get("runtime") != "host" else "process_psutil")
            else:
                for key, value in from_cgroup.items():
                    if key == "detected_by":
                        continue
                    meta.setdefault(key, value)
        if meta.get("detected_by") == "process_cgroup" and meta.get("container_id"):
            inspect = self.probe.inspect(
                meta["container_id"],
                runtime=meta.get("runtime") if meta.get("runtime") in RuntimeProbe.RUNTIMES else None,
            )
            if inspect:
                for key, value in inspect.items():
                    if value is not None:
                        meta.setdefault(key, value)
        uid = meta.get("pod_uid")
        if uid and uid in pods:
            meta.setdefault("pod", pods[uid]["pod"])
            meta.setdefault("namespace", pods[uid]["namespace"])
            meta["runtime"] = "kubernetes"
        if meta.get("runtime") == "kubernetes" and not meta.get("pod"):
            meta["note"] = ("pod detected from cgroup; run the agent with access to "
                            "/var/log/pods or the Kubernetes API for pod name/namespace")
        if pid is not None:
            meta.setdefault("pid", pid)
            name = self._proc_name(pid)
            if name:
                if name == "docker-proxy":
                    # userland proxy: the pid tells us nothing about the workload, and
                    # saying "docker-proxy" would look like a misdiagnosis to an operator.
                    meta["proxy_process"] = True
                else:
                    meta.setdefault("process", name)
        if container and not meta.get("runtime"):
            meta["runtime"] = "container"
        if env_flag(WORKLOAD_LOGS_ENV, False):
            runtime = meta.get("runtime") if meta.get("runtime") in RuntimeProbe.RUNTIMES else None
            # Only docker/podman workloads get a CLI tail: asking docker for a containerd
            # container id is a guaranteed miss (and in tests, a misleading hit).
            ref = (meta.get("name") or meta.get("container_id")) if runtime else None
            tail = self.probe.logs(ref, runtime=runtime) if ref else []
            if not tail and meta.get("runtime") == "kubernetes" and meta.get("pod"):
                # containerd/CRI-O pods usually have no CLI reachable from the agent; the
                # kubelet writes the same stdout to /var/log/pods on this node.
                tail = kubelet_log_tail(meta["pod"], meta.get("namespace") or "",
                                        pod_uid=meta.get("pod_uid"),
                                        container=meta.get("k8s_container"),
                                        pods_root=self.pods_root)
                if tail:
                    meta["log_excerpt"] = tail
                    meta["log_source"] = "kubelet /var/log/pods"
            if tail and "log_excerpt" not in meta:
                meta["log_excerpt"] = tail
                meta["log_source"] = ((meta.get("runtime") or "container")
                                      + " logs --tail " + str(LOG_TAIL_LINES))
        if not meta:
            return None
        return meta

    def _pid_workload(self, pid: int) -> dict:
        now = self._clock()
        with self._lock:
            hit = self._pid_cache.get(pid)
            if hit is not None and now - hit[0] < self.ttl:
                return dict(hit[1])
        info = parse_cgroup(read_cgroup(pid, proc_root=self.proc_root))
        if not info and self.psutil_fallback:
            # No cgroup to read (Windows, or a kernel without cgroup v1/v2 paths): the
            # process itself is the workload, and psutil can still name it. An opt-in
            # cmdline turns that into something an operator can act on.
            name = self._proc_name(pid)
            if name:
                info["process"] = name
            info["runtime"] = "host"
            if env_flag(WORKLOAD_CMDLINE_ENV, False):
                cmdline = process_cmdline(pid)
                if cmdline:
                    info["cmdline"] = cmdline
        with self._lock:
            if len(self._pid_cache) >= WORKLOAD_CACHE_MAX:
                self._pid_cache.clear()
            self._pid_cache[pid] = (now, dict(info))
        return dict(info)


_default: Optional[WorkloadResolver] = None
_default_lock = threading.Lock()


def get_resolver() -> WorkloadResolver:
    """Process-wide resolver, so the caches outlive one poll."""
    global _default
    with _default_lock:
        if _default is None:
            _default = WorkloadResolver()
        return _default


def reset_for_tests() -> None:
    """Forget the shared resolver (tests toggle the env flags)."""
    global _default
    with _default_lock:
        _default = None
