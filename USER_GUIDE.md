# LLM Gateway User Guide

Welcome to the LLM Gateway! This guide covers everything you need to know about navigating the Admin UI, managing tenants (owners), securing your LLM backends, and making API requests through the gateway.

---

## 1. Authentication & Access

### Admin Dashboard Login

The gateway provides a full web interface for administration.

- **URL**: `http://localhost:6130/ui` (or your production URL)
- **Default Credentials** (configurable via `.env`):
  - Email: `admin@example.com`
  - Password: `admin`

Once logged in, you will receive a JWT token stored in an HTTP-only cookie, allowing you to access all `/admin` API routes either through the UI or directly via scripts.

### Dashboard Refresh Cadences

Each dashboard card refreshes on its own clock instead of the whole page reloading every 30 seconds:

- **Live Traffic / Edge connectivity** stream over SSE every second (pause or slow them with the **Live** control).
- **Key metrics** (headline, alerts, cache, security, health) refresh every 30s by default; minimum 10s.
- **Telemetry timeline** refreshes every 2 min; minimum 1 min.
- **Top models** refreshes every 10 min; minimum 5 min.
- **Spend trajectory** refreshes daily by default (minimum 1h) and is served from a long-duration cache — historical days never change.

Pick any of these rates (never faster than the card's minimum) under **Customise → Refresh rate**.

### Programmatic Admin Login

If you are scripting admin actions, you can retrieve an access token via the API:

```bash
TOKEN=$(curl -s -X POST http://localhost:6130/auth/jwt/login \
  -d "username=admin@example.com&password=admin" | jq -r '.access_token')

# Use it in subsequent requests
curl -X GET http://localhost:6130/admin/backends \
  -H "Authorization: Bearer $TOKEN"
```

---

## 2. Platform Concepts

The gateway relies on three core entities to secure and route traffic: **Backends**, **Owners**, and **API Keys**.

### Backends

A Backend (model server) is an upstream LLM provider (e.g., a local Ollama instance, vLLM, llama.cpp, Ray Serve, SGLang, TGI, Triton / TensorRT-LLM, LMDeploy, NVIDIA NIM, KServe, Xinference, LocalAI, or an external provider like OpenAI/Anthropic).

- Pick the engine as the **server type**: it decides where the observability poller reads metrics. For Ray Serve set **Metrics URL** (Ray metrics export port) and/or **Ray dashboard URL** under *Engine metrics*. See [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md#inference-engines-docker-and-kubernetes-deployments).
- Models deployed on Kubernetes or in Docker are tracked on **Observability → Deployments**.

- You must create a backend to tell the gateway where to route traffic.
- Backends define **allowed endpoints** (whitelist) and supported **models**.
- Backends can be added dynamically without restarting the gateway.

### Owners (Tenancy)

Owners represent the logical tenants in the gateway. An Owner can be a specific User (`user`) or a broader Project scope (`project`).

- **All API Keys must belong to an Owner.**
- Owners allow you to track aggregated metrics (like token counts or Phoenix telemetry) across all keys belonging to that project/user.

### API Keys

API Keys are the tokens clients use to access the gateway.

- They are scoped with **RPM (Requests Per Minute)** limits.
- They can be restricted to specific **scopes** (e.g., `["chat", "generate"]`).
- They inherit the telemetry grouping of their parent Owner.

---

## 3. Configuring the Gateway via API

While you can perform all these actions in the Admin UI (`/ui`), below are the curl commands for automation. Ensure you have your `$TOKEN` from the login step.

### Step 3a: Create an LLM Backend

Tell the gateway where your models live. Here, we register a local Ollama instance.

```bash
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
```

```bash
# Register a local llama.cpp server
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

### Step 3b: Create an Owner

Register a tenant (e.g., a new project that needs LLM access).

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

### Step 3c: Generate an API Key

Generate a key for the new owner. Save the resulting `api_key` securely; you cannot view it again.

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

> **Rate limits resolve key → project → gateway.** Omit a limit to inherit the project's
> (`PATCH /admin/projects/{id}` also takes `rate_limit_rpm`, `rate_limit_tpm` and
> `max_concurrency`, and those count everything the project's keys do together); a blank
> project limit falls back to the gateway default (`DEFAULT_RATE_LIMIT_RPM`, 60). `0`
> means unlimited at that tier.

---

## 4. Making LLM Requests (Proxying)

Once you have an API Key (e.g., `sk-gateway-xxx...`), you can make requests to the gateway exactly as you would to the upstream provider!

For authentication, you can pass your API key in one of two ways:

- **Header**: `Authorization: Bearer sk-gateway-...`
- **Header**: `X-API-Key: sk-gateway-...`

### V2 Routing Strategies

The LLM Gateway uniquely supports two forms of routing.

#### 1. Direct Routing (`/direct/{backend_name}/...`)

Use Direct Routing when you want to explicitly target a registered backend by its exact `name` (e.g., "ollama"). This is required for endpoints that do not specify a model in a JSON payload (like `GET` requests).

```bash
# Example: List available models explicitly from your "ollama" backend
curl -X GET http://localhost:6130/direct/ollama/api/tags \
  -H "Authorization: Bearer $GATEWAY_API_KEY"
```

#### 2. Dynamic Provider Routing (`/{provider_type}/...`)

Use Dynamic Provider Routing when you want the gateway to automatically find the best backend based on the `model` specified in your JSON payload.

```bash
# Example: Standard chat request.
# The gateway reads "llama3.2:latest", finds an "ollama" type backend that supports it, and routes it.
curl -X POST http://localhost:6130/ollama/api/chat \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "llama3.2:latest",
    "messages": [
      {
        "role": "user",
        "content": "Hello! How are you?"
      }
    ]
  }'
```

> **Note:** For a full reference of Ollama endpoints mapped through the gateway, please see [`docs/gateway_ollama_endpoints.md`](docs/gateway_ollama_endpoints.md).

---

## 5. Bring Your Own Key (Provider Keys)

Instead of the gateway paying for inference or routing to local models, you can configure an Owner to bring their own public API key (e.g., an OpenAI API key).

- These keys are encrypted in the database using the `FERNET_KEY`.
- When the owner makes a request to the OpenAI endpoint, the gateway injects their specific provider key into the upstream request.

### Adding a Provider Key

```bash
curl -X POST http://localhost:6130/admin/owners/my-first-project/keys \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "openai",
    "key": "sk-proj-YOUR-OPENAI-KEY"
  }'
