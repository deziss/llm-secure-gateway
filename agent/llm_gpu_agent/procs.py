"""Process helpers: model hint from a command line, parent walk, container id.

Model hints are only a guess used for attribution. The gateway matches them against
the models configured on each server, so a wrong hint shows up as "host" attribution
rather than a wrong number.
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Callable, Optional

import psutil

_CONTAINER_RE = re.compile(r"[0-9a-f]{64}")
_GGUF_RE = re.compile(r"^(.+?)\.gguf$", re.IGNORECASE)
MAX_PARENT_DEPTH = 4  # vLLM v1 keeps VRAM in an EngineCore child; the API pid is one or two levels up

# Standalone engine recognition for GPU processes (including setproctitle rewrites such as
# VLLM::Worker_TP0, VLLM::EngineCore, VLLM::StageEngineCore). Kept here without importing
# engines.py so there is no circular dependency.
_ENGINE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("lmdeploy", ("lmdeploy", "lmdeploy.serve.openai.api_server")),
    ("xinference", ("xinference", "xinference-local", "xinference-supervisor", "xinference-worker")),
    ("localai", ("local-ai", "localai")),
    ("triton", ("tritonserver",)),
    ("vllm", ("vllm", "vllm.entrypoints", "vllm.scripts",
              "vllm.entrypoints.openai.api_server", "vllm.worker.worker",
              "vllm.worker.model_worker", "vllm.engine.async_llm_engine")),
    ("trtllm", ("trtllm-serve", "trtllm-llm-api-server", "trtllm.serve", "trtllm",
                "trtllm-build", "trtllm-server")),
    ("sglang", ("sglang", "sglang.launch_server", "sglang.srt.entrypoints.http_server",
                "sglang_router", "sglang.srt.server")),
    ("tgi", ("text-generation-launcher", "text-generation-inference", "text-generation-router",
             "tgi", "tgi-launcher", "tgi-launcher.rs")),
    ("ollama", ("ollama", "ollama runner", "ollama_llama_server")),
    ("llamacpp", ("llama-server", "llama-serve", "llama-cli", "llama-completion",
                  "llama-bench", "llama-quantize", "llama-server-bin", "mtmd-server")),
    ("ray", ("ray", "raylet", "ray-agent", "default_worker.py", "ray.util", "ray.serve",
             "ray.core.worker")),
)
_ENGINE_RAY_PAIRS = frozenset(("ray start", "serve run", "serve deploy", "serve start"))
_ENGINE_EMBEDDED_RAY: tuple[tuple[str, str], ...] = (
    ("vllm", "vllm"), ("sglang", "sglang"), ("trtllm", "trtllm"), ("tensorrtllm", "trtllm"),
    ("ollama", "ollama"), ("textgeneration", "tgi"), ("llamaserver", "llamacpp"),
)

ENRICH_TTL_SECONDS = 10.0  # how long per-process info may be reused across polls
ENRICH_CACHE_MAX = 2048  # a GPU host has a few dozen GPU pids; this only caps abuse

_ENRICH_LOCK = threading.Lock()
_ENRICH_CACHE: dict[tuple[int, float], tuple[float, dict]] = {}


def _start_ticks(pid: int, proc_root: str) -> Optional[int]:
    """starttime from /proc/<pid>/stat (clock ticks since boot), one small read.

    Unique per process instance, so it is exactly what a memo needs to notice pid reuse —
    and cheaper than psutil's create_time(), which converts to wall time and re-reads
    /proc/stat for the boot time on every call.
    """
    try:
        with open(os.path.join(proc_root, str(pid), "stat"), encoding="utf-8", errors="replace") as fh:
            text = fh.read(2048)
    except OSError:
        return None
    state_end = text.rfind(")")  # field 2 (comm) may contain spaces and parentheses
    fields = text[state_end + 1:].split() if state_end >= 0 else []
    try:
        return int(fields[19])  # field 22 of /proc/<pid>/stat
    except (IndexError, ValueError):
        return None


def _proc_instance_key(pid: int, lookup: Callable, proc_root: str) -> Optional[tuple]:
    """Identity of this pid's current process instance, or None if unknowable."""
    ticks = _start_ticks(pid, proc_root)
    if ticks is not None:
        return "ticks", ticks
    try:
        return "ctime", float(lookup(pid).create_time())
    except (psutil.Error, OSError, TypeError, ValueError, AttributeError):
        return None


