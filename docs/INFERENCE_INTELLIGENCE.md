# Universal Inference Intelligence Agent

Standalone, plugin-based telemetry and KV-cache inspection subsystem in `src/llm_gateway/inference_agent/` (no database dependency; deployable as sidecar, DaemonSet, or host process).

> Complements `agent/` (`llm-gpu-agent`) and gateway Prometheus scraping in [`servers.py`](../src/llm_gateway/observability/collect/servers.py) / [`engines.py`](../src/llm_gateway/observability/collect/engines.py). See [`OBSERVABILITY.md`](OBSERVABILITY.md) and [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Architecture

```mermaid
flowchart LR
    subgraph "Inference Host / Node"
        ENG["Engine (vLLM / SGLang / TRT-LLM / llama.cpp)"]
        GPU["GPU Runtime (NVML / DCGM / AMD SMI)"]
        PROC["OS (/proc, launch flags)"]
        subgraph "inference_agent"
            P["Engine Plugins"] --> NORM["Normalizer + Provenance"] --> RING["In-Memory Ring"] --> API["REST & /metrics"]
        end
        ENG -->|"L1: /metrics, HTTP"| P
        ENG -.->|"L3: opt-in hook"| P
        GPU -->|"L2: NVML / DCGM"| P
        PROC -->|"L2: cmdline / cgroups"| P
    end
    API -->|"Bearer / mTLS"| GW["LLM Secure Gateway"] --> UI["Admin UI / Prometheus / OTLP"]
```

Principles: **independently deployable**, **read-only by default** (`INFERENCE_KV_SNAPSHOT_ENABLED=false`), **zero fabricated metrics** (missing = `null` + explanation), **plugin isolation**.

## Collection Levels & Provenance

| Level | Name | Mechanism | Overhead | Typical Data |
|---|---|---|---|---|
| **L1** | Native Metrics | `/metrics`, read-only HTTP status | Minimal | KV usage %, prefix queries/hits, preemptions, residency histograms, HiCache tokens, queue depth |
| **L2** | Runtime & Host | NVML/DCGM/AMD SMI, `/proc`, cgroups, launch flags (`--enable-prefix-caching`, `--enable-hierarchical-cache`, `--kv-cache-metrics`) | Low | VRAM used/total, util, temp, XID/ECC, PID↔GPU map, launch flags |
| **L3** | Deep Instrumentation | Opt-in engine callback / debug hook / snapshot bridge | Mod–High | Block lifecycle events, pool layout, cross-tier transfers, gated tensor snapshots |

Every envelope carries `collection`:

```json
{
  "kv_cache_utilization_pct": 42.6,
  "prefix_cache": { "query_hit_ratio": 0.68, "token_reuse_ratio": 0.54 },
  "collection": {
    "level": "L1", "method": "prometheus_scrape", "confidence": "direct",
    "source": "http://127.0.0.1:8000/metrics", "collected_at": "2026-12-29T11:00:00Z",
    "engine": "vllm", "note": null
  }
}
```

| Field | Allowed Values | Meaning |
|---|---|---|
| `collection.level` | `"L1"` \| `"L2"` \| `"L3"` | Collection tier |
| `collection.method` | `"prometheus_scrape"`, `"http_status_api"`, `"nvml"`, `"dcgm"`, `"amdsmi"`, `"proc_cmdline"`, `"engine_hook"`, `"derived_counter_delta"`, `"unavailable"` | Collection mechanism |
| `collection.confidence` | `"direct"` \| `"inferred"` | Exact engine/driver value (or counter delta) vs. indirect estimate |
| `collection.note` | `string \| null` | Explains missing fields, version skew, or why `inferred` |

Gate destructive alerts/autoscalers on `confidence == "direct"` unless operators opt in to `inferred`.

## KV-Cache vs. GPU Memory Utilization

| Metric | Definition | Idle vLLM Example |
|---|---|---|
| `gpu_memory_utilization_pct` | `(Weights + Workspace + Fragmentation + KV Pool Reserved) / VRAM Total` | **~90–95%** (pre-allocated via `--gpu-memory-utilization`) |
| `kv_cache_utilization_pct` | `Active KV Blocks / Total KV Pool Blocks` | **< 5%** (true attention-cache pressure) |

Track both side by side: GPU memory alone causes false saturation pages on healthy idle engines; KV utilization tracks preemption risk and admission headroom.

## Prefix `hit_ratio` vs. `token_reuse_ratio`

| Metric | Formula (window $\Delta$) | Question |
|---|---|---|
| **`hit_ratio`** | $\Delta(\text{prefix\_cache\_hits}) / \Delta(\text{prefix\_cache\_queries})$ | Fraction of cache lookups that matched |
| **`token_reuse_ratio`** | $\Delta(\text{cached\_prompt\_tokens\_reused}) / \Delta(\text{total\_prompt\_tokens})$ | Fraction of prompt tokens skipping prefill |

**Example:** two 1,000-token prompts — A hits on 900 tokens, B misses on 0 tokens. `hit_ratio = 0.50` (`1/2`), `token_reuse_ratio = 0.45` (`900/2000`). Workloads with short hits and long RAG misses can show `hit_ratio > 0.70` with `token_reuse_ratio < 0.15`.

Use counter deltas ($\Delta$) across scrapes; return `null` on first scrape or reset (`current < previous`). Preserve pre-computed gauges (`sglang:cache_hit_rate`, `vllm:gpu_prefix_cache_hit_rate`) with `method: "prometheus_scrape"` and note whether windowed or cumulative.

## Engine Metric Mapping

Plugins probe canonical names first, then known aliases (`:` vs. `_`, `_total` suffixes). Never synthesize missing series.

### vLLM

| Normalized Field | vLLM Metric (aliases) | Type | Level / Confidence | Notes |
|---|---|---|---|---|
| `kv_cache_utilization_pct` | `vllm:kv_cache_usage_perc` (`vllm:gpu_cache_usage_perc`) | Gauge `0..1` ×100 | L1 / `direct` | Active blocks in reserved KV pool |
| `prefix_cache_queries_total` | `vllm:prefix_cache_queries_total` (`vllm:prefix_cache_queries`, `vllm:gpu_prefix_cache_queries_total`) | Counter | L1 / `direct` | Lookup queries |
| `prefix_cache_hits_total` | `vllm:prefix_cache_hits_total` (`vllm:prefix_cache_hits`, `vllm:gpu_prefix_cache_hits_total`) | Counter | L1 / `direct` | Lookup hits |
| `preemptions_total` | `vllm:num_preemptions_total` | Counter | L1 / `direct` | KV-pressure preemptions |
| `residency.block_lifetime_seconds` | `vllm:kv_block_lifetime_seconds` | Histogram | L1 / `direct` | Needs `--kv-cache-metrics` (`--kv-cache-metrics-sample`, default `0.01`) |
| `residency.block_idle_before_evict_seconds` | `vllm:kv_block_idle_before_evict_seconds` | Histogram | L1 / `direct` | Needs `--kv-cache-metrics`; high = oversized pool |
| `residency.block_reuse_gap_seconds` | `vllm:kv_block_reuse_gap_seconds` | Histogram | L1 / `direct` | Needs `--kv-cache-metrics` |

High `block_lifetime_seconds` + flat hit ratio = stranded blocks from long decodes.

### SGLang HiCache

Requires `--enable-metrics --enable-hierarchical-cache`. Plugins accept both `sglang:*` (native) and `sglang_*` (wrapper/exporter).

| Normalized Field | SGLang Metric (alias) | Type | Level / Confidence | Notes |
|---|---|---|---|---|
| `kv_cache_utilization_pct` | `sglang_token_usage` (`sglang:token_usage`) | Gauge `0..1` ×100 | L1 / `direct` | GPU KV token-pool util |
| `cached_tokens_total` | `sglang_cached_tokens_total` (`sglang:cached_tokens_total`) | Counter | L1 / `direct` | RadixAttention cached prompt tokens |
| `hicache.host_used_tokens` | `sglang_hicache_host_used_tokens` (`sglang:hicache_host_used_tokens`) | Gauge | L1 / `direct` | Tokens in CPU RAM (L2 tier) |
| `hicache.host_total_tokens` | `sglang_hicache_host_total_tokens` | Gauge | L1 / `direct` | Host L2 capacity |
| `hicache.load_back_seconds` | `sglang_hicache_load_back_seconds` (`sglang_load_back_duration_seconds`) | Histogram | L1 / `direct` | Host→GPU reload latency (PCIe check) |
| `hicache.evicted_tokens_total` | `sglang_evicted_tokens_total` | Counter | L1 / `direct` | GPU tier evictions |
| `hicache.load_back_tokens_total` | `sglang_load_back_tokens_total` | Counter | L1 / `direct` | Host→GPU reloaded tokens |

## Inspection REST API

Mounted at `/api/v1/inference/kv-cache`; requires bearer/API-key or mTLS auth (proxied by gateway for browser CSP); all responses carry `collection` provenance.

| Endpoint | Purpose | Level |
|---|---|---|
| `GET /api/v1/inference/kv-cache` | Summary: utilization, `hit_ratio` vs `token_reuse_ratio`, preemptions, HiCache totals, provenance | L1 (+ L2) |
| `GET /api/v1/inference/kv-cache/pools` | GPU HBM / L2 host RAM / L3 pools, block size, capacity, used/free | L1 / L2 / L3 |
| `GET /api/v1/inference/kv-cache/blocks` | Paginated block metadata (ID, pool, tier, ref/hit count, last access, tenant salt hash; no raw tokens) | L3 (or `501`/empty) |
| `GET /api/v1/inference/kv-cache/residency` | Histogram quantiles (`p50`/`p90`/`p99`) for lifetime, idle-before-evict, reuse gap | L1 (`--kv-cache-metrics`) |
| `GET /api/v1/inference/kv-cache/events` | Recent alloc, hit, evict, preemption, tier transfer events | L3 (or `inferred` deltas) |
| `GET /api/v1/inference/kv-cache/transfers` | Cross-tier transfer volume, count, load-back latency histograms | L1 (HiCache) / L3 |
| `GET /api/v1/inference/kv-cache/diagnostics` | Automated findings: VRAM/KV mismatch, early divergence, preemption storms, stranded blocks, missing flags | L1 + L2 |
| `GET /api/v1/inference/kv-cache/snapshot` | Admin-only audited raw KV tensor export (**disabled by default**) | L3 (gated) |

**Snapshot safety gate:** `INFERENCE_KV_SNAPSHOT_ENABLED=false` (default) rejects requests with `403`/`503` without touching engine memory. Enable only in isolated debug environments with admin auth, tenant scoping, size limits, and immutable audit logging.

## Alert Categories

Extends [`src/llm_gateway/alerts/rules.py`](../src/llm_gateway/alerts/rules.py) (`metric`, `comparator`, `threshold`, `window_s`, `severity`, `cooldown_s`). Pair `kv_cache_utilization_pct` with `preemptions_total` rate and queue wait — never alert on `gpu_memory_pct` alone.

| Category | Example Conditions | Severity | Alignment |
|---|---|---|---|
| **GPU / Hardware** | `gpu_memory_pct >= 95`, `gpu_temp_c >= 90`, `gpu_xid >= 1`, `gpu_ecc_dbe >= 1`, `deployment_oom` | `warning` / `critical` | `gpu_memory_critical`, `gpu_memory_warning`, `gpu_temp_high`, `gpu_xid_error`, `gpu_ecc_dbe_error`, `deployment_oom` |
| **Inference / KV-Cache** | `kv_cache_pct >= 95`, preemption spike, `hit_ratio`/`token_reuse_ratio` collapse, HiCache L2 exhaustion, high `load_back_seconds` p99, queue `waiting >= 32`, TTFT/ITL regression | `warning` / `critical` | Extends `kv_cache_saturated`, `inference_queue_high`, `server_avg_latency_ms` |
| **Agent Health** | Stale heartbeat, scrape timeout/errors, `confidence` downgrade (`direct` → `inferred`/`unavailable`), ring drops, snapshot gate misconfig | `info` / `warning` / `critical` | Parallels `backend_down` |