```

---

## 6. Telemetry & Observability

If enabled in your `.env`, all requests routed through the gateway are automatically captured as standard OpenTelemetry traces via Arize Phoenix.

- You can view the live telemetry dashboard at **`http://localhost:6006`**
- Traces capture input prompts, output responses, time-to-first-token, streaming latency, and exact token usage.
- Telemetry streams are dynamically grouped into projects matching your Owner IDs.

For deep-dive documentation on tracing, OpenInference specs, and troubleshooting metrics, please see the [`TELEMETRY_GUIDE.md`](TELEMETRY_GUIDE.md).

---

## 7. Side-by-Side Model Arena

The Model Arena allows operators and developers to compare responses and latency between two different models side-by-side using identical prompts.

- **URL**: `http://localhost:6130/admin/view/playground/compare`
- **Backend Filter**: Choose any registered backend (e.g. `vllm-node1`, `ollama`) to isolate models by provider or server.
- **Searchable Model Selector**: Live instant search through model lists.
- **Metrics Evaluated**:
  - Time to First Token (TTFT)
  - Total Completion Latency
  - Token Generation Speed (tokens/sec)
  - Response text rendering with full markdown and code highlighting

---

## 8. Financial Governance & Spend Quotas

The gateway enforces strict financial governance to avoid surprise bills from upstream LLM providers.

- **URL**: `http://localhost:6130/admin/view/spend`
- **Budget Caps**: Set `monthly_budget_usd` on an Owner or API Key. When exceeded, the gateway returns HTTP `429 Too Many Requests` with a budget exhaustion message.
- **Model Cost Metering**: Built-in per-token pricing table tracks prompt and completion token expenditures by Model and Owner in real time.

---

## 9. Model Aliases & Cross-Provider Failover

Virtual model names decouple client code from specific provider infrastructure.

- **URL**: `http://localhost:6130/admin/view/aliases`
- **Virtual Aliases**: Map client model requests like `smart-model` to `llama-3.3-70b` on `vllm-node1`.
- **Failover Chains**: Define prioritized fallback targets to automatically retry queries against backup models or providers on 429 rate limits or 5xx server errors.

---

## 10. Troubleshooting Common Issues

