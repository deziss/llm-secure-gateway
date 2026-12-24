"""Prefix-cache-aware routing (``ROUTING_STRATEGY=prefix_aware``).

Engines with automatic prefix caching (vLLM, SGLang) only skip prefill when the
request lands on the replica that already holds the prompt's KV blocks. Spread
a multi-turn conversation across replicas and every turn re-prefills the whole
history. This strategy keeps a conversation on one replica while it stays
healthy and not overloaded.

Keys (blake2b-128, chained, so key *i* covers the first *i* messages):

    h0 = H(model | salt | system | tools)
    h_i = H(h_{i-1} | message_i)

Keys are kept at checkpoints 1, 2, 4, 8, 16, 32, 64, n-2, n-1 and n. Turn *k+1*
of a conversation is turn *k*'s message list plus the reply and the next user or
tool message, so its n-2 checkpoint is exactly the full key turn *k* learned
(n-1 covers clients that send one message per turn). Image parts are hashed, and
``cache_control`` markers are dropped (they do not change the token prefix).
The tenant (owner id) always joins h0 and the session key, so tenants never
share learned affinity (a shared key would be a cross-tenant prompt/session
oracle). The ``cache_salt`` also joins when ``VLLM_CACHE_SALT`` is on.

An explicit session (``x-llm-gateway-session-id``, else ``x-llm-gateway-run-id``)
is checked before any prefix key.

Selection:
1. eligible candidates (the caller filters health, breaker, quarantine);
2. the deepest learned key whose backend is still eligible;
3. otherwise weighted rendezvous hashing on h1 (stable, ~1/n of keys move when
   a backend leaves);
4. load guard: KV >= ``PREFIX_AFFINITY_MAX_KV_PCT`` or waiting > max(2, 2 x the
   least-loaded candidate's waiting) spills to the second-ranked backend, then
   to gpu_aware scoring;
5. no candidate with prefix caching -> plain gpu_aware.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .. import rust_core
from .gpu_aware import _match_server_stat

CHECKPOINTS = (1, 2, 4, 8, 16, 32, 64)
DEFAULT_MAX_KV_PCT = 90.0
SESSION_HEADERS = ("x-llm-gateway-session-id", "x-llm-gateway-run-id")
PREFIX_ENGINES = ("vllm", "sglang")


def _h(*parts: bytes) -> bytes:
    if rust_core.RUST_CORE_AVAILABLE:
        return bytes.fromhex(rust_core.blake2b_parts(parts))
    h = hashlib.blake2b(digest_size=16)
    for p in parts:
        h.update(len(p).to_bytes(4, "big"))
        h.update(p)
    return h.digest()


def _canon(value: Any) -> Any:
    """JSON-able copy without cache_control; image payloads replaced by their hash."""
    if isinstance(value, dict):
        t = value.get("type")
        if t == "image_url":
            iu = value.get("image_url")
            url = iu.get("url") if isinstance(iu, dict) else iu
            return {"type": "image", "h": hashlib.blake2b(str(url).encode(), digest_size=16).hexdigest()}
        if t in ("image", "input_image") and ("source" in value or "image_url" in value):
            src = json.dumps(value.get("source") or value.get("image_url"), sort_keys=True, default=str)
            return {"type": "image", "h": hashlib.blake2b(src.encode(), digest_size=16).hexdigest()}
        return {k: _canon(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_canon(v) for v in value]
    return value


def _enc(value: Any) -> bytes:
    return json.dumps(_canon(value), sort_keys=True, separators=(",", ":"), default=str).encode()


def _conversation(body: dict) -> tuple[list, list]:
    """(system parts, remaining messages) from an OpenAI or Anthropic shaped body."""
    system: list = []
    if body.get("system") is not None:
        system.append(body.get("system"))
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        prompt = body.get("prompt")
        if prompt is None:
            prompt = body.get("input")
        if isinstance(prompt, list) and prompt and all(isinstance(p, dict) for p in prompt):
            msgs = prompt
        elif prompt is not None:
            msgs = [{"role": "user", "content": prompt}]
        else:
            msgs = []
    i = 0
    while i < len(msgs) and isinstance(msgs[i], dict) and msgs[i].get("role") in ("system", "developer"):
        system.append(msgs[i])
        i += 1
    return system, list(msgs[i:])


def tenant_salt(tenant: Optional[str], salt: Optional[str]) -> str:
    """Key salt that always carries the tenant (owner id), plus the cache salt if any."""
    return f"t={tenant or ''}|s={salt or ''}"


@dataclass
class AffinityRequest:
    """What the router knows that the body does not: tenant, cache salt and session id.

    ``tenant`` (the owner id) is folded into ``salt`` so that two tenants never
    share learned affinity, even with ``VLLM_CACHE_SALT`` off: a shared key
    would let one tenant probe whether another sent the same prompt or session.
    """
    salt: Optional[str] = None
    session_id: Optional[str] = None
    tenant: Optional[str] = None

    def __post_init__(self) -> None:
        if self.tenant is not None:
            self.salt = tenant_salt(self.tenant, self.salt)


@dataclass
class PrefixKeys:
    h0: str
    checkpoints: dict[int, str] = field(default_factory=dict)   # message count -> key
    session: Optional[str] = None

    @property
    def h1(self) -> str:
        return self.checkpoints.get(1, self.h0)

    def lookup_order(self) -> list[str]:
        """Session first, then prefix keys from deepest to shallowest."""
        out = [self.session] if self.session else []
        out += [self.checkpoints[c] for c in sorted(self.checkpoints, reverse=True)]
        return out

    def learn_keys(self) -> list[str]:
        return self.lookup_order()


def session_from_headers(headers: Any) -> Optional[str]:
    if headers is None:
        return None
    for name in SESSION_HEADERS:
        try:
            v = headers.get(name)
        except Exception:
            v = None
        if isinstance(v, str) and v.strip():
            return v.strip()[:128]
    return None


def build_keys(model: str, body: Optional[dict], salt: Optional[str] = None,
               session_id: Optional[str] = None, tenant: Optional[str] = None) -> PrefixKeys:
    body = body if isinstance(body, dict) else {}
    if tenant is not None:
        salt = tenant_salt(tenant, salt)
    system, msgs = _conversation(body)
    salt_b = (salt or "").encode()
    h = _h(b"p1", (model or "").encode(), salt_b, _enc(system), _enc(body.get("tools") or []))
    keys = PrefixKeys(h0=h.hex())
    n = len(msgs)
    wanted = {c for c in CHECKPOINTS if c <= n} | {n - 2, n - 1, n}
    wanted = {c for c in wanted if c > 0}
    for i, m in enumerate(msgs, start=1):
        h = _h(h, _enc(m))
        if i in wanted:
            keys.checkpoints[i] = h.hex()
    if session_id:
        keys.session = "s:" + _h(b"s1", (model or "").encode(), salt_b, session_id.encode()).hex()
    return keys


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------
def _weight(b) -> float:
    try:
        return float(max(1, int(getattr(b, "weight", 100) or 100)))
    except (TypeError, ValueError):
        return 100.0


def rendezvous_rank(backends: list, key: str) -> list:
    """Weighted rendezvous (HRW) order, best first: score = -w / ln(u)."""
    def score(b) -> float:
        name = getattr(b, "name", "")
        w = _weight(b)
        if rust_core.RUST_CORE_AVAILABLE:
            return rust_core.rendezvous_rank(key, name, w)
        d = hashlib.blake2b(f"{key}|{name}".encode(), digest_size=8).digest()
        u = (int.from_bytes(d, "big") + 1) / (2 ** 64 + 1)
        return -w / math.log(u)
    return sorted(backends, key=lambda b: (-score(b), getattr(b, "name", "")))


def _btype(b) -> str:
    bt = getattr(b, "backend_type", None)
    return str(getattr(bt, "value", bt) or "").lower()


def has_prefix_cache(backend, snapshot: dict) -> bool:
    """Known from the agent's launch flags; else inferred from prefix-hit metrics or engine type."""
    stat = _match_server_stat(backend, snapshot) or {}
    flag = stat.get("deploy_prefix_caching")
    if flag is not None:
        return bool(flag)
    if stat.get("eff_prefix_hit_pct_win") is not None or stat.get("eff_prefix_hit_pct") is not None:
        return True
    return _btype(backend) in PREFIX_ENGINES


