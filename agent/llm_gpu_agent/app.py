"""HTTP server + background poller.

Endpoints (Bearer GPU_AGENT_TOKEN required on everything except /healthz and /readyz):
  GET /v1/gpu    JSON snapshot (what the gateway reads) incl. the engines block
  GET /metrics   Prometheus text, llm_gpu_* names with a host label
  GET /healthz   liveness, no auth, no data
  GET /readyz    readiness, no auth: 200 while a fresh GPU sample exists, else 503

A background thread refreshes the snapshot every --interval seconds (default 2), so request
latency does not depend on NVML or rocm-smi call time.
"""
from __future__ import annotations

import argparse
import copy
import hmac
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import urlsplit

from . import __version__
from .collect import MIB, AmdCollector, NvidiaCollector
from . import containers
from . import inference
from . import portwatch
from . import workload
from .engines import VLLM, Discovery, budget_from_env, interval_from_env
from .procs import Memo, ancestor_pids, engine_hint, enrich, model_hints, process_identity
from .push import (
    DEFAULT_PUSH_BATCH_MAX,
    DEFAULT_PUSH_INTERVAL,
    DEFAULT_SPOOL_MAX_BYTES,
    _PushWorker,
)

logger = logging.getLogger("llm_gpu_agent")
TOKEN_ENV = "GPU_AGENT_TOKEN"


# argv for a GPU pid is needed only for the additive engine/model_hints fields, so it gets its
# own short memo: the enrich memo already covers name, model_hint and container id.
_ARGV_TTL_SECONDS = 10.0
_ARGV_MEMO = Memo(ttl=_ARGV_TTL_SECONDS)


def _argv_for(pid: int, lookup, proc_root: str) -> list[str]:
    """Command line of one GPU pid, memoised. Empty when unreadable (container, no perms)."""
    if lookup is None:
        return []
    key = (proc_root, pid, process_identity(pid, lookup, proc_root))
    hit = _ARGV_MEMO.get(key)
    if hit is not None:
        return hit
    argv: list[str] = []
    try:
        argv = [str(a) for a in (lookup(pid).cmdline() or [])]
    except Exception:  # AccessDenied / NoSuchProcess / hand-made fakes without cmdline()
        argv = []
    _ARGV_MEMO.put(key, argv)
    return argv


def _engine_fields(engines: list[dict]) -> dict:
    """pid -> engine kind, for the additive per-process `engine` field."""
    by_pid: dict[int, str] = {}
    for engine in engines:
        kind = engine.get("kind")
        for pid in engine.get("pids") or []:
            try:
                by_pid.setdefault(int(pid), kind)
            except (TypeError, ValueError):
                continue
    return by_pid


def attach_workload(port_access: Optional[dict],
                    resolver: Optional[workload.WorkloadResolver] = None) -> None:
    """Annotate each watched port with the workload that serves it (container/k8s/host).

    Best effort and budget-bounded inside ``WorkloadResolver``: a host without /proc
    visibility, without docker or without the CLI simply keeps ``workload`` off the
    port rows. Enabled by default; disable with ``GPU_AGENT_WORKLOAD_METADATA=0``.
    """
    if not port_access:
        return
    resolver = resolver if resolver is not None else workload.get_resolver()
    ports = []
    for row in port_access.get("ports") or []:
        try:
            ports.append(int(row.get("port")))
        except (TypeError, ValueError):
            continue
    if not ports:
        return
    try:
        found = resolver.resolve(ports)
    except Exception:  # pragma: no cover - defensive: never cost the agent its poll
        logger.debug("workload metadata unavailable", exc_info=True)
        return
    if not found:
        return
    for row in port_access.get("ports") or []:
        meta = found.get(row.get("port"))
        if meta:
            row["workload"] = meta


