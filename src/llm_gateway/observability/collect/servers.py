"""Model-server scrapers: vLLM /metrics, llama.cpp /metrics (+ /slots), Ollama /api/ps.

Each scraper returns a dict of ServerStat fields. Failures become a status instead of
raising: "unreachable" (network, timeout, HTTP error, auth), "unsupported" (server type
has no metrics source, or the endpoint is not exposed). Metric values are gateway-side
reads only; nothing is sent to the server except GET requests.

Counter-based rates (vLLM generation/prompt tokens) are computed from the previous
successful scrape of the same server, so the first scrape reports None.
"""
from __future__ import annotations

import logging
import math
import re
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

from . import promtext

logger = logging.getLogger(__name__)

SUPPORTED_TYPES = {"vllm", "llamacpp", "ollama"}

# Why a metric stays blank for a given engine. A dash that cannot be explained looks like a
# broken dashboard; these notes ride to the UI so the cell can say "Ollama exposes no queue
# depth" instead of saying nothing. Keys are the row fields the Models tab renders.
NOTES = {
    "ollama": {
        "server_running": "Ollama reports no in-flight request count",
        "server_waiting": "Ollama exposes no queue depth",
        "server_tok_s": "Ollama reports no token rate; only loaded models and VRAM",
        "kv_cache_pct": "Ollama exposes no KV-cache metric",
        "itl_ms": "Inter-token latency needs server-side timing (vLLM or gateway SSE deltas)",
        "eff_prefix_hit_pct": "Ollama publishes no prefix-cache counters, so reuse can't be measured here",
        "eff_spec_accept_pct": "Ollama publishes no speculative-decoding counters",
    },
    "llamacpp": {
        "kv_cache_pct": "This llama.cpp build exposes no llamacpp:kv_cache_usage_ratio (newer builds removed it)",
        "itl_ms": "Inter-token latency needs vLLM, or gateway SSE deltas on streaming responses",
        "server_tok_s": "Instantaneous rate needs --metrics on llama-server",
        "eff_prefix_hit_pct": "llama.cpp publishes its prompt-cache hits only on /slots, not as a measurable ratio",
        "eff_spec_accept_pct": "llama.cpp exposes no speculative-decoding acceptance counters (--model-draft output is not exported)",
    },
    "vllm": {
        "itl_ms": "vLLM exposes no inter-token metric here; needs gateway SSE deltas",
    },
    # vLLM production-stack router: aggregates a subset of the engines' metrics.
    # Queue depth, KV-cache usage and inter-token latency have no samples on the
    # router itself, so those cells would otherwise stay blank with no reason.
    "vllm-router": {
        "server_waiting": "The production-stack router exposes no queue-depth samples; waiting shows only when engines report it",
        "kv_cache_pct": ("The production-stack router exposes no KV-cache utilisation series. Run the GPU agent "
                         "(3.7.2 or later) on the engines' host with Docker discovery on, and link that host "
                         "to this server"),
        "itl_ms": "Router avg_itl is a placeholder until engines push timings; needs gateway SSE deltas",
    },
}

# Prefix caching is on by default on vLLM v1; speculative decoding is opt-in.
# Both publish counters under renamed names across versions, so every lookup
# tries the current name and then the older/`_total` variant.
_PREFIX_QUERIES = ("vllm:prefix_cache_queries", "vllm:prefix_cache_queries_total",
                   "vllm:gpu_prefix_cache_queries_total", "vllm:gpu_prefix_cache_queries")
_PREFIX_HITS = ("vllm:prefix_cache_hits", "vllm:prefix_cache_hits_total",
                "vllm:gpu_prefix_cache_hits_total", "vllm:gpu_prefix_cache_hits")
_PREFIX_RATE = "vllm:gpu_prefix_cache_hit_rate"          # router gauge, 0..1
_SPEC_DRAFTS = ("vllm:spec_decode_num_drafts", "vllm:spec_decode_num_drafts_total")
_SPEC_DRAFT_TOKENS = ("vllm:spec_decode_num_draft_tokens", "vllm:spec_decode_num_draft_tokens_total")
_SPEC_ACCEPTED = ("vllm:spec_decode_num_accepted_tokens", "vllm:spec_decode_num_accepted_tokens_total")

NOTE_PREFIX_UNSUPPORTED = ("This vLLM build publishes no vllm:prefix_cache_* counters, so prefix-cache "
                           "reuse can't be measured (engine too old, or prefix caching disabled with "
                           "--no-enable-prefix-caching)")
