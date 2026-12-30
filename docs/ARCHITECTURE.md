# Architecture

FastAPI monolith reverse proxy fronting LLM backends (Ollama, vLLM, llama.cpp, Ray Serve, SGLang, TGI, Triton/TensorRT-LLM, LMDeploy, NVIDIA NIM, KServe, Xinference, LocalAI, OpenAI, Anthropic, Google, Groq, custom). Runs on **uvloop** with **redis.asyncio** for non-blocking rate limiting and prompt caching; streams responses pass-through via **pure ASGI** middleware; exports OpenInference traces to Arize Phoenix.

## Middleware chain (outermost → innermost)

Registered via `app.add_middleware` (no `BaseHTTPMiddleware` buffering):

| # | Class | Responsibility |
|---|---|---|
| 1 | `SecurityHeadersMiddleware` | HSTS, CSP (`script-src 'self'`), `X-Frame-Options` |
| 2 | `IPTrackingMiddleware` | Records client IP + last-seen timestamp |
| 3 | `CSRFMiddleware` | Double-submit cookie for `/admin` & `/auth` mutations |
| 4 | `LoginRateLimitMiddleware` | Brute-force protection on login endpoints |
| 5 | `BackpressureMiddleware` | Caps in-flight requests; holds slot until stream finishes |
| 6 | `PolicyMiddleware` | Scope policy evaluation + audit log |
| 7 | `AuthMiddleware` | Validates API key (cached) or passes cookie auth. Exempt: `/`, `/health`, `/docs`, `/openapi.json`, `/admin/*`, `/auth/*`. |

## Request & resilience pipeline

1. **Auth / policy / rate limit**: `IPTrackingMiddleware` → `PolicyMiddleware` → `AuthMiddleware` → router (`proxy.py` V1, `v2_proxy.py` V2) → `proxy_helpers.py` (`apply_rate_limit`, `get_owner_id_from_request`, `check_owner_permissions`, `build_backend_auth_headers`).
2. **Routing modes**:
   - **V1 auto** (`/{path}`): matches `model` field. `ENABLE_EXPERIMENTAL_ROUTING=false` picks first backend; `true` random load-balances. `ROUTING_STRATEGY` selects `least_busy`, `weighted_random`, `gpu_aware`, `cost_aware`, or `prefix_aware` — see [docs/ROUTING.md](ROUTING.md).
   - **V2 direct** (`/direct/{backend_name}/{path}`): named backend; skips *routing* only, never guardrails/PII/spend/rate limits ([docs/GUARDRAIL_CONFORMANCE.md](GUARDRAIL_CONFORMANCE.md)).
   - **V2 provider** (`/provider/{provider}/{path}`): matches `backend_type`.
3. **Pooling, retry & circuit breaker**: pooled HTTPX clients (`keepalive_expiry=15.0s`, `UPSTREAM_TIMEOUT=120.0s`). On transport errors (`ConnectError`, `ConnectTimeout`, `ReadTimeout`, `ReadError`, `RemoteProtocolError`, `WriteError`, `TransportError`), evicts the dead client via `_reset_client(base_url)`. Up to 3 attempts with backoff (1s → 2s → 4s) when `ENABLE_RETRY_BACKOFF=true` (min 2 attempts by default), then tries `fallback_urls`. Any 5xx counts as a circuit failure. `CircuitBreaker` opens after `CIRCUIT_BREAKER_FAILURE_THRESHOLD` (5) failures and half-opens after `CIRCUIT_BREAKER_RECOVERY_TIMEOUT` (30s) allowing a single probe.
4. **Granular `(backend, model)` quarantine**: `401`/`403` → `QUARANTINE_FORBIDDEN` (1h), `429` → `QUARANTINE_RATE_LIMIT` (5m), `503` → `QUARANTINE_OVERLOADED` (1m), `500`/`502`/`504` → `QUARANTINE_SERVER_ERR` (30s). Failover chains skip quarantined targets.

## Security & encryption

- **Auth**: API key (`Authorization: Bearer sk-gateway-...` or `x-api-key`, SHA-256 in `apikey.key_hash`); session cookie `fastapiusersauth` (FastAPI-Users); `X-Spiffe-ID` header (MVP trusted mesh sidecar).
- **Authorization**: `PolicyMiddleware` (`chat` scope) → `proxy_helpers.check_owner_permissions` (`backend.allowed_endpoints` + `OwnerPermission` row) → danger block (`/api/pull`, `/api/delete`, `/api/push`, `/api/create` when `owner.block_endpoints=true`). `admin`/`manager` UI roles bypass owner permission checks.
- **Encryption at rest**: Fernet (`enc:v1:`) for `providerkey.encrypted_key` and `llmbackend.api_key` using `GATEWAY_SECRET_KEY` (fallback: `ENCRYPTION_KEY` → `SECRET_KEY` → `AUTH_SECRET` → ephemeral). Legacy plaintext keys: `POST /admin/backends/encrypt-keys`. `OwnerService` raises `RuntimeError` if `ENCRYPTION_KEY` is unset.