def collect_once(nvidia: Optional[NvidiaCollector], amd: Optional[AmdCollector], host: str,
                 lookup=None, proc_root: str = "/proc", engines=None,
                 port_watcher: Optional[portwatch.PortWatcher] = None,
                 workload_resolver: Optional[workload.WorkloadResolver] = None,
                 docker=None,
                 inference_collector=None) -> dict:
    """One snapshot. `engines` may be None (disabled), a Discovery, or a list of engine dicts.

    Engine discovery is disabled when `engines` is None so that a caller (or a test) asking for
    a snapshot never triggers process walks or probes it did not ask for; the poller in `main`
    passes the shared, cached Discovery.

    `port_watcher` samples direct-access hits on model-serving ports. When it is None the
    `port_access` key is omitted entirely (same rule: no unrequested work, no empty noise).
    `workload_resolver`, when given, annotates each watched port with its container/pod/host.
    `docker` is a containers.DockerDiscovery (or None: the block is reported as disabled).
    """
    gpus: list[dict] = []
    for c in (nvidia, amd):
        if c is not None:
            gpus.extend(c.sample())
    enrich_kw = {"proc_root": proc_root}
    if lookup is not None:
        enrich_kw["lookup"] = lookup
    engine_list, engines_error = _engine_snapshot(engines)
    port_access = port_watcher.observe(engine_list) if port_watcher is not None else None
    if port_access is not None and workload_resolver is not None:
        attach_workload(port_access, resolver=workload_resolver)
    by_pid = _engine_fields(engine_list)
    containers_block = _containers_snapshot(docker)
    container_index = containers.host_pid_index(containers_block["items"])
    cache: dict[int, dict] = {}
    for g in gpus:
        procs = []
        for p in g.pop("processes", []) or []:
            pid = p["pid"]
            if pid not in cache:
                cache[pid] = enrich(pid, **enrich_kw)
            info = cache[pid]
            argv = _argv_for(pid, lookup, proc_root)
            procs.append({
                "pid": pid,
                "name": info["name"],
                "used_mib": p.get("used_mib"),
                "model_hint": info["model_hint"],
                "container_id": info["container_id"],
                # additive: which engine owns this pid, and every model its argv advertises
                "engine": by_pid.get(pid) or (engine_hint(info["name"], argv) if engines is not None else None),
                "model_hints": model_hints(argv),
                # additive: the Docker container whose init is this pid or an ancestor, if any
                "container": _container_of(pid, container_index, lookup),
            })
        g["processes"] = procs
    doc = {
        "host": host,
        "agent_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "engines": engine_list,
        "engines_error": engines_error,
        "gpus": gpus,
        "containers": containers_block,
    }
    if port_access is not None:
        doc["port_access"] = port_access
    if inference_collector is not None:
        try:
            targets = docker.probe_targets() if isinstance(docker, containers.DockerDiscovery) else []
            doc["inference"] = (inference_collector(engine_list, host, targets) if targets
                                else inference_collector(engine_list, host))
        except Exception:  # never cost the agent its GPU sample
            logger.debug("inference snapshot failed", exc_info=True)
            doc["inference"] = []
    return doc


def _empty_containers() -> dict:
    """The `containers` block when discovery is off or has not run: enabled false, no items."""
    return {"enabled": False, "error": None, "items": []}


def _containers_snapshot(docker) -> dict:
    """The `containers` block from a DockerDiscovery; never raises."""
    if docker is None:
        return _empty_containers()
    try:
        block = docker.snapshot()
        return {"enabled": bool(block.get("enabled")), "error": block.get("error"),
                "items": list(block.get("items") or [])}
    except Exception as exc:  # a broken container source must not cost us the GPU data
        logger.warning("container snapshot failed", exc_info=True)
        return {"enabled": False, "error": type(exc).__name__, "items": []}


def _container_of(pid: int, index: dict, lookup) -> Optional[dict]:
    """{"id", "name"} of the container owning pid (directly or by ancestry), else None."""
    if not index:
        return None
    for ancestor in ancestor_pids(pid, lookup, max_depth=containers.ANCESTOR_DEPTH):
        hit = index.get(ancestor)
        if hit:
            return dict(hit)
    return None


def _empty_port_access() -> dict:
    """Neutral shape so gateway-side readers can assume `port_access` always parses."""
    return {"observed_at": None, "ports": [],
            "totals": {"ports_watched": 0, "hits_total": 0, "hits_unapproved": 0,
                       "peers": 0, "approved_configured": True, "hits_cumulative": 0},
            "trusted_ips": []}