NOTE_SPEC_OFF = ("Speculative decoding is off: the engine publishes no vllm:spec_decode_* counters. "
                 "Launch it with --speculative-config to track acceptance here")
NOTE_SPEC_NO_TRAFFIC = ("Speculative decoding is enabled but no draft has been scored yet, so there is "
                        "no acceptance ratio to show")
NOTE_PREFIX_IDLE = "Prefix caching is active but no cache lookup has been served since the engine started"
# What the agent read off the engine's own command line, which turns a guess into a fact.
NOTE_PREFIX_ON_NO_COUNTERS = ("Prefix caching is enabled at launch, but this vLLM build publishes no "
                              "hit-rate counters (version skew)")
NOTE_PREFIX_DISABLED = ("Prefix caching was disabled at launch (--no-enable-prefix-caching); "
                        "no counters expected")
NOTE_SPEC_ON_NO_COUNTERS = ("Speculative decoding is enabled at launch but the engine publishes no "
                            "acceptance counters (flag/version mismatch)")


def metric_notes(server_type: str | None, stat: dict | None = None,
                 deploy: dict | None = None) -> dict[str, str]:
    """Per-field explanations of what this engine cannot report (empty when nothing to say).

    `deploy` carries what the agent read off the engine's command line (deploy_prefix_caching,
    deploy_spec_decode). With it, a missing counter says whether the feature was never launched
    rather than leaving the reader to wonder about the engine version; without it the wording
    stays as hedged as it has to be.
    """
    _register_engine_scrapers()
    notes = dict(NOTES.get(server_type or "") or {})
    stat = stat or {}
    deploy = deploy or {}
    prefix_deployed = deploy.get("deploy_prefix_caching")
    spec_deployed = deploy.get("deploy_spec_decode")
    if server_type == "llamacpp" and stat.get("gen_tok_s") is None:
        notes["server_tok_s"] = "Start llama-server with --metrics for token rates"
    if server_type in ("vllm", "vllm-router"):
        if not stat.get("eff_prefix_counters"):
            if prefix_deployed is True:
                notes["eff_prefix_hit_pct"] = NOTE_PREFIX_ON_NO_COUNTERS
            elif prefix_deployed is False:
                notes["eff_prefix_hit_pct"] = NOTE_PREFIX_DISABLED
            else:
                notes["eff_prefix_hit_pct"] = NOTE_PREFIX_UNSUPPORTED
        elif stat.get("eff_prefix_hit_pct") is None:
            notes["eff_prefix_hit_pct"] = NOTE_PREFIX_IDLE
    if server_type in ("vllm", "vllm-router"):
        if stat.get("eff_spec_enabled"):
            if stat.get("eff_spec_accept_pct") is None:
                notes["eff_spec_accept_pct"] = NOTE_SPEC_NO_TRAFFIC
        elif spec_deployed is True:
            notes["eff_spec_accept_pct"] = NOTE_SPEC_ON_NO_COUNTERS
        else:
            notes["eff_spec_accept_pct"] = NOTE_SPEC_OFF
    if stat.get("kv_cache_pct") is not None:
        notes.pop("kv_cache_pct", None)
    return notes

# name -> (previous scrape time, generation counter, prompt counter)
_prev_counters: dict[str, tuple[float, float | None, float | None]] = {}
# (server, metric, label value) -> (previous scrape time, counter)
_prev_series: dict[tuple[str, str, str], tuple[float, float]] = {}
# efficiency series id -> {series key: previous counter value} (prefix/spec counters)
_eff_prev: dict[str, dict[str, float]] = {}


def drop_rate_state(prefix: str, keep: set[str] | None = None) -> None:
    """Forget counter baselines of scrape targets named ``prefix...`` that are not in ``keep``.

    When ``keep`` is None, drops the exact target named ``prefix`` (e.g. a backend
    whose type changed). Kubernetes pods come and go on every rollout; without this
    their baselines pile up.
    """
    if keep is None:
        _prev_counters.pop(prefix, None)
        for key in [k for k in _prev_series if k[0] == prefix]:
            _prev_series.pop(key, None)
        for key in [k for k in _eff_prev if k == prefix or k.startswith(prefix + ":")]:
            _eff_prev.pop(key, None)
        return

    def stale(name: str) -> bool:
        return name.startswith(prefix) and name not in keep

    for name in [n for n in _prev_counters if stale(n)]:
        _prev_counters.pop(name, None)
    for key in [k for k in _prev_series if stale(k[0])]:
        _prev_series.pop(key, None)
    # Efficiency/histogram state keys are "<target name>:<suffix>".
    for key in [k for k in _eff_prev
                if k.startswith(prefix) and not any(k.startswith(n + ":") for n in keep)]:
        _eff_prev.pop(key, None)


