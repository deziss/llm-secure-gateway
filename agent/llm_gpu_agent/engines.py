"""Inference engine discovery: which engines run on this host and which models they serve.

The per-process ``model_hint`` in :mod:`procs` only works when a command line names the model.
Ollama runners, Ray actors, ``default_worker.py``, TGI's launcher and most containerised
servers have opaque command lines, so their GPU memory cannot be attributed to a model. This
module finds those engines from the other side: classify the process, read the ports it is
listening on, and ask the engine for its own model list (``GET /v1/models``, or ``GET
/api/tags`` for Ollama). Command-line names stay the fallback.

Four rules hold this together:

*loopback only.* Probes always go to ``http://127.0.0.1:<port>`` for a port some local process
is actually listening on. No address comes from a config file or a scan range.
*bounded.* One refresh walks at most MAX_WALK_PIDS processes, reads listen ports for at most
MAX_PROBE_PIDS of them, issues at most MAX_PROBES_PER_REFRESH requests of
PROBE_TIMEOUT_SECONDS each, and stops at a wall-clock budget.
*never raises.* Trouble becomes an ``engines_error`` value ("timeout" or an exception class
name); the poller cannot die here.
*cached.* Hits live ENGINE_HIT_TTL_SECONDS, misses ENGINE_MISS_TTL_SECONDS, so a hung upstream
slows one refresh instead of every /v1/gpu request.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import threading
import time
import urllib.request
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

import psutil

from .procs import MAX_PARENT_DEPTH, Memo, deploy_flags, model_hints, process_identity

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- kinds ----
VLLM = "vllm"
OLLAMA = "ollama"
LLAMACPP = "llamacpp"
SGLANG = "sglang"
TGI = "tgi"
TRTLLM = "trtllm"
LMDEPLOY = "lmdeploy"
XINFERENCE = "xinference"
LOCALAI = "localai"
TRITON = "triton"
RAY = "ray"  # also how Ray Serve is reported: runtime "ray", models from the proxy's /v1/models
OPENAI_COMPATIBLE = "openai-compatible"
KINDS = (VLLM, OLLAMA, LLAMACPP, SGLANG, TGI, TRTLLM, LMDEPLOY, XINFERENCE, LOCALAI, TRITON,
         RAY, OPENAI_COMPATIBLE, "unknown")

RAY_WORKER = "default_worker.py"

# (kind, exact argv entries). First rule that hits wins, so specific engines come first.
# Matching whole argv entries (plus adjacent pairs, for "vllm serve" / "ray start") is what
# keeps a model checkpoint called "ray-1-bundle" from inventing a ray engine.
_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # LMDeploy first: `lmdeploy serve api_server` carries the bare token "api_server", which
    # the vLLM rule below would otherwise claim.
    (LMDEPLOY, ("lmdeploy", "lmdeploy serve", "lmdeploy.serve.openai.api_server")),
    (XINFERENCE, ("xinference", "xinference-local", "xinference-supervisor", "xinference-worker")),
    (LOCALAI, ("local-ai", "localai")),
    (TRITON, ("tritonserver",)),
    (VLLM, ("vllm", "vllm serve", "vllm.entrypoints", "api_server", "vllm.scripts",
            "vllm.entrypoints.openai.api_server", "vllm.worker.worker",
            "vllm.worker.model_worker", "vllm.engine.async_llm_engine")),
    (TRTLLM, ("trtllm-serve", "trtllm-llm-api-server", "trtllm.serve", "trtllm",
              "trtllm-build", "trtllm-server")),
    (SGLANG, ("sglang", "sglang.launch_server", "sglang.srt.entrypoints.http_server",
              "sglang_router", "sglang.srt.server")),
    (TGI, ("text-generation-launcher", "text-generation-inference", "text-generation-router",
           "tgi", "tgi-launcher", "tgi-launcher.rs")),
    (OLLAMA, ("ollama", "ollama serve", "ollama runner", "ollama_llama_server")),
    (LLAMACPP, ("llama-server", "llama-serve", "llama-cli", "llama-completion",
                "llama-bench", "llama-quantize", "llama-server-bin", "mtmd-server")),
    (RAY, ("ray", "ray start", "raylet", "ray-agent", RAY_WORKER, "ray.util", "ray.serve",
           "ray.core.worker")),
)

# Ray Serve CLI pairs: `serve run app:graph` / `serve deploy config.yaml` / `serve start` start Serve under Ray.
# Only the adjacent pair counts, so a bare "serve" argument does not make a process a Ray one.
_RAY_SERVE_PAIRS = frozenset(("serve run", "serve deploy", "serve start"))
# Internal Ray control/dashboard/client ports that do not serve /v1/models and should not burn probe budget.
_RAY_INTERNAL_PORTS = frozenset((6379, 8265, 10001))

# Which engines expose which Prometheus path. Ollama reports per-model memory on /api/ps,
# everything else runs the usual /metrics.
_METRICS_PATH: dict[str, Optional[str]] = {
    VLLM: "/metrics", LLAMACPP: "/metrics", SGLANG: "/metrics", TRTLLM: "/metrics",
    TGI: "/metrics", RAY: "/metrics", OPENAI_COMPATIBLE: "/metrics", OLLAMA: "/api/ps",
    LMDEPLOY: "/metrics", XINFERENCE: "/metrics", LOCALAI: "/metrics",
    TRITON: "/metrics",  # Triton's Prometheus endpoint is its own port, 8002 by default
}

# Engines whose efficiency switches we know how to read off the command line. Others would
# only ever produce None, and saying so would look like "feature off".
DEPLOY_FLAG_KINDS = (VLLM,)

# Ollama keeps its own registry; every other engine speaks the OpenAI model API.
_MODELS_PATH: dict[str, str] = {OLLAMA: "/api/tags"}
_DEFAULT_MODELS_PATH = "/v1/models"
_PARSE_PATH = {OLLAMA: "ollama"}

# Listeners worth probing even when no command line explains them, the usual case for a
# containerised engine whose port the host only sees on a proxy. None means "a known
# OpenAI-compatible server port", reported as openai-compatible. Only documented defaults.
_PORT_KINDS: dict[int, Optional[str]] = {
    11434: OLLAMA,                       # ollama
    8000: None, 8080: None,              # vLLM OpenAI server, llama.cpp server; Ray Serve HTTP proxy default
    9000: TGI, 8021: TGI,                # text-generation-inference
    30000: SGLANG,                       # sglang default port
    23333: LMDEPLOY,                     # lmdeploy api_server default port
    9997: XINFERENCE,                    # xinference default port
    8002: TRITON,                        # triton metrics default; a bare listener never becomes an engine
    5000: None,                          # trtllm-serve
    8081: None,                          # Ray Serve HTTP proxy
}

GGUF_RE = re.compile(r"^(.+?)\.gguf$", re.IGNORECASE)

# -------------------------------------------------------------- budgets ----
ENGINES_INTERVAL_SECONDS = 30.0
ENGINES_INTERVAL_ENV = "GPU_AGENT_ENGINES_INTERVAL"
ENGINES_BUDGET_MS_ENV = "GPU_AGENT_ENGINES_BUDGET_MS"
ENGINES_BUDGET_MS_DEFAULT = 1500.0
PROBE_TIMEOUT_SECONDS = 1.5
ENGINE_HIT_TTL_SECONDS = 60.0
ENGINE_MISS_TTL_SECONDS = 15.0
LISTEN_PORTS_TTL_SECONDS = 10.0
MAX_WALK_PIDS = 2048
MAX_ENGINES = 64
MAX_MODELS = 32
MAX_PIDS = 40
MAX_PORTS = 16
MAX_PROBES_PER_REFRESH = 16
MAX_PROBE_PIDS = 48
MAX_ANCESTOR_DEPTH = MAX_PARENT_DEPTH + 4  # gpu child (4 hops) + driver/worker/supervisor hops
LISTEN_STATUSES = frozenset(("LISTEN", "LISTEN6"))


def interval_from_env(default: float = ENGINES_INTERVAL_SECONDS) -> float:
    """Refresh period from ``$GPU_AGENT_ENGINES_INTERVAL``, else the default."""
    raw = os.getenv(ENGINES_INTERVAL_ENV, "")
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            logger.warning("%s is not a number: %r", ENGINES_INTERVAL_ENV, raw)
    return default


def budget_from_env(default: float = ENGINES_BUDGET_MS_DEFAULT) -> float:
    """Milliseconds one refresh may spend before it reports error "timeout"."""
    raw = os.getenv(ENGINES_BUDGET_MS_ENV, "")
    if raw:
        try:
            value = float(raw)
            if value >= 0:
                return value
        except ValueError:
            logger.warning("%s is not a number: %r", ENGINES_BUDGET_MS_ENV, raw)
    return default


# ------------------------------------------------------------ classify ----
def _spellings(entry: str) -> set[str]:
    """Every way one argv entry can name its program.

    Real command lines are paths (`/usr/local/bin/vllm`) or setproctitle rewrites
    (`VLLM::EngineCore`, `ray::VLLMHttpServer`), and the rules table spells both as bare
    names. Without this, the process that actually holds the VRAM stays unattributed.
    """
    out = {entry}
    if "/" in entry:
        out.add(entry.rsplit("/", 1)[-1])
    if "::" in entry:
        out.update(p for p in entry.split("::") if p)
    return out


def _tokens(argv: list[str]) -> set[str]:
    """argv entries lower-cased (and de-pathed), plus adjacent pairs so multi-word forms match."""
    parts = [a.strip().lower() for a in argv if a and a.strip()]
    out: set[str] = set()
    for part in parts:
        out |= _spellings(part)
    out.update(f"{a} {b}" for a, b in zip(parts, parts[1:]))
    return out


def _kind_of(tokens: set[str]) -> Optional[str]:
    """Exact token match, plus dotted-prefix match so `ray.serve.scripts` counts as `ray.serve`."""
    for kind, needles in _RULES:
        exact = set(needles)
        if tokens & exact:
            return kind
        for token in tokens:
            for needle in exact:
                if "." in needle and token.startswith(needle + "."):
                    return kind
    return None


def _uses_ray(tokens: set[str], argv: list[str]) -> bool:
    """True when this command line belongs to a Ray cluster (driver, actor, or node proc)."""
    if {"ray", "ray start", "raylet", "ray-agent", "ray.util", "ray.serve",
            "ray.core.worker"} & tokens:
        return True
    if _RAY_SERVE_PAIRS & tokens:
        return True
    for entry in argv:
        low = entry.strip().lower()
        # ray::ServeController, ray::ProxyActor, ray::HTTPProxyActor, ray::ServeReplica... are Serve actors
        if low.startswith("ray::") or low.startswith("ray://") or low.endswith(":default_worker"):
            return True
        if low == RAY_WORKER or low.endswith("/" + RAY_WORKER):
            return True
    return False


# Engine names buried inside an otherwise opaque Ray actor title, e.g.
# "ray::VLLMHttpServer.launch_server". Only consulted for processes already known to be Ray,
# so an unrelated actor cannot acquire an engine kind by accident.
_EMBEDDED: tuple[tuple[str, str], ...] = (
    ("vllm", VLLM), ("sglang", SGLANG), ("trtllm", TRTLLM), ("tensorrtllm", TRTLLM),
    ("ollama", OLLAMA), ("textgeneration", TGI), ("llamaserver", LLAMACPP),
)


def _embedded_kind(tokens: set[str]) -> Optional[str]:
    for token in tokens:
        flat = re.sub(r"[^0-9a-z]", "", token)
        for needle, kind in _EMBEDDED:
            if needle in flat:
                return kind
    return None


def _gguf(argv: Iterable[str]) -> Optional[str]:
    """Model name when the command line points straight at a .gguf file (llama.cpp)."""
    for entry in argv:
        name = entry.split("=", 1)[-1].strip()
        if not name:
            continue
        match = GGUF_RE.match(os.path.basename(name))
        if match and match.group(1):
            return match.group(1)
    return None


def classify_proc(argv: Optional[list[str]]) -> tuple[Optional[str], Optional[str]]:
    """Return ``(runtime, kind)`` for one command line.

    An engine running under Ray keeps its own kind and reports ``runtime="ray"``: the gateway
    needs to know this is vLLM serving qwen3-30b-fp8, not merely that Ray exists somewhere on
    the host. A bare Ray process with nothing recognisable inside is ``("ray", "ray")``.
    """
    argv = [a for a in (argv or []) if a]
    if not argv:
        return None, None
    tokens = _tokens(argv)
    runtime = RAY if _uses_ray(tokens, argv) else None
    kind = _kind_of(tokens)
    if kind == RAY:
        kind = None  # ray alone is a runtime; it only earns a kind when nothing more specific did
    if kind is None and runtime == RAY:
        kind = _embedded_kind(tokens)
    if kind is None and _gguf(argv):
        return runtime, LLAMACPP
    if kind is None and runtime == RAY:
        return RAY, RAY
    return runtime, kind


def classify(argv: Optional[list[str]]) -> Optional[str]:
    """Engine kind for one command line, or None when the process is not an engine."""
    return classify_proc(argv)[1]


# --------------------------------------------------------------- ports ----
ConnLookup = Callable[..., Any]


def _is_listen(conn: Any) -> bool:
    status = getattr(conn, "status", None)
    if isinstance(status, str) and status.strip():
        return status.strip().upper() in LISTEN_STATUSES
    # No usable status (very old psutil, hand-made stand-ins): in the raw tcp table an
    # empty remote address is what LISTEN means.
    return bool(getattr(conn, "laddr", None)) and not getattr(conn, "raddr", None)


def listening(pid: int, lookup: Callable[..., Any] = psutil.Process) -> list[int]:
    """TCP ports this pid is listening on, sorted and de-duplicated. Never raises.

    Deliberately not ``/proc/<pid>/net/tcp``: that file describes the process's network
    *namespace*, so on a host with containers it lists every published port in the namespace
    rather than this pid's. psutil asks the kernel which socket each entry belongs to, which
    is per-pid correct — cheap enough to afford for the few dozen candidate pids here.
    """
    conns: Any = None
    for attr in ("net_connections", "connections"):  # net_connections is the modern name
        try:
            conns = getattr(lookup(pid), attr)(kind="inet")
            break
        except Exception:  # AccessDenied (other user's pid), NoSuchProcess, platform quirks
            conns = None
    ports: set[int] = set()
    for conn in conns or []:
        if not _is_listen(conn):
            continue
        try:
            port = int(getattr(getattr(conn, "laddr", None), "port", 0) or 0)
        except (TypeError, ValueError):
            continue
        if 0 < port < 65536:
            ports.add(port)
    return sorted(ports)


# --------------------------------------------------------- model probes ---
def is_loopback(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _decode(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", "replace")
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return None
    return None


def models_from_openai(body: Any) -> list[str]:
    """``data[].id`` from a /v1/models document (a bare list is accepted too)."""
    rows = body.get("data") if isinstance(body, dict) else body
    out: list[str] = []
    for item in rows if isinstance(rows, list) else []:
        ident = item.get("id") if isinstance(item, dict) else item
        ident = str(ident).strip() if ident is not None else ""
        if ident:
            out.append(ident)
    return out


def models_from_ollama(body: Any) -> list[str]:
    """``models[].name`` from Ollama's /api/tags."""
    rows = body.get("models") if isinstance(body, dict) else body
    out: list[str] = []
    for item in rows if isinstance(rows, list) else []:
        name = (item.get("name") or item.get("model")) if isinstance(item, dict) else item
        name = str(name).strip() if name is not None else ""
        if name:
            out.append(name)
    return out