def _engine_snapshot(engines) -> tuple[list, Optional[str]]:
    """Normalise whatever was passed as `engines` into the (list, error) the payload carries."""
    if engines is None:
        return [], None
    if isinstance(engines, Discovery):
        return engines.snapshot()
    if isinstance(engines, (list, tuple)):
        return [dict(e) for e in engines], None
    snapshot = getattr(engines, "snapshot", None)
    if callable(snapshot):
        try:
            engines_value, error = snapshot()
            return list(engines_value or []), error
        except Exception as exc:  # a broken engine source must not cost us the GPU data
            logger.warning("engine snapshot failed", exc_info=True)
            return [], type(exc).__name__
    return [], None


def _esc(v: Any) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def metrics_text(doc: dict) -> str:
    host = doc.get("host", "")
    lines: list[str] = []

    def emit(name: str, help_text: str, rows: list[tuple[dict, float]]) -> None:
        if not rows:
            return
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
        for labels, value in rows:
            lab = ",".join(f'{k}="{_esc(v)}"' for k, v in labels.items() if v is not None)
            lines.append(f"{name}{{{lab}}} {value}")

    gpus = doc.get("gpus", [])

    def base(g: dict) -> dict:
        return {"host": host, "gpu": g.get("index"), "uuid": g.get("uuid") or "",
                "name": g.get("name") or "", "vendor": g.get("vendor") or ""}

    emit("llm_gpu_utilization_ratio", "GPU utilisation 0..1",
         [(base(g), g["util_pct"] / 100.0) for g in gpus if g.get("util_pct") is not None])
    emit("llm_gpu_memory_used_bytes", "GPU memory in use",
         [(base(g), g["mem_used_mib"] * MIB) for g in gpus if g.get("mem_used_mib") is not None])
    emit("llm_gpu_memory_total_bytes", "GPU memory capacity",
         [(base(g), g["mem_total_mib"] * MIB) for g in gpus if g.get("mem_total_mib") is not None])
    emit("llm_gpu_temperature_celsius", "GPU temperature",
         [(base(g), g["temp_c"]) for g in gpus if g.get("temp_c") is not None])
    emit("llm_gpu_power_watts", "GPU power draw",
         [(base(g), g["power_w"]) for g in gpus if g.get("power_w") is not None])
    proc_rows = []
    for g in gpus:
        for p in g.get("processes") or []:
            if p.get("used_mib") is None:
                continue
            proc_rows.append(({"host": host, "gpu": g.get("index"), "pid": p.get("pid"),
                               "process": p.get("name") or "", "model": p.get("model_hint") or ""},
                              p["used_mib"] * MIB))
    emit("llm_gpu_process_memory_bytes", "GPU memory used by one process", proc_rows)

    engine_rows, model_rows = [], []
    prefix_rows, spec_rows = [], []
    for e in doc.get("engines") or []:
        labels = {"host": host, "engine": e.get("name") or "", "url": (e.get("urls") or [""])[0]}
        engine_rows.append((dict(labels), 1))
        if e.get("kind") == VLLM:
            flags = e.get("deploy_flags") or {}
            # vLLM has prefix caching on unless the command line says otherwise; speculating is opt-in.
            prefix_rows.append((dict(labels), 0 if flags.get("enable_prefix_caching") is False else 1))
            spec_rows.append((dict(labels), 1 if flags.get("speculative_decoding") else 0))
        for model in e.get("models") or []:
            per_model = dict(labels)
            per_model["model"] = model
            model_rows.append((per_model, 1))
    emit("llm_gpu_engine_info", "Inference engine detected on this host", engine_rows)
    emit("llm_gpu_engine_models", "Model served by a detected engine", model_rows)
    emit("llm_gpu_engine_prefix_caching_enabled",
         "vLLM prefix caching enabled at launch (1 on, 0 explicitly disabled)", prefix_rows)
    emit("llm_gpu_engine_speculative_decoding_enabled",
         "vLLM speculative decoding enabled at launch", spec_rows)

    port_rows, hit_rows, unapproved_rows, peer_rows = portwatch.port_metric_rows(doc)
    emit("llm_gpu_port_info", "Model-serving port watched for direct access", port_rows)
    emit("llm_gpu_port_hits", "New inbound connections observed on a model-serving port", hit_rows)
    emit("llm_gpu_port_hits_unapproved",
         "New connections from IPs outside GPU_AGENT_TRUSTED_IPS", unapproved_rows)
    emit("llm_gpu_port_peer_hits", "New connections on a model-serving port, per source IP", peer_rows)
    return "\n".join(lines) + "\n"


