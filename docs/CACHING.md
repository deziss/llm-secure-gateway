# Response caching

The gateway can answer a repeated request from its cache instead of calling the model. Caching is off until you turn it on in **Settings › Caching**.

## Two caches

| Cache | Setting | Matches | Used for |
|---|---|---|---|
| Exact | `ENABLE_EXACT_CACHE` | Same model and the same value for every answer-changing field: messages, `tools`, `tool_choice`, `response_format`, `temperature`, `top_p`, `seed`, `stop`, `n`, `max_tokens` / `max_completion_tokens`, penalties, `logit_bias`, reasoning settings | Any non-streaming request with `temperature` ≤ 0.1 |
| Semantic | `ENABLE_SEMANTIC_CACHE`, `SEMANTIC_CACHE_THRESHOLD` (default `0.85`) | A similar prompt for the same model | Plain chat only. Requests with tools, functions, `tool_choice`, `response_format` or tool results skip it |

Transport fields (`stream`, `user`, `metadata`) are not part of the key. Entries live in Redis (when `REDIS_URL` is set), each replica's memory and the database, for `CACHE_TTL_SECONDS` (default 3600).

A hit carries `X-Cache: HIT` or `X-Cache: SEMANTIC-HIT` (with `X-Cache-Similarity`).

## Who can receive a cached answer

Every lookup runs **after** authentication, the model and endpoint permission check and the input guardrails, so a key that may not call a model never receives that model's cached answers.

Answers are partitioned by `CACHE_SCOPE`:

| `CACHE_SCOPE` | Partition | When to use |
|---|---|---|
| `project` (default) | One per project | Most installs |
| `key` | One per API key; a browser session without a key falls back to its project | Several teams or apps share one project and must not see each other's answers |
| `shared` | One for everyone | Public, non-personal answers only (an FAQ bot). Any project can receive any other project's cached answers |

A caller can narrow its partition further with the `X-Gateway-Cache-Namespace` header (letters, digits and `._:@/+=-`, up to 128 characters), for example one namespace per end user of a chatbot. The header only ever narrows: it is added to the partition, so it cannot reach another project's entries.

## vLLM prefix cache

vLLM keeps its own cache of prompt prefixes (KV blocks) on each server, shared by every caller. A caller can tell from time-to-first-token whether another caller recently sent the same prefix. With **Isolate vLLM prefix cache** on (`VLLM_CACHE_SALT=true`), the gateway sends vLLM a `cache_salt` derived from the caller's partition (an HMAC keyed by `AUTH_SECRET`, so it cannot be guessed), and vLLM reuses prefix blocks only within that partition. The field is sent only to `vllm` servers and removed if a fallback routes the request elsewhere. The salt follows `CACHE_SCOPE`; with `shared` no salt is sent.

Cost: projects that send the same long system prompt no longer share its prefix cache, so their first token can arrive later. Leave it off when every project on a vLLM server trusts the others. Requires a vLLM version that accepts `cache_salt`.

## Clearing the cache

- **Settings › Caching › Clear cache**, or `POST /admin/cache/purge` (admin), deletes every entry in Redis, the database and each replica's memory, and returns the counts. The action is audited as `response_cache_purged`.
- After an upgrade that changes the key format, the first start clears old entries once (tracked by the `CACHE_KEY_VERSION` setting), because they can never be hit again.

## How other gateways isolate caches

- **TrueFoundry** scopes the cache per user or virtual account automatically and adds an optional namespace for a finer split ([docs](https://www.truefoundry.com/docs/ai-gateway/caching.md)).
- **Portkey** partitions the cache by request headers by default; a custom namespace header narrows it ([docs](https://portkey.ai/docs/product/ai-gateway/cache-simple-and-semantic.md)).
- **Zuplo** recommends one namespace per tenant on shared routes ([docs](https://zuplo.com/docs/caching/semantic-caching.md)).
- **Apache APISIX** has a per-consumer scope switch for its AI cache ([docs](https://apisix.apache.org/docs/apisix/next/plugins/ai-cache/)).
- **Research:** a shared similarity cache lets one user detect another's prompts by measuring response time ([Song et al.](https://arxiv.org/html/2409.20002)). For similarity caches the fix is a separate lookup index per principal; for prefix caches, salting ([Governing the KV Cache, 2026](https://arxiv.org/pdf/2608.09225)). The gateway does both: partitioned caches, and the optional vLLM `cache_salt`.