def _parser_for(kind: Optional[str]) -> Callable[[Any], list[str]]:
    return models_from_ollama if kind == OLLAMA else models_from_openai


def models_from_tgi_info(body: Any) -> list[str]:
    """``model_id`` from TGI's /info endpoint when /v1/models is unavailable."""
    if not isinstance(body, dict):
        return []
    ident = body.get("model_id")
    name = str(ident).strip() if ident is not None else ""
    return [name] if name else []


class Prober:
    """Loopback-only GET helper with a TTL cache keyed on (kind, url)."""

    def __init__(
        self,
        urlopen: Optional[Callable[[str, float], Any]] = None,
        clock: Optional[Callable[[], float]] = None,
        timeout: float = PROBE_TIMEOUT_SECONDS,
        hit_ttl: float = ENGINE_HIT_TTL_SECONDS,
        miss_ttl: float = ENGINE_MISS_TTL_SECONDS,
    ) -> None:
        self._urlopen = urlopen or _real_urlopen
        self._cache = Memo(clock=clock, ttl=hit_ttl)
        self.timeout = max(0.05, float(timeout))
        self.hit_ttl = float(hit_ttl)
        self.miss_ttl = float(miss_ttl)
        self.calls = 0

    def fetch(self, kind: Optional[str], url: str) -> tuple[list[str], bool]:
        """Return ``(models, answered)`` for one engine, from cache while fresh.

        ``answered`` is False when the port refused or timed out, which stops the next refresh
        from re-poking a dead port before its miss TTL expires.
        """
        key = (kind or OPENAI_COMPATIBLE, url)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        models: list[str] = []
        answered = False
        if is_loopback(url):  # belt and braces: this agent never dials a non-local address
            path = _MODELS_PATH.get(kind or "", _DEFAULT_MODELS_PATH)
            try:
                self.calls += 1
                body = _decode(self._urlopen(url + path, self.timeout))
                if body is not None:
                    models = [m[:200] for m in _parser_for(kind)(body)][:MAX_MODELS]
                    answered = bool(models)
            except Exception as exc:  # OSError/URLError/HTTP errors/timeouts: expected
                logger.debug("engine probe failed for %s: %s", url, exc)
            if not answered and kind == TGI:
                try:
                    self.calls += 1
                    body = _decode(self._urlopen(url + "/info", self.timeout))
                    if body is not None:
                        models = [m[:200] for m in models_from_tgi_info(body)][:MAX_MODELS]
                        answered = bool(models)
                except Exception as exc:
                    logger.debug("TGI /info probe failed for %s: %s", url, exc)
        self._cache.put(key, (models, answered),
                        ttl=self.hit_ttl if answered else self.miss_ttl)
        return models, answered