READY_FACTOR = 5.0  # /readyz goes 503 once the last sample is 5 poll intervals old


def _seq_seed() -> int:
    """Wall-clock milliseconds: a restarted agent starts above any seq it sent before."""
    return int(datetime.now(timezone.utc).timestamp() * 1000)


class AgentState:
    """Latest snapshot plus the bookkeeping /readyz needs.

    /healthz only proves the HTTP thread is alive; it stays 200 long after the poller has died.
    Readiness therefore tracks the age of the last *successful* GPU sample against the poll
    interval, which is what the gateway and the container HEALTHCHECK actually care about.
    """

    def __init__(self, token: str, host: str, poll_interval: float = 2.0, max_queue: int = 300,
                 seq_start: Optional[int] = None) -> None:
        self.token = token
        self.host = host
        self.poll_interval = max(0.1, float(poll_interval))
        self.samples = 0
        self._lock = threading.Lock()
        # Seed from wall-clock ms so seq keeps rising across agent restarts:
        # the gateway drops any batch whose seq is <= the last one it acked.
        self._seq = _seq_seed() if seq_start is None else int(seq_start)
        # Samples waiting for the push worker. main() passes 0 in pull-only mode: nothing would
        # ever drain them, and each one is a deep copy of the whole snapshot.
        self._queue: deque[dict] = deque(maxlen=max(0, int(max_queue)))
        self._doc: dict = {"host": host, "agent_version": __version__, "generated_at": None,
                           "engines": [], "engines_error": None, "gpus": [],
                           "containers": _empty_containers(),
                           "port_access": _empty_port_access()}
        self._last_sample: Optional[float] = None

    def set(self, doc: dict) -> None:
        ts = doc.get("generated_at") or datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._doc = doc
            self._last_sample = time.monotonic()
            self.samples += 1
            self._seq += 1
            if not self._queue.maxlen:
                return
            self._queue.append({
                "seq": self._seq,
                "ts": ts,
                "gpus": copy.deepcopy(doc.get("gpus") or []),
                "engines": copy.deepcopy(doc.get("engines") or []),
                "containers": copy.deepcopy(doc.get("containers")),
                "port_access": copy.deepcopy(doc.get("port_access")),
            })

    def drain_samples(self, max_items: int = 30) -> list[dict]:
        """Pop up to ``max_items`` queued samples in FIFO order for push delivery."""
        limit = max(1, int(max_items))
        out: list[dict] = []
        with self._lock:
            while self._queue and len(out) < limit:
                out.append(self._queue.popleft())
        return out

    def get(self) -> dict:
        with self._lock:
            return self._doc

    def readiness(self) -> tuple[bool, dict]:
        """(ok, body) for /readyz: fresh sample and at least one sample ever taken."""
        with self._lock:
            last, samples = self._last_sample, self.samples
        if last is None or samples == 0:
            return False, {"ok": False, "age_s": None, "samples": samples}
        age = max(0.0, time.monotonic() - last)
        ok = age < READY_FACTOR * self.poll_interval
        return ok, {"ok": ok, "age_s": round(age, 3), "samples": samples}


class _Poller(threading.Thread):
    def __init__(self, state: AgentState, collect, interval: float) -> None:
        super().__init__(name="gpu-poller", daemon=True)
        self.state = state
        self.collect = collect
        self.interval = interval
        self._stop_evt = threading.Event()

    def run(self) -> None:
        while not self._stop_evt.is_set():
            started = time.monotonic()
            try:
                self.state.set(self.collect())
            except Exception:
                logger.exception("gpu poll failed")
            self._stop_evt.wait(max(0.1, self.interval - (time.monotonic() - started)))

    def stop(self) -> None:
        self._stop_evt.set()


IDLE_TIMEOUT_SECONDS = 15.0  # a held-open connection may not pin its handler thread forever