### Upstream 500 Upstream Err / 502 Bad Gateway / `httpx.ReadError`
- **Symptom**: Requests fail abruptly with `502 Bad Gateway` or `500 Upstream Err` in Live Traces with very low duration (20ms–50ms, 0 tokens generated), accompanied by `httpx.ReadError: [Errno 104] Connection reset by peer` or `exceptions must derive from BaseException` in gateway container logs.
- **Root Causes & Gateway Mitigations**:
  - **Non-ASCII / Typographic Unicode Characters**: Coding agents (VS Code Copilot SDK, Cline, Roo Code) dispatch system prompts and tool schemas containing typographical characters (em-dashes `—`, curly quotes `“` `”`, directional arrows `→`, math operators `≤`, `≥`). When passed as raw multi-byte UTF-8, upstream tokenizers and C++ HTTP parsers in vLLM or llama.cpp abruptly reset the TCP connection. The gateway applies `ensure_ascii=True` (`serialize_json_body()`) to safely encode all non-ASCII characters as `\uXXXX` sequences.
  - **Coding Agent History Replay**: Multi-turn coding sessions often replay earlier model output containing provider-specific chain-of-thought metadata (`reasoning`, `reasoning_content`, `cot_id`, `cot_summary`). These attributes cause vLLM's Jinja chat template rendering to crash and reset the socket. The gateway strips non-standard reasoning fields and validates `tool_calls` structure prior to upstream forwarding.
  - **Hop-by-Hop Header Poisoning**: Incoming client requests containing `Connection: close` or hop-by-hop headers per RFC 7230/9110 can close persistent keep-alive sockets in the HTTPX connection pool. The gateway automatically strips these headers before dispatching to backend servers.
  - **Uvicorn Keepalive Mismatch**: Upstream vLLM default keepalive timeout is often 5s. If the client pool keeps connections alive longer, upstream silently resets idle connections. The gateway uses a 4s keepalive expiry and retries transient connection resets with fresh connections.
- **Diagnostic Verification**:
  ```bash
  # Test upstream vLLM health directly from gateway container:
  docker exec -it llm-gateway curl -v http://<vllm-host>:<port>/health

  # Test completions through gateway:
  curl -N http://localhost:6130/v1/chat/completions \
    -H "Authorization: Bearer <your-api-key>" \
    -H "Content-Type: application/json" \
    -d '{"model": "qwen3.8-flash-next", "messages": [{"role": "user", "content": "Hello"}], "stream": true}'
  ```

### Admin Tables Appear Empty (`/admin/view/servers` or `/admin/view/projects`)
- **Symptom**: The table frame and headers render normally, but no data rows or search filter input appear.
- **Root Cause & Resolution**:
  - **Stale Browser Disk Cache**: Browsers may retain cached older Javascript bundles that lack compatibility shims for zero-dependency `GatewayTable`.
  - **Fix**: Perform a hard refresh (**Ctrl + Shift + R** on Windows/Linux or **Cmd + Shift + R** on macOS) or clear site cookies/cache.
  - **Verification**: Check developer console (`F12`) — ensure all static scripts resolve with status 200/304 and contain query parameter `?v={{ asset_v }}`.

### `413 Request Entity Too Large` (often seen as `502 … 413 <html>` by agents)
- **Symptom**: An agent or IDE client fails with `413` after a long prompt, sometimes wrapped as `Failed to get response … 502 … 413 <html><title>413 Request Entity Too Large</title>` and retried several times.
- **Root Cause**: The request body is larger than a size limit. There are two, and the first one to answer wins: nginx's `client_max_body_size` (which replies with an HTML page before the gateway is ever involved) and the gateway's own `MAX_REQUEST_BYTES`.
- **Resolution**:
  - Raise both together and keep the order `nginx client_max_body_size >= MAX_REQUEST_HARD_BYTES >= MAX_REQUEST_BYTES`, then `docker compose up -d`. The gateway now answers oversized requests with a JSON error (never HTML), so clients surface a readable message.
  - Optionally enable `CONTEXT_RECOVERY_ENABLED=true` with a cheap `CONTEXT_RECOVERY_MODEL`: the gateway then digests the older part of the conversation and retries the request. It is opt-in and lossy by design.
  - Client-side, treat `413` as non-retryable-as-is: trim images/files or older turns before resending.
  - Full details, config table and verification commands: **[docs/REQUEST_SIZE_LIMITS.md](docs/REQUEST_SIZE_LIMITS.md)**.

### Circuit Breaker Tripping Prematurely
- **Symptom**: Requests return `502 Bad Gateway: Circuit breaker OPEN for backend...` or `Model is quarantined for XX seconds`.
- **Resolution**:
  - Check the backend health and verify the endpoint responds to `/health`.
  - The circuit breaker auto-recovers via half-open probe requests once the backend stabilizes.
  - Model quarantines expire automatically after 30 seconds for 5xx errors or 60 seconds for timeouts.

### Timestamps & Local Timezone Rendering
- **Behavior**: All gateway database records, audit logs, and API responses persist and transmit timestamps in unambiguous UTC ISO 8601 (`+00:00` or `Z`).
- **UI Localization**: The gateway admin interface automatically parses all UTC timestamps via `window.parseIsoDate()` and renders them in the viewer's local browser timezone (e.g. `13:36:40` in IST / UTC+05:30) across Live Traces, Trace Waterfall details, Dashboard charts, Users (`Joined`, `Last Login`), Audit history, and Settings. Hovering over any timestamp reveals the complete localized date and time tooltip.