## Services & database

Singletons exposed via `get_*_service()` under `services/`: `config_service.py` (`ConfigService`), `auth_service.py` (`AuthService`), `owner_service.py` (`OwnerService`), `email_service.py` (`EmailService`), `federation_service.py` (`FederationService`), `secops_service.py` (`SecOpsEngine`), `conman_client.py` (SSRF-guarded Docker/Swarm/K8s client), `port_access_service.py` (`DirectPortTraceStore`).

**Core & extended tables** (22 tables as of v0.19.0):

| Table(s) | Key role |
|---|---|
| `USER`, `OWNER`, `INVITECODE` | Auth users, tenants (`rate_limit_rpm/tpm`, `max_concurrency`, `monthly_budget_usd`, `block_endpoints`), invites |
| `APIKEY`, `OWNERPERMISSION`, `PROVIDERKEY` | Hashed keys (`scopes`, `expires_at`, `rate_limit_rpm`), per-owner model/endpoint ACLs, encrypted provider keys |
| `LLMBACKEND`, `ModelServer` (`model_server`) | Registered backends (`base_url`, `backend_type`, `api_key` encrypted, `models`, `fallback_urls`, `allowed_endpoints`) |
| `FallbackChain`, `ModelAlias`, `SYSTEMSETTING` | Failover chains, alias → model+backend map, runtime key/value config |
| `SpendRecord`, `ModelPricing`, `ModelTelemetryRollup` | Spend attribution, USD pricing catalog, time-bucketed rollups |
| `CachedResponse`, `AuditLog` | Exact-match prompt cache; tamper-evident audit trail (`RETENTION_DAYS_AUDIT`) |
| `AlertRule`, `AlertIncident` | Metric alert rules and deduped incidents |
| `AgentRun`, `AgentStep` | Agent workflow runs, step waterfalls, handoff edges |
| `GpuHost`, `NodeHost`, `ObsIntegration`, `PolicyProfile` | GPU/node inventory, external exporters, TTL-cached per-tenant policy overrides (`/admin/policy-profiles`) |

## Admin UI (`frontend/` → `src/llm_gateway/static/app/`)

React 19, Vite 8, TanStack Router + Query, Tailwind CSS 4, Base UI, uPlot. Served by `routers/spa.py`:
- `/assets/*` (immutable, 1y cache); SPA paths serve `index.html` (`no-store`); `/app/*` and legacy `/admin/dashboard`, `/admin/view/*`, `/auth/login` redirect to root paths (`routers/ui.py`).
- `GET /admin/ui/context` returns bootstrap JSON (user, role, license capabilities, tier, flags, scopes).
- Adding a top-level route requires adding it to **both** `SPA_EXACT_ROUTES` and the `_spa_page` loop in `routers/spa.py` (new first segments go in `SPA_SUBTREE_PREFIXES`) so `is_spa_path()` exempts it from API auth/CSRF middleware.
- Dev/check: `make frontend` (build), `make frontend-dev` (Vite `:5173` → `GATEWAY_URL`, default `:8000`), `make frontend-check` (Biome, TS, Vitest).

## Telemetry, federation & deployment tracking

- **Phoenix tracing** (`telemetry/`: `tracing.py`, `metrics.py`, `streaming.py`, `setup.py`): OpenInference spans (`llm.model_name`, `llm.input_messages`, `llm.output_messages`, `llm.token_count.{prompt,completion,total}`, `llm.time_to_first_token`, `owner.id`, `provider`, `backend.name`, `routing_mode`), isolated per tenant as project `gateway-{owner}-{provider}`.
- **Prometheus/OTLP metrics**: `llm_gateway_requests_{total,success_total,failed_total}`, `llm_gateway_{prompt,completion,total}_tokens_total`, `llm_gateway_request_duration_seconds`, `llm_gateway_backend_latency_seconds`.
- **Federation** (`federation_service.py`): polls every 30s when `ENABLE_MODEL_FEDERATION=true` (`ollama`: `/api/tags`; `vllm`/`openai`/`groq`/`custom`: `/v1/models`; `anthropic`: `/v1/models` with `x-api-key` + `anthropic-version`; `google`: unsupported).
- **Deployments** (`observability/api.py::build_deployments`, `export/server_gauges.py`, `alerts/incidents.py::_add_deployment_samples`): merges model servers (`observability/collect/servers.py`, `engines.py`), Docker agent (`agent/llm_gpu_agent/containers.py`), and Kubernetes loop (`observability/collect/k8s.py`, `OBS_K8S_POLL_INTERVAL=30s`, CRDs for KServe/KubeRay/NIM/LeaderWorkerSet, DB session closed before cluster I/O).

## v3.1–v3.3 subsystems & SDKs

