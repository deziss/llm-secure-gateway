# Architecture

## Overview

The LLM Secure Gateway is a FastAPI monolith acting as a secure reverse proxy in front of one or more LLM backends (Ollama, vLLM, llama.cpp, Ray Serve, SGLang, TGI, Triton / TensorRT-LLM, LMDeploy, NVIDIA NIM, KServe, Xinference, LocalAI, OpenAI, Anthropic, Google, Groq, or custom). It enforces authentication, rate limiting, policy, and per-owner permissions before forwarding requests, and emits structured traces to Arize Phoenix.

---

## System Architecture

```mermaid
graph TB
    subgraph "Clients"
        SDK[API Client / SDK]
        UI[Admin Browser UI]
        WL[Workload / SPIFFE]
    end

    subgraph "LLM Secure Gateway  (FastAPI)"
        direction TB
        IP[IPTrackingMiddleware]
        PM[PolicyMiddleware]
        AM[AuthMiddleware]

        subgraph "Routers"
            PROXY[proxy.py — V1 model routing]
            V2[v2_proxy.py — V2 direct / provider]
            ADM[admin / backends / owners / users / settings]
            UI_R[ui.py — Admin HTML pages]
        end

        PH[proxy_helpers.py]
        SVC[Services layer]
        POL[policy.py]
        AUD[audit.py]
        RL[rate_limit.py]
        TEL[telemetry/ package]
    end

    subgraph "Persistence"
        PG[(PostgreSQL)]
    end

    subgraph "LLM Backends"
        OL[Ollama]
        VL[vLLM]
        LLC[llama.cpp]
        OAI[OpenAI API]
        ANT[Anthropic API]
        GRQ[Groq API]
    end

    subgraph "Observability"
        PHX[Arize Phoenix]
    end

    SDK -->|Bearer / x-api-key| IP
    UI  -->|Cookie| IP
    WL  -->|X-Spiffe-ID header| IP

    IP --> PM --> AM

    AM -->|JWT / Cookie| UI_R
    AM -->|API Key validated| PROXY
    AM -->|API Key validated| V2
    AM -->|Cookie / JWT| ADM

    PROXY --> PH
    V2    --> PH
    PH    --> SVC
    SVC   --> PG

    PROXY -->|httpx streaming| OL
    PROXY -->|httpx streaming| VL
    PROXY -->|httpx streaming| OAI
    V2    -->|httpx streaming| ANT
    V2    -->|httpx streaming| GRQ

    TEL -->|OTLP| PHX
    PROXY --> TEL
    V2    --> TEL
    ADM   --> SVC
```

---

## Request Flow — Proxy Call

```mermaid
sequenceDiagram
    participant C as Client
    participant IPM as IPTrackingMiddleware
    participant PM as PolicyMiddleware
    participant AM as AuthMiddleware
    participant PR as proxy.py / v2_proxy.py
    participant PH as proxy_helpers
    participant DB as PostgreSQL
    participant BE as LLM Backend
    participant PHX as Phoenix

    C->>IPM: POST /v1/chat/completions
    IPM->>PM: update IP timestamp, pass through
    PM->>PM: evaluate policy (scope check)
    PM->>AM: allowed
    AM->>DB: validate API key hash
    DB-->>AM: APIKey row
    AM->>PR: inject request.state.user

    PR->>PH: apply_rate_limit(request)
    PR->>PH: get_owner_id_from_request(request)
    PR->>DB: resolve backend (model routing)
    PR->>PH: check_owner_permissions(session, owner_id, backend, path, model)
    DB-->>PR: OwnerPermission rows
    PR->>PH: build_backend_auth_headers(...)
    DB-->>PR: ProviderKey (decrypted)

    PR->>PHX: start span "llm_request"
    PR->>BE: httpx streaming request
    BE-->>PR: SSE stream
    PR-->>C: StreamingResponse (pass-through)
    PR->>PHX: record token usage, end span
```

---

## Resilience & Granular Quarantining

