# Universal Inference Intelligence Agent

The **Universal Inference Intelligence Agent** (`src/llm_gateway/inference_agent/`) is a standalone, plugin-based telemetry and KV-cache inspection subsystem. It lives in this repository for shared schemas and gateway integration, while remaining independently deployable next to inference hosts (sidecar, DaemonSet, or host process) with no database dependency.

> **Relationship to existing observability:** Host-level GPU discovery already lives in `agent/` (`llm-gpu-agent`), and gateway-side Prometheus scraping lives in [`src/llm_gateway/observability/collect/servers.py`](../src/llm_gateway/observability/collect/servers.py) and [`src/llm_gateway/observability/collect/engines.py`](../src/llm_gateway/observability/collect/engines.py). This agent formalizes engine-agnostic KV-cache telemetry, collection-level honesty, and inspection APIs across vLLM, SGLang (including HiCache), TensorRT-LLM, llama.cpp, Ollama, and custom backends. See [`OBSERVABILITY.md`](OBSERVABILITY.md) and [`ARCHITECTURE.md`](ARCHITECTURE.md) for the surrounding gateway pipeline.

---

## Architecture

```mermaid
flowchart LR
    subgraph "Inference Host / Node"
        ENG["Inference Engine\n(vLLM / SGLang / TRT-LLM / llama.cpp)"]
        GPU["GPU Runtime\n(NVML / DCGM / AMD SMI)"]
        PROC["OS / Process\n(/proc, launch flags)"]

        subgraph "Universal Inference Intelligence Agent (src/llm_gateway/inference_agent/)"
            direction TB
            P1["vLLM Plugin"]
            P2["SGLang HiCache Plugin"]
            P3["Other Engine Plugins"]
            NORM["Normalizer & Provenance Stamping\n(collection.method + confidence)"]
            RING["Bounded In-Memory Ring\n(pools, blocks, events, transfers)"]
            API["REST & /metrics Server\n(/api/v1/inference/kv-cache/*)"]
            P1 --> NORM
            P2 --> NORM
            P3 --> NORM
            NORM --> RING
            RING --> API
        end

        ENG -->|"L1: /metrics, HTTP"| P1
        ENG -->|"L1: /metrics, HiCache"| P2
        ENG -.->|"L3: opt-in hook / callback"| P1
        GPU -->|"L2: NVML / DCGM"| P3
        PROC -->|"L2: cmdline flags / cgroups"| P3
    end

    API -->|"Bearer / mTLS"| GW["LLM Secure Gateway\n(observability + alerts)"]
    GW --> UI["Admin UI / Prometheus / OTLP"]
```

### Design Principles

1. **In-repo, independently deployable:** Lives under `src/llm_gateway/inference_agent/` with a self-contained plugin interface so it can run embedded during development or as a standalone host/sidecar service in production.
2. **Read-only by default:** Collection issues non-mutating reads (HTTP `GET`, NVML/SMI queries, `/proc` inspection). Raw KV tensor inspection is disabled by default (`INFERENCE_KV_SNAPSHOT_ENABLED=false`).
3. **Zero fabricated telemetry:** If an engine does not expose a metric, the field is returned as `null` with an explicit explanation—never guessed or defaulted to `0`.
4. **Plugin isolation:** A failing or slow engine plugin degrades only its own series and never stalls other plugins or the inference engine.

---

## Collection Levels (L1 / L2 / L3)

Every metric series and inspection response declares how it was collected.

| Level | Name | Mechanism | Overhead | Typical Data |
|---|---|---|---|---|
| **L1** | Native Metrics | Engine-exposed Prometheus `/metrics` or read-only HTTP status endpoints | Minimal (scrape-only) | KV-cache usage %, prefix queries/hits, preemptions, residency histograms, HiCache token counters, queue depth |
| **L2** | Runtime & Host Correlation | NVML / DCGM / AMD SMI, OS `/proc`, container cgroups, launch-flag inspection (`--enable-prefix-caching`, `--enable-hierarchical-cache`, `--kv-cache-metrics`) | Low | GPU VRAM used/total, GPU utilization, temperature, XID/ECC, process-to-GPU mapping, launch capability flags |
| **L3** | Deep Instrumentation | Opt-in engine callback, debug hook, or KV event/snapshot bridge | Moderate–High (opt-in) | Per-block lifecycle events (alloc/hit/evict/offload/load-back), pool layout, cross-tier transfers, gated raw tensor snapshots |