def _real_urlopen(url: str, timeout: float) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "llm-gpu-agent"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return response.read()


# ------------------------------------------------------------ discovery ---
def default_proc_iter(max_pids: int = MAX_WALK_PIDS) -> list[tuple[int, list[str], int]]:
    """``[(pid, argv, ppid)]`` for live processes, truncated at the budget. Never raises."""
    rows: list[tuple[int, list[str], int]] = []
    try:
        procs = psutil.process_iter(attrs=["cmdline", "ppid"], ad_value=None)
    except Exception as exc:  # pragma: no cover - psutil works everywhere we run
        logger.warning("process scan unavailable: %s", exc)
        return rows
    for proc in procs:
        if len(rows) >= max_pids:
            break
        try:
            info = proc.info
            pid = int(info.get("pid") or proc.pid)
        except Exception:
            continue
        argv = info.get("cmdline")
        ppid = info.get("ppid")
        rows.append((pid, list(argv) if isinstance(argv, list) else [],
                     int(ppid) if isinstance(ppid, int) else 0))
    return rows


def _clean(values: list[str], cap: int, limit: int = 200) -> list[str]:
    """De-duplicate preserving order, truncating defensively."""
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        value = str(value).strip()[:limit]
        if value and value not in seen:
            seen.add(value)
            out.append(value)
        if len(out) >= cap:
            break
    return out