The gateway implements multi-tier resilience across proxies:
- **Per-URL Circuit Breaking**: `CircuitBreaker` trips after 5 consecutive transport failures.
- **Granular Model Quarantining**: Rather than failing an entire multi-model cluster node, failing `(backend, model)` routes enter a temporary quarantine window:
  - `401 / 403` (Quota/Auth failure): 1-hour cooldown (`QUARANTINE_FORBIDDEN`)
  - `429` (Rate limiting): 5-minute cooldown (`QUARANTINE_RATE_LIMIT`)
  - `503` (Overload / slot exhaustion): 1-minute cooldown (`QUARANTINE_OVERLOADED`)
  - `500 / 502 / 504` (Server crash / internal error): 30-second cooldown (`QUARANTINE_SERVER_ERR`)
- **Cross-Provider Failover Chains**: Evaluates prioritized fallback targets, automatically bypassing any targets currently in cooldown quarantine.

---

## Middleware Chain

All middlewares are **pure ASGI** implementations (since v0.19.0) — no `BaseHTTPMiddleware` task-group buffering, so streaming responses pass through frame-by-frame with no per-request body copying. Middleware is applied with `app.add_middleware` (first registered = outermost); outermost-to-innermost order:

| Order | Class | Purpose |
|---|---|---|
| 1 (outermost) | `SecurityHeadersMiddleware` | Adds HSTS/CSP/X-Frame-Options etc. to every response |
| 2 | `IPTrackingMiddleware` | Records client IP + last-seen timestamp |
| 3 | `CSRFMiddleware` | Double-submit cookie CSRF protection for `/admin` and `/auth` POST/PUT/DELETE |
| 4 | `LoginRateLimitMiddleware` | Brute-force protection on login endpoints |
| 5 | `BackpressureMiddleware` | Caps in-flight requests; the concurrency slot is held until a streamed response body completes |
| 6 | `PolicyMiddleware` | Evaluates scope policy; writes to audit log |
| 7 (innermost) | `AuthMiddleware` | Validates API key (Bearer / x-api-key, cached) or passes cookie-auth to router |

Routes exempt from `AuthMiddleware`: `/`, `/health`, `/docs`, `/openapi.json`, `/admin/*`, `/auth/*`.

The event loop runs on **uvloop**, and rate limiting / prompt caching use **redis.asyncio**, so no Redis I/O blocks the request path.

---

## Service Layer

```
services/
├── config_service.py      ConfigService       — LLM backend CRUD, system settings read
├── auth_service.py        AuthService         — API key creation, validation, revocation
├── owner_service.py       OwnerService        — Owner CRUD, provider key encrypt/decrypt
├── email_service.py       EmailService        — SMTP transactional email (welcome, reset, alerts)
├── federation_service.py  FederationService   — Background loop: poll backends, update model lists
├── secops_service.py      SecOpsEngine        — Tenant-scoped security event correlation & timelines
├── conman_client.py       Conman client       — Optional SSRF-guarded Docker/Swarm/K8s orchestration
└── port_access_service.py DirectPortTraceStore — Direct/unexplained port & unattributed GPU trace ring buffer
```

All services are singletons instantiated at module import time and exposed via `get_*_service()` dependency functions. `OwnerService` raises `RuntimeError` at startup if `ENCRYPTION_KEY` is not set.

---

## Database Schema

```mermaid
erDiagram
    USER {
        uuid id PK
        string email UK
        string hashed_password
        enum role
        bool is_active
        bool is_superuser
        bool is_verified
        datetime created_at
    }

    OWNER {
        string id PK
        enum type
        string name
        string email
        string user_id FK
        bool block_endpoints
        bool is_active
        int max_keys
        float monthly_budget_usd
        int rate_limit_rpm
        int rate_limit_tpm
        int max_concurrency
    }

    APIKEY {
        string key_hash PK
        string prefix
        string owner_id FK
        json scopes
        datetime expires_at
        int rate_limit_rpm
        bool is_active
    }

    LLMBACKEND {
        string name PK
        string base_url
        enum backend_type
        string api_key
        json models
        json fallback_urls
        json allowed_endpoints
    }

    OWNERPERMISSION {
        int id PK
        string owner_id FK
        string backend_name FK
        json allowed_models
        json allowed_endpoints
    }

    PROVIDERKEY {
        int id PK
        string owner_id FK
        string provider_id
        string encrypted_key
    }

    SYSTEMSETTING {
        string key PK
        string value
    }

    INVITECODE {
        string code PK
        string created_by
        string used_by
        bool is_used
    }

    OWNER ||--o{ APIKEY : "has"
    OWNER ||--o{ OWNERPERMISSION : "has"
    OWNER ||--o{ PROVIDERKEY : "has"
    LLMBACKEND ||--o{ OWNERPERMISSION : "referenced by"
    USER ||--o| OWNER : "linked to"
```

