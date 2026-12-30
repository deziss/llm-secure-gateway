# LLM Gateway User Guide

## 1. Authentication & Access

### Admin Dashboard Login
- **URL**: `http://localhost:6130/ui`
- **Default Credentials** (set in `.env`): `admin@example.com` / `admin`
- Login sets an HTTP-only JWT cookie used for all `/admin` API routes.

### Dashboard Refresh Cadences
Configure per card under **Customise → Refresh rate** (cannot go below minimum):

| Card | Default | Minimum | Notes |
| :--- | :--- | :--- | :--- |
| Live Traffic / Edge connectivity | 1s (SSE) | — | Pause/slow via **Live** control |
| Key metrics (headline, alerts, cache, security, health) | 30s | 10s | — |
| Telemetry timeline | 2 min | 1 min | — |
| Top models | 10 min | 5 min | — |
| Spend trajectory | Daily | 1h | Long-duration cache |

### Programmatic Admin Login
```bash
TOKEN=$(curl -s -X POST http://localhost:6130/auth/jwt/login \
  -d "username=admin@example.com&password=admin" | jq -r '.access_token')

curl -X GET http://localhost:6130/admin/backends \
  -H "Authorization: Bearer $TOKEN"
```

---

## 2. Core Entities

| Entity | Purpose |
| :--- | :--- |
| **Backend** | Upstream LLM provider (Ollama, vLLM, llama.cpp, Ray Serve, SGLang, TGI, Triton/TensorRT-LLM, LMDeploy, NVIDIA NIM, KServe, Xinference, LocalAI, OpenAI, Anthropic). Defines `models` and `allowed_endpoints` whitelist. Added dynamically without restart. |
| **Owner** | Logical tenant (`user` or `project`). Required for every API key; aggregates metrics and telemetry across keys. |
| **API Key** | Client credential with `rate_limit_rpm` and `scopes` (e.g., `["chat", "generate"]`). Inherits parent Owner's telemetry grouping. |