def clear_enrich_cache() -> None:
    """Drop the memo. Mainly for tests and for a collector rebuild."""
    with _ENRICH_LOCK:
        _ENRICH_CACHE.clear()


def _tail(model: str) -> Optional[str]:
    if model.startswith("/") or model.endswith(".gguf"):
        base = os.path.basename(model)
        if base.startswith("sha256-"):  # ollama blob path: not a model name
            return None
        return base[: -len(".gguf")] if base.endswith(".gguf") else base
    return model or None


def _is_python_module_launch(argv: list[str]) -> bool:
    """True for `python[3.x] [opts] -m <module> ...`, where -m names a module, not a model."""
    return bool(argv) and os.path.basename(argv[0]).startswith("python") and "-m" in argv


def model_hint(argv: list[str]) -> Optional[str]:
    """Best model name for a command line, or None.

    Priority: --served-model-name (vLLM, what clients call), --alias (llama.cpp),
    --model / -m, then `vllm serve <model>`.
    """
    if not argv:
        return None

    def value_of(*flags: str) -> Optional[str]:
        for i, a in enumerate(argv):
            for f in flags:
                if a == f and i + 1 < len(argv):
                    return argv[i + 1]
                if a.startswith(f + "="):
                    return a.split("=", 1)[1]
        return None

    served = value_of("--served-model-name")
    if served:
        first = served.split(",")[0].strip()
        if first:
            return first
    alias = value_of("--alias")
    if alias:
        return alias
    model = value_of("--model")
    if model:
        return _tail(model)
    # `-m` is llama.cpp's model flag, but `python -m uvicorn ...` uses it for a module name.
    if not _is_python_module_launch(argv):
        model = value_of("-m")
        if model:
            return _tail(model)
    if "serve" in argv:
        i = argv.index("serve")
        if any(os.path.basename(a) == "vllm" for a in argv[:i]) and i + 1 < len(argv):
            nxt = argv[i + 1]
            if not nxt.startswith("-"):
                return _tail(nxt)
    return None


def resolve_hint(pid: int, lookup: Callable = psutil.Process, max_depth: int = MAX_PARENT_DEPTH) -> Optional[str]:
    """Model hint for a GPU process, walking up parents when the process itself has none."""
    cur = pid
    for _ in range(max_depth):
        try:
            proc = lookup(cur)
            argv = proc.cmdline()
            ppid = proc.ppid()
        except (psutil.Error, OSError):
            return None
        hint = model_hint(argv)
        if hint:
            return hint
        if ppid <= 1 or ppid == cur:
            return None
        cur = ppid
    return None


def ancestor_pids(pid: int, lookup: Optional[Callable] = None, max_depth: int = MAX_PARENT_DEPTH) -> list[int]:
    """``[pid, parent, grandparent, ...]`` up to max_depth hops. Stops at init, cycles and errors."""
    lookup = lookup or psutil.Process
    out = [pid]
    cur = pid
    for _ in range(max_depth):
        try:
            ppid = int(lookup(cur).ppid())
        except Exception:  # NoSuchProcess / AccessDenied / hand-made fakes
            break
        if ppid <= 1 or ppid in out:
            break
        out.append(ppid)
        cur = ppid
    return out


def proc_name(pid: int, lookup: Callable = psutil.Process) -> Optional[str]:
    try:
        return lookup(pid).name()
    except (psutil.Error, OSError):
        return None


