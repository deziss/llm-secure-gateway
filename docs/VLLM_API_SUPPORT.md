# vLLM Native API Support

vLLM native APIs are proxied through `/direct/{backend_name}/{endpoint}` with Bearer auth (`Authorization: Bearer sk-gateway-{token}`).

## Endpoint Status

| Endpoint | Method | Status | HTTP | Notes |
|---|---|---|---|---|
| `/health` | GET | Supported | 200 | Health check (`{}`) |
| `/metrics` | GET | Supported | 200 | Prometheus text format |
| `/tokenize` | POST | Supported | 200 | Encode prompt → `{count, max_model_len, tokens, token_strs}` |
| `/detokenize` | POST | Supported | 200 | Decode tokens → `{prompt}` |
| `/v1/models` | GET | Supported | 200 | OpenAI model list |
| `/v1/completions` | POST | Supported | 200 | OpenAI completions |
| `/v1/chat/completions` | POST | Supported | 200 | OpenAI chat completions |
| `/v1/embeddings` | POST | Supported | 200 | Embeddings (if enabled) |
| `/v1/audio/transcriptions` | POST | Supported | 200 | Audio transcription (if enabled) |
| `/v1/audio/translations` | POST | Supported | 200 | Audio translation (if enabled) |
| `/generate` | POST | Needs verification | 404 | Direct vLLM generation |

## Active Cluster: `vllm-node1`

- **Endpoint:** `http://192.0.2.42:8000` | **Name:** `vllm-node1` | **Type:** `VLLM`

| Model | Type | Endpoint |
|---|---|---|
| `llama-3.1-8b` | Chat / Text | `/v1/chat/completions` |
| `qwen-2.5-14b` | Chat / Text | `/v1/chat/completions` |
| `llama-3.3-70b` | Large Reasoning | `/v1/chat/completions` |
| `llama-4-scout` | Lightweight Reasoning | `/v1/chat/completions` |
| `llava-1.6-34b` | Multimodal | `/v1/chat/completions` |
| `nemotron-3-nano-30b-a3b` | Chat / CoT | `/v1/chat/completions` |
| `bge-m3` | Vector Embeddings (1024-d) | `/v1/embeddings` |
| `qwen-3-30b-a3b` | Chat / CoT | `/v1/chat/completions` |

## Quick Test Examples

Base URL: `http://localhost:6130` with `-H "Authorization: Bearer sk-gateway-YOUR_KEY"`.

```bash
# Chat completion (standard federated route)
curl -X POST http://localhost:6130/v1/chat/completions \
  -H "Authorization: Bearer sk-gateway-YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"llama-3.1-8b","messages":[{"role":"user","content":"Explain quantum computing briefly."}],"max_tokens":256,"temperature":0.7}'

# Embeddings
curl -X POST http://localhost:6130/v1/embeddings \
  -H "Authorization: Bearer sk-gateway-YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"bge-m3","input":"Semantic search sentence to embed."}'

# Direct native endpoints (replace vLLM-example with backend name)
curl http://localhost:6130/direct/vLLM-example/health -H "Authorization: Bearer sk-gateway-YOUR_KEY"
curl http://localhost:6130/direct/vLLM-example/metrics -H "Authorization: Bearer sk-gateway-YOUR_KEY"
curl http://localhost:6130/direct/vLLM-example/v1/models -H "Authorization: Bearer sk-gateway-YOUR_KEY"

curl -X POST http://localhost:6130/direct/vLLM-example/tokenize \
  -H "Authorization: Bearer sk-gateway-YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"qwen3.5-27b","prompt":"Hello world"}'

curl -X POST http://localhost:6130/direct/vLLM-example/detokenize \
  -H "Authorization: Bearer sk-gateway-YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"qwen3.5-27b","tokens":[1,2,3,4,5]}'

curl -X POST http://localhost:6130/direct/vLLM-example/v1/completions \
  -H "Authorization: Bearer sk-gateway-YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"qwen3.5-27b","prompt":"Q: What is 2+2?\nA:","max_tokens":50}'

curl -X POST http://localhost:6130/direct/vLLM-example/v1/chat/completions \
  -H "Authorization: Bearer sk-gateway-YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"qwen3.5-27b","messages":[{"role":"user","content":"Say hello"}],"max_tokens":50}'
```

## Defaults & Configuration

Enabled by default: model federation (`/v1/models`, `/api/tags`), per-key rate limiting, OpenTelemetry/Phoenix telemetry, security headers, RBAC scopes, fallback URLs, circuit breaker, HTTP streaming.

```yaml
name: vLLM-example
base_url: http://vllm-server:8000
backend_type: vllm
models:
  - qwen3.5-27b
allowed_endpoints:
  - "*"  # or restrict to /v1/*, /tokenize, /metrics, etc.
```

```bash
ENABLE_MODEL_FEDERATION=true
ENABLE_EXPERIMENTAL_ROUTING=false
ENABLE_RETRY_BACKOFF=false
```

## Troubleshooting

- **404:** confirm backend is configured, `allowed_endpoints` permits the path, and vLLM exposes it.
- **429:** check API key `rate_limit_rpm`.
- **502 / `httpx.ReadError` (immediate reset in 0.02–0.04s, `[Errno 104]`):**
  - **Multibyte UTF-8:** typographic chars (`—`, `“`, `”`, `→`, `≤`, `≥`) can crash vLLM's parser; gateway uses `serialize_json_body()` with `ensure_ascii=True`.
  - **Non-standard reasoning history:** fields like `reasoning`, `reasoning_content`, `cot_id`, `cot_summary` can break Jinja templates; gateway strips them and normalizes stringified `tool_calls` in `normalize_backend_payload()`.
  - **Hop-by-hop headers:** `Connection: close` and hop-by-hop headers are stripped per RFC 7230/9110.
  - **Uvicorn 5s keepalive:** gateway sets `keepalive_expiry=4.0s` and retries dropped sockets with fresh connections.
  - Also verify `curl -v http://<vllm-host>:<port>/health`, circuit breaker logs (`Circuit breaker OPEN for backend...`), and firewall rules.

## Next Steps

- [ ] Verify/enable `/generate` if exposed by the backend
- [ ] Optional dedicated routes for vLLM native APIs
- [ ] Configure multi-backend model federation and Grafana dashboards