### Honest Provenance Contract (`collection.method` & `confidence`)

Every telemetry envelope carries a `collection` object describing provenance and certainty:

```json
{
  "kv_cache_utilization_pct": 42.6,
  "prefix_cache": {
    "query_hit_ratio": 0.68,
    "token_reuse_ratio": 0.54
  },
  "collection": {
    "level": "L1",
    "method": "prometheus_scrape",
    "confidence": "direct",
    "source": "http://127.0.0.1:8000/metrics",
    "collected_at": "2026-12-29T11:00:00Z",
    "engine": "vllm",
    "note": null
  }
}
```

| Field | Allowed Values | Meaning |
|---|---|---|
| `collection.level` | `"L1"` \| `"L2"` \| `"L3"` | Collection tier used to produce the payload or field |
| `collection.method` | `"prometheus_scrape"`, `"http_status_api"`, `"nvml"`, `"dcgm"`, `"amdsmi"`, `"proc_cmdline"`, `"engine_hook"`, `"derived_counter_delta"`, `"unavailable"` | Concrete mechanism that produced the observation |
| `collection.confidence` | `"direct"` \| `"inferred"` | `direct`: reported verbatim by the engine or hardware driver (or exact delta of its monotonic counters). `inferred`: estimated or correlated from indirect signals (e.g., VRAM deltas, launch flags, slot heuristics). |
| `collection.note` | `string \| null` | Explains missing fields, version skew, or why a value is `inferred` (never left blank when degraded) |

Rule of thumb: **downstream alerts and autoscalers should gate destructive actions on `confidence == "direct"`** unless an operator explicitly enables inferred signals.

---

## KV-Cache Utilization vs. GPU Memory Utilization

These two percentages measure **different resources** and must never be merged or substituted for one another.

```mermaid
flowchart TB
    subgraph "GPU Physical VRAM (e.g., 80 GiB H100) — Reported by NVML / DCGM (L2)"
        direction TB
        W["Model Weights & Shards\n(e.g., 32 GiB — static)"]
        A["CUDA Kernels, Workspace & Activations\n(e.g., 6 GiB — dynamic)"]
        F["Allocator Reserved / Fragmentation\n(e.g., 4 GiB)"]
        subgraph "Pre-Allocated KV-Cache Pool (e.g., 38 GiB reserved)"
            USED["Active / Cached KV Blocks\n(e.g., 11 GiB — in use or reusable)"]
            FREE["Free KV Blocks\n(e.g., 27 GiB — available inside pool)"]
        end
    end

    GPU_M["gpu_memory_utilization_pct ≈ 90–95%\n((W + A + F + Pool Reserved) / VRAM Total)"]
    KV_M["kv_cache_utilization_pct ≈ 28.9%\n(Active KV Blocks / Total KV Pool Blocks)"]

    W --> GPU_M
    A --> GPU_M
    F --> GPU_M
    USED --> KV_M
    FREE --> KV_M
```

- **Why GPU memory looks "full" while idle:** Engines like vLLM pre-allocate up to `--gpu-memory-utilization` (commonly `0.90`) at startup. A quiet server can report **90%+ GPU memory utilization** alongside **< 5% KV-cache utilization**.
- **Operational consequence:**
  - Alerting on `gpu_memory_utilization_pct` alone causes false-positive saturation pages on healthy pre-allocated servers.
  - Alerting on `kv_cache_utilization_pct` tracks true attention-cache pressure, preemption risk, and admission headroom.
  - Both must be tracked side by side to distinguish *OOM risk from weights/workspace* vs. *KV pool exhaustion*.