- Backend **server type** tells the observability poller where to scrape metrics. For Ray Serve, set **Metrics URL** and/or **Ray dashboard URL** under *Engine metrics*. See [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md#inference-engines-docker--kubernetes-deployments).
- Kubernetes and Docker deployments appear under **Observability → Deployments**.

---

## 3. Configure via API

All steps below are also available in `/ui`. Export `$TOKEN` from Section 1.

### Register a Backend
```bash
# Ollama
curl -X POST http://localhost:6130/admin/backends \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "ollama",
    "base_url": "http://host.docker.internal:11434",
    "backend_type": "ollama",
    "models": ["llama3.2:latest", "mistral:latest"],
    "allowed_endpoints": ["/api/chat", "/api/generate", "/api/tags"]
  }'

# llama.cpp
curl -X POST http://localhost:6130/admin/backends \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "llamacpp-local",
    "base_url": "http://host.docker.internal:8080/v1",
    "backend_type": "llamacpp",
    "models": ["llama-3.1-8b-instruct"],
    "allowed_endpoints": ["/v1/chat/completions", "/v1/models"]
  }'
```

### Create an Owner
```bash
curl -X POST http://localhost:6130/admin/owners \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "my-first-project",
    "name": "My First Project",
    "type": "project",
    "email": "team@example.com"
  }'
```

### Generate an API Key
Save the returned `api_key` immediately — it cannot be retrieved again.

```bash
curl -X POST http://localhost:6130/admin/keys \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "owner": "my-first-project",
    "scopes": ["chat", "models"],
    "rate_limit_rpm": 60
  }'
```

> **Rate limit hierarchy (key → project → gateway):** Omitted limits inherit the project's (`PATCH /admin/projects/{id}` accepts `rate_limit_rpm`, `rate_limit_tpm`, `max_concurrency`, shared across all project keys), then `DEFAULT_RATE_LIMIT_RPM` (`60`). `0` = unlimited at that tier.

---

## 4. Proxying LLM Requests

Authenticate with either `Authorization: Bearer sk-gateway-...` or `X-API-Key: sk-gateway-...`.

- **Direct Routing (`/direct/{backend_name}/...`)** — Targets a named backend explicitly. Required for endpoints without a JSON `model` field (e.g., `GET`).
  ```bash
  curl -X GET http://localhost:6130/direct/ollama/api/tags \
    -H "Authorization: Bearer $GATEWAY_API_KEY"
  ```
- **Dynamic Provider Routing (`/{provider_type}/...`)** — Matches a backend by the payload's `model` field.
  ```bash
  curl -X POST http://localhost:6130/ollama/api/chat \
    -H "Authorization: Bearer $GATEWAY_API_KEY" \
    -H "Content-Type: application/json" \
    -d '{"model": "llama3.2:latest", "messages": [{"role": "user", "content": "Hello!"}]}'
  ```

For full Ollama endpoint mappings, see [docs/gateway_ollama_endpoints.md](docs/gateway_ollama_endpoints.md).

---

## 5. Bring Your Own Key (BYOK)

Store an Owner's upstream provider key (encrypted with `FERNET_KEY`); the gateway injects it on matching requests.

```bash
curl -X POST http://localhost:6130/admin/owners/my-first-project/keys \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"provider": "openai", "key": "sk-proj-YOUR-OPENAI-KEY"}'
```

---

## 6. Features & Admin Views

| Feature | URL | Notes |
| :--- | :--- | :--- |
| **Telemetry (Arize Phoenix)** | `http://localhost:6006` | Captures prompts, outputs, TTFT, streaming latency, token usage grouped by Owner ID. See [TELEMETRY_GUIDE.md](TELEMETRY_GUIDE.md). |
| **Model Arena** | `http://localhost:6130/admin/view/playground/compare` | Side-by-side comparison with backend filter, searchable model selector, TTFT, total latency, tokens/sec, markdown/code rendering. |
| **Financial Governance** | `http://localhost:6130/admin/view/spend` | Set `monthly_budget_usd` per Owner or API Key (exceeding returns HTTP `429`). Built-in per-token cost metering. |
| **Model Aliases & Failover** | `http://localhost:6130/admin/view/aliases` | Map virtual names (e.g., `smart-model` → `llama-3.3-70b` on `vllm-node1`) with fallback chains on `429` or `5xx`. |

---

## 7. Troubleshooting

### Upstream `500 Upstream Err` / `502 Bad Gateway` / `httpx.ReadError`
- **Symptom**: Abrupt failure in 20–50ms (0 tokens) with `httpx.ReadError: [Errno 104] Connection reset by peer` or `exceptions must derive from BaseException`.
- **Causes & Built-in Mitigations**:
  - **Non-ASCII / typographic Unicode** (`—`, curly quotes, `→`, `≤`, `≥`) in coding-agent prompts resetting C++/vLLM parsers → gateway encodes JSON via `ensure_ascii=True` (`serialize_json_body()`).
  - **Agent history replay** containing `reasoning`, `reasoning_content`, `cot_id`, or `cot_summary` breaking Jinja chat templates → gateway strips non-standard reasoning fields and validates `tool_calls`.
  - **Hop-by-hop headers** (e.g., `Connection: close`, RFC 7230/9110) poisoning HTTPX keep-alive pools → stripped automatically.
  - **Uvicorn 5s keepalive mismatch** → gateway uses 4s keepalive expiry and retries transient resets.
- **Verify**:
  ```bash
  docker exec -it llm-gateway curl -v http://<vllm-host>:<port>/health

  curl -N http://localhost:6130/v1/chat/completions \
    -H "Authorization: Bearer <your-api-key>" \
    -H "Content-Type: application/json" \
    -d '{"model": "qwen3.8-flash-next", "messages": [{"role": "user", "content": "Hello"}], "stream": true}'
  ```

### Empty Admin Tables (`/admin/view/servers`, `/admin/view/projects`)
- **Cause**: Stale browser cache missing `GatewayTable` shims.
- **Fix**: Hard refresh (`Ctrl+Shift+R` / `Cmd+Shift+R`) or clear site cache. In DevTools (`F12`), confirm static scripts return `200`/`304` with `?v={{ asset_v }}`.

### `413 Request Entity Too Large` (sometimes wrapped as `502 … 413 <html>`)
- **Cause**: Body exceeded nginx `client_max_body_size` (returns HTML) or gateway `MAX_REQUEST_BYTES` (returns JSON).
- **Fix**: Raise both keeping `nginx client_max_body_size >= MAX_REQUEST_HARD_BYTES >= MAX_REQUEST_BYTES`, then run `docker compose up -d`. Optionally set `CONTEXT_RECOVERY_ENABLED=true` with a cheap `CONTEXT_RECOVERY_MODEL` (opt-in, lossy). Clients should trim payload rather than retrying as-is. See [docs/REQUEST_SIZE_LIMITS.md](docs/REQUEST_SIZE_LIMITS.md).

### Circuit Breaker Tripping
- **Symptom**: `502 Bad Gateway: Circuit breaker OPEN for backend...` or `Model is quarantined for XX seconds`.
- **Fix**: Check backend `/health`. Breakers auto-recover via half-open probes; quarantines expire after 30s (`5xx`) or 60s (timeouts).

### Timestamps & Timezones
- Database records, audit logs, and API responses use UTC ISO 8601 (`+00:00` or `Z`). The Admin UI converts them to browser local time via `window.parseIsoDate()` (full localized date/time shown on hover).