def engine_hint(name: Optional[str] = None, argv: Optional[list[str]] = None) -> Optional[str]:
    """Best-effort engine label from a process name and/or command line.

    Recognises ``VLLM::Worker_*``, ``VLLM::EngineCore``, ``VLLM::StageEngineCore``,
    ``sglang``, ``ollama``, ``ray``, ``llamacpp``, ``triton``, ``tgi``, ``trtllm``,
    ``lmdeploy``, ``xinference``, and ``localai``.
    """
    entries: list[str] = []
    if name:
        entries.append(str(name))
    for item in argv or []:
        if item:
            entries.append(str(item))
    if not entries:
        return None
    parts = [e.strip().lower() for e in entries if e and e.strip()]
    tokens: set[str] = set()
    for part in parts:
        tokens.add(part)
        if "/" in part:
            tokens.add(part.rsplit("/", 1)[-1])
        if "::" in part:
            tokens.update(p for p in part.split("::") if p)
    argv_parts = [a.strip().lower() for a in (argv or []) if a and a.strip()]
    tokens.update(f"{a} {b}" for a, b in zip(argv_parts, argv_parts[1:]))

    is_ray = bool(_ENGINE_RAY_PAIRS & tokens) or any(
        p.startswith("ray::") or p.startswith("ray://") or p.endswith(":default_worker")
        or p == "default_worker.py" or p.endswith("/default_worker.py")
        for p in parts
    )
    for kind, needles in _ENGINE_RULES:
        exact = set(needles)
        if tokens & exact:
            if kind == "ray":
                is_ray = True
                continue
            return kind
        for token in tokens:
            for needle in exact:
                if "." in needle and token.startswith(needle + "."):
                    if kind == "ray":
                        is_ray = True
                        break
                    return kind
    if is_ray:
        for token in tokens:
            flat = re.sub(r"[^0-9a-z]", "", token)
            for needle, kind in _ENGINE_EMBEDDED_RAY:
                if needle in flat:
                    return kind
        return "ray"
    for entry in entries:
        base = os.path.basename(entry.split("=", 1)[-1].strip())
        if _GGUF_RE.match(base):
            return "llamacpp"
    return None


def resolve_engine(pid: int, lookup: Callable = psutil.Process,
                   max_depth: int = MAX_PARENT_DEPTH) -> Optional[str]:
    """Engine label for a GPU process, walking up parents when the process itself has none."""
    cur = pid
    ray_seen = False
    for _ in range(max_depth):
        try:
            proc = lookup(cur)
            name = proc.name()
            argv = proc.cmdline()
            ppid = proc.ppid()
        except (psutil.Error, OSError):
            break
        hint = engine_hint(name, argv)
        if hint and hint != "ray":
            return hint
        if hint == "ray":
            ray_seen = True
        if ppid <= 1 or ppid == cur:
            break
        cur = ppid
    return "ray" if ray_seen else None