---

## Prefix Query `hit_ratio` vs. `token_reuse_ratio`

Prefix-cache efficiency has **two distinct ratios** that answer different questions. Conflating them hides partial-prefix waste and skews capacity planning.

| Metric | Formula (over scrape window $\Delta$) | Question Answered |
|---|---|---|
| **`hit_ratio`** (query / block lookup hit rate) | $\dfrac{\Delta(\text{prefix\_cache\_hits})}{\Delta(\text{prefix\_cache\_queries})}$ | What fraction of cache lookups (or queried prefix units) matched an existing cached entry? |
| **`token_reuse_ratio`** (effective prompt token reuse) | $\dfrac{\Delta(\text{cached\_prompt\_tokens\_reused})}{\Delta(\text{total\_prompt\_tokens})}$ | What fraction of total incoming prompt tokens skipped prefill computation by reusing cached KV? |

### Worked Example

Suppose two requests arrive in a scrape window, each with **1,000 prompt tokens**:
- Request A shares a 900-token system prompt (cache hit on 900 tokens).
- Request B has a unique 100-token header followed by 900 shared tokens (prefix diverges early, so 0 tokens hit, or only 100 tokens match on a different block alignment).

Even if **1 of 2 queries hits** (`hit_ratio = 0.50`), total reused tokens are `900 / 2,000` (`token_reuse_ratio = 0.45`). On workloads where short queries hit frequently while long RAG prompts miss early due to injected timestamps, `hit_ratio` can exceed `0.70` while `token_reuse_ratio` sits below `0.15`—explaining why TTFT remains high despite a healthy-looking hit rate.

### Windowed vs. Cumulative Computation

- Prefer **counter deltas** ($\Delta$) between consecutive scrapes to reflect current traffic rather than lifetime history since engine boot.
- On the first scrape (or after a counter reset when `current < previous`), report `null` rather than a negative or lifetime-skewed number.
- If an engine only publishes a pre-computed gauge (e.g., `sglang:cache_hit_rate` or router `vllm:gpu_prefix_cache_hit_rate`), preserve it with `collection.method: "prometheus_scrape"` and document whether it is engine-windowed or cumulative.

---

## Real Engine Metric Mapping

Metric names drift across engine versions (for example, `:` vs. `_` separators and `_total` suffixes). Plugins probe the canonical name first, then known version aliases, and never synthesize missing series.

### vLLM

Existing gateway scraping in [`servers.py`](../src/llm_gateway/observability/collect/servers.py) already handles `_total` and `gpu_` naming drift for prefix counters.

| Normalized Field | vLLM Prometheus Metric | Type | Level / Confidence | Notes |
|---|---|---|---|---|
| `kv_cache_utilization_pct` | `vllm:kv_cache_usage_perc` (alias: `vllm:gpu_cache_usage_perc`) | Gauge (`0..1`, scaled ×100) | L1 / `direct` | Active KV block utilization inside the reserved pool (not total VRAM) |
| `prefix_cache_queries_total` | `vllm:prefix_cache_queries_total` (aliases: `vllm:prefix_cache_queries`, `vllm:gpu_prefix_cache_queries_total`) | Counter | L1 / `direct` | Prefix cache lookup queries |
| `prefix_cache_hits_total` | `vllm:prefix_cache_hits_total` (aliases: `vllm:prefix_cache_hits`, `vllm:gpu_prefix_cache_hits_total`) | Counter | L1 / `direct` | Prefix cache hits |
| `preemptions_total` | `vllm:num_preemptions_total` | Counter | L1 / `direct` | Requests preempted due to KV block pressure (recompute or swap) |
| `residency.block_lifetime_seconds` | `vllm:kv_block_lifetime_seconds` | Histogram | L1 / `direct` | Allocation-to-eviction lifetime; requires `--kv-cache-metrics` (and `--kv-cache-metrics-sample`, default `0.01`) without `--disable-log-stats` |
| `residency.block_idle_before_evict_seconds` | `vllm:kv_block_idle_before_evict_seconds` | Histogram | L1 / `direct` | Time a block sat unaccessed from last touch until eviction; requires `--kv-cache-metrics` |
| `residency.block_reuse_gap_seconds` | `vllm:kv_block_reuse_gap_seconds` | Histogram | L1 / `direct` | Interval between consecutive accesses to a reused block; requires `--kv-cache-metrics` |