def is_healthy(backend, snapshot: dict) -> bool:
    stat = _match_server_stat(backend, snapshot)
    return not stat or stat.get("status") in (None, "ok", "unsupported", "disabled")


def load_of(backend, model: str, snapshot: dict, inflight: int) -> tuple[Optional[float], float]:
    """(kv_cache_pct, waiting incl. gateway in-flight)."""
    stat = _match_server_stat(backend, snapshot) or {}
    mstats = (stat.get("model_stats") or {}).get(model) or {}
    kv = mstats.get("kv_cache_pct")
    if kv is None:
        kv = stat.get("kv_cache_pct")
    waiting = mstats.get("waiting")
    if waiting is None:
        waiting = stat.get("waiting")
    w = float(waiting or 0) + max(0, int(inflight or 0))
    return (None if kv is None else float(kv)), w


@dataclass
class PrefixChoice:
    backend: Any
    result: str            # learned | session | hash | spill | fallback
    reason: str            # header detail
    spilled_from: str = ""


def select_prefix_aware(
    candidates: list,
    model: str,
    keys: PrefixKeys,
    snapshot: dict,
    get_inflight: Callable[[Any], int],
    gpu_fallback: Callable[[list], Any],
    *,
    learned: Optional[tuple[str, str]] = None,
    max_kv_pct: float = DEFAULT_MAX_KV_PCT,
) -> PrefixChoice:
    if not any(has_prefix_cache(b, snapshot) for b in candidates):
        return PrefixChoice(gpu_fallback(candidates), "fallback", "no_prefix_cache")

    # Skip unhealthy backends during pod draining/crashes while preserving fallback if all report unhealthy.
    healthy = [b for b in candidates if is_healthy(b, snapshot)]
    pool = healthy if healthy else candidates

    ranked = rendezvous_rank(pool, keys.h1)
    by_name = {getattr(b, "name", ""): b for b in pool}
    target = None
    result = "hash"
    # Prefer exact serving-layer KV-cache block overlap when pushed via kv_events.
    if keys.checkpoints:
        try:
            from .kv_events import get_kv_event_store

            prefix_hashes = [keys.checkpoints[c] for c in sorted(keys.checkpoints)]
            kv_backend, kv_ratio = get_kv_event_store().best_backend_for_hashes(
                [getattr(b, "name", "") for b in candidates],
                prefix_hashes,
            )
            if kv_backend and kv_ratio > 0.0 and kv_backend in by_name:
                target = by_name[kv_backend]
                result = "kv_event"
        except Exception:
            pass
    if target is None and learned:
        lkey, lname = learned
        if lname in by_name:
            target = by_name[lname]
            result = "session" if lkey == keys.session else "learned"
    if target is None:
        target = ranked[0]

    loads = {getattr(b, "name", ""): load_of(b, model, snapshot, get_inflight(b)) for b in candidates}
    min_wait = min(w for _kv, w in loads.values())
    queue_cap = max(2.0, 2.0 * min_wait)

    def overload(b) -> Optional[str]:
        kv, w = loads[getattr(b, "name", "")]
        if kv is not None and kv >= max_kv_pct:
            return "kv"
        if w > queue_cap:
            return "queue"
        return None

    why = overload(target)
    if why is None or len(candidates) < 2:
        return PrefixChoice(target, result, result)

    others = [b for b in ranked if b is not target]
    second = others[0]
    if overload(second) is None:
        return PrefixChoice(second, "spill", f"spill_{why}", spilled_from=target.name)
    return PrefixChoice(gpu_fallback(others), "spill", f"spill_{why}_gpu_aware", spilled_from=target.name)
