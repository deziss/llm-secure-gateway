# LLM Secure Gateway

[![Version](https://img.shields.io/badge/version-3.6.0-blue.svg)](pyproject.toml)
[![Python](https://img.shields.io/badge/python-3.14+-3776AB.svg?logo=python&logoColor=white)](Dockerfile)
[![License](https://img.shields.io/badge/license-AGPL--3.0-green.svg)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.168.3+-009688.svg?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Docker](https://img.shields.io/badge/docker-ready-2496ED.svg?logo=docker&logoColor=white)](docker-compose.yml)
[![Tests](https://img.shields.io/badge/tests-2941%20passing-brightgreen.svg)](tests/)
[![CI](https://github.com/deziss/llm-secure-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/deziss/llm-secure-gateway/actions/workflows/ci.yml)
[![Docker Publish](https://github.com/deziss/llm-secure-gateway/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/deziss/llm-secure-gateway/actions/workflows/docker-publish.yml)

<p align="center">
  <img src="assets/dashboard.png" alt="The LLM Secure Gateway operations dashboard in dark mode: KPI cards, the Models-by-status fleet board with Models/Servers tabs, 24-hour inference telemetry, live traffic, spend trajectory and GPU utilisation" width="720" />
  &nbsp;
  <img src="assets/dashboard-mobile.png" alt="The same operations dashboard on a phone with the brand header: KPI cards stacked over the fleet board and charts" width="190" />
  <br />
  <em>The operations dashboard on desktop and on a phone, dark theme. Every panel refreshes at least every 10 seconds by default (1 s on the live views). Screenshots use demo data.</em>
</p>

<p align="center">
  <img src="assets/reports.png" alt="The Reports page: range picker (1 h, 24 h, 7 d, 30 d, Custom), memory unit switch, LLM narrator selector, traffic/GPU/host tabs and a Download PDF button" width="720" />
  <br />
  <em>Observe › Reports — server, model, GPU and memory report with a custom date/time range; the PDF is narrated by one of your own gateway models (tables-only fallback).</em>
</p>

**LLM Secure Gateway** is an enterprise-grade, multi-tenant AI reverse proxy and governance layer for local and cloud Large Language Models. It provides virtualized API key management, granular role-based access control (RBAC), intelligent cross-provider failover, PII sanitization, and full-stack observability with OpenTelemetry and Arize Phoenix.

Supports **Ollama**, **vLLM**, **llama.cpp**, **Ray Serve**, **SGLang**, **TGI**, **Triton / TensorRT-LLM**, **LMDeploy**, **NVIDIA NIM**, **KServe**, **Xinference**, **LocalAI**, **OpenAI**, **Anthropic Claude**, **Google Gemini**, **Groq**, and custom OpenAI-compatible backends — each self-hosted engine with its own metrics scraper.

---

## What problem does this solve?

Handing raw provider keys to every application is how teams lose control of their LLM spend and their data. This gateway sits between your applications and your models so that:

| Without a gateway | With LLM Secure Gateway |
| :--- | :--- |
| Every app holds a real OpenAI/Anthropic key | Apps hold scoped virtual keys; real credentials stay encrypted at rest |
| No idea who spent what | Per-tenant spend, token and quota tracking with budget ceilings |
| One provider outage takes you down | Prioritized fallback chains across providers, with per-model quarantining |
| Prompts leave with PII intact | Regex and rule-based PII scrubbing before the request reaches the model |
| No audit trail | OpenTelemetry traces, Prometheus metrics and an audit log per request |

It speaks the **OpenAI** and **Ollama** wire protocols, so most clients need only a changed base URL — no SDK rewrite.

> **Runs fully offline.** Since v0.10.0 every front-end asset is vendored in the image and the Content-Security-Policy is `'self'`-only. The admin UI works unchanged on air-gapped hosts and behind egress proxies, with zero outbound requests from the browser.

---

## Table of Contents

- [What problem does this solve?](#what-problem-does-this-solve)
- [Highlights & Capabilities](#highlights--capabilities)
- [Architecture Overview](#architecture-overview)
- [Quick Start](#quick-start)
- [Client Usage Examples](#client-usage-examples)
- [Configuration Reference](#configuration-reference)
- [Documentation Directory](#documentation-directory)
- [Contributing](#contributing)
- [Plans & Feature Gating](#plans--feature-gating-licencia)
- [License](#license)

---

## Highlights & Capabilities

### 🚀 High-Performance Multi-Backend Routing
- **Universal Provider Support**: Route requests to Ollama, vLLM clusters, llama.cpp servers, OpenAI, Anthropic, Google Gemini, Groq, or custom self-hosted endpoints.
- **Cost & Capacity `"auto"` Model Optimizer**: Requests targeting `model="auto"` (or `smart-route` / `auto-router`) are scored across cost, latency, quality, and capacity headroom (`balanced`, `cost_first`, `latency_first`, `quality_first`, `custom` presets plus per-project overrides) while enforcing context-window, tool-calling, vision, and tenant budget constraints (`/admin/optimizer/*`, **Aliases** page, `X-Gateway-Optimizer` header).
- **Queue-Aware & Least-Busy Dynamic Routing**: Real-time traffic balancing across model replicas factoring in in-flight request counts from `LiveStats`, capacity weights, and rolling latency.
- **APC-Safe Context Compaction & 90s Empty-Reply Recovery**: In `compact` and `hybrid` modes, Redis Context Manager (`context/manager.py`) defers Tier-1 tool-result clearing until utilization reaches `CONTEXT_BG_SUMMARY_PCT` (`55%`, keeping `CONTEXT_KEEP_RECENT_TOOL_PAIRS=12` in `docker-compose.prod.yml`) so vLLM's Automatic Prefix Cache (APC) stays intact across normal turns. Streaming empty-reply recovery (`services/empty_reply_recovery.py`) peeks up to `EMPTY_REPLY_PEEK_MAX_S=90` s, extracts `<think>`-only blocks, and injects `chat_template_kwargs: {"enable_thinking": false}` on vLLM replays when reasoning produced no visible text.
- **Native Anthropic Protocol**: Direct `/v1/messages` and `/messages` endpoint supporting Claude Code, Cursor, Cline, and Anthropic SDKs with bidirectional translation to OpenAI/vLLM backends.
- **Protocol Translation**: Bidirectionally converts between OpenAI and Anthropic formats, including automatic `<think>` reasoning tag filtering.
- **Images & Audio for Text-Only Models**: a vision model describes screenshots, a speech model transcribes `input_audio` and a TTS model speaks the answer (`message.audio`), so a text-only coding model works with agents that attach images or voice. If a text-only model rejects images, the gateway drops them and retries once instead of failing. Settings › Routing › Media bridges.
- **Client-Agent Profiles**: per-agent output shaping (Claude Code, Codex, Copilot, Gemini CLI, Antigravity, Cursor, Cline, OpenCode, OpenClaw, …): reasoning handling, stream usage, parameter dropping, concise answers, token caps. Global and per project.
- **Model Federation**: Aggregates distributed backend models into unified `/v1/models` and `/api/tags` endpoints.
- **Native Ollama Protocol**: Full `/api/chat`, `/api/generate`, `/api/tags`, and `/api/version` compatibility for drop-in use with OpenWebUI and the Ollama CLI.

### 🛡️ Enterprise Security & Multi-Tenancy
- **Multi-Dimensional Rate Limiting**: Enforces Concurrency Semaphores (`max_concurrency`), Tokens-Per-Minute (`rate_limit_tpm`) and Requests-Per-Minute (`rate_limit_rpm`) per API key **and per project** (a project's counters are shared by all its keys), falling back to gateway defaults (`DEFAULT_RATE_LIMIT_*`), with atomic Redis storage and in-process fallback.
- **Scoped Virtual API Keys**: Generate per-tenant keys restricted by model whitelist, route whitelist, CIDR IP filters, rate limits, and expiration dates.
- **One-Click Client Setup Snippets**: Instant, interactive copy-paste setup configs in the Admin UI for Claude Code CLI, Cursor, Continue.dev, Python SDKs (OpenAI & Anthropic), and cURL.
- **Zero-Trust Identity**: SPIFFE / mTLS identity extraction and validation support for service-to-service deployments.
- **Credential Vault**: Sensitive upstream provider credentials stored encrypted at rest using AES-128 Fernet cryptography.
- **Hardened Administrative UI**: Dark-mode management portal built with Tailwind CSS, Lucide icons, double-submit cookie CSRF tokens, and semantic accessibility (WCAG).
- **Responsive Admin Panel**: Sidebar navigation on desktop, an icon rail on tablets and a slide-over drawer on phones. Data tables collapse into labelled cards below 768px, light and dark themes are first-class, and every dialog traps focus and closes on Escape.
- **Zero External Requests**: Every JS and CSS dependency is vendored into the image and the CSP is `'self'`-only, so the UI is fully functional air-gapped and leaks no browsing signal to third-party CDNs.
- **Content Moderation & PII Shield**: Real-time regex and rule-based scrubbing for credit cards, SSNs, phone numbers, and harmful prompts before reaching upstream models. Output guardrails scan assistant replies (including live SSE streams) and PII masking works in both directions — streamed deltas are masked with a carry window so secrets split across chunks are still caught.
- **Semantic Prompt Validation**: Requests are scored against stored good/bad exemplar prompts with sparse-embedding cosine similarity (no external vector store) — flag for audit or reject before any upstream call. Managed via `/admin/prompt-exemplars` with a built-in dry-run scorer.

### ⚡ Resilience & Fault Tolerance
- **Granular Model Quarantining**: Temporarily isolates failing `(backend, model)` routes upon HTTP errors (401/403: 1h, 429: 5m, 503: 1m, 500: 30s) while keeping healthy models on the same host operational.
- **Cross-Provider Fallback Chains**: Prioritized failover across backends and models if a provider fails or exceeds capacity.
- **Per-Backend Circuit Breaking**: Automatically trips unhealthy backend endpoints after consecutive transport failures.

### 🧪 Built-in Playgrounds & Operations Dashboard
- **Operations Dashboard**: dark/light admin portal with KPI cards (requests, error rate, p90 latency, spend, connected clients, model servers, active models), 24-hour inference telemetry, the Phoenix-red live traffic curve, 14-day spend trajectory, top models, budget and key-expiry alerts, response-cache savings, security events, and backend health. Every card refreshes on its own cadence with a per-card minimum (Live Traffic streams over SSE every second; the 14-day spend chart refreshes daily and long-range data is cached server-side). A **Refresh** selector sets the page cadence (`Off / 10s / 30s / 1m / 5m / 15m`, default 10 s), and the fleet panel switches between "Models by status" and "Servers by status" in place.
- **Edge Connectivity**: real requester identity behind proxies — left-most `X-Forwarded-For` hop with a "forwarded via" trail, client tool detected from the User-Agent (`openai-python`, `curl`, `langchain`, `ollama`, `vscode/cursor`…), request counts, the models each IP called, and a **`Direct`** badge for external IPs that hit a watched host model port directly (bypassing the gateway).
- **API Tester**: Request history with one-click re-run, a timing bar (time to first byte and first token, tokens, tokens/s), Body / Headers / Stream tabs that surface the gateway's `X-Cache` and budget headers, and copy-as-code for cURL, Python (`openai` SDK) and JavaScript.
- **Chat & Model Arena**: Markdown rendering with copy buttons, a live "thinking" panel that collapses when the answer starts, and per-message and per-conversation token and context usage.
- **Embedding Playground**: PCA, t-SNE and UMAP layouts computed in a Web Worker; nearest-neighbour scores, a similarity matrix, semantic search and vector arithmetic; clustering; cosine, dot and euclidean metrics; sessions saved in the browser; JSON/CSV import and export.
- **Audit History**: A filterable view of the persistent audit trail for admins and managers.

### 📊 Full-Stack Observability & Governance
- **Historical Telemetry Aggregation Engine**: Multi-scale timeseries querying across 1s (Live), 1m, 1h, 6h, 12h, and 24h horizons with dynamic bucket downsampling, model deep-dive modal (Traffic, Latency TTFT/ITL, Token Throughput, Memory & KV Cache), and at-least-once PostgreSQL rollup persistence — a failed DB flush retries on the next tick instead of losing the minute.
- **Per-second live mode (v2.1.0)**: `history?timeframe=1s` serves 60 rolling one-second buckets straight from the in-memory live stats (no database read), and **Observe › Models** plus the model drill-down expose it as a `1s` range that redraws every second.
- **Operational Reports (v2.1.0)**: **Observe › Reports** (`/reports`, managers) builds a server / model / GPU / node report for `1h`, `24h`, `7d`, `30d` or any custom date-and-time range, with a MiB / GB / GiB memory toggle. The PDF download is written by the gateway itself and optionally narrated by a model you pick from the configured generators — if that model is down or late, the PDF still ships, tables only. See [docs/API_REFERENCE.md § Reports](docs/API_REFERENCE.md#reports-v210).
- **Deployment Tracking (Ray Serve, Docker, Kubernetes)**: Ray Serve application/deployment health and per-deployment rates; inference containers found by the GPU agent in Docker; read-only tracking of models on Kubernetes (KServe, KubeRay RayService, NIM, LeaderWorkerSet, plain engine pods) with replicas, restarts, OOM kills and engine metrics through the pod proxy — all on one Deployments tab with alerts. See [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md#inference-engines-docker-and-kubernetes-deployments).
- **Engine-Aware Efficiency Tracking**: prefix-cache hit ratio and speculative-decoding acceptance scraped from each vLLM/vLLM-production-stack engine's own counters (live and historical), cross-checked against what the engine was *launched* with via the GPU agent's `deploy_flags` — so "no counters" distinguishes disabled-at-launch from version skew. Works across vLLM, Ollama, llama.cpp and Ray-served engines with per-engine attribution.
- **Arize Phoenix Multi-Tenant Project Isolation**: OpenInference-compliant distributed tracing with decoupled root spans (`gateway-{tenant}-{provider}`) for both OpenAI and native Anthropic `/v1/messages`.
- **Prometheus & Metrics**: Native `/metrics` endpoint tracking request latency, token throughput, cache hits, error rates, and active connections.
- **Fleet Control Center & Conman Orchestration**: **Observe › Infrastructure › Control center** (`GET /admin/observability/fleet-control`) unifies live GPU host telemetry, process-to-model VRAM attribution, KV-cache/queue metrics, Kubernetes inference workloads, active quarantines, circuit breakers, concurrent agent capacity heuristics (`estimated_max_concurrent_agents`), and deterministic recommendations. When `CONMAN_URL` is configured (via env or encrypted DB settings), the dedicated **System › Conman** (`/conman`) dashboard provides a live stack KPI summary, per-server stack filtering (**Stacks**), expandable host containers (**Servers & containers**), **Kubernetes & Swarm** scope/workload controls, and **Configuration** (`/admin/conman/*`).
- **End-to-End Agent Execution Waterfall**: **Observe › Traces** (`GET /admin/observability/agent-runs/{run_id}/timeline`, `POST /v1/agents/steps`) stitches gateway LLM calls, MCP calls, SDK-reported spans (`tool`, `db`, `mcp`, `compact`, `handoff`, `cache`, `llm`), and child subagent runs into a single execution waterfall and chronological event timeline.
- **SecOps Incident Correlation Timeline**: `SecOpsEngine` (`services/secops_service.py`, `/admin/secops/*`, **System › Audit history**) correlates prompt injections, guardrail blocks, PII/secret detections, MCP tool denials/pin mismatches, direct port access, unattributed GPU load, and auth failures into tenant-scoped `SecurityIncident` timelines across `OWASP-LLM01`, `OWASP-LLM06`, `OWASP-LLM08`, `GOV-POLICY`, and `INFRA-ACCESS`.
- **Port Access & Port Direct Access Traces (v1.0.0+)**: the GPU agent counts every connection to model-serving ports (direct, nginx, or any proxy) with requester IP and socket state (`ESTABLISHED`, `TIME_WAIT`), and the gateway joins it with its own routing ledger to attribute each hit to an API key, owner and model — or mark it *unexplained*. `DirectPortTraceStore` (`GET /admin/observability/port-access/traces`, **Observe › Infrastructure › Port direct access traces**) excludes the gateway's own egress/self traffic and registered-server GPU-load noise without external callers by default, surfaces real external caller IPs on the **Dashboard › Edge connectivity** table with a **`Direct`** badge, merges across replicas via Redis, and feeds SecOps correlation.
- **Token-Level Streaming Telemetry**: High-frequency async parser computing real-time prompt, completion, and total token usage on chunked responses.
- **Spend & Cost Governance**: Dynamic per-model token pricing (USD per 1M tokens), auto-detected provider costs when API keys are added (OpenAI, Anthropic, Gemini, Groq, DeepSeek), custom manual overrides, per-tenant budget ceilings, and monthly spend tracking.

---

## Key Concepts

| Term | What it is |
|---|---|
| **User** | A person who signs in to the admin panel. Has an email, a password and a role: Admin, Manager, Developer or Viewer. |
| **Project** | An API consumer: owns API keys, a monthly budget, backend permissions and rate limits, and is what spend is billed to. *Personal* projects are linked to one user; *Team or service* projects stand alone (CI jobs, apps). Called "Owner" before v0.13.0; the API accepts both `/admin/projects` and the deprecated `/admin/owners`. |
| **API key** | A `sk-gateway-…` token issued to a project, with scopes, an optional expiry and an optional budget. |
| **Model server** | An upstream the gateway routes to: an Ollama host, a vLLM cluster, an OpenAI account… Its **server type** (`vllm`, `ollama`, `openai`…) is what `/provider/{type}` routes by; `/direct/{server}` targets one server by name. Called "backend" before v0.13.0: `/admin/backends` and the `backend_type` field still work. |

---

## Architecture Overview

```
                          ┌────────────────────────┐
                          │   Client Application   │
                          │ (OpenWebUI, SDK, CLI)  │
                          └───────────┬────────────┘
                                      │ HTTP / Stream
                                      ▼
             ┌──────────────────────────────────────────────────┐
             │            LLM Secure Gateway (FastAPI)          │
             │                                                  │
             │  ┌────────────────────────────────────────────┐  │
             │  │ Middleware Pipeline                        │  │
             │  │ • IP Tracking     • SPIFFE / mTLS Extract  │  │
             │  │ • CSRF Protection • RBAC / Virtual API Key │  │
             │  │ • Rate Limiter    • Policy & Route Check   │  │
             │  └──────────────────────┬─────────────────────┘  │
             │                         │                        │
             │  ┌──────────────────────▼─────────────────────┐  │
             │  │ Processing & Services                      │  │
             │  │ • PII Scanner & Guardrails                 │  │
             │  │ • Prompt Caching (Redis / In-Memory)       │  │
             │  │ • Protocol Translation (OpenAI/Anthropic)  │  │
             │  │ • Model Quarantining & Failover Engine     │  │
             │  └──────────────────────┬─────────────────────┘  │
             └─────────────────────────┼────────────────────────┘
                                       │
        ┌──────────────┬───────────────┼───────────────┬──────────────┐
        ▼              ▼               ▼               ▼              ▼
 ┌─────────────┐ ┌───────────┐ ┌───────────────┐ ┌───────────┐ ┌─────────────┐
 │   Ollama    │ │   vLLM    │ │   llama.cpp   │ │  OpenAI   │ │  Anthropic  │
 │  Instances  │ │  Cluster  │ │    Servers    │ │  & Gemini │ │   & Groq    │
 └─────────────┘ └───────────┘ └───────────────┘ └───────────┘ └─────────────┘
```

---

## Quick Start

### Run the prebuilt images (no checkout)

Images are published to GHCR for linux/amd64 and arm64: `ghcr.io/deziss/llm-secure-gateway` and the optional `ghcr.io/deziss/llm-secure-gateway-gpu-agent`. To pull and run them anywhere, see [deploy/README.md](deploy/README.md).

### Prerequisites
- **Docker Engine** 24.0+ and **Docker Compose** v2+
- *(Optional for local development)*: **Python 3.14+**

### Pre-built Docker Image (GHCR)
You can pull the official container directly (authenticate to GHCR first — see [deploy/README.md](deploy/README.md#authenticating-to-ghcr)):
```bash
echo "$GITHUB_TOKEN" | docker login ghcr.io -u <github-username> --password-stdin
docker pull ghcr.io/deziss/llm-secure-gateway:latest
```

### 1. Clone & Configure
```bash
git clone https://github.com/deziss/llm-secure-gateway.git
cd llm-secure-gateway

# Copy example environment configuration
cp .env.example .env
```

Edit `.env` and configure your initial secrets (at minimum set `ENCRYPTION_KEY`, `AUTH_SECRET`, `DEFAULT_ADMIN_EMAIL`, and `DEFAULT_ADMIN_PASSWORD`).

### 2. Launch Services
```bash
docker compose up -d
```

The gateway container compiles and initializes Alembic database migrations automatically upon boot.

#### Development (update & rebuild)
```bash
# Clone if missing, otherwise pull latest changes
if [ -d llm-secure-gateway/.git ]; then
  git -C llm-secure-gateway pull
else
  git clone https://github.com/deziss/llm-secure-gateway.git
fi
cd llm-secure-gateway

docker compose up -d --build --no-deps
```

#### Production (update & rebuild)
```bash
# Clone if missing, otherwise pull latest changes
if [ -d llm-secure-gateway/.git ]; then
  git -C llm-secure-gateway pull
else
  git clone https://github.com/deziss/llm-secure-gateway.git
fi
cd llm-secure-gateway

docker compose -f docker-compose.prod.yml --profile gpu --profile redis --profile context-redis up -d --build --no-deps
```

> **Note:** On a brand-new install (or when a release includes new database migrations), omit `--no-deps` (and for production, run `docker compose -f docker-compose.prod.yml run --rm migrate` first).

### 3. Service Access Points

The admin UI runs as its own container (`frontend`: the React build on nginx). It serves the UI pages and bundles on port 6130 and passes every other path (API, `/v1`, `/mcp`, `/auth`, ...) to the gateway, so one URL still serves both. Set `SERVE_UI=true` on the gateway to have it serve the UI itself without the frontend container.

| Service / Interface | URL | Description |
| :--- | :--- | :--- |
| **Admin UI** | `http://localhost:6130/` | Fleet board, servers, projects & keys, spend, observability, settings (served by the `frontend` container) |
| **Sign in** | `http://localhost:6130/login` | Login page for administrators & tenants |
| **Interactive Playgrounds** | `http://localhost:6130/playground` | API tester, chat, compare and embedding playgrounds |
| **Gateway API (direct)** | `http://localhost:6131` | The gateway without the UI container in front (dev compose; debugging) |
| **REST API Documentation** | `http://localhost:6130/docs` | Interactive OpenAPI / Swagger interface |
| **Phoenix Observability** | `http://localhost:6006` | Arize Phoenix tracing UI (if enabled) |
| **Prometheus Metrics** | `http://localhost:6130/metrics` | Prometheus metrics scrape target |

---

## Client Usage Examples

> **Official SDKs:** First-party Python (`llm-gateway-sdk` `0.2.0` / `deziss_gateway`) and zero-dependency TypeScript (`@deziss/gateway` `0.1.0`) SDKs with automatic `agent_run` waterfall headers, streaming SSE, retries, and typed exceptions are documented in **[docs/SDK.md](docs/SDK.md)**. Drop-in OpenAI and Anthropic SDK clients also work out of the box.

### Using OpenAI Python SDK
Set `base_url` to the gateway and supply your Gateway API key:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:6130/v1",
    api_key="gw-live-your-virtual-api-key"
)

response = client.chat.completions.create(
    model="llama-3.3-70b-instruct",
    messages=[
        {"role": "system", "content": "You are a helpful coding assistant."},
        {"role": "user", "content": "Write a Python function to compute Fibonacci numbers."}
    ],
    temperature=0.7,
)

print(response.choices[0].message.content)
```

### Using Ollama CLI & OpenWebUI
Point your Ollama client directly to the gateway host:

```bash
export OLLAMA_HOST=http://localhost:6130

# Verify gateway connectivity and version
curl http://localhost:6130/api/version
# Output: {"version": "1.0.0"}

# Query aggregated models
curl -H "Authorization: Bearer gw-live-your-key" http://localhost:6130/api/tags
```

### Direct cURL Request
```bash
curl -X POST http://localhost:6130/v1/chat/completions \
  -H "Authorization: Bearer gw-live-your-key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "mistral-7b-instruct",
    "messages": [{"role": "user", "content": "Explain circuit breakers in distributed systems."}],
    "stream": false
  }'
```

---

## Configuration Reference

### Core Variables

| Variable | Required | Default | Purpose |
| :--- | :---: | :--- | :--- |
| `DATABASE_URL` | **Yes** | `postgresql+asyncpg://...` | PostgreSQL async connection string |
| `ENCRYPTION_KEY` | **Yes** | — | 32-byte url-safe base64 key for Fernet credential encryption |
| `AUTH_SECRET` | **Yes** | — | Secret key for JWT user session signature verification |
| `DEFAULT_ADMIN_EMAIL` | **Yes** | — | Initial administrator account email |
| `DEFAULT_ADMIN_PASSWORD` | **Yes** | — | Initial administrator account password |
| `GATEWAY_SECRET_KEY` | No | — | Fernet key used to encrypt model-server API keys at rest. Falls back to `ENCRYPTION_KEY` / `SECRET_KEY` / `AUTH_SECRET`. Set once and back it up — see [UPGRADE.md](UPGRADE.md) |
| `DEFAULT_RATE_LIMIT_RPM` | No | `60` | Requests/minute a key or project gets when its own limit is blank. Admin-editable (Settings › Access); see `DEFAULT_RATE_LIMIT_TPM`, `DEFAULT_MAX_CONCURRENCY` (both `0` = unlimited) |

### Performance & Scaling Options

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `REDIS_URL` | — | Redis URL for distributed rate limiting, prompt caching, cross-replica cache invalidation and the leader lease (e.g. `redis://redis:6379/0`). Required for more than one gateway replica |
| `GATEWAY_REPLICAS` | `1` | Gateway processes sharing one database (`2` in `docker-compose.prod.yml`). Above 1 without `REDIS_URL` logs a warning |
| `ROUTING_STRATEGY` | — | Dynamic backend selector (`prefix_aware`, `gpu_aware`, `least_busy`, `cost_aware`, `weighted_random`; `docker-compose.prod.yml` defaults to `prefix_aware`) |
| `PGBOUNCER_URL` | — | PgBouncer URL for high-concurrency database connection pooling |
| `DATABASE_READ_URL` | — | Streaming read replica for dashboards, history and lists. Falls back to the primary when the replica is down or lagging |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `10` / `20` | Connections per engine per replica. Keep `replicas × (pool + overflow)` below Postgres `max_connections` |
| `DATABASE_URL` (multi-host) | — | `?host=a:5432&host=b:5432` for HA failover; the gateway connects to the writable host |

All scaling variables and topologies: **[docs/SCALING.md](docs/SCALING.md)**.
| `ENABLE_MODEL_FEDERATION`| `true` | Periodically discovers and registers models across all active backends |
| `FEDERATION_POLL_INTERVAL`| `300` | Model discovery polling interval in seconds |
| `ENABLE_TELEMETRY` | `false` | Master on/off switch for all OpenTelemetry / Phoenix **export**. Off by default — no exporter is created, so an unreachable collector cannot produce retry spam |
| `PHOENIX_COLLECTOR_ENDPOINT` | `http://localhost:6006` | Target endpoint for Arize Phoenix OTLP traces (only used when `ENABLE_TELEMETRY=true`) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | — | OTLP collector endpoint. Inside Docker this must **not** be `localhost` — that resolves to the container itself. Use `host.docker.internal` or the collector's service name |
| `CIRCUIT_BREAKER_FAILURE_THRESHOLD` | `5` | Consecutive failures (including 5xx when retries are on) before a backend's circuit opens |
| `CIRCUIT_BREAKER_RECOVERY_TIMEOUT` | `30` | Seconds an open circuit waits before admitting a single half-open probe |
| `MAX_REQUEST_BYTES` | `8388608` | Largest inference request body the gateway accepts (8 MiB). Over-limit requests get a JSON `413` without the body being read |
| `MAX_REQUEST_HARD_BYTES` | `33554432` | Absolute ceiling (32 MiB) above which a request is rejected even when context recovery is on. Must stay ≤ nginx's `client_max_body_size` |
| `CONTEXT_RECOVERY_ENABLED` | `false` | Opt-in: retry a too-large request by digesting the older context with a helper model (map-reduce). Lossy by design — see [docs/REQUEST_SIZE_LIMITS.md](docs/REQUEST_SIZE_LIMITS.md) |
| `CONTEXT_RECOVERY_MODEL` | — | Model used for the digest. Empty = the request's own model. Any cheap fast model works |
| `CONTEXT_RECOVERY_MAX_CHUNKS` | `12` | Cap on digest pieces per request; larger requests fall back to a plain `413` |
| `CONTEXT_RECOVERY_SUMMARY_TOKENS` | `512` | `max_tokens` for each digest call |

### Governance & Security Options

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `GATEWAY_SECRET_KEY` | — | Fernet key that encrypts model-server API keys at rest (`enc:v1:` prefix). Falls back to `ENCRYPTION_KEY` → `SECRET_KEY` → `AUTH_SECRET` → ephemeral key |
| `SPIFFE_TRUSTED_HEADER` | `false` | Fail-closed by default: `X-Spiffe-ID` is only trusted behind a trusted mesh sidecar when explicitly opted in |
| `SPIFFE_SIDECAR_TOKEN` | — | Shared secret (`X-Spiffe-Token`) required when header trust is enabled |
| `OBSERVABILITY_CAPTURE_LEVEL` | `metadata` | Prompt/content capture in traces: `metadata` (never capture content), `redacted`, or `full` |
| `OBSERVABILITY_MAX_CONTENT_CHARS` | `2000` | Truncation cap applied after redaction for `redacted`/`full` capture |
| `RETENTION_DAYS_AUDIT` | `0` | Audit-log retention (0 = keep forever — audit logs are compliance evidence) |
| `RETENTION_DAYS_TRACES` | `90` | Agent trace/run retention |
| `RETENTION_DAYS_SPEND_METRICS` | `0` | Spend/telemetry rollup retention |

### Guardrails, Prompt Guarding & PII

These are **runtime settings** (editable live in the Admin UI / `PATCH /admin/settings/{key}`; the env vars seed the defaults on first boot). All are off by default.

| Setting | Default | Purpose |
| :--- | :--- | :--- |
| `ENABLE_GUARDRAILS` | `false` | Input guardrails: prompt-injection detection (override / role-hijack / extraction / jailbreak), `GUARDRAIL_SENSITIVITY` low/medium/high |
| `GUARDRAIL_OUTPUT_ENABLED` | *(follows `ENABLE_GUARDRAILS`)* | Output guardrails: scan assistant text and replace violative responses with a notice — works on non-stream bodies and **incrementally on streaming SSE** (byte-identical passthrough when off) |
| `GUARDRAIL_OUTPUT_ACTION` | `block` | `block` replaces streamed/buffered content with `[GUARDRAIL_NOTICE]`; `warn` audits + tags the trace and forwards unchanged |
| `ENABLE_PII_MASKING` | `false` | Request-side PII redaction (credit cards, SSN, email, phone, API keys) before the prompt reaches the model |
| `GUARDRAIL_OUTPUT_PII_MASKING` | *(follows `ENABLE_PII_MASKING`)* | Response-side PII masking: streamed deltas are masked field-by-field with a carry window (PII split across chunks is still caught); masked text is also what caches/traces receive |
| `PII_MASK_CATEGORIES` | *(all)* | Optional comma-separated category filter: `financial,identity,contact,credentials` |
| `PII_PATTERNS` | *(built-ins)* | JSON object to extend/override the built-in PII regex pack (`pattern`, `label`, `category`, `enabled`) |
| `PROMPT_VALIDATION_ENABLED` | `false` | **Semantic prompt validation**: compares each request's prompt against stored good/bad exemplars (sparse-embedding cosine similarity, no external vector store). Fails open |
| `PROMPT_VALIDATION_MODE` | `denylist` | `denylist` (flag near bad exemplars), `allowlist` (require near good), `both` |
| `PROMPT_VALIDATION_THRESHOLD` | `0.60` | Cosine similarity that trips the gate |
| `PROMPT_VALIDATION_ACTION` | `flag` | `flag` audits and proceeds; `block` rejects with `400` before any upstream call |

Exemplars are managed at `GET/POST/DELETE /admin/prompt-exemplars` with a dry-run scorer at `POST /admin/prompt-exemplars/validate`.

### Key Rotation Automation

Keys can carry a rotation policy (`rotate_interval_days`, `rotation_grace_days`). A background sweep notifies owners of rotation-due keys (at most once per day per key via webhooks). `POST /admin/keys/{prefix}/rotate` mints a replacement that inherits owner, scopes, quotas and rotation policy; the old key stays valid for a configurable grace window (zero-downtime overlap) and is then marked rotated. Rotated keys cannot be rotated twice.

### Latency Profile (v0.19.0)

The gateway hot path is fully non-blocking: pure-ASGI middleware (no per-request body buffering, streaming passed through frame-by-frame), `uvloop`, and `redis.asyncio` for rate limiting and prompt caching. Measured overhead on the API path (pooled keep-alive clients, admin-plane routes exercising auth + policy + rate limiting): **p50 ≈ 8ms, p95 ≈ 10ms** with `/health` near bare-ASGI at p50 3.4ms / p95 5ms — under the sub-10ms p95 overhead benchmark used by commercial gateways.

### Running on a LAN IP without HTTPS (dev mode)

The session cookie is `Secure`, and browsers silently drop `Secure` cookies on
plain-HTTP origins other than `localhost`. Opening the admin panel as
`http://<server-ip>:6130` therefore "logs in" and bounces straight back to the
login page.

The proper fix is HTTPS: put a TLS reverse proxy (nginx, Caddy, Traefik) in
front of the gateway, or browse it via `http://localhost:6130` (for example over
an SSH tunnel), which browsers treat as secure.

For a trusted dev LAN only, you can opt in to insecure HTTP:

```bash
# .env
ALLOW_INSECURE_HTTP=true
```

then `docker compose up -d`. Cookies are sent without `Secure` (still
`HttpOnly`, `SameSite=Lax`), HSTS is not sent even if `FORCE_HTTPS=true`, a
warning is logged at startup and the top bar shows a "Dev mode: insecure HTTP"
badge. Session cookies and passwords then travel **unencrypted** — never use
this in production. Chrome's "Password fields present on an insecure page"
warning is expected and only goes away with HTTPS.

---

## Scaling

One gateway with one Postgres database needs no extra configuration. To run two or more gateway replicas, add Redis (`REDIS_URL`, `--profile redis`); for read-heavy dashboards add the optional streaming replica (`--profile replica`, `DATABASE_READ_URL`); for database failover list several hosts in `DATABASE_URL`. The guide covers topologies, pool sizing, the replica setup on an existing volume, failover limits and how to verify each piece: **[docs/SCALING.md](docs/SCALING.md)**.

---

## Observability

The gateway measures each model's traffic (RPS, queue, tok/s, time to first token), the model servers and GPUs behind it, and its own process health. The numbers show on the **Observability** page in the admin UI (admins and managers), at `/metrics` for Prometheus, and over OTLP to the tool you choose.

- Admin page: `/admin/observability`. Tabs for Models, Groups, GPUs, Gateway, Live Traces, Integrations, Alert Center, Agent Intelligence and Port Access.
- Reports: **Observe › Reports** (`/reports`, managers) turns the same stored rollups into a server / model / GPU / node report for a preset or custom range and downloads it as a PDF, optionally narrated by one of the gateway's own models. See **[docs/API_REFERENCE.md § Reports](docs/API_REFERENCE.md#reports-v210)**.
- Prometheus: `GET /metrics` on the gateway port, with an optional bearer token (`OBS_METRICS_TOKEN`).
- GPU metrics: a small GPU agent per host (`--pid=host`, GPU device access), or an existing DCGM or nvidia_gpu_exporter.
- Port Access: the same GPU agent watches model-serving ports and reports who connects to them; the gateway attributes each hit to a key/owner/model or flags it as bypassing the gateway. See **[docs/OBSERVABILITY.md § Port Access](docs/OBSERVABILITY.md#port-access-v100)**.
- Sinks: `OBS_EXPORTERS=langfuse,grafana,...` picks presets for Phoenix, Langfuse, LangSmith, OpenObserve, SigNoz, Grafana, Datadog, Honeycomb, New Relic, Elastic or any OTLP collector.

See **[docs/OBSERVABILITY.md](docs/OBSERVABILITY.md)** for the architecture, preset variables, GPU agent install, the metric reference and known gaps.

---

## Telemetry (off by default)

Export is **opt-in**: `ENABLE_TELEMETRY=false` (default) builds no OTLP exporter at all, so an absent collector cannot fill the logs with `Connection refused` retries. Set `ENABLE_TELEMETRY=true` with `PHOENIX_COLLECTOR_ENDPOINT` / `OTEL_EXPORTER_OTLP_ENDPOINT` to export, or pick tools with `OBS_EXPORTERS`.

Both settings need `docker compose up -d` (a `docker restart` reuses the container's old environment), and inside Docker the endpoint must not be `localhost`. Verify with `docker compose logs gateway | grep -i telemetry`. Details in **[TELEMETRY_GUIDE.md §0](TELEMETRY_GUIDE.md#0-turning-telemetry-on-and-off)**.

---

## Troubleshooting & Health Checks

The full symptom → cause → fix list lives in **[USER_GUIDE.md §10](USER_GUIDE.md#10-troubleshooting-common-issues)**. The three cases people hit most:

- **`502 Bad Gateway` / `500 Upstream Err` in 20ms–50ms** (`httpx.ReadError`): the upstream aborted the socket. The gateway already ASCII-escapes typography, strips replayed reasoning fields and drops hop-by-hop headers; verify upstream health with `docker exec -it llm-gateway curl -v http://<backend-host>:<port>/health`.
- **`413 Request Entity Too Large` / `502 … 413 <html>` from an agent**: the body exceeds a size limit. nginx and the gateway each have one and they must be raised together; oversized requests now return JSON, not an nginx HTML page. See **[docs/REQUEST_SIZE_LIMITS.md](docs/REQUEST_SIZE_LIMITS.md)**.
- **Data sources › Port access: "agent is not watching ports" / Docker discovery `PermissionError`**: set `GPU_AGENT_WATCH_PORTS` and `GPU_AGENT_TRUSTED_IPS` for that host's agent, and `DOCKER_GID` to the socket's group (`stat -c %g /var/run/docker.sock`), then recreate the agent. See [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md).
- **Admin tables render without rows**: stale cached scripts — hard refresh (`Ctrl+Shift+R` / `Cmd+Shift+R`).

---

## Documentation Directory

| Document | Purpose |
| :--- | :--- |
| [USER_GUIDE.md](USER_GUIDE.md) | Step-by-step walkthrough for backends, spend quotas, failover & troubleshooting |
| [docs/VLLM_API_SUPPORT.md](docs/VLLM_API_SUPPORT.md) | vLLM integration, supported endpoints, and connection/encoding troubleshooting |
| [docs/API_REFERENCE.md](docs/API_REFERENCE.md) | Complete reference for all REST endpoints, request bodies, and responses |
| [docs/SDK.md](docs/SDK.md) | Official Python (`llm-gateway-sdk` / `deziss_gateway`) and TypeScript (`@deziss/gateway`) SDKs, plus OpenAI/Anthropic drop-in usage |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | In-depth architectural designs, sequence diagrams, and security models |
| [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) | Observability: admin page, `/metrics`, GPU agent, export presets and metric reference |
| [docs/SCALING.md](docs/SCALING.md) | Scaling: gateway replicas + Redis, PgBouncer, streaming read replica, HA failover, pool sizing, verification |
| [docs/KUBERNETES.md](docs/KUBERNETES.md) | Kubernetes & Helm deployment: external Postgres/Redis, migration hook Job, probes, HPA/PDB/NetworkPolicy, SSE ingress, GPU agent DaemonSet |
| [docs/WINDOWS.md](docs/WINDOWS.md) | Windows Server & Windows 11: install the agent as a service, run the gateway natively, what works and what degrades |
| [docs/REQUEST_SIZE_LIMITS.md](docs/REQUEST_SIZE_LIMITS.md) | Request size limits: `413` handling, nginx `client_max_body_size`, opt-in context recovery |
| [docs/LICENSING.md](docs/LICENSING.md) | Licencia feature gating: gated capabilities, what is never gated, keys, offline lease |
| [docs/SPEND_BASIS.md](docs/SPEND_BASIS.md) | Spend authority: in-flight reservations that stop a budget being raced past, estimation basis, `X-Gateway-Spend-Basis` |
| [docs/GUARDRAIL_CONFORMANCE.md](docs/GUARDRAIL_CONFORMANCE.md) | Which proxied paths run guardrails (all of them), and the executable conformance suite behind that claim |
| [docs/SUPPLY_CHAIN.md](docs/SUPPLY_CHAIN.md) | Supply chain: SLSA provenance + CycloneDX SBOM attestations on published images, how to verify them |
| [docs/COMPLIANCE_MAPPING.md](docs/COMPLIANCE_MAPPING.md) | Which control (SOC 2, HIPAA, ISO 27001) each shipped capability answers, and explicitly no attestation |
| [TELEMETRY_GUIDE.md](TELEMETRY_GUIDE.md) | Configuration guide for Arize Phoenix, OpenTelemetry, and Prometheus |
| [docs/MCP.md](docs/MCP.md) | MCP gateway (beta): registering MCP servers, tool permissions and pinning, OAuth for MCP clients, client setup |
| [docs/SSO.md](docs/SSO.md) | OIDC single sign-on (Pro): Keycloak, Entra ID, Okta, Google, Authentik; role mapping, SSO-only and break-glass |
| [docs/ROUTING.md](docs/ROUTING.md) | Routing strategies, including prefix-cache-aware routing |
| [docs/PROVIDERS.md](docs/PROVIDERS.md) | Provider catalog: presets, auth styles, Azure OpenAI, AWS Bedrock and Google Vertex adapters |
| [docs/GATEWAY_COMPARISON.md](docs/GATEWAY_COMPARISON.md) | How the gateway compares with LiteLLM, Bifrost, Portkey, Kong, Agent Router/llm-d and others, including where it lags |
| [UPGRADE.md](UPGRADE.md) | Migration guidelines, version upgrade procedures, and breaking changes |
| [CHANGELOG.md](CHANGELOG.md) | Chronological release notes and changelog history |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contribution standards, local dev setup & PR rules |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Community code of conduct guidelines |
| [.github/SECURITY.md](.github/SECURITY.md) | Security vulnerability disclosure policy |

---

## Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) for local development setup, coding standards and the pull request process, and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) before opening an issue or PR.

- **Found a bug?** [Open a bug report](https://github.com/deziss/llm-secure-gateway/issues/new?template=bug_report.yml)
- **Want a feature?** [Open a feature request](https://github.com/deziss/llm-secure-gateway/issues/new?template=feature_request.yml)
- **Found a vulnerability?** Please follow the disclosure process in [SECURITY.md](.github/SECURITY.md) rather than opening a public issue.

---

## Plans & Feature Gating (Licencia)

The gateway licenses itself through [Licencia](docs/LICENSING.md): it validates a key plus its
hardware fingerprint with the licensing server and caches an offline lease. Without a key it runs
as **Community**, which is a supported deployment, not a broken one.

| | Community | Pro / Enterprise |
| :--- | :--- | :--- |
| Proxying, virtual API keys, model servers, dashboard, audit, guardrails, `GET /metrics` | ✅ (seat quotas `max_backends` 2 / `max_keys` 5) | ✅ |
| Sign-in, admin-created users, Settings > License | ✅ | ✅ |
| Observability API, alert center, export integrations, self-registration, invite minting, project writes | 🔒 `403` upgrade message | ✅ |

- Gated capabilities: `observability` and `alert_center` (whole admin API, reads included) plus write-only gates on `integrations`, `registration`, `invites` and `projects` — the invite list, existing projects and the Prometheus integration card stay readable. Locking any of them answers `403` naming the capability and the plan.
- Never gated: proxy traffic, Prometheus scraping of `/metrics` (env-configured), API keys, the dashboard, the license endpoints themselves, sign-in.
- Per capability: `enterprise` → on; an explicit `features` entry in the entitlements blob wins; `pro` → on; `community` → off. Unknown names and a broken licensing layer fail closed, so provisioning a customer's exact feature set never needs a gateway release.
- `LICENCIA_URL` / `LICENCIA_API_KEY` / `LICENCIA_LICENSE_KEY` / `LICENCIA_LEASE_FILE` / `LICENCIA_HARDWARE_ID`, or paste a key in **Settings > License & Subscription > Upgrade plan** (persisted in the DB). The seat fingerprint is persisted in the DB on first start (pin it with `LICENCIA_HARDWARE_ID`) so container rebuilds keep the same seat; unknown Licencia plan slugs normalize to a tier instead of dropping to Community, and **Replace existing seat** in the Upgrade dialog transfers a stuck activation. Check-ins follow the server's `checkInInterval`; a periodic `4xx` revokes and deletes the cached lease, while `429`/`5xx`/network errors ride the lease until grace expiry.

Full gate matrix, resolution rules, lease semantics and seat quotas: **[docs/LICENSING.md](docs/LICENSING.md)**.

---

## License

LLM Secure Gateway is **dual-licensed**:

- **Community Edition (`AGPL-3.0-or-later`)** — Open source under the GNU Affero
  General Public License v3.0 or later. See [LICENSE](LICENSE). Under the AGPL,
  organizations that modify the software and make the modified version available
  for network interaction generally have corresponding source-code disclosure
  obligations.
- **Commercial License (Pro / Enterprise / Custom Agreements)** — Organizations
  that need different licensing terms (including closed-source modifications),
  commercial support, or Pro/Enterprise capabilities may obtain a separate
  written commercial license. See [COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md)
  and [NOTICE](NOTICE).

Third-party dependency licensing is summarized in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) (exact per-image inventory in
the SBOM attestations described in [docs/SUPPLY_CHAIN.md](docs/SUPPLY_CHAIN.md)).
External contributors should review [CLA.md](CLA.md).

> *This section is informational and not legal advice; have qualified
> software-licensing counsel review your actual distribution and licensing model
> before relying on commercial terms.*