def _engine_name(kind: str, ports: list[int]) -> str:
    """Stable human key such as "vllm-13313", used as the ``engine`` metric label."""
    return f"{kind}-{ports[0]}" if ports else kind


_RAY_REPLICA_PREFIX = "ray::servereplica:"
_RAY_GENERIC_NAMES = frozenset({
    "default", "router", "proxyactor", "httpproxyactor", "openaiproxy",
    "openaiproxyactor", "vllmdeployment", "llmdeployment", "deployment", "modeldeployment",
})


def _ray_serve_replica_key(argv: list[str]) -> Optional[str]:
    """Return normalized ``app:deployment`` key for ``ray::ServeReplica:<app>:<dep>``."""
    for entry in argv:
        low = entry.strip().lower()
        if low.startswith(_RAY_REPLICA_PREFIX):
            return low[len(_RAY_REPLICA_PREFIX):].strip(":") or None
    return None


def _ray_serve_replica_models(argv: list[str]) -> list[str]:
    """Extract app/deployment names from ``ray::ServeReplica:<app>:<deployment>``."""
    out: list[str] = []
    for entry in argv:
        low = entry.strip().lower()
        if not low.startswith(_RAY_REPLICA_PREFIX):
            continue
        raw = entry.strip()[len(_RAY_REPLICA_PREFIX):]
        for part in raw.split(":"):
            part = part.strip()
            if part and part.lower() not in _RAY_GENERIC_NAMES:
                out.append(part)
    return out


