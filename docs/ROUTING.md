# Routing

`ROUTING_STRATEGY` (Settings → Routing → Routing strategy, or env) picks a backend when multiple serve the same model.

| `ROUTING_STRATEGY` | Behaviour |
|---|---|
| empty (default) | First backend listing the model (least busy if `ENABLE_EXPERIMENTAL_ROUTING=true`) |
| `least_busy` | Fewest in-flight requests, adjusted by weight and recent latency |
| `weighted_random` | Random weighted by `weight` and recent latency |
| `gpu_aware` | Live score from KV cache, queue depth, free VRAM, latency, health |
| `cost_aware` | Cheapest healthy backend, tiebreak by latency and queue |
| `prefix_aware` | Replica holding the conversation's prompt cache |

Dynamic strategies stamp `X-Gateway-Route-Reason` for **admin UI callers only** (never API-key callers, to avoid leaking prefix/session matches or internal topology).

## Prefix-Aware Routing

Keeps multi-turn / agent loops on the vLLM/SGLang replica holding their KV blocks:

1. **Eligible backends:** host the model, healthy, closed circuit breaker, not quarantined (falls back to all backends hosting the model if none qualify).
2. **Learned affinity:** chained keys `h0 = blake2b-128(model | salt | system | tools)`, `h_i = H(h_{i-1} | message_i)`. Stores keys at indices `1, 2, 4, 8, 16, 32, 64, n-2, n-1, n`; picks deepest eligible match (images hashed; `cache_control` ignored).
3. **Session first:** `x-llm-gateway-session-id` (or `x-llm-gateway-run-id`) checked before prefix keys.
4. **New conversations:** weighted rendezvous hashing on `h1` using backend `weight`.
5. **Load guard:** skips replica if KV ≥ `PREFIX_AFFINITY_MAX_KV_PCT` (default `90`) or queue > `max(2, 2 × quietest queue)` (waiting + in-flight); spills to 2nd replica, then `gpu_aware`.
6. **No prefix caching:** inferred from `deploy_prefix_caching`, prefix-hit metrics, or vLLM/SGLang type; otherwise acts as `gpu_aware`.

Learns only on status `< 400` from the responding backend (including fallback targets). Skips learning on empty-reply retry (fresh `cache_salt`), image stripping, or context compression.