def container_id(pid: int, proc_root: str = "/proc") -> Optional[str]:
    """12-char container id from /proc/<pid>/cgroup (docker, containerd, podman, k8s)."""
    try:
        with open(os.path.join(proc_root, str(pid), "cgroup"), encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    m = _CONTAINER_RE.search(text)
    return m.group(0)[:12] if m else None


def _enrich_uncached(pid: int, lookup: Callable, proc_root: str) -> dict:
    return {
        "name": proc_name(pid, lookup),
        "model_hint": resolve_hint(pid, lookup),
        "container_id": container_id(pid, proc_root),
    }


def enrich(pid: int, lookup: Callable = psutil.Process, proc_root: str = "/proc",
           ttl: float = ENRICH_TTL_SECONDS) -> dict:
    """name, model_hint, container_id for one GPU process. Never raises.

    Name, command line and cgroup barely change over a poll interval, but computing them
    costs ~7 /proc reads per pid (and up to 4 more per parent walked). The agent polls
    every 2s, so the same reads are repeated forever; a short memo keyed on
    (pid, start time) keeps the numbers honest while collapsing that storm. Processes
    whose start time cannot be read (fakes, dead pids) simply bypass the memo.
    """
    instance = _proc_instance_key(pid, lookup, proc_root)
    if instance is None:
        return _enrich_uncached(pid, lookup, proc_root)

    key = (proc_root, pid, instance)
    now = time.monotonic()
    with _ENRICH_LOCK:
        hit = _ENRICH_CACHE.get(key)
        if hit is not None and now - hit[0] < ttl:
            return dict(hit[1])

    info = _enrich_uncached(pid, lookup, proc_root)

    with _ENRICH_LOCK:
        if len(_ENRICH_CACHE) >= ENRICH_CACHE_MAX:  # drop entries whose process is gone or stale
            for k in [k for k, (t, _) in _ENRICH_CACHE.items() if now - t >= ttl]:
                del _ENRICH_CACHE[k]
            if len(_ENRICH_CACHE) >= ENRICH_CACHE_MAX:
                _ENRICH_CACHE.clear()
        _ENRICH_CACHE[key] = (now, dict(info))
    return info


class Memo:
    """Small TTL memo with a hard size cap, for anything polled every few seconds.

    Extracted from the same idea that makes ``enrich`` cheap: key on process identity, reuse
    while fresh, and never let a long-lived cache grow without bound. Thread-safe because the
    poller, the HTTP handler and the engine refresher can all touch it.
    """

    def __init__(
        self,
        clock: Optional[Callable[[], float]] = None,
        ttl: float = 10.0,
        max_size: int = ENRICH_CACHE_MAX,
    ) -> None:
        self._clock = clock or time.monotonic
        self._ttl = float(ttl)
        self._max_size = max(1, int(max_size))
        self._lock = threading.Lock()
        self._entries: dict[Any, tuple[float, Any]] = {}  # key -> (expires_at, value)

    def get(self, key: Any) -> Any:
        """Cached value while fresh, else None. Expired entries are dropped on read."""
        now = self._clock()
        with self._lock:
            hit = self._entries.get(key)
            if hit is None:
                return None
            expires_at, value = hit
            if now >= expires_at:
                del self._entries[key]
                return None
            return value

    def put(self, key: Any, value: Any, ttl: Optional[float] = None) -> None:
        """Store a value; pass a ttl to override the default for this entry only."""
        stamp = self._clock()
        window = self._ttl if ttl is None else float(ttl)
        with self._lock:
            self._entries[key] = (stamp + window, value)  # per-entry expiry: hits and misses differ
            if len(self._entries) > self._max_size:
                self._drop_expired(stamp)
            while len(self._entries) > self._max_size:  # still full: evict what expires first
                oldest = min(self._entries.items(), key=lambda kv: kv[1][0])[0]
                del self._entries[oldest]

    def _drop_expired(self, now: float) -> None:
        for key in [k for k, (expires_at, _) in self._entries.items() if now >= expires_at]:
            del self._entries[key]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def process_identity(
    pid: int, lookup: Callable = psutil.Process, proc_root: str = "/proc"
) -> Optional[tuple]:
    """Public form of the pid-instance key used by the enrich memo.

    Callers that memoise per-process facts (engine listen ports, for example) need the same
    identity check ``enrich`` uses, or their cache would happily serve a dead pid's ports to
    the unrelated process that later reused that pid.
    """
    return _proc_instance_key(pid, lookup, proc_root)


def model_hints(argv: list[str]) -> list[str]:
    """Every model name a command line advertises, best-known first, de-duplicated.

    ``model_hint`` returns exactly one name because that is all per-process attribution can
    use. Engine discovery wants them all: ``vllm serve --served-model-name a,b,c`` serves
    three models and reporting only ``a`` would hide two of them. The existing single-value
    contract of ``model_hint`` is untouched.
    """
    if not argv:
        return []

    def values_of(*flags: str) -> list[str]:
        found: list[str] = []
        for i, entry in enumerate(argv):
            for flag in flags:
                if entry == flag and i + 1 < len(argv):
                    found.append(argv[i + 1])
                elif entry.startswith(flag + "="):
                    found.append(entry.split("=", 1)[1])
        return found

    names: list[str] = []
    for served in values_of("--served-model-name"):
        names.extend(part.strip() for part in served.split(","))
    names.extend(values_of("--alias"))
    names.extend(_tail(m) or "" for m in values_of("--model"))
    if not _is_python_module_launch(argv):  # -m names a module there, not a model
        names.extend(_tail(m) or "" for m in values_of("-m"))
    single = model_hint(argv)  # keeps `vllm serve <model>` covered by one agreed rule
    if single:
        names.append(single)

    out: list[str] = []
    for name in names:
        name = (name or "").strip()
        if name and name not in out:
            out.append(name)
    return out


# Deployment-efficiency switches we can read straight off the command line. Observability
# needs them because an absent counter means different things when the feature was never
# launched versus when the engine simply doesn't publish it.
SPEC_FLAGS = ("--speculative-config", "--speculative-model",
              "--num-speculative-tokens", "--speculative-token-map")
PREFIX_ON = "--enable-prefix-caching"
PREFIX_OFF = ("--no-enable-prefix-caching", "--disable-prefix-caching")


def deploy_flags(argv: list[str]) -> Optional[dict]:
    """Efficiency settings stated on the command line: {"enable_prefix_caching": bool,
    "speculative_decoding": True}. None when the argv states none of them."""
    if not argv:
        return None
    flags: dict = {}
    for entry in argv:
        token = entry.split("=", 1)[0]
        if token in PREFIX_OFF:  # Checked before the positive form: it is a substring.
            flags["enable_prefix_caching"] = False
        elif token == PREFIX_ON:
            flags["enable_prefix_caching"] = True
        if token in SPEC_FLAGS:
            flags["speculative_decoding"] = True
    return flags or None
