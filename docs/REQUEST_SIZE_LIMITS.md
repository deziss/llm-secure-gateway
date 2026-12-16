# Request size limits & context recovery

**Who needs this:** anyone whose AI agent reports

```
Reason: Failed to get response from the AI model; retried 5 times ...
Last error: 502 Request Failed: 413 <html><head><title>413 Request Entity Too Large</title></head>
<body><center><h1>413 Request Entity Too Large</h1></center><hr><center>nginx/1.29.8</center></body></html>
```

That is not the model failing. It is the reverse proxy refusing to carry the
request, and it is fixable with one config change plus one optional feature.

---

## Why it happens

An agent resends its whole running context on every turn: system prompt, tool
schemas, every prior tool result. Ten minutes of agent work is easily 1–10 MB of
JSON.

Two independent size limits stand in front of a model:

| Layer | Directive / setting | Default | What it sends back |
| :--- | :--- | :--- | :--- |
| nginx (`nginx.conf`) | `client_max_body_size` | **1 MB** | `413` + **HTML page** |
| gateway | `MAX_REQUEST_BYTES` | 8 MB | `413` + **JSON error** |

nginx enforces its limit *before* proxying, so when it trips, the gateway never
sees the request: it cannot explain the problem, cannot compress it, and the
client receives an HTML page where it expected JSON. Agents that cannot parse
the error just retry (the message above retried 5 times) and give up.

**Therefore the two layers are coupled and must move together.**

```
nginx client_max_body_size  >=  MAX_REQUEST_HARD_BYTES  >=  MAX_REQUEST_BYTES
```

This repo ships `client_max_body_size 20m` in `nginx.conf` and an 8 MB gateway
budget, so the gateway — not nginx — is the component that answers.

---

## What the gateway does instead

### 1. A readable JSON error

`RequestBodyLimitMiddleware` (`src/llm_gateway/middleware.py`) covers the
inference endpoints (`/v1/chat/completions`, `/v1/completions`,
`/v1/embeddings`, `/v1/messages`, `/api/chat`, `/api/generate`,
`/api/v1/embeddings`) and answers over-limit requests in ~1 ms without reading
the body:

```json
{
  "error": {
    "message": "Request body is 10.68 MB, over the gateway limit of 8.00 MB. Gateway context recovery is disabled, so the request was not split. Set CONTEXT_RECOVERY_ENABLED=true (admin > Settings) to let the gateway compress oversized contexts with a helper model. To avoid this: trim the conversation history / tool results you resend, or ask an admin to raise MAX_REQUEST_BYTES and nginx client_max_body_size together.",
    "type": "request_too_large",
    "code": "request_too_large",
    "param": null,
    "limit_bytes": 8388608,
    "actual_bytes": 11200065,
    "recovery_enabled": false,
    "recovery_model": null
  }
}
```

with `X-Gateway-Request-Limit-Bytes: 8388608`. Knowledge/file-upload endpoints
keep their own multipart limits — this guard is deliberately inference-only, and
it never buffers a body it can judge from `Content-Length`.

### 2. Context recovery (optional, off by default)

With `CONTEXT_RECOVERY_ENABLED=true` the gateway becomes the agent for this
situation: instead of failing, it compresses the request and forwards it.

```
oversized request
   ├─ split into digest-sized pieces            services/body_budget.py
   │    · every piece carries the client's system/developer instructions
   │    · the final piece keeps the live question VERBATIM
   ├─ each piece digested by the helper model    temperature 0.1, <= SUMMARY_TOKENS
   ├─ notes concatenated into one summary
   └─ final request = instructions + summary + verbatim live turn  -> real model
```

It also fires the other way round: if the **upstream** answers 413 or a
`maximum context length ...` 400/422, the gateway compresses and replays the
request once, in-place, before the client sees anything. A failed recovery
leaves the original response untouched, so the feature can only help.

Compression operates on OpenAI-shaped payloads (`messages` with
`system`/`developer` instructions), i.e. `/v1/chat/completions` and the
Ollama-compat routes, on both the pre-flight and post-rejection path. The
Anthropic `/v1/messages` endpoint is still fully protected by the JSON `413`
guard above — it just is not auto-compressed, because rewriting an Anthropic
message body (block arrays, `cache_control`, top-level `system`) is lossy in
ways the OpenAI shape is not, so refusing beats guessing there.

**Recovery is deliberately lossy.** The helper model's notes are not the
original tool output. Enable it where "answer from a summary" beats "no
answer"; leave it off where every token of history is load-bearing (legal,
medical, codegen with exact file contents). The response carries the truth:

| Header | Meaning |
| :--- | :--- |
| `X-Gateway-Context-Recovery` | `split` when the context was compressed |
| `X-Gateway-Context-Digests` | helper calls made |
| `X-Gateway-Context-Lossy` | `true` = older turns were dropped to fit |

Cached responses are never poisoned: a compressed request is never stored under
the original prompt's cache key.

---

## Context window: fallback, trim, digest, then a clear error

A different limit from the byte budget above: the model's own context window
(`prompt + max_tokens`). The gateway knows the window from, in order:
`model_options[model].max_context` on the model server, the `max_model_len`
the upstream reports on `GET /v1/models` (vLLM; cached 5 min), or a limit
parsed from an earlier context-length 400 (cached 30 min). When the window is
unknown, nothing is pre-empted.

When the prompt does not fit, the strategies run in this order, each at most once:

1. **Fallback.** `model_options[model].context_fallback` (a model or alias) gets
   the same request, if its window is known to be bigger. Header
   `X-Gateway-Context: fallback:<model>`.
2. **Middle trim (opt-in).** `CONTEXT_TRIM_ENABLED=true` (Settings or env), or
   `X-Gateway-Context-Strategy: trim`. Keeps system/developer messages, the first
   user turn and the newest turns; drops the oldest middle turns, with assistant
   tool calls and their results dropped together, and inserts
   `[gateway: N earlier messages omitted to fit the context window]`. Header
   `X-Gateway-Context: trimmed:<n>`.
3. **Digest (opt-in).** The map-reduce above, when `CONTEXT_RECOVERY_ENABLED=true`
   or `X-Gateway-Context-Strategy: digest`. Header `X-Gateway-Context-Recovery: split`.
4. **Clear error.** HTTP 400 without waiting on the upstream (pre-flight), or
   when the upstream's own 400 says the prompt is too long:

   ```json
   {"error": {"message": "This request's prompt is ~N tokens, which exceeds the context window of M for model 'X'. ...",
              "type": "invalid_request_error", "param": "messages", "code": "context_length_exceeded"}}
   ```

   On `/v1/messages` the shape is `{"type":"error","error":{"type":"invalid_request_error","message":...}}`.
   The agent should compact its own history and retry.

`X-Gateway-Context-Strategy: none` skips steps 1-3 for that request; step 4 still applies.
Pre-flight checks use a 3% safety margin because the estimate is chars/4.

Not handled: a request whose `max_tokens` alone exceeds the window is
rejected, not clamped.

---

## Configuration

Admin **Settings** controls `CONTEXT_RECOVERY_*` at runtime (SystemSettings win
over env). `MAX_REQUEST_*` are env-only and need a recreate, not a restart:

```bash
docker compose up -d    # NOT docker restart — env changes need a new container
```

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `MAX_REQUEST_BYTES` | `8388608` | JSON budget for an inference request. Requests under it are forwarded untouched. |
| `MAX_REQUEST_HARD_BYTES` | `33554432` | Absolute ceiling, enforced even with recovery on. Must be <= nginx `client_max_body_size`. |
| `CONTEXT_RECOVERY_ENABLED` | `false` | Arm compression. Set this in env **as well as** Settings: the nginx-facing middleware can only read env. |
| `CONTEXT_RECOVERY_MODEL` | *(empty)* | Helper model for digests. Empty = the model the request already targets. |
| `CONTEXT_RECOVERY_MAX_CHUNKS` | `12` | Cap on digest calls; oldest context is dropped first when it binds. |
| `CONTEXT_RECOVERY_SUMMARY_TOKENS` | `512` | `max_tokens` per digest call. |
| `CONTEXT_TRIM_ENABLED` | `false` | Opt-in middle trim when a prompt does not fit the model's window (see *Context window* above). Settings row wins over env. |

### Choosing the helper model

Digesting is cheap, mechanical summarisation — a fast small model is the right
tool and keeps recovery latency low:

* Good: `qwen2.5:7b-instruct`, `llama3.1:8b-instruct`, `phi3.5`, a hosted
  mini/nano/flash tier.
* Bad: the flagship you are already paying real reasoning tokens for; anything
  with reasoning enabled (digest quality suffers, and the notes must be plain
  prose).
* It must accept OpenAI-style `/v1/chat/completions` and be registered in the
  gateway (the helper's own backend and API key are resolved for the digest
  call).
* Warm it before relying on it — a cold helper means recovery fails (honestly:
  you get the explanatory 413, never a partial answer).

---

## If you are the agent/client

On HTTP 413 with `error.type == "request_too_large"`:

1. **Do not retry the same payload.** `limit_bytes` tells you the real budget.
2. Trim what you resend: truncate old tool results, drop superseded file
   contents, summarise your own older turns.
3. `error.code == "context_recovery_available"` means the gateway *can*
   compress — one retry is reasonable; that path costs an extra helper call.
4. `recovery_enabled: false` means retrying identical bytes is pointless.

---

## Verify it

```bash
# nginx accepts the sizes the gateway is configured to accept
docker run --rm -v "$PWD/nginx.conf:/etc/nginx/nginx.conf:ro" \
  --entrypoint nginx nginx:1.29-alpine -t

# a 10 MB request gets JSON, not HTML, and answers in ~ms
python3 -c "import json;open('/tmp/big.json','w').write(json.dumps(
  {'model':'x','messages':[{'role':'user','content':'pad '*700000}]}))"
curl -sS -D- -o- -X POST http://localhost:6130/v1/chat/completions \
  -H 'content-type: application/json' --data-binary @/tmp/big.json | head -20
# expect: HTTP/1.1 413 ... content-type: application/json
#         x-gateway-request-limit-bytes: 8388608 ... {"error":{...}}
```

Tests: `tests/test_body_budget.py` (splitter invariants),
`tests/test_context_recovery.py` (policy),
`tests/test_context_recovery_dispatch.py` (router glue),
`TestRequestBodyLimitMiddleware` in `tests/test_middleware.py`.

## Related

* [docs/ARCHITECTURE.md](ARCHITECTURE.md) — request path through nginx → gateway → backend
* [docs/API_REFERENCE.md](API_REFERENCE.md) — proxy endpoints
* `nginx.conf` — `client_max_body_size` with the coupling comment
* `src/llm_gateway/services/body_budget.py`, `context_recovery.py`,
  `context_recovery_dispatch.py`