> **Diagnostic tip:** High `vllm:kv_block_lifetime_seconds` paired with flat prefix hit ratios indicates stranded blocks pinned by long decode sequences. High `vllm:kv_block_idle_before_evict_seconds` indicates oversized KV capacity or loose eviction pressure.

### SGLang HiCache

SGLang **HiCache** extends RadixAttention beyond GPU VRAM (L1 cache tier) into host CPU RAM (L2 cache tier) and optional distributed storage (L3 tier) when launched with `--enable-metrics --enable-hierarchical-cache`. Note that native SGLang uses colon-separated names (`sglang:*`, as seen in [`engines.py`](../src/llm_gateway/observability/collect/engines.py)), while downstream wrappers/exporters commonly emit underscore-separated names (`sglang_*`). Plugins accept both spellings.

| Normalized Field | SGLang HiCache Metric | Type | Level / Confidence | Notes |
|---|---|---|---|---|
| `kv_cache_utilization_pct` | `sglang_token_usage` (alias: `sglang:token_usage`) | Gauge (`0..1`, scaled ×100) | L1 / `direct` | GPU KV token-pool utilization |
| `cached_tokens_total` | `sglang_cached_tokens_total` (alias: `sglang:cached_tokens_total`) | Counter | L1 / `direct` | Cumulative prompt tokens served from RadixAttention cache; feeds `token_reuse_ratio` |
| `hicache.host_used_tokens` | `sglang_hicache_host_used_tokens` (alias: `sglang:hicache_host_used_tokens`) | Gauge | L1 / `direct` | KV tokens currently resident in host CPU RAM (L2 tier) |
| `hicache.host_total_tokens` | `sglang_hicache_host_total_tokens` | Gauge | L1 / `direct` | Total capacity of the host L2 tier (used to compute L2 occupancy %) |
| `hicache.load_back_seconds` | `sglang_hicache_load_back_seconds` (variant: `sglang_load_back_duration_seconds`) | Histogram | L1 / `direct` | Host-to-device KV load-back duration; flags PCIe/interconnect bottlenecks |
| `hicache.evicted_tokens_total` | `sglang_evicted_tokens_total` | Counter | L1 / `direct` | Tokens evicted from GPU tier (companion signal when exposed) |
| `hicache.load_back_tokens_total` | `sglang_load_back_tokens_total` | Counter | L1 / `direct` | Tokens reloaded from host memory to GPU (companion signal when exposed) |

---

## KV-Cache Inspection REST API

All endpoints sit under `/api/v1/inference/kv-cache`, require bearer/API-key or mTLS authentication (gateway proxies them for browser callers to preserve strict CSP), and return responses stamped with `collection` provenance.