Beyond the core entities above, the data layer (22 tables as of v0.19.0) includes:

| Table | Purpose |
|---|---|
| `ModelServer` | Registered model servers/backends (table `model_server`); `api_key` Fernet-encrypted at rest (`enc:v1:`) |
| `FallbackChain`, `ModelAlias` | Multi-model fallback chains and alias → model+backend mapping used by both proxy planes |
| `SpendRecord`, `ModelPricing`, `ModelTelemetryRollup` | Per-request spend attribution, USD pricing catalog, time-bucketed telemetry rollups |
| `CachedResponse` | Persistent exact-match prompt cache (with hit counts and expiry) |
| `AlertRule`, `AlertIncident` | Declarative alert rules (metric/comparator/window/target filter) + deduped incident episodes with ack workflow |
| `AgentRun`, `AgentStep` | Agent-run correlation: one workflow, many gateway LLM calls, with step waterfalls and handoff edges |
| `GpuHost`, `NodeHost` | Infrastructure inventory reported by the GPU/node agents |
| `ObsIntegration` | External observability export destinations |
| `PolicyProfile` | Per-tenant (owner-scoped) policy overrides merged into `PolicyEngine` decisions; TTL-cached, admin CRUD under `/admin/policy-profiles` |
| `AuditLog` | Tamper-evidence audit trail; retention configured per tier (`RETENTION_DAYS_AUDIT`) |

---

## Routing Strategies

### V1 — Model-Based (Auto-Routing)

Requests to `/{path}` are routed by matching the `model` field in the request body against registered backends.

| Setting | Behaviour |
|---|---|
| `ENABLE_EXPERIMENTAL_ROUTING=false` (default) | First backend that lists the model wins |
| `ENABLE_EXPERIMENTAL_ROUTING=true` | Random load-balance across all matching backends |

`ROUTING_STRATEGY` picks a smarter strategy (`least_busy`, `weighted_random`, `gpu_aware`, `cost_aware`, `prefix_aware`); see [docs/ROUTING.md](ROUTING.md).

### V2 — Direct Routing

`/direct/{backend_name}/{path}` — routes to the named backend explicitly. Bypass model-based selection. Guardrails, PII masking, spend authority and rate limits still apply: the route skips *routing*, never *safety* ([docs/GUARDRAIL_CONFORMANCE.md](GUARDRAIL_CONFORMANCE.md)).

### V2 — Provider Routing

`/provider/{provider}/{path}` — routes to any backend whose `backend_type` matches `provider` (e.g. `ollama`, `openai`).

### Fallback URLs & Connection Resilience

Each backend can configure `fallback_urls`. The gateway manages persistent pooled HTTPX connections per backend with proactive `keepalive_expiry=15.0s` to prevent races against upstream server keep-alive timeouts.

- **Transport & Network Failure Recovery**: Catches `ConnectError`, `ConnectTimeout`, `ReadTimeout`, `ReadError`, `RemoteProtocolError`, `WriteError`, and all `TransportError` exceptions.
- **Client Pool Eviction**: On transport error or unexpected connection reset before headers, the dead pooled client is evicted and cleanly closed via `_reset_client(base_url)` so subsequent attempts establish a clean TCP handshake.
- **Retry & Backoff**: Up to 3 attempts with exponential backoff (1s → 2s → 4s) when `ENABLE_RETRY_BACKOFF=true`, and at least 2 attempts by default to recover from stale keep-alive drops without user-facing 502 errors.
- **Failover**: If all attempts on a URL fail, it falls back to the next configured URL in `fallback_urls`, and trips the circuit breaker on repeated failures. Any 5xx response counts as a circuit failure, even when retries are disabled; the last 5xx response is still streamed back to the client.
- **Circuit Breaker**: Opens after `CIRCUIT_BREAKER_FAILURE_THRESHOLD` consecutive failures (default 5) and half-opens after `CIRCUIT_BREAKER_RECOVERY_TIMEOUT` seconds (default 30). In half-open state only a single probe request is admitted; concurrent callers still see the circuit as open until the probe succeeds (closes) or fails (re-opens).
- **Configurable Upstream Timeout**: Defaults to 120.0s (`UPSTREAM_TIMEOUT` environment variable) to support extended reasoning / thinking token generation.

