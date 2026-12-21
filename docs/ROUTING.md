# Routing

When several backends serve the same model, the gateway picks one per request.
`ROUTING_STRATEGY` (Settings → Routing → Routing strategy, or the env var) chooses how.

| `ROUTING_STRATEGY` | Picks |
|---|---|
| empty (default) | The first backend that lists the model. With `ENABLE_EXPERIMENTAL_ROUTING=true`, the least busy one. |
| `least_busy` | Fewest requests in flight, adjusted by weight and recent latency. |
| `weighted_random` | A random backend, weighted by `weight` and recent latency. |
| `gpu_aware` | The best score from live metrics: KV cache, queue depth, free GPU memory, latency and health. |
| `cost_aware` | The cheapest healthy backend for the model, with a latency and queue tiebreak. |
| `prefix_aware` | The replica that already holds the conversation's prompt cache. See below. |

Dynamic strategies add an `X-Gateway-Route-Reason` response header for admin UI
callers only, for example `prefix_aware:learned; backend=vllm-a`. API-key callers
never get it: `learned` or `session` would reveal that an earlier request carried
the same prompt prefix or session id, and the backend name is internal topology.

## Prefix-aware routing

vLLM and SGLang skip prefill for the part of a prompt they have already cached.
This saves time only when the request reaches the replica that holds those KV blocks.
If a multi-turn conversation or an agent loop moves between replicas, every turn
prefills the whole history again. `prefix_aware` keeps a conversation on one
replica while that replica is healthy and not overloaded.

### How a backend is chosen

1. **Eligible backends.** These are backends that host the model, are not marked
   unhealthy by the poller, have a closed circuit breaker, and do not have the model
   in quarantine. If none qualify, the gateway uses all backends that host the model.
2. **Learned affinity.** The gateway hashes the request into chained keys:
   - `h0 = blake2b-128(model | salt | system | tools)`
   - `h_i = H(h_{i-1} | message_i)`

   It keeps the keys at messages 1, 2, 4, 8, 16, 32, 64, n-2, n-1 and n. The next
   turn of a conversation contains the previous request in full, so its n-2 key
   matches. The gateway uses the deepest key it has seen before, if that backend
   is still eligible. Images are hashed. `cache_control` markers are ignored.
3. **Session first.** A request with `x-llm-gateway-session-id` (or
   `x-llm-gateway-run-id`) is looked up by that session before any prefix key.
   Agents that edit their history keep their replica this way.
4. **New conversations.** The gateway runs weighted rendezvous hashing on `h1`.
   A backend's `weight` sets its share. Adding or removing a backend moves only
   about 1/n of the conversations.