class _Handler(BaseHTTPRequestHandler):
    server_version = f"llm-gpu-agent/{__version__}"
    # HTTP/1.1 + Content-Length on every response lets the gateway's pooled httpx client
    # and Prometheus reuse one connection per scrape instead of reconnecting each time.
    protocol_version = "HTTP/1.1"
    # Applies to each socket read: without it, an idle keep-alive connection keeps its
    # handler thread alive for the lifetime of the process.
    timeout = IDLE_TIMEOUT_SECONDS

    def log_message(self, fmt: str, *args: Any) -> None:  # never log request headers (they hold the token)
        logger.debug("%s %s", self.address_string(), fmt % args)

    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        supplied = self.headers.get("Authorization", "").encode()
        expected = f"Bearer {self.server.state.token}".encode()
        return hmac.compare_digest(supplied, expected)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._send(200, b'{"ok": true}', "application/json")
        if path == "/readyz":  # unauthenticated on purpose: a container HEALTHCHECK has no token
            ok, body = self.server.state.readiness()
            return self._send(200 if ok else 503, json.dumps(body).encode(), "application/json")
        if path not in ("/v1/gpu", "/v1/inference", "/metrics"):
            return self._send(404, b'{"error": "not found"}', "application/json")
        if not self._authorized():
            return self._send(401, b'{"error": "unauthorized"}', "application/json",
                              {"WWW-Authenticate": 'Bearer realm="llm-gpu-agent"'})
        doc = self.server.state.get()
        if path == "/v1/gpu":
            return self._send(200, json.dumps(doc).encode(), "application/json")
        if path == "/v1/inference":
            body = {
                "host": doc.get("host"),
                "agent_version": doc.get("agent_version"),
                "generated_at": doc.get("generated_at"),
                "snapshots": list(doc.get("inference") or []),
            }
            return self._send(200, json.dumps(body).encode(), "application/json")
        return self._send(200, metrics_text(doc).encode(), "text/plain; version=0.0.4; charset=utf-8")


def make_server(host: str, port: int, state: AgentState) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), _Handler)
    srv.daemon_threads = True
    srv.state = state  # type: ignore[attr-defined]
    return srv


def build_collectors(enable_nvidia: bool = True, enable_amd: bool = True):
    nvidia = amd = None
    if enable_nvidia:
        try:
            nvidia = NvidiaCollector()
        except Exception as e:
            logger.info("NVIDIA not available: %s", e)
    if enable_amd:
        c = AmdCollector()
        if c.available:
            amd = c
        else:
            logger.info("AMD not available (no amdsmi, no rocm-smi)")
    return nvidia, amd


def _stop_on_sigterm(srv: ThreadingHTTPServer) -> None:
    """Make SIGTERM (docker stop, systemctl stop) run the same cleanup as Ctrl-C.

    Without a handler the kernel ignores SIGTERM for pid 1, so a container is only ever killed
    after the grace period, and samples waiting to be pushed are lost.
    """
    def handler(_signum: int, _frame: Any) -> None:
        # shutdown() waits for serve_forever(), which runs on this very thread.
        threading.Thread(target=srv.shutdown, name="shutdown", daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, handler)
    except ValueError:  # not the main thread (embedded or under test)
        logger.debug("SIGTERM handler not installed outside the main thread")