---

## Security Model

### Authentication Layers

1. **API Key** (`Authorization: Bearer sk-gateway-...` or `x-api-key`): hashed with SHA-256, stored in `apikey.key_hash`. Validated in `AuthMiddleware`.
2. **Cookie (UI)**: FastAPI-Users session cookie `fastapiusersauth`. Passed through `AuthMiddleware` to router-level FastAPI-Users dependency.
3. **SPIFFE** (`X-Spiffe-ID` header): Trusted header from a secure mesh sidecar. MVP implementation — assumes boundary is secured.

### Authorization Layers

| Layer | Enforcement point | What it checks |
|---|---|---|
| Policy scope | `PolicyMiddleware` | API key must have `chat` scope |
| Backend endpoint whitelist | `proxy_helpers.check_owner_permissions` | Path must match `backend.allowed_endpoints` |
| Owner permission | `proxy_helpers.check_owner_permissions` | Owner must have a matching `OwnerPermission` row |
| Danger block | `proxy.py` / `v2_proxy.py` | Blocks `/api/pull`, `/api/delete`, `/api/push`, `/api/create` when `owner.block_endpoints=true` |
| Admin UI bypass | All proxy routes | `role=admin` or `role=manager` users skip owner permission checks |

### Encryption

Provider keys (`providerkey.encrypted_key`) and model-server API keys (`llmbackend.api_key`, since v0.19.0, stored with an `enc:v1:` prefix) are Fernet-encrypted at rest using `GATEWAY_SECRET_KEY` (falling back to `ENCRYPTION_KEY` → `SECRET_KEY` → `AUTH_SECRET`, then an ephemeral key). Existing plaintext backend keys can be upgraded in place via `POST /admin/backends/encrypt-keys`. Keys are masked in admin API responses and never logged.

---

## Admin UI