5. **Load guard.** The chosen replica is skipped in either case:
   - its KV cache is at or above `PREFIX_AFFINITY_MAX_KV_PCT` (default 90);
   - its queue is longer than max(2, 2 × the quietest candidate's queue). The
     queue counts the server's waiting requests plus the gateway's in-flight requests.

   The request then spills to the second-ranked replica. If that replica is also
   overloaded, it goes to `gpu_aware` scoring.
6. **No prefix caching.** If no candidate has prefix caching, the strategy behaves
   like `gpu_aware`. Prefix caching is read from the agent's launch flags
   (`deploy_prefix_caching`). If the flags are unknown, it is inferred from
   prefix-hit metrics or a vLLM/SGLang backend type.

The gateway learns after the upstream answers with a status below 400. It records
the backend that actually answered, which is the fallback-chain target when the
primary failed. It learns nothing from responses that went through a replay: the
empty-reply retry (which uses a fresh `cache_salt`), image stripping, or context compression.

### Tenant isolation

The tenant (owner id) always goes into `h0` and the session key, so two tenants
never share learned affinity, even with the same prompt or session id. With
`VLLM_CACHE_SALT=true`, each cache partition also sends its own `cache_salt`, so
vLLM never shares blocks between tenants, and the same salt joins `h0`. With the
salt off, vLLM itself may still share cached blocks between tenants that land on
the same replica. A `cache_salt` the client sends in the body is also used.

### Storage and replicas

Affinity lives in an in-process LRU (50,000 keys, `PREFIX_AFFINITY_TTL_S`,
default 600 s). With `REDIS_URL` set, replicas share it:
- writes are fire-and-forget `SET EX`;
- reads are one `MGET` capped at 25 ms.

If Redis is slow or down, the gateway uses its local entries. Routing never fails because of Redis.

### Settings

| Setting | Default | Range |
|---|---|---|
| `ROUTING_STRATEGY` | empty in code (`prefix_aware` in `docker-compose.prod.yml`) | see the table above |
| `PREFIX_AFFINITY_TTL_S` | `600` | 10–86400 seconds |
| `PREFIX_AFFINITY_MAX_KV_PCT` | `90` | 1–100 |

### Visibility

- `X-Gateway-Route-Reason` (admin UI callers only) gives the outcome:
  - `prefix_aware:learned`, `prefix_aware:session` or `prefix_aware:hash`;
  - `prefix_aware:spill_kv`, `prefix_aware:spill_queue`, or the same with `_gpu_aware` when the second replica was also busy;
  - `prefix_aware:no_prefix_cache`.
- The OTel counter `gateway.routing.affinity{result}` counts `learned`, `session`,
  `hash`, `spill` and `fallback`.
- Each row of the live servers snapshot carries these fields, measured over the
  last five minutes on each replica:
  - `affinity_hit_pct`: requests that followed a learned or session key;
  - `affinity_spill_pct`: requests that preferred this server and were moved off;
  - `affinity_requests`.

### With the vLLM production-stack router

If the gateway sits in front of a [vLLM production-stack](https://github.com/vllm-project/production-stack)
router rather than individual engines, let that router keep sessions together.
Give it the same session header the gateway uses:

```bash
vllm-router --routing-logic session --session-key x-llm-gateway-session-id ...
```

Agents then send `x-llm-gateway-session-id` (or the gateway's observability run
headers). The gateway forwards the header, and the router pins the session to one engine.
Use `prefix_aware` in the gateway when it routes to the engines directly, and the
router's session routing when the router owns them.

## Tool-call loop breaker

Coding agents on weaker models sometimes repeat one tool call with the same
arguments for many minutes. Every repeat is another full model call with a longer
prompt, and the loop never ends by itself. The gateway sees the whole conversation
on every request, so it can stop the loop without help from the client.

It runs on `/v1/chat/completions` (all routes) and `/v1/messages`, only when the
request continues an agent loop, which means the last message is a tool result.
It looks at the tool calls made since the last human message:

1. Each call is fingerprinted by tool name plus canonical JSON arguments (key
   order and whitespace do not matter). Its result is fingerprinted by its text.
2. For the newest call, it counts identical calls among the last
   `LOOP_GUARD_WINDOW` (20) calls. A repeat that got the same result counts 1. A
   repeat whose result changed, such as polling a running command, counts ½.
3. At `LOOP_GUARD_WARN_AT` (3), the gateway appends a short note to the last tool
   result. The note says the call was already made N times and asks the model to
   use the result, change approach, or answer. Adding it at the end keeps the
   prompt prefix, so the server's prefix cache stays valid, and works with chat
   templates that reject a mid-conversation system message.
4. At `LOOP_GUARD_BREAK_AT` (6), the gateway does not call the model. It answers
   with a final assistant message: no tool calls, `finish_reason: stop`
   (Anthropic: `end_turn`), and SSE when the request streams. The message names
   the tool and the arguments. The agent ends the step instead of spinning.

The response carries `X-Gateway-Loop-Guard: warned|broken; tool=<name>; repeats=<n>`,
and the gateway logs the event. On by default. To turn it off, use Settings → Routing →
System resilience or `LOOP_GUARD_ENABLED=false`. A client can skip it for one request
with `X-Gateway-Loop-Guard: off`.

The design follows the warn-then-block escalation that agent runtimes use, such as
OpenRouter's doom-loop detection and OpenClaw's loop detection. The thresholds are
more forgiving, because the gateway cannot tell an idempotent call from one the
client retries on purpose.