def _split_ports(value: Optional[str]) -> list[str]:
    """Split a CLI/env list value; keeps strings so callers decide how to parse them."""
    return (value or "").replace(",", " ").split()


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="llm-gpu-agent", description=__doc__.splitlines()[0])
    p.add_argument("--host", default=os.getenv("GPU_AGENT_BIND", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.getenv("GPU_AGENT_PORT", "9835")))
    p.add_argument("--interval", type=float, default=2.0, help="seconds between GPU polls")
    p.add_argument("--host-label", default=os.getenv("GPU_AGENT_HOST_LABEL") or socket.gethostname())
    p.add_argument("--no-nvidia", action="store_true")
    p.add_argument("--no-amd", action="store_true")
    p.add_argument("--watch-ports", default=os.getenv("GPU_AGENT_WATCH_PORTS"),
                   help="enable the direct-access watcher on these ports (in addition to the "
                        "ports of detected engines); pass an empty value for engine ports only")
    p.add_argument("--trusted-ips", default=os.getenv("GPU_AGENT_TRUSTED_IPS"),
                   help="source IPs/CIDRs allowed to reach model ports (gateway, nginx, sidecar)")
    p.add_argument("--push-url", default=os.getenv("GPU_AGENT_PUSH_URL"),
                   help="gateway push ingest URL (enables push mode alongside --push-token)")
    p.add_argument("--push-token", default=os.getenv("GPU_AGENT_PUSH_TOKEN"),
                   help="Bearer token for gateway push ingest")
    p.add_argument("--push-interval", type=float,
                   default=float(os.getenv("GPU_AGENT_PUSH_INTERVAL", str(DEFAULT_PUSH_INTERVAL))),
                   help="seconds between push batches")
    p.add_argument("--push-batch-max", type=int,
                   default=int(os.getenv("GPU_AGENT_PUSH_BATCH_MAX", str(DEFAULT_PUSH_BATCH_MAX))),
                   help="maximum samples per push POST")
    p.add_argument("--spool-dir", default=os.getenv("GPU_AGENT_SPOOL_DIR"),
                   help="on-disk spool directory used when push destination is unreachable")
    p.add_argument("--spool-max-bytes", type=int,
                   default=int(os.getenv("GPU_AGENT_SPOOL_MAX_BYTES", str(DEFAULT_SPOOL_MAX_BYTES))),
                   help="maximum total bytes retained in the push spool directory")
    args = p.parse_args(argv)

    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    token = os.getenv(TOKEN_ENV, "")
    if not token:
        print(f"{TOKEN_ENV} must be set; the agent refuses to run without a token", file=sys.stderr)
        return 2

    nvidia, amd = build_collectors(not args.no_nvidia, not args.no_amd)
    if nvidia is None and amd is None:
        logger.warning("no GPU backend found; serving an empty GPU list")

    engines = Discovery(interval=interval_from_env(), budget_ms=budget_from_env())
    docker = containers.DockerDiscovery()  # GPU_AGENT_DOCKER=auto|on|off, read-only, opt-in by socket
    # The watcher is opt-in but engine ports are already known, so an empty --watch-ports still
    # watches every detected model port. It samples on the poll path, never on a request path.
    watcher = None
    if args.watch_ports is not None:
        watcher = portwatch.PortWatcher(extra_ports=portwatch.ports_from_env(_split_ports(args.watch_ports)),
                                        trusted=portwatch.trusted_ips_from_env()
                                        if args.trusted_ips is None
                                        else portwatch.as_networks(_split_ports(args.trusted_ips)))
        logger.info("port watcher on: extra=%s trusted=%s",
                    watcher.extra_ports or "-",
                    [str(n) for n in watcher.trusted] or "none (all hits are unapproved)")
    push_enabled = bool(args.push_url and args.push_token)
    state = AgentState(token, args.host_label, poll_interval=args.interval,
                       max_queue=300 if push_enabled else 0)
    resolver = workload.get_resolver() if watcher is not None else None
    inf_collector = (
        inference.collector.CachedInferenceCollector().collect
        if inference.inference_metrics_enabled()
        else None
    )
    poller = _Poller(state,
                     lambda: collect_once(nvidia, amd, args.host_label, engines=engines,
                                          port_watcher=watcher, workload_resolver=resolver,
                                          docker=docker, inference_collector=inf_collector),
                     args.interval)
    try:
        poller.state.set(poller.collect())
    except Exception:  # same contract as the poller loop: a bad sample must not stop startup
        logger.exception("first gpu poll failed")
    poller.start()
    engines.start()  # keeps the engines cache warm off the poll path too
    docker.start()

    push_worker: Optional[_PushWorker] = None
    if push_enabled:
        push_worker = _PushWorker(
            state,
            args.push_url,
            args.push_token,
            args.host_label,
            interval=args.push_interval,
            batch_max=args.push_batch_max,
            spool_dir=args.spool_dir,
            spool_max_bytes=args.spool_max_bytes,
        )
        push_worker.start()
        logger.info("push mode enabled -> %s (interval=%.1fs batch_max=%d)",
                    args.push_url, args.push_interval, args.push_batch_max)
    elif args.push_url or args.push_token:
        logger.warning("push mode disabled: both GPU_AGENT_PUSH_URL and GPU_AGENT_PUSH_TOKEN must be set")

    srv = make_server(args.host, args.port, state)
    logger.info("llm-gpu-agent %s on %s:%d (host=%s)", __version__, args.host, args.port, args.host_label)
    _stop_on_sigterm(srv)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if push_worker is not None:
            push_worker.stop()
            push_worker.join(timeout=5.0)
        poller.stop()
        engines.stop()
        docker.stop()
        srv.server_close()
        if nvidia is not None:
            nvidia.close()
        if amd is not None:
            amd.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