- **Tenant isolation:** owner id is always mixed into `h0` and session key. With `VLLM_CACHE_SALT=true`, each partition sends its own `cache_salt` (client-supplied `cache_salt` also honored).
- **Storage:** in-process LRU (50,000 keys, `PREFIX_AFFINITY_TTL_S` default `600 s`, range `10–86400`). With `REDIS_URL`, fire-and-forget `SET EX` + single `MGET` capped at `25 ms` (local fallback on slow/down Redis).
- **Visibility:** `X-Gateway-Route-Reason` values: `prefix_aware:learned|session|hash`, `prefix_aware:spill_kv|spill_queue` (`_gpu_aware` if 2nd busy), `prefix_aware:no_prefix_cache`. OTel counter: `gateway.routing.affinity{result}` (`learned`, `session`, `hash`, `spill`, `fallback`). Live snapshot fields (5 min window): `affinity_hit_pct`, `affinity_spill_pct`, `affinity_requests`.
- **vLLM production-stack router:** if routing through [vllm-project/production-stack](https://github.com/vllm-project/production-stack), let it pin sessions instead:
  ```bash
  vllm-router --routing-logic session --session-key x-llm-gateway-session-id ...
  ```

| Setting | Default | Range |
|---|---|---|
| `ROUTING_STRATEGY` | empty (`prefix_aware` in `docker-compose.prod.yml`) | table above |
| `PREFIX_AFFINITY_TTL_S` | `600` | `10–86400` s |
| `PREFIX_AFFINITY_MAX_KV_PCT` | `90` | `1–100` |

## Tool-Call Loop Breaker

Runs on `/v1/chat/completions` and `/v1/messages` when the last message is a tool result. On by default (`LOOP_GUARD_ENABLED=false` or `X-Gateway-Loop-Guard: off` to skip):

1. Fingerprints each call since the last human message by tool name + canonical JSON args; hashes result text.
2. Counts repeats in last `LOOP_GUARD_WINDOW` (`20`): same result = `1`, changed result = `0.5`.
3. At `LOOP_GUARD_WARN_AT` (`3`): appends a warning note to the last tool result (preserves prompt prefix / APC).
4. At `LOOP_GUARD_BREAK_AT` (`6`): returns a final assistant message with no tool calls (`finish_reason: stop` / Anthropic `end_turn`; SSE if streaming).

Header: `X-Gateway-Loop-Guard: warned|broken; tool=<name>; repeats=<n>`.

## `"auto"` Model Optimizer (v3.2.0)

Triggered when `"model"` is an alias in `_AUTO_MODEL_ALIASES` (`src/llm_gateway/routing/model_optimizer.py`: `"auto"`, `"smart-route"`, `"auto-router"`, `"optimizer"`, `"optimal"`, `""`, `"*"`), no explicit `?provider=` is pinned, and `OPTIMIZER_POLICY_JSON.enabled` is `true` (otherwise falls back to `routing.complexity`).

1. **Hard constraints:** healthy (`ok`/`unsupported`/`disabled`), non-quarantined, closed breaker, permitted by `allowed_models`/`excluded_models`, fits `ModelMetadata.max_context_tokens` (or `model_options.max_context`) including `max_completion_tokens`/`max_tokens` (default `512`), satisfies `supports_tools`/`supports_vision`, under `max_cost_per_request_usd`, and respects `budget_ceiling_steering` vs `remaining_budget_usd` when cheaper/`$0.00` options exist.
2. **Scoring (`[0, 1]` weighted sum):** `w_cost` (`routing.cost_aware` / `ModelPricing`; local = `$0.00`), `w_latency` (`LiveStats` EWMA), `w_quality` (`classify_complexity` vs `quality_tier` 1–5), `w_capacity` (live `kv_cache_pct` + queue).

| Preset | `w_cost` | `w_latency` | `w_quality` | `w_capacity` |
|---|---:|---:|---:|---:|
| `balanced` (default) | `0.25` | `0.25` | `0.30` | `0.20` |
| `cost_first` | `0.70` | `0.10` | `0.10` | `0.10` |
| `latency_first` | `0.10` | `0.70` | `0.10` | `0.10` |
| `quality_first` | `0.10` | `0.10` | `0.70` | `0.10` |
| `custom` | normalized | normalized | normalized | normalized |

Policy API (`SystemSetting` `OPTIMIZER_POLICY_JSON` + `project_overrides`, `cache_bus` invalidated): `GET /admin/optimizer/policy`, `PUT /admin/optimizer/policy` (admin-only), `POST /admin/optimizer/simulate`.

`SpendBasisMiddleware` stamps (including SSE):

```text
X-Gateway-Optimizer: model=qwen3-30b-fp8; backend=vllm-prod; preset=balanced; complexity=medium; score=0.8420; cost=$0.000000
```

## APC-Safe Context Clearing & Empty-Reply Recovery (v3.1.0–v3.3.0)

**APC-safe Tier-1 clearing (`src/llm_gateway/context/manager.py`):** in `compact`/`hybrid` modes, `clear_stale_tool_results` is gated at `bg_summary_pct` (default `55%`, range `20–95` via `CONTEXT_BG_SUMMARY_PCT` or `PUT /admin/context/settings`). Below threshold, tool messages stay byte-identical for vLLM APC (`clear_tools` still clears immediately). At/above threshold, stale outputs ≥ `blob_min_bytes` (`2048`) outside `CONTEXT_KEEP_RECENT_TOOL_PAIRS` (code default `4`, range `1–64`; `12` in `docker-compose.prod.yml`) become `[archived ref=ctx_...]`. In `hybrid`, Tier-3 memory blocks tail-append right before the final message (`build_epoch_prompt`).

**Empty-reply recovery (`src/llm_gateway/services/empty_reply_recovery.py`, `EMPTY_REPLY_RETRY=true`):** replays once on HTTP `200` with no usable text or `tool_calls`.

- **Extended streaming peek:** holds undecided SSE up to `EMPTY_REPLY_HOLD_S` (`2.0 s`), then peeks in `_GuardedStream` emitting `: gateway-keepalive` every `EMPTY_REPLY_KEEPALIVE_S` (`5.0 s`) up to `EMPTY_REPLY_PEEK_MAX_S` (`90.0 s`).
- **`<think>`-only detection:** `_visible_outside_think`, `_extract_think_only`, and `_Peek._feed_content` treat `<think>...</think>`-only (or unclosed `<think>`) output as empty/reasoning-only.
- **Truncated reasoning:** `finish_reason == "length"` inside reasoning (`truncated_in_reasoning`) passes through with no replay and stamps `X-Gateway-Empty-Retry: truncated-reasoning`.
- **vLLM retry:** when `first.reasoning` or `first.reasoning_tokens > 0` and caller omitted `chat_template_kwargs`, `replay_body` injects `chat_template_kwargs: {"enable_thinking": False}` with a fresh `cache_salt` and `temperature >= 0.6` (`REPLAY_MIN_TEMPERATURE`).

## Static vLLM VRAM Thresholds (v3.3.0)

Tuned in `src/llm_gateway/services/throttle_service.py` (`ThrottleConfig`) and `src/llm_gateway/services/gpu_forecaster.py` (`compute_pressure`) to avoid false throttling on engines pre-allocating 90–95% VRAM:

| Threshold | Env Var | Default | Purpose |
|---|---|---:|---|
| `soft_vram_pct` | `THROTTLE_SOFT_VRAM_PCT` | `96.0` | Soft concurrency shrink above static vLLM pre-allocation |
| `hard_vram_pct` | `THROTTLE_HARD_VRAM_PCT` | `99.5` | Hard overload protection near physical OOM |
