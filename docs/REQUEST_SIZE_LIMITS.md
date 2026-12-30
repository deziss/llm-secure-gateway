# Request Size Limits & Context Recovery

Agents resend their full running context (system prompt, tool schemas, prior tool results) on every turn, easily hitting 1–10 MB. When nginx rejects the body, agents see an unparseable HTML `413` instead of JSON and retry blindly.

## Two Coupled Limits

| Layer | Setting | Default | Over-Limit Response |
| :--- | :--- | :--- | :--- |
| nginx (`nginx.conf`) | `client_max_body_size` | **1 MB** (`20m` in repo) | `413` + **HTML** (blocks gateway) |
| Gateway | `MAX_REQUEST_BYTES` | 8 MB | `413` + **JSON** |

Keep them ordered:

```text
nginx client_max_body_size  >=  MAX_REQUEST_HARD_BYTES  >=  MAX_REQUEST_BYTES
```

## Gateway Behaviour

### 1. Structured JSON `413`

`RequestBodyLimitMiddleware` (`src/llm_gateway/middleware.py`) guards `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/messages`, `/api/chat`, `/api/generate`, and `/api/v1/embeddings`. Over-limit requests are rejected in ~1 ms from `Content-Length` (no body buffered) with `X-Gateway-Request-Limit-Bytes: 8388608`:

```json
{
  "error": {
    "message": "Request body is 10.68 MB, over the gateway limit of 8.00 MB. ...",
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

File/knowledge upload endpoints keep their own multipart limits.

### 2. Context Recovery (Optional, Default Off)

With `CONTEXT_RECOVERY_ENABLED=true`, oversized OpenAI-shaped payloads (`/v1/chat/completions` and Ollama-compat routes) are compressed instead of rejected:

1. `services/body_budget.py` splits history into digest chunks; each keeps system/developer instructions, and the final chunk keeps the live turn verbatim.
2. A helper model summarizes each chunk (`temperature=0.1`, `<= SUMMARY_TOKENS`).
3. Final request = instructions + concatenated notes + verbatim live turn.

Also triggers once in-place when upstream returns `413` or a `maximum context length ...` `400`/`422`; failures leave the original response intact. Anthropic `/v1/messages` gets the JSON `413` guard but is **not** auto-compressed (block arrays / `cache_control` / top-level `system`).

**Recovery is lossy.** Enable only where summaries beat failure; leave off where every token is load-bearing. Compressed responses are never cached under the original prompt's key.

| Header | Meaning |
| :--- | :--- |
| `X-Gateway-Context-Recovery` | `split` when compressed |
| `X-Gateway-Context-Digests` | Helper calls made |
| `X-Gateway-Context-Lossy` | `true` if older turns were dropped to fit |

## Context Window Overflow Order

Separate from the byte budget: `prompt + max_tokens` vs. the model's window, resolved from `model_options[model].max_context`, upstream `GET /v1/models` `max_model_len` (cached 5 min), or a parsed context-length `400` (cached 30 min). Pre-flight checks apply a 3% safety margin (chars/4 estimate); unknown windows are not pre-empted.

Strategies run in order, each at most once (`X-Gateway-Context-Strategy: none` skips 1–3):

1. **Fallback:** route to `model_options[model].context_fallback` if its window is known larger. Header: `X-Gateway-Context: fallback:<model>`.
2. **Middle trim (opt-in):** `CONTEXT_TRIM_ENABLED=true` or `X-Gateway-Context-Strategy: trim`. Keeps system/developer messages, first user turn, and newest turns; drops oldest middle turns (tool call + result pairs together) and inserts `[gateway: N earlier messages omitted to fit the context window]`. Header: `X-Gateway-Context: trimmed:<n>`.
3. **Digest (opt-in):** map-reduce above when `CONTEXT_RECOVERY_ENABLED=true` or `X-Gateway-Context-Strategy: digest`. Header: `X-Gateway-Context-Recovery: split`.
4. **Clear `400` error:** `code: "context_length_exceeded"`, `type: "invalid_request_error"`, `param: "messages"` (or Anthropic `{"type":"error","error":{"type":"invalid_request_error","message":...}}` on `/v1/messages`).

`max_tokens` alone exceeding the window is rejected, not clamped.

## Configuration

`CONTEXT_RECOVERY_*` and `CONTEXT_TRIM_ENABLED` can be set in Admin **Settings** (`SystemSettings` wins over env). `MAX_REQUEST_*` are env-only and require `docker compose up -d` (not `docker restart`).

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `MAX_REQUEST_BYTES` | `8388608` | Inference JSON budget |
| `MAX_REQUEST_HARD_BYTES` | `33554432` | Absolute ceiling even with recovery on; must be `<=` nginx `client_max_body_size` |
| `CONTEXT_RECOVERY_ENABLED` | `false` | Set in env **and** Settings (middleware reads env only) |
| `CONTEXT_RECOVERY_MODEL` | *(empty)* | Helper model for digests; empty = target model |
| `CONTEXT_RECOVERY_MAX_CHUNKS` | `12` | Max digest calls; oldest context dropped first when exceeded |
| `CONTEXT_RECOVERY_SUMMARY_TOKENS` | `512` | `max_tokens` per digest call |
| `CONTEXT_TRIM_ENABLED` | `false` | Opt-in middle trim (Settings wins over env) |

**Helper model:** pick a fast, warmed, non-reasoning OpenAI-compatible model registered in the gateway (e.g. `qwen2.5:7b-instruct`, `llama3.1:8b-instruct`, `phi3.5`, or a mini/nano/flash tier). Avoid flagship or reasoning-enabled models.

## Client Handling on `413`

- Do **not** retry identical bytes when `recovery_enabled: false`; use `limit_bytes` as the budget and trim old tool outputs / history.
- `error.code == "context_recovery_available"` permits one retry (incurs helper digest calls).

## Verification & Tests

```bash
# Validate nginx config
docker run --rm -v "$PWD/nginx.conf:/etc/nginx/nginx.conf:ro" \
  --entrypoint nginx nginx:1.29-alpine -t

# Confirm 10 MB body returns JSON 413 with limit header
python3 -c "import json;open('/tmp/big.json','w').write(json.dumps(
  {'model':'x','messages':[{'role':'user','content':'pad '*700000}]}))"
curl -sS -D- -o- -X POST http://localhost:6130/v1/chat/completions \
  -H 'content-type: application/json' --data-binary @/tmp/big.json | head -20
```

Tests: `tests/test_body_budget.py`, `tests/test_context_recovery.py`, `tests/test_context_recovery_dispatch.py`, `TestRequestBodyLimitMiddleware` in `tests/test_middleware.py`.

Related: [ARCHITECTURE.md](ARCHITECTURE.md) · [API_REFERENCE.md](API_REFERENCE.md) · `nginx.conf` · `src/llm_gateway/services/{body_budget,context_recovery,context_recovery_dispatch}.py`