| Method & Path | Purpose | Typical Level |
|---|---|---|
| `GET /api/v1/inference/kv-cache` | Summary view: utilization, prefix `hit_ratio` vs. `token_reuse_ratio`, preemption rate, HiCache tier totals, and active engine provenance | L1 (+ L2) |
| `GET /api/v1/inference/kv-cache/pools` | Logical and physical KV pools (GPU HBM, host RAM / HiCache L2, external L3), block size, capacity, used vs. free counts | L1 / L2 / L3 |
| `GET /api/v1/inference/kv-cache/blocks` | Paginated block-level metadata (block ID, pool, tier, ref count, hit count, last access timestamp, tenant salt hash — no raw tokens) | L3 (or `501`/empty with note) |
| `GET /api/v1/inference/kv-cache/residency` | Histogram snapshots and quantiles (`p50`/`p90`/`p99`) for block lifetime, idle-before-evict, and reuse gap | L1 (`--kv-cache-metrics`) |
| `GET /api/v1/inference/kv-cache/events` | Recent KV lifecycle event stream (allocations, prefix hits, evictions, preemptions, tier promotions/demotions) | L3 (or derived deltas tagged `inferred`) |
| `GET /api/v1/inference/kv-cache/transfers` | Cross-tier KV transfer stats (GPU ↔ host RAM ↔ distributed store): byte/token volume, count, and load-back latency histograms | L1 (HiCache) / L3 |
| `GET /api/v1/inference/kv-cache/diagnostics` | Automated health findings: pre-allocated VRAM vs. KV mismatch, early-prefix divergence, preemption storms, stranded blocks, missing engine flags | L1 + L2 |
| `GET /api/v1/inference/kv-cache/snapshot` | Point-in-time raw KV tensor snapshot export (admin-only, audited, **disabled by default**) | L3 (gated) |

### Raw Tensor Snapshot Safety Gate

`GET /api/v1/inference/kv-cache/snapshot` is **disabled by default**:

```bash
INFERENCE_KV_SNAPSHOT_ENABLED=false
```

Because raw KV tensors can expose sensitive prompt state across requests and impose significant memory/bandwidth overhead:
- When `INFERENCE_KV_SNAPSHOT_ENABLED=false`, the endpoint rejects requests (`403 Forbidden` or `503 Service Unavailable`) without touching engine memory.
- Enabling it is intended strictly for isolated debugging or research environments; every invocation must enforce admin authorization, tenant-scope checks, bounded size limits, and an immutable audit log record.

---

## Alert Categories

Alert categories extend the gateway's rule engine conventions in [`src/llm_gateway/alerts/rules.py`](../src/llm_gateway/alerts/rules.py) (`metric`, `comparator`, `threshold`, `window_s`, `severity`, `cooldown_s`).

| Category | Example Conditions | Typical Severity | Existing Rule / Signal Alignment |
|---|---|---|---|
| **GPU / Hardware** | Sustained VRAM exhaustion (`gpu_memory_pct >= 95`), thermal throttling (`gpu_temp_c >= 90`), new XID errors (`gpu_xid >= 1`), double-bit ECC errors (`gpu_ecc_dbe >= 1`), container OOM (`deployment_oom`) | `warning` / `critical` | Aligned with `gpu_memory_critical`, `gpu_memory_warning`, `gpu_temp_high`, `gpu_xid_error`, `gpu_ecc_dbe_error`, `deployment_oom` |
| **Inference / KV-Cache** | KV pool saturation (`kv_cache_pct >= 95`), preemption spikes (`vllm:num_preemptions_total` rate), prefix `hit_ratio` or `token_reuse_ratio` collapse vs. baseline, HiCache L2 exhaustion (`hicache_host_used_tokens / total`), high `load_back_seconds` p99, queue depth (`waiting >= 32`), TTFT/ITL regression | `warning` / `critical` | Extends `kv_cache_saturated`, `inference_queue_high`, `server_avg_latency_ms` |
| **Agent Health** | Agent heartbeat stale / unreachable, plugin scrape timeout or consecutive errors, sudden `confidence` downgrade (`direct` → `inferred` or `unavailable`), ring buffer drops, snapshot gate misconfiguration | `info` / `warning` / `critical` | Parallels `backend_down` scoped to the telemetry collector itself |

### Separating Saturation Signals

Never trigger a KV-cache saturation alert solely from `gpu_memory_pct`: an idle vLLM instance reserving 90% VRAM triggers false pages, while a smaller KV pool inside a memory-constrained container can saturate and preempt requests well below 90% host VRAM. Pair `kv_cache_utilization_pct` with `preemptions_total` rate and queue wait time for actionable paging.