def _cmdline_models(argvs: list[list[str]]) -> list[str]:
    """Model names guessable from command lines, including every --served-model-name entry."""
    names: list[str] = []
    for argv in argvs:
        names.extend(model_hints(argv))
        names.extend(_ray_serve_replica_models(argv))
        stem = _gguf(argv)
        if stem:
            names.append(stem)
    return _clean(names, MAX_MODELS)


def _deploy_flags(kind: Optional[str], argvs: list[list[str]]) -> Optional[dict]:
    """Efficiency settings the group's command lines state, merged across every process in it.

    Only engines whose flags we actually know about are reported; anything else leaves the field
    None so the gateway says "unknown" rather than "not configured".
    """
    if kind not in DEPLOY_FLAG_KINDS:
        return None
    merged: dict = {}
    for argv in argvs or []:
        for key, value in (deploy_flags(argv) or {}).items():
            merged[key] = value
    return merged or None


def _entry(
    kind: str,
    pids: list[int],
    ports: list[int],
    models: list[str],
    source: Optional[str],
    runtime: Optional[str],
    deploy: Optional[dict] = None,
) -> dict:
    """One engine record in exactly the shape the gateway reads."""
    reported = kind if kind in KINDS else OPENAI_COMPATIBLE
    return {
        "kind": reported,
        "name": _engine_name(reported, ports),
        "pids": [int(pid) for pid in pids[:MAX_PIDS]],
        "ports": [int(port) for port in ports[:MAX_PORTS]],
        "urls": [f"http://127.0.0.1:{port}" for port in ports[:MAX_PORTS]],
        "models": _clean(list(models), MAX_MODELS),
        "model_source": source if (models and source in ("api", "cmdline")) else None,
        "runtime": runtime,
        "metrics_path": _METRICS_PATH.get(reported),
        "deploy_flags": deploy,
    }