- **`"auto"` Model Optimizer** (`routing/model_optimizer.py`, `routers/optimizer.py`): triggers on `model` in `auto`, `smart-route`, `auto-router`, `optimizer`, `optimal`, `*`. Loads `OPTIMIZER_POLICY_JSON` (`cache_bus` key `optimizer.policy`) + `ProjectOptimizerOverride`. Filters permitted/healthy/non-quarantined `(backend, model)` pairs by context window, tools, vision, `max_cost_per_request_usd`, and remaining budget (`budget_ceiling_steering`); scores on cost (`log1p`), latency (`LiveStats`/EWMA), quality (`quality_tier` 1–5 + `routing/complexity.py`), and headroom (`kv_cache_pct`, queue depth) under `balanced`/`cost_first`/`latency_first`/`quality_first`/`custom`. Sets `X-Gateway-Optimizer`. API: `GET/PUT /admin/optimizer/policy`, `POST /admin/optimizer/simulate`.
- **SecOps Correlation** (`services/secops_service.py`, `routers/secops.py`): non-blocking ingest from `AuditLogger.log()` (skips `security_incident`). Maps to `OWASP-LLM01` (`prompt_injection`, `guardrail_block`, `guardrail_flag`), `OWASP-LLM06` (`pii_detected`, `secret_detected`, `guardrail_output_block`), `OWASP-LLM08` (`mcp_tool_denied`, `mcp_tool_pin_mismatch`, `dangerous_tool_args`), `GOV-POLICY` (non-allow `policy_eval`), `INFRA-ACCESS` (`unattributed_gpu_load`, `direct_port_access`, `auth_failed`). Tenant-scoped keys (`(owner_id, run_id|identity|ip_address)`), window `SECOPS_CORRELATION_WINDOW_S` (`300s`). Opens `SecurityIncident` immediately on high/critical events or ≥2 correlated events; deduplicates webhooks by cooldown. API: `GET /admin/secops/summary`, `GET /admin/secops/incidents[/{id}]`, CSRF-protected `PATCH /admin/secops/incidents/{id}`.
- **Fleet Control Center** (`observability/fleet_control.py`, `GET /admin/observability/fleet-control`, Community live mode): joins `poller.get_snapshot()`, `get_live_stats().snapshot()`, `ModelServer`, `k8s_mod.get_snapshot()`, `get_active_quarantines()`, `get_circuit_breaker().get_status()`. Computes `estimated_max_concurrent_agents` (`DEFAULT_SINGLE_STREAM_TPS=35.0`, `MIN_AGENT_TPS_RATIO=0.5`, `MIN_AGENT_TPS=10.0`, `BATCH_SCALE_FACTOR=4.0`, KV headroom; `0` if `healthy_replicas==0`) and recommendations (`kv_cache_saturated`, `high_queue_depth`, `consolidation_candidate`, `circuit_breaker_open`, `model_quarantined`, `gpu_xid_error`, `gpu_high_temperature`, `high_unattributed_gpu_load`).
- **Conman** (`services/conman_client.py`, `routers/conman.py`, UI **System › Conman** `/conman`): optional `deziss/conman` integration (inert if `CONMAN_URL` unset). Runtime settings in `SystemSetting` (`CONMAN_URL`, `CONMAN_API_KEY`, `CONMAN_MASTER_KEY`, `CONMAN_TIMEOUT_S`, `CONMAN_AUTO_REMEDIATE_ENABLED`, `CONMAN_REMEDIATE_COOLDOWN_S`); keys encrypted via `secret_crypto.py` and sent via `X-API-Key` / `X-Master-Key`. SSRF-blocks metadata hosts (`169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`). Manager reads (`/config`, `/status`, `/fleet`, `/links`, `/stacks`, `/agents/{agent_id}/containers`, logs/inspect, `/scopes/detail`, `/scopes/kubectl-hints`); audited admin mutations (`PUT /config`, `POST /test`, container/stack lifecycle, Swarm `scale`, K8s `scale|restart|delete_pod`, `POST /remediate`).
- **Port Direct Access Traces** (`DirectPortTraceStore` in `services/port_access_service.py`): thread-safe ring buffer (`MAX_DIRECT_TRACES`) fed by `record_from_report()`. Tracks non-gateway `ESTABLISHED`/`TIME_WAIT` sockets and `unattributed_gpu_load`, mirrors to Redis (`aget_direct_traces()` → `GET /admin/observability/port-access/traces`), and feeds `SecOpsEngine`.
- **Official SDKs & Waterfall** (`sdk/python`, `sdk/typescript`, `routers/agent_steps.py`): Python `llm-gateway-sdk` `0.2.0` (`llm_gateway_sdk`: `Gateway`, `AsyncGateway`, zero-dep `agent_run`/`GatewayRun`/`run_headers`/`current_run`) and TS `@deziss/gateway` `0.1.0` (zero-dep Fetch/SSE + `@deziss/gateway/node` `AsyncLocalStorage` `withAgentRun`). Propagate `x-llm-gateway-{run-id,agent,parent-agent,session-id}`; report spans (`tool`, `db`, `mcp`, `compact`, `handoff`, `cache`, `llm`) via `POST /v1/agents/steps` (`observability/agents.py::record_client_step`), joined in `GET /admin/observability/agent-runs/{run_id}/timeline`. See [docs/SDK.md](SDK.md).