The admin UI is a React single-page app in `frontend/` (React 19, Vite 8, TanStack Router + Query,
Tailwind CSS 4, Base UI, uPlot). `make frontend` (or the Dockerfile's `frontend` stage) builds it into
`src/llm_gateway/static/app/`, which `routers/spa.py` serves at root `/`:

- `/assets/*` — content-hashed bundles, cached for a year (`immutable`).
- every SPA client path (`/`, `/login`, `/servers`, `/observe/*`, …) — `index.html` (`no-store`), so client routes survive a reload.
- `/app/*` — legacy 302 redirects to the corresponding root paths (`/`).
- `GET /admin/ui/context` — bootstrap JSON: signed-in user and role, license capabilities, tier,
  registration flag, remember-me days, dev-mode flag, policy scope options.

The UI talks only to the existing JSON APIs under `/admin` and `/auth` with the session cookie and the
CSRF double-submit header. It ships no inline script and no CDN asset, so the CSP is
`script-src 'self'`. Pre-2.0 page URLs (`/admin/dashboard`, `/admin/view/*`, `/auth/login`, …)
redirect to their root UI routes (`routers/ui.py`). `/static` now only carries the logo and favicon.

Development: `make frontend-dev` runs Vite on :5173 and proxies API calls to `GATEWAY_URL`
(default `http://localhost:8000`). `make frontend-check` runs Biome, TypeScript and Vitest.

**Adding a top-level UI route** (e.g. `/reports` in v2.1.0) is a two-line backend change: the path
must be listed in `SPA_EXACT_ROUTES` **and** in the `for _route in (...)` loop that attaches
`_spa_page` in `routers/spa.py`. Routes nested under an existing group (`/observe/…`,
`/playground/…`) are covered by `SPA_SUBTREE_PREFIXES` and need nothing. Both lists matter: the
route loop is what serves `index.html` for the path, and `is_spa_path()` — used by the pure-ASGI
auth and CSRF middlewares to decide which paths to skip — is what stops a plain page load from
being treated as an API call and answered with `401`/`404` instead of the shell. Nested routes
added with a new first segment must be added to `SPA_SUBTREE_PREFIXES` instead.

---

## Telemetry

The `telemetry/` package (split into `tracing.py`, `metrics.py`, `streaming.py`, `setup.py`) integrates with Arize Phoenix for LLM-specific tracing. Each request creates an OpenInference-compliant span with:

- `llm.model_name`, `llm.input_messages`, `llm.output_messages`
- `llm.token_count.prompt`, `llm.token_count.completion`, `llm.token_count.total`
- `llm.time_to_first_token`
- `owner.id`, `provider`, `backend.name`, `routing_mode`

**Multi-tenant isolation**: Each `(owner_id, provider)` pair gets its own Phoenix tracer pointing to a distinct project name (`gateway-{owner}-{provider}`). This prevents cross-tenant trace mixing in Phoenix dashboards.

Metrics (Prometheus/OTLP):

| Metric | Type | Description |
|---|---|---|
| `llm_gateway_requests_total` | Counter | All proxy requests |
| `llm_gateway_requests_success_total` | Counter | Successful (2xx) requests |
| `llm_gateway_requests_failed_total` | Counter | Failed requests |
| `llm_gateway_prompt_tokens_total` | Counter | Prompt tokens consumed |
| `llm_gateway_completion_tokens_total` | Counter | Completion tokens generated |
| `llm_gateway_total_tokens_total` | Counter | Combined prompt + completion tokens |
| `llm_gateway_request_duration_seconds` | Histogram | End-to-end gateway latency |
| `llm_gateway_backend_latency_seconds` | Histogram | Backend-only latency |

---

## Background Services

### Model Federation (`federation_service.py`)

Polls all registered backends every 30 seconds when `ENABLE_MODEL_FEDERATION=true`. Updates `llmbackend.models` in the database. Runs as an `asyncio.Task` launched at startup.

Backend polling endpoints:

| Backend type | Endpoint |
|---|---|
| `ollama` | `GET /api/tags` |
| `vllm`, `openai`, `groq`, `custom` | `GET /v1/models` |
| `anthropic` | `GET /v1/models` (with `x-api-key` + `anthropic-version` headers) |
| `google` | Not supported (returns empty list) |

## Deployment tracking (v1.2.0)

Three read-only sources feed **Observability → Deployments**:

- **Model servers**: `observability/collect/servers.py` (vLLM, llama.cpp, Ollama) and
  `observability/collect/engines.py` (Ray Serve + dashboard, SGLang, LMDeploy, TGI, Triton,
  TensorRT-LLM, auto-detection for NIM / KServe / Xinference / LocalAI / custom), run by the poller.
- **Docker**: the GPU agent's optional Docker Engine API discovery (`agent/llm_gpu_agent/containers.py`),
  passed through the agent's `/v1/gpu` payload.
- **Kubernetes**: `observability/collect/k8s.py`, its own background loop (`OBS_K8S_POLL_INTERVAL`,
  default 30 s) over the `k8s_cluster` table. Lists pods, Deployments, StatefulSets, Services and the
  KServe / KubeRay / NIM / LeaderWorkerSet CRDs, and reads engine metrics through the API-server pod
  proxy. The DB session is closed before any cluster I/O; each refresh has an overall deadline.

`observability/api.py::build_deployments` merges them into the live payload; gauges are in
`export/server_gauges.py` and alert samples in `alerts/incidents.py::_add_deployment_samples`.

---

## v3.1–v3.3 Subsystems & Official SDKs

### Cost & Capacity `"auto"` Model Optimizer (`routing/model_optimizer.py`, `routers/optimizer.py`)

When a request targets `model="auto"` (or `smart-route`, `auto-router`, `optimizer`, `optimal`, `*`), `resolve_auto_model()` loads the cached `OptimizerPolicy` (`SystemSetting` key `OPTIMIZER_POLICY_JSON`, `cache_bus`-backed TTL cache `optimizer.policy`) merged with any per-project `ProjectOptimizerOverride`, and delegates to `select_optimal_model_and_backend()`:
1. **Candidate Enumeration & Hard Constraints**: filters permitted, healthy, non-quarantined `(backend, model)` pairs against estimated context window capacity, tool-calling support, vision support, `max_cost_per_request_usd`, and remaining tenant budget (`budget_ceiling_steering`, preferring `$0.00` local models when budget is tight).
2. **Multi-Objective Scoring**: scores survivors across normalized `[0, 1]` dimensions — cost (`log1p` scaling via `cost_aware`), latency (`LiveStats`/backend EWMA), quality (`quality_tier` 1–5 + `routing/complexity.py` tier), and capacity headroom (`kv_cache_pct` + queue depth) — using `balanced`, `cost_first`, `latency_first`, `quality_first`, or `custom` weights. Stamps `X-Gateway-Optimizer` on responses and falls back cleanly to heuristic `complexity` routing if disabled or no candidate qualifies.
3. **Admin & Simulation API (`routers/optimizer.py`)**: `GET/PUT /admin/optimizer/policy` (validated, audited, cache-busted) and `POST /admin/optimizer/simulate` for dry-run candidate/exclusion breakdowns without dispatching upstream calls.

### SecOps Incident Correlation (`services/secops_service.py`, `routers/secops.py`)

`AuditLogger.log()` (`audit.py`) feeds events non-blockingly into `SecOpsEngine.ingest_audit_event()` (skipping `security_incident` to prevent recursion).
- **Classification & Scoping**: maps events into `OWASP-LLM01` (`prompt_injection`, `guardrail_block`, `guardrail_flag`), `OWASP-LLM06` (`pii_detected`, `secret_detected`, `guardrail_output_block`), `OWASP-LLM08` (`mcp_tool_denied`, `mcp_tool_pin_mismatch`, `dangerous_tool_args`), `GOV-POLICY` (non-allow `policy_eval`), and `INFRA-ACCESS` (`unattributed_gpu_load`, `direct_port_access`, `auth_failed`). Correlation keys are strictly tenant-scoped (`(owner_id, run_id)`, `(owner_id, identity)`, `(owner_id, ip_address)`).
- **Correlation & Lifecycle**: stages single low/medium events in a pending window (`SECOPS_CORRELATION_WINDOW_S`, default `300s`) and immediately opens a `SecurityIncident` on high/critical single events (`secret_detected`, `guardrail_block`, `mcp_tool_pin_mismatch`, `unattributed_gpu_load`, `direct_port_access`) or >= 2 correlated events, upgrading severity on cross-category chaining. Deduplicates webhook notifications (`security_incident`) by cooldown while escalating immediately on severity increases.
- **API (`routers/secops.py`)**: `GET /admin/secops/summary`, `GET /admin/secops/incidents`, `GET /admin/secops/incidents/{incident_id}`, and CSRF-protected `PATCH /admin/secops/incidents/{incident_id}` (`open`, `acknowledged`, `resolved`, `false_positive`).

### Fleet Control Center (`observability/fleet_control.py`, `observability/api.py`)

`build_fleet_control_snapshot()` (served at `GET /api/v1/observability/fleet-control`, enabled in Community live mode) joins live `poller.get_snapshot()` data, `get_live_stats().snapshot()`, registered `ModelServer` rows, `k8s_mod.get_snapshot()`, `get_active_quarantines()`, and `get_circuit_breaker().get_status()`.
- Computes per-model concurrent interactive agent capacity (`estimated_max_concurrent_agents`) from observed/baseline decode throughput (`DEFAULT_SINGLE_STREAM_TPS = 35.0`, `MIN_AGENT_TPS_RATIO = 0.5`, `MIN_AGENT_TPS = 10.0`, `BATCH_SCALE_FACTOR = 4.0`) bounded by KV-cache headroom (`max(0, 100 - kv_cache_pct) / 100`), returning `0` when `healthy_replicas == 0`.
- Generates deterministic prioritized recommendations (`kv_cache_saturated`, `high_queue_depth`, `consolidation_candidate`, `circuit_breaker_open`, `model_quarantined`, `gpu_xid_error`, `gpu_high_temperature`, `high_unattributed_gpu_load`).

### Conman Infrastructure Orchestration (`services/conman_client.py`, `routers/conman.py`)

Optional integration with `deziss/conman` for live Docker/Podman, Compose stack, Docker Swarm, and Kubernetes scope/workload management (inert when `CONMAN_URL` is unset).
- **Config & SSRF Security**: reads runtime overrides from `SystemSetting` (`CONMAN_URL`, `CONMAN_API_KEY`, `CONMAN_MASTER_KEY`, `CONMAN_TIMEOUT_S`, `CONMAN_AUTO_REMEDIATE_ENABLED`, `CONMAN_REMEDIATE_COOLDOWN_S`) loaded at startup in `main.py` with env fallbacks. API/master keys are Fernet-encrypted at rest via `secret_crypto.py` and sent via `X-API-Key` / `X-Master-Key` (never `Authorization: Bearer`). `CONMAN_URL` is validated against cloud-metadata hosts (`169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`) and disallowed IP ranges.
- **Router & UI (`routers/conman.py`, `/admin/conman/*`, **System › Conman** `/conman`)**: manager-scoped reads (`/config`, `/status`, `/fleet`, `/links`, `/stacks`, `/agents/{agent_id}/containers`, container/pod logs & inspect, `/scopes/detail`, `/scopes/kubectl-hints`) and audited admin-only mutations (`PUT /config`, `POST /test`, container `start|stop|restart`, stack `up|start|stop|restart|down`, Swarm `scale`, K8s `scale|restart|delete_pod`, and cooldown-guarded `POST /remediate`). Removed from **Observe › Infrastructure › Control center** in favor of a dedicated **System › Conman** dashboard (`Stacks`, `Servers & containers`, `Kubernetes & Swarm`, `Configuration`).

### Port Direct Access Traces (`DirectPortTraceStore`)

`DirectPortTraceStore` in `services/port_access_service.py` maintains a thread-safe ring buffer (`MAX_DIRECT_TRACES`) fed by `record_from_report()` whenever port-access scans run.
- Merges peer hit history with live `ESTABLISHED` (`active_peers`) and `TIME_WAIT` (`time_wait_peers`) sockets, recording non-gateway or unexplained direct connections plus `unattributed_gpu_load` findings with watermark/cooldown deduplication.
- Mirrors recorded traces non-blockingly to Redis for cross-replica reads (`aget_direct_traces()`, served at `GET /api/v1/observability/port-access/traces`), and emits `direct_port_access` and `unattributed_gpu_load` events into `SecOpsEngine`.

### Official SDKs & Agent Execution Waterfall (`sdk/python`, `sdk/typescript`, `routers/agent_steps.py`)

- **Python (`sdk/python/`, package `llm-gateway-sdk` `0.2.0`, importable as `llm_gateway_sdk` or `deziss_gateway`)**: provides sync `Gateway` and async `AsyncGateway` clients (requiring optional `httpx`) alongside zero-dependency `agent_run`, `GatewayRun`, `run_headers`, and `current_run` helpers.
- **TypeScript (`sdk/typescript/`, package `@deziss/gateway` `0.1.0`)**: zero-dependency Fetch/SSE client for Node 20+, Deno, Bun, Workers, and browsers, plus `@deziss/gateway/node` using `AsyncLocalStorage` (`withAgentRun`) to propagate `x-llm-gateway-run-id`, `x-llm-gateway-agent`, `x-llm-gateway-parent-agent`, and `x-llm-gateway-session-id` across async calls.
- **Waterfall Correlation**: both SDKs emit run headers on `/v1/*` requests and report non-LLM spans (`tool`, `db`, `mcp`, `compact`, `handoff`, `cache`, `llm`) via `POST /v1/agents/steps` (`routers/agent_steps.py` → `observability/agents.py::record_client_step`), which `GET /api/v1/observability/agent-runs/{run_id}/timeline` joins with gateway/MCP steps and child runs into an end-to-end waterfall. See [docs/SDK.md](SDK.md).