class _Budget:
    """Stops a refresh from spending more probes or more milliseconds than it may."""

    def __init__(self, deadline: float, clock: Callable[[], float], probes: int) -> None:
        self._deadline = deadline
        self._clock = clock
        self._probes = probes
        self.spent = 0
        self.timed_out = False

    def expired(self) -> bool:
        return self._clock() >= self._deadline

    def can_probe(self) -> bool:
        if self.expired():
            self.timed_out = True
            return False
        return self.spent < self._probes

    def spend(self) -> None:
        self.spent += 1


class Discovery:
    """Engine snapshot served from cache; refreshes are budgeted and never raise.

    ``snapshot()`` is what the HTTP handler and the poller call. ``refresh()`` runs
    synchronously when the cache is stale, which is fine for a caller that is already
    off-request (the poller thread); ``start()`` moves even that onto its own thread.
    """

    def __init__(
        self,
        proc_iter: Optional[Callable[..., Iterable[Any]]] = None,
        lookup: Callable[..., Any] = psutil.Process,
        urlopen: Optional[Callable[[str, float], Any]] = None,
        clock: Optional[Callable[[], float]] = None,
        proc_root: str = "/proc",
        interval: float = ENGINES_INTERVAL_SECONDS,
        budget_ms: float = ENGINES_BUDGET_MS_DEFAULT,
        timeout: float = PROBE_TIMEOUT_SECONDS,
        listen_ttl: float = LISTEN_PORTS_TTL_SECONDS,
        prober: Optional[Prober] = None,
    ) -> None:
        self._proc_iter = proc_iter or default_proc_iter
        self._lookup = lookup
        self._clock = clock or time.monotonic
        self._proc_root = proc_root
        self._interval = max(1.0, float(interval))
        self._budget_ms = max(0.0, float(budget_ms))
        self._listen = Memo(clock=clock, ttl=listen_ttl)
        self._prober = prober or Prober(urlopen=urlopen, clock=clock, timeout=timeout)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._engines: list[dict] = []
        self._error: Optional[str] = None
        self._last = 0.0
        self._started = False

    # ----------------------------------------------------------- thread --
    def start(self, name: str = "engines-refresh") -> None:
        """Keep the cache warm in a daemon thread so snapshots never pay for probing."""
        with self._lock:
            if self._started:
                return
            self._started = True
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:  # a refresh must never take the thread down
                logger.exception("engine refresh loop failed")
            self._stop.wait(self._interval)

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    close = stop

    # ----------------------------------------------------------- public --
    def snapshot(self) -> tuple[list[dict], Optional[str]]:
        """``(engines, error)`` from cache, refreshed when older than the interval."""
        try:
            self.refresh()
        except Exception as exc:  # refresh() already swallows; this is the paranoia layer
            logger.warning("engine snapshot failed", exc_info=True)
            with self._lock:
                return [], type(exc).__name__
        with self._lock:
            return [dict(engine) for engine in self._engines], self._error

    def refresh(self, force: bool = False) -> bool:
        """Rebuild the cache when stale. Returns True when work was done."""
        with self._lock:
            if not force and (self._clock() - self._last) < self._interval:
                return False
        try:
            engines, error = self.discover()
        except BaseException as exc:  # the poller must survive anything this module does
            logger.warning("engine discovery failed", exc_info=True)
            engines, error = [], type(exc).__name__
        with self._lock:
            self._engines, self._error = engines, error
            self._last = self._clock()
        return True

    # ------------------------------------------------------- internals ---
    def _ports(self, pid: int) -> list[int]:
        """Listen ports for a pid, memoised on process identity so a restart re-reads."""
        key = ("ports", self._proc_root, pid,
               process_identity(pid, lookup=self._lookup, proc_root=self._proc_root))
        hit = self._listen.get(key)
        if hit is not None:
            return hit
        ports = listening(pid, lookup=self._lookup)
        self._listen.put(key, ports)
        return ports

    def discover(self) -> tuple[list[dict], Optional[str]]:
        """One full pass: classify, group into servers, read ports, probe models, format."""
        budget = _Budget(self._clock() + (self._budget_ms / 1000.0 if self._budget_ms else 1e9),
                         self._clock, MAX_PROBES_PER_REFRESH)
        try:
            rows = list(self._proc_iter(max_pids=MAX_WALK_PIDS))[:MAX_WALK_PIDS]
        except Exception as exc:
            logger.debug("engine process walk failed", exc_info=True)
            return [], type(exc).__name__

        ppids: dict[int, int] = {}
        argvs: dict[int, list[str]] = {}
        for row in rows:  # accept short tuples from any callable a test hands us
            try:
                pid = int(row[0])
            except (TypeError, ValueError, IndexError):
                continue
            argv = list(row[1]) if len(row) > 1 and isinstance(row[1], list) else []
            ppid = int(row[2]) if len(row) > 2 and isinstance(row[2], int) else 0
            ppids[pid], argvs[pid] = ppid, argv

        engines, claimed = self._resolve_groups(self._group(ppids, argvs), budget)
        for engine in self._port_fallback(claimed, budget):
            if len(engines) < MAX_ENGINES:
                engines.append(engine)
        error = "timeout" if budget.timed_out or budget.expired() else None
        return engines[:MAX_ENGINES], error

    def _resolve_groups(self, groups: dict, budget: _Budget) -> tuple[list[dict], set[int]]:
        """Read listen ports and probe models for each group. Returns engines and used ports."""
        engines: list[dict] = []
        claimed: set[int] = set()
        for root in sorted(groups)[:MAX_PROBE_PIDS]:
            group = groups[root]
            kind = self._group_kind(group)
            ports = self._collect_ports(group, budget)
            claimed.update(ports)
            engine = self._build(kind, group, ports, budget)
            if engine is not None:
                engines.append(engine)
            if len(engines) >= MAX_ENGINES or budget.expired():
                break
        return engines, claimed

    def _collect_ports(self, group: dict, budget: _Budget) -> list[int]:
        """Listen ports of the pids in one group. The root's matter most, so it is read first."""
        found: list[int] = []
        pids = [pid for pid in ([group["root"]] + list(group.get("pids") or []))]
        seen_pid: set[int] = set()
        for pid in pids:
            if pid in seen_pid or pid <= 0:
                continue
            seen_pid.add(pid)
            if budget.expired():
                budget.timed_out = True
                break
            for port in self._ports(pid):
                if port not in found:
                    found.append(port)
            if len(found) >= MAX_PORTS or len(seen_pid) >= MAX_PROBE_PIDS:
                break
        return sorted(found)[:MAX_PORTS]

    def _port_fallback(self, seen_ports: set[int], budget: _Budget) -> list[dict]:
        """Engines that only show up as a listener on a well-known port.

        Inside a container without host PID visibility the agent sees ``docker-proxy`` (or
        nothing) holding the published port, so no command line can ever be classified. A
        documented engine port is therefore worth one probe; it only becomes an engine if it
        answers with a model list, so an unrelated service on 8000 stays invisible.
        """
        engines: list[dict] = []
        for port, kind in sorted(_PORT_KINDS.items()):
            if port in seen_ports:
                continue
            group = {"root": 0, "pids": [], "argvs": [], "runtime": None}
            # require_api: a bare listener is only an engine if it names a model back to us
            engine = self._build(kind or OPENAI_COMPATIBLE, group, [port], budget,
                                 require_api=True)
            if engine is not None:
                engines.append(engine)
        return engines

    def _group(self, ppids: dict[int, int], argvs: dict[int, list[str]]) -> dict[int, dict]:
        """Collapse the pid table into one entry per engine server.

        Each engine pid walks up to MAX_ANCESTOR_DEPTH ancestors to find the server that owns
        it, so a vLLM worker under ``ray::``, a ``default_worker.py`` child, or ollama's
        runner all land in the parent's record instead of becoming a second phantom engine.
        """
        groups: dict[int, dict] = {}
        replica_roots: dict[str, int] = {}
        for pid in sorted(argvs):
            runtime, kind = classify_proc(argvs[pid])
            if kind is None and runtime is None:
                continue  # not an engine and not Ray: don't spend a listen-port read on it
            rep_key = _ray_serve_replica_key(argvs[pid])
            if rep_key:
                root = replica_roots.setdefault(rep_key, pid)
            else:
                root = self._owner(pid, ppids, argvs)
            group = groups.setdefault(root, {"root": root, "kinds": [], "pids": [],
                                             "argvs": [], "runtime": None})
            if not group["runtime"]:
                # the root's own runtime wins when it has one; this pid's is only a fallback
                group["runtime"] = classify_proc(argvs.get(root) or argvs[pid])[0] or runtime
            if kind:
                group["kinds"].append(kind)
            if pid not in group["pids"]:
                group["pids"].append(pid)
                if len(group["pids"]) > MAX_PIDS:
                    del group["pids"][MAX_PIDS:]
            group["argvs"].append(argvs[pid])
        return groups

    def _owner(self, pid: int, ppids: dict[int, int], argvs: dict[int, list[str]]) -> int:
        """The engine server that owns this pid: itself only when no ancestor is the same engine.

        A vLLM ``EngineCore`` child or an ``ollama_llama_server`` runner is the process holding
        the VRAM, but it is not the server. Left alone it would become a second engine record
        with no models; walking past a parent that names the *same* engine keeps the worker in
        its server's record, which is what lets the gateway credit the memory to a model.
        """
        _, kind = classify_proc(argvs.get(pid, []))
        seen = {pid}
        current = pid
        root = pid
        for i in range(MAX_ANCESTOR_DEPTH):
            parent = ppids.get(current, 0)
            if parent <= 0 or parent in seen or parent not in argvs:
                break
            seen.add(current)
            current = parent
            p_runtime, p_kind = classify_proc(argvs.get(parent, []))
            if kind is not None and kind != RAY and p_kind == kind:
                root = parent  # same engine, one level up: that is the server (or closer to it)
            elif p_runtime == RAY or p_kind == RAY:
                if i == 0 or kind is None:
                    root = parent  # cluster layer: group the Ray procs together
                continue
            elif kind is None and p_kind is not None and p_kind != RAY:
                return parent  # an unrelated-but-named engine above: it is the owner
            else:
                break
        return root

    @staticmethod
    def _group_kind(group: dict) -> Optional[str]:
        """Most specific kind seen in a group: a real engine beats a bare "ray"."""
        kinds = group.get("kinds") or []
        for kind in kinds:
            if kind != RAY:
                return kind
        return RAY if kinds else None

    def _build(
        self,
        kind: Optional[str],
        group: dict,
        ports: list[int],
        budget: _Budget,
        require_api: bool = False,
    ) -> Optional[dict]:
        """Build one engine record, preferring the engine's own model list over argv guesses.

        `require_api` is for entries inferred from a port alone: without a model list from the
        engine we would be guessing, and the gateway cannot attribute anything to a guess.
        """
        pids = group.get("pids") or []
        runtime = group.get("runtime")
        models: list[str] = []
        source: Optional[str] = None
        for port in ports:
            if (kind == RAY or runtime == RAY) and port in _RAY_INTERNAL_PORTS:
                continue
            url = f"http://127.0.0.1:{port}"
            if not budget.can_probe():
                break
            budget.spend()
            fetched, answered = self._prober.fetch(kind, url)
            if answered and fetched:
                models, source = fetched, "api"
                break
        if not models:
            models = _cmdline_models(group.get("argvs") or [])
            source = "cmdline" if models else None
        if kind is None or ((kind == OPENAI_COMPATIBLE or require_api) and source != "api"):
            return None  # a well-known port that answers nothing is not an engine
        if not ports and not models:
            return None  # no listener and no name: the gateway could learn nothing from it
        return _entry(kind, pids, ports, models, source, runtime,
                      _deploy_flags(kind, group.get("argvs") or []))