class ScrapeUnsupported(Exception):
    """The server is reachable but does not expose the data we need."""


def server_root(base_url: str) -> str:
    """Metrics and /api/ps live at the server root, not under /v1."""
    base = (base_url or "").rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base


def _headers(api_key: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _int(v: float | None) -> int | None:
    return int(v) if v is not None else None


def _rate(name: str, now: float, gen: float | None, prompt: float | None) -> tuple[float | None, float | None]:
    prev = _prev_counters.get(name)
    _prev_counters[name] = (now, gen, prompt)
    if prev is None:
        return None, None
    dt = now - prev[0]
    if dt <= 0:
        return None, None

    def rate(cur: float | None, old: float | None) -> float | None:
        if cur is None or old is None or cur < old:  # missing, or the counter reset (restart)
            return None
        return (cur - old) / dt

    return rate(gen, prev[1]), rate(prompt, prev[2])


async def _get(client: httpx.AsyncClient, url: str, api_key: str | None) -> httpx.Response:
    r = await client.get(url, headers=_headers(api_key))
    if r.status_code in (401, 403):
        raise httpx.HTTPError(f"auth rejected (HTTP {r.status_code})")
    r.raise_for_status()
    return r


def _series_rate(server: str, metric: str, label: str, now: float, value: float | None) -> float | None:
    """Per-second rate of one labelled counter series since the previous scrape."""
    key = (server, metric, label)
    prev = _prev_series.get(key)
    if value is None:
        return None
    _prev_series[key] = (now, value)
    if prev is None:
        return None
    dt = now - prev[0]
    if dt <= 0 or value < prev[1]:  # first sample, clock skew, or counter reset
        return None
    return (value - prev[1]) / dt


def _counter_delta(state_key: str, key: str, value: float | None) -> float | None:
    """Increase of a monotonic counter since the previous scrape of this series.

    ``key`` distinguishes series sharing one state entry (e.g. "pcq" vs "pch").
    None on the first scrape (no baseline yet) and on counter resets (engine
    restart), where the delta would be a lie.
    """
    if value is None or value != value:  # None or NaN
        return None
    state = _eff_prev.setdefault(state_key, {})
    prev = state.get(key)
    state[key] = value
    if prev is None or value < prev:
        return None
    return value - prev


def empty_eff() -> dict[str, Any]:
    """Efficiency fields with unknown values; always present so the UI can tell
    "engine cannot report" (notes) from "no traffic yet"."""
    return {
        "eff_prefix_hit_pct": None,       # since engine start, %
        "eff_prefix_hit_pct_win": None,   # since previous scrape, %
        "eff_prefix_queries_win": None,   # cache lookups in the window
        "eff_prefix_counters": None,      # engine publishes prefix counters at all
        "eff_spec_enabled": None,         # spec decoding counters exist (opt-in feature)
        "eff_spec_accept_pct": None,      # accepted / draft tokens since start, %
        "eff_spec_accept_pct_win": None,  # same over the scrape window, %
        "eff_spec_tokens_per_draft": None,  # mean acceptance length (1 + accepted/drafts)
        "eff_spec_drafts_win": None,      # drafting rounds in the window
    }


def _efficiency(state_key: str, queries: float | None, hits: float | None,
                hit_rate: float | None, drafts: float | None,
                draft_tokens: float | None, accepted: float | None) -> dict[str, Any]:
    """Prefix-cache and speculative-decoding efficiency from engine counters.

    Engines expose raw cumulative counters; what shows whether a deployed
    optimization is paying off is the *ratio*, and the ratio over recent
    traffic too — a cache warmed over weeks still has to earn its keep on
    current requests (``*_win`` = since the previous scrape, unprefixed =
    since engine start). Routers snapshot each engine's ratio as a gauge
    (``hit_rate``, already per engine) alongside the cumulative counters.
    """
    eff = empty_eff()
    # -- prefix caching ------------------------------------------------------
    if hit_rate is not None and queries is None and hits is None:
        # Gauge-only router snapshot: the engine's own cumulative ratio, 0..1.
        eff["eff_prefix_counters"] = True
        eff["eff_prefix_hit_pct"] = round(min(1.0, max(0.0, hit_rate)) * 100.0, 1)
    if queries is not None or hits is not None:
        eff["eff_prefix_counters"] = True
        q = queries if queries is not None else 0.0
        h = min(hits or 0.0, q) if queries is not None else (hits or 0.0)
        if q > 0:
            eff["eff_prefix_hit_pct"] = round(100.0 * min(max(h, 0.0), q) / q, 1)
        if queries is not None and hits is not None:  # need both sides to trust a ratio
            dq = _counter_delta(state_key, "pcq", queries)
            dh = _counter_delta(state_key, "pch", hits)
            if dq is not None and dh is not None and dq > 0:
                eff["eff_prefix_hit_pct_win"] = round(100.0 * min(max(dh, 0.0), dq) / dq, 1)
            if dq is not None:
                eff["eff_prefix_queries_win"] = dq
    # -- speculative decoding --------------------------------------------------
    if drafts is None and draft_tokens is None and accepted is None:
        return eff  # counters absent == feature off (opt-in); note explains it
    eff["eff_spec_enabled"] = True
    if draft_tokens and accepted is not None:
        eff["eff_spec_accept_pct"] = round(100.0 * min(accepted, draft_tokens) / draft_tokens, 1)
    if drafts and drafts > 0 and accepted is not None:
        eff["eff_spec_tokens_per_draft"] = round(1.0 + min(accepted, drafts * 8) / drafts, 2)
    d_dt = _counter_delta(state_key, "sd_dt", draft_tokens)
    d_acc = _counter_delta(state_key, "sd_acc", accepted)
    d_dft = _counter_delta(state_key, "sd_dft", drafts)
    if d_dt is not None and d_acc is not None and d_dt > 0:
        eff["eff_spec_accept_pct_win"] = round(100.0 * min(d_acc, d_dt) / d_dt, 1)
    if d_dft is not None:
        eff["eff_spec_drafts_win"] = d_dft
        if d_dft > 0 and d_acc is not None:
            eff["eff_spec_tokens_per_draft"] = round(1.0 + min(d_acc, d_dft * 8) / d_dft, 2)
    return eff


def _eff_from_samples(state_key: str, samples: list, **match: str) -> dict[str, Any]:
    """Efficiency for one series set (one engine, or one model on an engine)."""
    queries = next((promtext.total(samples, n, **match) for n in _PREFIX_QUERIES
                    if promtext.total(samples, n, **match) is not None), None)
    hits = next((promtext.total(samples, n, **match) for n in _PREFIX_HITS
                 if promtext.total(samples, n, **match) is not None), None)
    drafts = next((promtext.total(samples, n, **match) for n in _SPEC_DRAFTS
                   if promtext.total(samples, n, **match) is not None), None)
    draft_tokens = next((promtext.total(samples, n, **match) for n in _SPEC_DRAFT_TOKENS
                         if promtext.total(samples, n, **match) is not None), None)
    accepted = next((promtext.total(samples, n, **match) for n in _SPEC_ACCEPTED
                     if promtext.total(samples, n, **match) is not None), None)
    return _efficiency(state_key, queries, hits, None, drafts, draft_tokens, accepted)


def _by_label(samples: list, name: str, label: str) -> dict[str, float]:
    """Sum one metric's samples per value of `label` (samples without the label are skipped)."""
    out: dict[str, float] = {}
    for smp in samples:
        if smp.name == name and label in smp.labels:
            out[smp.labels[label]] = out.get(smp.labels[label], 0.0) + smp.value
    return out


def _kv_pct(samples: list, **match: str) -> float | None:
    """vLLM KV-cache usage in percent. The gauge has one 0..1 series per engine core, so
    data-parallel deployments are averaged; a sum would pass 100%."""
    for name in ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"):
        vals = [s.value for s in promtext.select(samples, name, **match) if math.isfinite(s.value)]
        if vals:
            return 100.0 * sum(vals) / len(vals)
    return None


def _by_label_names(samples: list, names: tuple[str, ...], label: str) -> dict[str, float]:
    """_by_label for renamed metric families: first name with any sample wins."""
    for name in names:
        found = _by_label(samples, name, label)
        if found:
            return found
    return {}


def _sum_all(by_url: dict[str, float]) -> float | None:
    return sum(by_url.values()) if by_url else None


def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def match_engine_model(engine_url: str, models: list[str]) -> str | None:
    """Best-effort engine -> model mapping for a vLLM router.

    The production-stack router labels per-engine metrics with the engine URL only. Engine
    hostnames are usually named after the model ("llama31.internal" serves "llama-3.1-8b"),
    so match the first hostname label against model names with punctuation removed. Returns
    None when nothing or more than one model matches equally well.
    """
    host = urlparse(engine_url).hostname or engine_url
    key = _alnum(host.split(".")[0])
    if not key:
        return None
    scored: list[tuple[int, str]] = []
    for m in models:
        norm = _alnum(m)
        if norm and (norm.startswith(key) or key.startswith(norm)):
            common = len(next((norm[:i] for i in range(min(len(norm), len(key)), 0, -1)
                               if norm[:i] == key[:i]), ""))
            scored.append((common, m))
    if not scored:
        return None
    scored.sort(reverse=True)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


def _is_router(samples: list) -> bool:
    names = {smp.name for smp in samples}
    return "vllm:healthy_pods_total" in names or "vllm:num_incoming_requests_total" in names


def _scrape_router(target: dict, samples: list, now: float) -> dict[str, Any]:
    """vLLM production-stack router: per-engine series labelled server=<engine url>,
    plus per-model incoming request counters labelled model=<name>."""
    name = target["name"]
    models = list(target.get("models") or [])
    running = _by_label(samples, "vllm:num_requests_running", "server")
    waiting = _by_label(samples, "vllm:num_requests_waiting", "server")
    prefill = _by_label(samples, "vllm:num_prefill_requests", "server")
    decoding = _by_label(samples, "vllm:num_decoding_requests", "server")
    qps = _by_label(samples, "vllm:current_qps", "server")
    itl = _by_label(samples, "vllm:avg_itl", "server")
    healthy = _by_label(samples, "vllm:healthy_pods_total", "server")
    out_tok = _by_label_names(
        samples, ("vllm:output_tokens_total", "vllm:generation_tokens_total"), "server"
    )
    in_tok = _by_label_names(
        samples, ("vllm:input_tokens_total", "vllm:prompt_tokens_total"), "server"
    )
    kv_by_srv = _by_label_names(
        samples, ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"), "server"
    )
    incoming = _by_label(samples, "vllm:num_incoming_requests_total", "model")
    # Efficiency counters arrive per engine (server=<url>); the router also
    # mirrors each engine's cumulative prefix hit ratio as a gauge.
    pcq = _by_label_names(samples, _PREFIX_QUERIES, "server")
    pch = _by_label_names(samples, _PREFIX_HITS, "server")
    pcr = _by_label(samples, _PREFIX_RATE, "server")
    sd_drafts = _by_label_names(samples, _SPEC_DRAFTS, "server")
    sd_draft_tok = _by_label_names(samples, _SPEC_DRAFT_TOKENS, "server")
    sd_accepted = _by_label_names(samples, _SPEC_ACCEPTED, "server")

    def _nonneg(v: float | None) -> float | None:
        return v if v is not None and v >= 0 else None  # the router reports -1 for "no data"

    engines = []
    for url in sorted(set(running) | set(out_tok) | set(healthy) | set(kv_by_srv) | set(pcq) | set(pcr)):
        kv_raw = _nonneg(kv_by_srv.get(url))
        engines.append({
            "url": url,
            "model": match_engine_model(url, models),
            "healthy": bool(healthy.get(url)) if url in healthy else None,
            "running": _int(running.get(url)),
            "waiting": _int(waiting.get(url)),
            "prefill": _int(prefill.get(url)),
            "decoding": _int(decoding.get(url)),
            "qps": _nonneg(qps.get(url)),
            "itl_ms": _nonneg(itl.get(url)) * 1000.0 if _nonneg(itl.get(url)) is not None else None,
            "kv_cache_pct": round(kv_raw * 100.0, 1) if kv_raw is not None else None,
            "out_tok_s": _series_rate(name, "out", url, now, out_tok.get(url)),
            "in_tok_s": _series_rate(name, "in", url, now, in_tok.get(url)),
            **_efficiency(f"{name}:e:{url}", pcq.get(url), pch.get(url), pcr.get(url),
                          sd_drafts.get(url), sd_draft_tok.get(url), sd_accepted.get(url)),
        })

    # One engine and one model left over after name matching: they belong together.
    unmatched_engines = [e for e in engines if e["model"] is None]
    unmatched_models = [m for m in models if m not in {e["model"] for e in engines}]
    if len(unmatched_engines) == 1 and len(unmatched_models) == 1:
        unmatched_engines[0]["model"] = unmatched_models[0]

    model_stats: dict[str, dict[str, Any]] = {}
    for m in models:
        mine = [e for e in engines if e["model"] == m]
        rps = _series_rate(name, "incoming", m, now, incoming.get(m))

        def _sum(field: str) -> float | None:
            vals = [e[field] for e in mine if e[field] is not None]
            return sum(vals) if vals else None

        itls = [e["itl_ms"] for e in mine if e["itl_ms"] is not None]
        kvs = [e["kv_cache_pct"] for e in mine if e["kv_cache_pct"] is not None]
        mestat = _efficiency(
            f"{name}:m:{m}",
            sum((pcq.get(e["url"]) or 0.0) for e in mine) if any(e["url"] in pcq for e in mine) else None,
            sum((pch.get(e["url"]) or 0.0) for e in mine) if any(e["url"] in pch for e in mine) else None,
            None,
            sum((sd_drafts.get(e["url"]) or 0.0) for e in mine) if any(e["url"] in sd_drafts for e in mine) else None,
            sum((sd_draft_tok.get(e["url"]) or 0.0) for e in mine) if any(e["url"] in sd_draft_tok for e in mine) else None,
            sum((sd_accepted.get(e["url"]) or 0.0) for e in mine) if any(e["url"] in sd_accepted for e in mine) else None,
        )
        if mestat["eff_prefix_hit_pct"] is None:  # gauge-only router: plain mean of engine ratios
            ratios = [e["eff_prefix_hit_pct"] for e in mine if e.get("eff_prefix_hit_pct") is not None]
            if ratios:
                mestat["eff_prefix_hit_pct"] = round(sum(ratios) / len(ratios), 1)
                mestat["eff_prefix_counters"] = True
        model_stats[m] = {
            "rps": rps,
            "running": _int(_sum("running")),
            "waiting": _int(_sum("waiting")),
            "out_tok_s": _sum("out_tok_s"),
            "itl_ms": sum(itls) / len(itls) if itls else None,
            "kv_cache_pct": round(sum(kvs) / len(kvs), 1) if kvs else None,
            "engines": len(mine),
            **mestat,
        }

    def _total(field: str) -> float | None:
        vals = [e[field] for e in engines if e[field] is not None]
        return sum(vals) if vals else None

    total_eff = _efficiency(
        f"{name}:total",
        _sum_all(pcq), _sum_all(pch), None,
        _sum_all(sd_drafts), _sum_all(sd_draft_tok), _sum_all(sd_accepted),
    )
    if total_eff["eff_prefix_hit_pct"] is None:  # gauge-only router: mean of engine ratios
        ratios = [e["eff_prefix_hit_pct"] for e in engines if e.get("eff_prefix_hit_pct") is not None]
        if ratios:
            total_eff["eff_prefix_hit_pct"] = round(sum(ratios) / len(ratios), 1)
            total_eff["eff_prefix_counters"] = True

    total_kvs = [e["kv_cache_pct"] for e in engines if e["kv_cache_pct"] is not None]
    if not total_kvs:
        unlabeled_kv = _nonneg(promtext.total(samples, "vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"))
        if unlabeled_kv is not None:
            total_kvs = [round(unlabeled_kv * 100.0, 1)]
    return {
        "kind": "vllm-router",
        "running": _int(_total("running")),
        "waiting": _int(_total("waiting")),
        "kv_cache_pct": round(sum(total_kvs) / len(total_kvs), 1) if total_kvs else None,
        "gen_tok_s": _total("out_tok_s"),
        "prompt_tok_s": _total("in_tok_s"),
        "loaded_models": [{"name": m} for m in sorted(model_stats)],
        "engines": engines,
        "model_stats": model_stats,
        **total_eff,
    }


async def scrape_vllm(client: httpx.AsyncClient, target: dict, now: float) -> dict[str, Any]:
    root = server_root(target["base_url"])
    url = (target.get("metrics_url") or "").strip() or f"{root}/metrics"
    samples = promtext.parse((await _get(client, url, target.get("api_key"))).text)
    if not any(s.name.startswith("vllm:") for s in samples):
        raise ScrapeUnsupported("no vllm:* metrics at /metrics")
    return parse_vllm_samples(target, samples, now)


def parse_vllm_samples(target: dict, samples: list, now: float) -> dict[str, Any]:
    """vLLM engine or production-stack router stats from already-parsed samples.

    Shared with engines that embed vLLM (Ray Serve LLM, KServe, NIM) once their series
    are renamed back to ``vllm:*``.
    """
    if _is_router(samples):
        return _scrape_router(target, samples, now)
    gen = promtext.total(samples, "vllm:generation_tokens_total")
    prompt = promtext.total(samples, "vllm:prompt_tokens_total")
    gen_s, prompt_s = _rate(target["name"], now, gen, prompt)

    # A vLLM engine labels its series with model_name; one server can serve several names.
    model_stats: dict[str, dict[str, Any]] = {}
    gen_by = _by_label(samples, "vllm:generation_tokens_total", "model_name")
    req_by = _by_label(samples, "vllm:request_success_total", "model_name")
    run_by = _by_label(samples, "vllm:num_requests_running", "model_name")
    wait_by = _by_label(samples, "vllm:num_requests_waiting", "model_name")
    for m in sorted(set(run_by) | set(gen_by)):
        estats = _eff_from_samples(f'{target["name"]}:m:{m}', samples, model_name=m)
        model_stats[m] = {
            "rps": _series_rate(target["name"], "success", m, now, req_by.get(m)),
            "running": _int(run_by.get(m)),
            "waiting": _int(wait_by.get(m)),
            "out_tok_s": _series_rate(target["name"], "gen", m, now, gen_by.get(m)),
            "itl_ms": None,
            "kv_cache_pct": _kv_pct(samples, model_name=m),
            "engines": 1,
            **estats,
        }
    return {
        "kind": "vllm",
        "running": _int(promtext.total(samples, "vllm:num_requests_running")),
        "waiting": _int(promtext.total(samples, "vllm:num_requests_waiting")),
        "kv_cache_pct": _kv_pct(samples),
        "gen_tok_s": gen_s,
        "prompt_tok_s": prompt_s,
        "loaded_models": [{"name": m} for m in sorted(model_stats)],
        "engines": [],
        "model_stats": model_stats,
        **_eff_from_samples(f'{target["name"]}:total', samples),
    }


async def scrape_llamacpp(client: httpx.AsyncClient, target: dict, now: float) -> dict[str, Any]:
    root = server_root(target["base_url"])
    key = target.get("api_key")
    try:
        samples = promtext.parse((await _get(client, f"{root}/metrics", key)).text)
        if any(s.name.startswith("llamacpp:") for s in samples):
            ratio = promtext.total(samples, "llamacpp:kv_cache_usage_ratio")
            return {
                "running": _int(promtext.total(samples, "llamacpp:requests_processing")),
                "waiting": _int(promtext.total(samples, "llamacpp:requests_deferred")),
                "kv_cache_pct": round(ratio * 100.0, 1) if ratio is not None and 0 <= ratio <= 1 else None,
                "gen_tok_s": promtext.total(samples, "llamacpp:predicted_tokens_seconds"),
                "prompt_tok_s": None,
                "loaded_models": [],
            }
    except httpx.HTTPStatusError:
        pass  # /metrics not enabled on this build: fall through to /slots
    try:
        slots = (await _get(client, f"{root}/slots", key)).json()
    except httpx.HTTPStatusError as e:
        raise ScrapeUnsupported("start llama-server with --metrics or --slots") from e
    if not isinstance(slots, list):
        raise ScrapeUnsupported("unexpected /slots payload")
    busy = sum(1 for s in slots if isinstance(s, dict) and s.get("is_processing"))
    return {"running": busy, "waiting": None, "kv_cache_pct": None, "gen_tok_s": None,
            "prompt_tok_s": None, "loaded_models": []}


async def scrape_ollama(client: httpx.AsyncClient, target: dict, now: float) -> dict[str, Any]:
    root = server_root(target["base_url"])
    data = (await _get(client, f"{root}/api/ps", target.get("api_key"))).json()
    loaded = [
        {
            "name": m.get("name") or m.get("model"),
            "size_bytes": _int(m.get("size")),
            "vram_bytes": _int(m.get("size_vram")),
        }
        for m in (data.get("models") or []) if isinstance(m, dict)
    ]
    # Ollama has no queue or token-rate metric; those stay gateway-side only.
    return {"running": None, "waiting": None, "kv_cache_pct": None, "gen_tok_s": None,
            "prompt_tok_s": None, "loaded_models": loaded}


_SCRAPERS: dict[str, Callable[[httpx.AsyncClient, dict, float], Awaitable[dict[str, Any]]]] = {
    "vllm": scrape_vllm,
    "llamacpp": scrape_llamacpp,
    "ollama": scrape_ollama,
}


_engines_registered = False


def _register_engine_scrapers() -> None:
    """Add the engines.py scrapers on first use.

    Not at import time: engines.py imports helpers from this module, so registering during
    this module's import would make the import order of the two modules matter.
    """
    global _engines_registered
    if _engines_registered:
        return
    from . import engines as _engines
    _SCRAPERS.update(_engines.SCRAPERS)
    for kind, notes in _engines.NOTES.items():
        NOTES.setdefault(kind, notes)
    SUPPORTED_TYPES.update(_engines.SCRAPERS)
    _engines_registered = True


def base_stat(target: dict) -> dict[str, Any]:
    return {
        "name": target["name"],
        "server_type": target.get("server_type"),
        "url": target.get("base_url"),
        "status": "unreachable",
        "fetched_at": None,
        "error": None,
        "running": None,
        "waiting": None,
        "kv_cache_pct": None,
        "gen_tok_s": None,
        "prompt_tok_s": None,
        "loaded_models": [],
        "kind": target.get("server_type"),
        "models": list(target.get("models") or []),
        "engines": [],
        "model_stats": {},
        "gpu_host": target.get("gpu_host"),
        "gpu_indices": target.get("gpu_indices"),
        "metric_notes": {},
        **empty_eff(),
    }


async def _probe_openai_models(client: httpx.AsyncClient, target: dict) -> list[dict[str, str]]:
    """Best-effort GET /v1/models when a server's metrics omit per-model series."""
    base = (target.get("base_url") or "").strip()
    if not base:
        return []
    url = f"{server_root(base)}/v1/models"
    try:
        r = await client.get(url, headers=_headers(target.get("api_key")))
        if r.status_code != 200:
            return []
        body = r.json()
    except (httpx.HTTPError, ValueError):
        return []
    rows = body.get("data") if isinstance(body, dict) else body
    if not isinstance(rows, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in rows:
        ident = item.get("id") if isinstance(item, dict) else item
        name = str(ident).strip() if ident is not None else ""
        if name and name not in seen:
            seen.add(name)
            out.append({"name": name})
    return out


async def scrape_server(client: httpx.AsyncClient, target: dict, now: float | None = None) -> dict[str, Any]:
    """One scrape. Never raises for network or protocol problems; see module docstring."""
    now = time.time() if now is None else now
    _register_engine_scrapers()
    stat = base_stat(target)
    scraper = _SCRAPERS.get(target.get("server_type") or "")
    if scraper is None:
        stat["status"] = "unsupported"
        stat["error"] = f"no metrics source for server type {target.get('server_type')!r}"
        return stat
    try:
        stat.update(await scraper(client, target, now))
        if not stat.get("loaded_models") and stat.get("model_stats"):
            stat["loaded_models"] = [{"name": m} for m in sorted(stat["model_stats"])]
        if not stat.get("loaded_models") and target.get("server_type") != "ollama":
            probed = await _probe_openai_models(client, target)
            if probed:
                stat["loaded_models"] = probed
        stat["status"] = "ok"
        stat["metric_notes"] = metric_notes(stat.get("kind") or target.get("server_type"), stat)
    except ScrapeUnsupported as e:
        stat["status"] = "unsupported"
        stat["error"] = str(e)
    except httpx.TimeoutException:
        stat["error"] = "timeout"
    except httpx.HTTPStatusError as e:
        code = e.response.status_code
        if code in (404, 405, 501):
            # It answered: the server is up, it just publishes no metrics at this URL.
            stat["status"] = "unsupported"
            stat["error"] = f"no metrics endpoint (HTTP {code}); set the server's metrics URL"
        else:
            stat["error"] = f"HTTP {code}"
    except httpx.HTTPError as e:
        stat["error"] = str(e)[:200] or type(e).__name__
    except (ValueError, TypeError, AttributeError) as e:
        stat["status"] = "unsupported"
        stat["error"] = f"unexpected response: {type(e).__name__}"
    return stat
