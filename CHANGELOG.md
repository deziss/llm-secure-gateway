## [3.7.2] - 2026-12-31

Release Notes: KV-cache data for vLLM engines behind a router.

No database migration and no new settings are required. The fix is in the GPU agent: update the agent on every GPU host.

### 🐛 Fixed: no KV-cache data for vLLM engines behind a router

- **GPU agent (`agent/llm_gpu_agent/`):** Inference containers that publish no port, such as vLLM engines behind a production-stack router, are now read on their private Docker address. Before, the agent only tried `127.0.0.1` and found nothing. Needs Docker discovery (`GPU_AGENT_DOCKER`, on by default when the socket is mounted).
- **Models page:** The note on an empty KV-cache chart for a router now says how to get the data.

## [3.7.1] - 2026-12-31

Release Notes: KV-cache data from the GPU agent, mobile layout fixes, and frontend bug fixes.

No database migration and no new settings are required. Update the GPU agent together with the gateway so KV-cache readings can be matched to the right model server by port. If you opened the client snippets dialog with a real API key on an earlier version, that key may be in your proxy or access logs; rotate it.

### 🐛 Fixed: missing KV-cache data, mobile layout, and frontend bugs

- **KV cache (`observability/collect/`, `ingest.py`, `api.py`):** Readings reported by the GPU agent are now used when the gateway cannot scrape the engine itself. Data-parallel vLLM ranks are averaged instead of summed.
- **Engines without `/metrics`:** A 404, 405 or 501 no longer marks a healthy model server as down.
- **Projects API:** An unknown project `type` returns 422 instead of being stored and breaking the projects list.
- **Model servers:** Removing a provider preset now takes effect and deletes its stored credentials.
- **Mobile:** Docs & guides appears in the sidebar, which now closes with Escape and keeps focus inside. Panels, tables, tabs and toolbars fit narrow screens.
- **Client snippets:** The API key is filled in by the browser and is no longer sent in the request URL.
- **Playground:** The API tester sends the right body for each endpoint; chat shows errors sent mid-stream, applies max tokens to Ollama, and keeps the conversation when you leave during a reply.
- **Forms and dashboard:** Key limits and node or Kubernetes names show validation errors, and dashboard polling stops when you leave the page.
- **Image builds (`Dockerfile`, `docker-publish.yml`):** The admin UI is built natively instead of under arm64 emulation, which could hang the build. Image builds have a time limit and are tried up to 3 times.

## [3.7.0] - 2026-12-30

Release Notes: Gateway and GPU agent hardening, with required production secrets.

No database migration is required. Read "Upgrading to `3.7.0`" in `UPGRADE.md` before updating a production compose deployment.

### ⚠️ Changed: action required on upgrade

- **`docker-compose.prod.yml`** does not start until `POSTGRES_PASSWORD`, `DEFAULT_ADMIN_EMAIL` and `DEFAULT_ADMIN_PASSWORD` are set. An existing database keeps its old password until you change it in Postgres.
- **`DEFAULT_ADMIN_PASSWORD`** only creates the first admin. Changing it later has no effect; use `scripts/reset_admin_password.py`.

### 🐛 Fixed: agent stalls and lost pushes, double-counted batches, and crashed background loops

- **GPU agent stalls (`agent/llm_gpu_agent/{inference/collector,workload}.py`):** Inference probes run in the background and in parallel, and a failing `docker ps` is cached, so a hung engine or container daemon no longer delays GPU samples.
- **GPU agent push reliability (`push.py`, `app.py`):** SIGTERM shuts down cleanly and spools samples still in memory; HTTP 413 splits the batch instead of dropping it; a full disk loses one batch instead of all of them.
- **AMD and NVIDIA collection (`collect.py`):** `"N/A"` values from `amdsmi` no longer break sampling; MI300 power, temperature, and per-process VRAM are reported; NVML restarts after a driver reload.
- **Inference metrics (`inference/collector.py`):** Data-parallel vLLM engines are summed, `vllm:prompt_tokens_cached_total` is read, and all of an engine's ports are tried. Ollama no longer reports its VRAM share as KV-cache utilization.
- **Agent ingest (`observability/ingest.py`):** Batches are claimed atomically before processing, and across replicas and restarts when `REDIS_URL` is set, so a retried batch is not counted twice.
- **Background loops (`background.py`, `main.py`):** A crashed loop restarts with backoff and shows on `/health/ready`. Shutdown waits for loops, emails and webhooks to finish before the final flushes.
- **Fire-and-forget tasks:** Emails, webhooks and MCP connection cleanup keep a task reference, so they can no longer be garbage collected mid-run.
- **Key expiry webhooks:** `key_expiring` and `key_expired` are sent at most once per key per day instead of on every cache miss.
- **Health probes:** Compose healthchecks and `k8s-manifest.yaml` use `/health/ready`, since `/health` returns 200 during a DB outage.
- **`GET /readyz`:** The body says `"ok": false` when samples are stale, matching the 503 status.

### 🔒 Security: no default passwords, and API keys stop at expiry

- **No default passwords in `docker-compose.prod.yml`:** `POSTGRES_PASSWORD`, `DEFAULT_ADMIN_EMAIL` and `DEFAULT_ADMIN_PASSWORD` are required. The `replicator` role is created only when `REPLICATION_PASSWORD` is set. See `UPGRADE.md` before upgrading.
- **Admin password (`main.py`):** Startup no longer overwrites the stored admin password with `DEFAULT_ADMIN_PASSWORD`, which undid changes made in the UI. Use `scripts/reset_admin_password.py` to reset it.
- **API key expiry (`services/auth_service.py`):** A cached key stops working when it expires instead of up to 60 seconds later.
- **GPU agent outbound HTTP (`loopback.py`, `push.py`):** Loopback probes ignore `http_proxy` and refuse redirects; the push client no longer replays its token to a redirect target.

### ⚡ Improved: updated runtime dependencies

- **Runtime:** OpenTelemetry 1.46.2/0.67b2, starlette 1.11.2, fastapi 0.168.5, redis 8.2.1, sqlmodel 0.0.53, python-multipart 0.0.37, asgiref 3.14.0, protobuf 7.37.1, python-dotenv 1.2.5 and aiosmtplib 5.1.5. `python-multipart` now rejects malformed multipart boundaries and headers.
- **Dependabot:** Related and non-major Python updates are grouped, so packages that pin each other move together.

## [3.6.3] - 2026-12-30

Release Notes: **`v3.6.3`** is a security, reliability, and documentation-cleanup release. It fixes **16 HIGH/MEDIUM security and correctness issues** across the Python gateway, GPU agent, Rust proxy, and Python/TypeScript SDKs; removes deprecated functions, insecure endpoints, and legacy `deziss` code aliases/headers/env fallbacks; renames the Helm chart to `deployments/helm/llm-gateway/`; compacts 20 documentation files (−3,582 net lines) while fixing 24 stale references and 8 broken anchors; and fixes the 6 pre-existing test isolation failures blocking Dependabot PRs #51–#56 (`3,013 passed, 1 skipped, 0 failed`). No database migration is required.

### 🔒 Security

- **Remote image inliner SSRF & DoS hardening (`src/llm_gateway/services/image_inliner.py`):** Reused `mcp.ssrf.check_ip`, `resolve_and_vet`, and `read_capped`; pinned resolved IPs (`_ImagePinnedTransport`), rejected userinfo/fragments/`localhost`/`metadata.google.internal`, disabled redirects (`follow_redirects=False`), capped downloads at 10 MiB (`MAX_IMAGE_BYTES`), and enforced `image/*` content type.
- **Bot token leak & fail-open Discord signature fix (`services/discord_bot.py`, `services/slack_bot.py`):** Switched outbound backend `Authorization` header from the bot token to `backend.api_key`, sanitized user-facing error messages, and added fail-closed `cryptography` Ed25519 verification fallback when `pynacl` is unavailable.
- **Self-service guard-rail enforcement (`routers/owners.py`):** Applied non-admin/non-manager restrictions on `POST /admin/keys` and `POST /admin/owners` matching `PATCH`.
- **Constant-time secret checks, XSS escaping & DoS bounds (`routers/bots.py`, `services/email_service.py`, `middleware.py`):** Switched webhook, CSRF, and `X-Spiffe-Token` comparisons to `secrets.compare_digest`; escaped dynamic Telegram HTML; returned HTTP 400 on invalid JSON in `discord_webhook`; enabled Jinja2 `select_autoescape(["html", "htm", "xml"])`; and added idle-IP pruning on `LoginRateLimitMiddleware._attempts`.
- **Rust proxy auth header stripping, scope enforcement & chunked buffering (`rust/llm_gateway_proxy/src/{proxy,auth}.rs`):** Added `strip_auth: bool` to strip caller `authorization`, `x-api-key`, and `cookie` headers on direct upstream forwarding (preserving them on Python fallback); removed `chat` wildcard scope bypass onto `/v1/embeddings` and unknown routes while aligning `llm:chat`/`llm:embed`/`llm:read`/`read_only`; and required `Some(len) <= MAX_JSON_USAGE_INSPECT_BYTES` for JSON usage buffering.
- **GPU agent loopback bypass fix (`agent/llm_gpu_agent/{containers,engines}.py`):** Replaced `host.startswith("127.")` with `localhost` / `ipaddress.ip_address(host).is_loopback` (blocking `127.evil.com`).

### 🐛 Fixed

- **GPU agent `inspect` subcommand & Prometheus mapping (`agent/llm_gpu_agent/workload.py`, `inference/collector.py`):** Added missing `"inspect"` subcommand to `RuntimeProbe._INSPECT`; removed cumulative counter `nv_inference_request_success` from `running_requests` and byte count `nv_gpu_memory_used_bytes` from `kv_util`.
- **DB session leak & unbounded `AgentStep` query (`routers/backends.py`, `observability/agents.py`):** Closed DB session before streaming 300s Ollama pulls; replaced full `(run_id, seq)` scan in `flush_agent_records` with SQL `GROUP BY` + `func.max(AgentStep.seq)`.
- **TypeScript SDK fixes (`sdk/typescript/src/{node,client}.ts`):** Dropped unused `legacy` param from `envFallback` and added case-insensitive header deduplication in `buildHeaders()`.
- **CI test isolation & Dependabot PR blockers (`tests/test_tracking.py`, `tests/test_tracking_details.py`, `tests/test_obs_live_mode.py`, `tests/test_follower_local_scrape.py`):** Cleared `direct_port_trace_store` in `setup_method()`, added `"direct"` to `ENTRY_KEYS`, classified `GET /agents/health` and `GET /port-access/diagnostics` as `LIVE`, and fixed `from test_push_multireplica import FakeRedis`.

### 🧹 Removed & Changed

- Removed `LiveStats.drain_minute_rollups()` (`observability/store.py`), deprecated `GET /admin/observability/port-access/explain` (`observability/api.py`, `POST` remains), `DezissRun` alias and `sdk/python/deziss_gateway/` compatibility namespace, `DEZISS_*` SDK env fallbacks, `x-deziss-*` header aliases (`context/session.py`, `observability/agents.py`), and `RULES_EXPORT_LEGACY_FORMATS = ("deziss-alert-rules",)` (`routers/alerts.py`).
- Renamed Helm chart `deployments/helm/deziss-llm-gateway/` → `deployments/helm/llm-gateway/` and updated all 21 chart/template files.
- Compacted `README.md` (single dashboard screenshot, minimal Service Access Points without Phoenix/playground, removed Architecture/Playgrounds/Licencia sections) and 19 other documentation files (−3,582 net lines); fixed 24 stale references and 8 broken heading anchors across 11 docs.

## [3.6.0] - 2026-12-29

Release Notes: **`v3.6.0`** introduces three major architectural modules: the **Universal Inference Intelligence Agent** (`src/llm_gateway/inference_agent/` + zero-dependency standalone collector inside `agent/llm_gpu_agent/inference/` with `/v1/inference`, `/api/v1/inference/kv-cache/*`, and `POST /snapshot` disabled by default), the **Context Integrity Engine** (`src/llm_gateway/context_intelligence/` with typed segments, immutable versioned `FactRegistry`, 5 deterministic validators catching entity/value swaps, CAS atomic compaction, and full benchmark suite `NUM`/`TAB`/`RAG`/`AGT`/`CMP`), and **Agent-to-Agent Data Transfer Lineage** (`observability/transfers.py` with separated latencies and SHA-256 payload verification). No database migration is required.

### ✨ Added

- **Universal Inference Intelligence Agent (`src/llm_gateway/inference_agent/`, `agent/llm_gpu_agent/inference/`, `routers/inference_kv.py`, `docs/INFERENCE_INTELLIGENCE.md`):** Plugin-based engine registry with L1 adapters for **vLLM**, **SGLang / HiCache**, **Ollama** (`confidence="inferred"`), **Triton / TRT-LLM**, **TGI**, **llama.cpp**, and **custom**, strictly separating query `hit_ratio` vs `token_reuse_ratio` and `direct` vs `inferred` provenance. Integrated pure-stdlib, loopback-only collector directly into `agent/llm_gpu_agent/` (`GET /v1/inference`, zero new deps). Added `/api/v1/inference/kv-cache{,/pools,/blocks,/residency,/events,/transfers,/diagnostics,/ingest}` and `POST /snapshot` (disabled by default → `403` unless `INFERENCE_KV_SNAPSHOT_ENABLED=true` + admin).
- **Context Integrity Engine & Benchmark Suite (`src/llm_gateway/context_intelligence/`, `tests/context_intelligence/`, `docs/CONTEXT_INTEGRITY.md`):** Added 11 typed `SegmentType`s, immutable versioned `FactRegistry` (`active` vs `superseded`, `SourceRef` provenance, conflict preservation, duplicate-label disambiguation, tenant/agent isolation), 5 deterministic validators (numerical `Decimal`, relationship catching `ENTITY_VALUE_SWAP`, referential, calculation rules, fail-closed `IntegrityReport` emitting `CRITICAL: CONTEXT INTEGRITY FAILURE`), CAS `AtomicCompactionCoordinator`, and full benchmark suite (`NUM-001..005`, `TAB-001..002`, `RAG-001..003`, `AGT-001..002`, `CMP-001..003`, plus Product A/B price-swap reproduction).
- **Agent-to-Agent Transfer Lineage (`src/llm_gateway/observability/transfers.py`, `tests/observability/test_transfers.py`, `docs/AGENT_COMMUNICATION.md`):** Added `TransferTracker` recording `message_id`, `trace_id`, `parent_message_id`, `dataset_id`, `context_epoch`, `artifact_ref`, `compression_ratio`, 6 separated latencies, SHA-256 verification, `payload_corruption` alerts, and lineage DAG queries.

### 🔧 Chore

- Added `go-agent/` to `.gitignore` so the standalone Go `deziss-agent` prototype remains local/untracked for now.

## [3.5.0] - 2026-12-29

Release Notes: **`v3.5.0`** ships **R1–R3** from Implementation Plan v2 plus UI polish: **Direct Trace Diagnostics** (`/admin/observability/port-access/diagnostics`), **Agent Trace Health** (`/admin/observability/agents/health`), **single-click theme toggle & mobile Docs/Help cleanup**, **Context 2.0 5-tier inheritance** (`Global → Project → API Key → User → Agent` with non-global `mode="off"` = inherit, `AgentContextProfile`, admin API, Python/TypeScript SDK helpers, and **Observe › Context** Inheritance Preview/CRUD UI), **separated Kubernetes health probes** (`/health/{startup,live,ready}`), a **production Helm chart** (`deployments/helm/deziss-llm-gateway/`), and **release metadata validation** (`scripts/check_release_metadata.py`). Includes additive migration `037_context_2_hierarchy`.

### ✨ Added

- **Context 2.0 5-Tier Inheritance (`auth/models.py`, `models.py`, `alembic/versions/037_context_2_hierarchy.py`, `context/settings.py`, `routers/context.py`, `sdk/`, `frontend/src/features/observe/context/`):** Added `User.context_config`, `AgentContextProfile`, per-field resolver `resolve_context_policy()` (`global → project → api_key → user → agent`) where non-global `mode="off"` inherits and explicit boolean `false` overrides remain honored. Added `/admin/context/effective`, `GET/PUT /admin/context/users/{user_id}`, and `GET/POST/PATCH/DELETE /admin/context/agents` (upsert/race-safe, RBAC & tenant-scoped). Extended Python & TypeScript SDKs with `context_headers` / `contextHeaders`, `agent` / `context_profile` chat header injection, and `context.effective(...)`. Added **Inheritance Preview**, **User Context Override**, and **Agent Profiles** UI in **Observe › Context › Settings**.
- **Kubernetes Health Probes & Helm Chart (`main.py`, `deployments/helm/deziss-llm-gateway/`, `docs/KUBERNETES.md`):** Added separated `GET /health/startup`, `GET /health/live` (independent of DB/Redis outages), and `GET /health/ready` (`SELECT 1` + optional Redis `ping()`). Added Helm chart (`Chart.yaml`, `values{,-dev,-prod}.yaml`, Gateway & Frontend Deployments/Services, `pre-install,pre-upgrade` migration Job, HPA, PDB, NetworkPolicy, RBAC, SSE-tuned Ingress & Gateway API `HTTPRoute`, `ServiceMonitor`, and optional GPU agent `DaemonSet`).
- **Direct Trace Diagnostics & Agent Trace Health (`services/port_access_service.py`, `observability/agents.py`, `observability/api.py`, `frontend/src/features/observability/`):** Added `GET /admin/observability/port-access/diagnostics` + **Direct trace diagnostics** panel inside **Observe › Infrastructure › Port direct access traces**, and `GET /admin/observability/agents/health` + **Trace pipeline** strip inside **Observe › Traces › Agents**.
- **Release Metadata Validator (`scripts/check_release_metadata.py`):** Validates version parity across all 6 release metadata sources (`pyproject.toml`, `frontend/package.json`, `agent/pyproject.toml`, `agent/llm_gpu_agent/__init__.py`, `src/llm_gateway/observability/__init__.py`, and `README.md` version badge).

### 🐛 Fixed

- **Single-Click Theme Toggle & Mobile Navigation Cleanup (`topbar.tsx`, `guides.tsx`, `nav.ts`, `app-shell.tsx`):** Replaced the 3-button theme switcher with a single toggle cycling `light → dark → system` on every click, and hid Docs/Help buttons and the `Resources` sidebar group on mobile/tablet (`< lg`).
- **Canonical Observability API Docs & Metadata Sync (`README.md`, `docs/`):** Normalized all stale `/api/v1/observability/...` references to `/admin/observability/...` and synced `README.md` badges (`3.5.0`, `FastAPI 0.168.3+`, `2941 passing`).

## [3.4.5] - 2026-12-25

Release Notes: **`v3.4.5`** moves **Conman** into its own **System › Conman** (`/conman`) stack dashboard, turns **Playgrounds** into a collapsible sidebar dropdown with persistent **Chat** settings/history toggle/project selector, filters gateway self/egress traffic & registered-server noise out of **Port direct access traces**, surfaces external direct callers with a **`Direct`** badge in **Dashboard › Edge connectivity**, and removes the project initials avatar badge from **Projects & keys**. No database migration is required.

### ✨ Added

- **Dedicated `System › Conman` Stack Dashboard (`/conman`, `features/conman/conman-page.tsx`, `routes/_admin/conman.tsx`):** Moved Conman out of **Observe › Infrastructure › Control center** into its own **System** sidebar navigation entry (`minRole: "manager"`). Includes a live KPI summary strip (`Servers / agents`, `Active stacks`, `Containers`, `K8s & Swarm`), a **Stacks** dashboard with per-server filtering and lifecycle controls (`Start`, `Restart`, `Stop`, `Down`, `View on server`), **Servers & containers** (expandable container logs/inspect/start/stop/restart), **Kubernetes & Swarm** (scope details, pod logs, rollout restart, scaling, `kubectl` hints), and **Configuration**.
- **Collapsible `Playgrounds` Sidebar Dropdown & Chat Persistence (`app/shell/nav.ts`, `app/shell/app-shell.tsx`, `features/playground/chat/chat-page.tsx`):** Combined `Playgrounds` (`API tester`, `Chat`, `Embeddings`, `Compare models`) into a collapsible sidebar dropdown (persisted in `localStorage`, auto-expanded on `/playground*` routes). **Chat** now remembers the last selected `provider`, `model`, `projectId`, `system`, `temperature`, `maxTokens`, `streaming`, `vision`, and `historyEnabled` across page switches, adds a **Project** selector (scoping saved history per project), and adds a **Chat history** on/off switch (on: persisted locally and sent as multi-turn context; off: stateless single-turn without saving).
- **Dashboard `Direct` Caller Badge (`services/port_access_service.py`, `tracking.py`, `features/dashboard/panels.tsx`):** Added `get_direct_caller_ips()` and merged external direct-port callers into `tracking.get_active_ips()` with `direct: true`, displaying a **`Direct`** badge in **Dashboard › Edge connectivity**.

### 🐛 Fixed

- **Exclude Gateway Self/Egress & Registered-Server Noise from Port Direct Access Traces (`services/port_access_service.py`):** `DirectPortTraceStore` now excludes gateway self/egress (`egress_ip`, `verdict == "gateway"`, `"self"` reason) and registered-server `unattributed_gpu_load` entries without external caller IPs by default (both on recording and in `list_traces()`).
- **Projects & Keys Row Cleanup (`features/projects/projects-page.tsx`):** Removed the initials avatar badge displayed before each project name.

## [3.4.0] - 2026-12-25

Release Notes: **`v3.4.0`** adds the **Model Permission Approval Gate** (users request model server access with allowed models and justification comments; admins approve, reject, or revoke from **Projects & keys** with optional review notes and audit events) and hardens **backend upsert & concurrent `IntegrityError` race safety** across 7 persistence paths (`OwnerPermission`, `ProviderKey`, `ModelPricing`, `auto_seed_pricing_for_provider`, `McpServer`, `McpOAuthConsent`, and `SystemSetting`). Includes additive migration `036_permission_requests`.

### ✨ Added

- **Model Permission Approval Gate (`models.py`, `alembic/versions/036_permission_requests.py`, `routers/owners.py`, `frontend/src/features/projects/`):** Added `PermissionRequest` (`permission_request` table) and endpoints `/admin/projects/{owner_id}/permission-requests` (`POST`/`GET`), `/admin/permission-requests` (`GET`, admin-only queue), and `/admin/permission-requests/{request_id}/{approve,reject,revoke}` (`POST`, admin-only). Approving upserts `OwnerPermission` (optionally narrowing `allowed_models`) and invalidates the permission cache; revoking deletes the matching `OwnerPermission` and invalidates the cache. All transitions emit audit events. Added **Request model access** form (non-admin users), **Access requests** list in the permissions dialog, and the **Permission approval gate** queue panel on **Projects & keys**.

### 🐛 Fixed

- **Backend Upsert & Concurrent Race Safety (`routers/owners.py`, `services/owner_service.py`, `services/spend_service.py`, `services/pricing_catalog.py`, `routers/mcp_admin.py`, `mcp/oauth_server.py`, `routers/settings.py`):** Fixed the `POST /admin/projects/{owner_id}/permissions` `500 Internal Server Error` when granting an already-permitted `(owner_id, backend_name)` pair by switching to safe upsert (`_upsert_owner_permission()`) with `IntegrityError` rollback/retry, and updated the dialog button label to **Update access** when already granted. Audited all `UniqueConstraint` / `unique=True` / primary-key insert paths and added `IntegrityError` rollback/retry (or `409 Conflict` for `create_mcp_server`) across `ProviderKey`, `ModelPricing`, `auto_seed_pricing_for_provider`, `McpServer`, `McpOAuthConsent`, and `SystemSetting`.

## [3.3.0] - 2026-12-25

Release Notes: **`v3.3.0`** fixes long-context coding-agent slowdowns & `/compact` `422` failures and refreshes all documentation for `v3.1.0`–`v3.3.0`: **APC-safe Tier-1 tool clearing** (`context/manager.py` gates clearing on `bg_summary_pct` in `compact`/`hybrid` modes; `CONTEXT_KEEP_RECENT_TOOL_PAIRS=12` in `docker-compose.prod.yml`), **90s Empty-Reply & `<think>` recovery** (`EMPTY_REPLY_PEEK_MAX_S=90`, inline `<think>`-only empty detection, `enable_thinking=False` vLLM replay), **static vLLM VRAM threshold tuning** (`soft_vram_pct=96.0`, `hard_vram_pct=99.5`), Context Store test isolation fix, and full docs sync.

### 🐛 Fixed

- **APC-Safe Context Clearing & File Re-Read Loop Prevention (`context/manager.py`, `docker-compose.prod.yml`):** Gated Tier-1 `clear_stale_tool_results()` in `compact` and `hybrid` modes behind `util_pct >= bg_summary_pct` (leaving `clear_tools` immediate) and raised `CONTEXT_KEEP_RECENT_TOOL_PAIRS` default in `docker-compose.prod.yml` from `4` to `12`, keeping vLLM Automatic Prefix Cache intact below summary thresholds even when raising `max_context` / `compact_trigger_pct`.
- **90s Empty-Reply & `/compact` `422` Recovery (`services/empty_reply_recovery.py`):** Increased `EMPTY_REPLY_PEEK_MAX_S` default from `20.0`s to `90.0`s for 100K+ prefill prompts, updated `message_is_empty` / `_Peek` / `_Empty` to detect inline `<think>...</think>` reasoning-only replies when visible content is empty, and passed `chat_template_kwargs: {"enable_thinking": false}` on vLLM empty-reasoning replays.
- **Static vLLM VRAM Thresholds (`services/throttle_service.py`, `services/gpu_forecaster.py`):** Raised default `soft_vram_pct` (`85.0 → 96.0`) and `hard_vram_pct` (`97.0 / 95.0 → 99.5`) so vLLM's normal startup VRAM pre-allocation does not trigger `hard_breach` concurrency clamping.
- **Context Store Redis Backoff Isolation (`context/store.py`):** Scoped `_fail_redis()` so injected test clients never set global `_redis_disabled_until`.

### 📚 Docs

- Updated `README.md`, `UPGRADE.md`, `docs/SDK.md`, `docs/API_REFERENCE.md`, `docs/OBSERVABILITY.md`, `docs/ROUTING.md`, `docs/ARCHITECTURE.md`, `docs/GATEWAY_COMPARISON.md`, and `docs/TESTING.md` for `v3.1.0`–`v3.3.0`.

## [3.2.0] - 2026-12-25

Release Notes: **`v3.2.0`** introduces the **AI SecOps Incident Correlation Timeline** (`/admin/secops/*`), **Port Direct Access Traces** (`DirectPortTraceStore` moved into **Observe › Infrastructure › Port direct access traces** with background recording and Redis replication), and **Conman (`deziss/conman`) Docker / Swarm / Kubernetes Infrastructure Orchestration** (`/admin/conman/*`, encrypted DB config, container logs/inspect, stacks, K8s workload scale/rollout restart/pod logs, and guarded remediation). No database migration is required.

### ✨ Added

- **AI SecOps Incident Correlation (`services/secops_service.py`, `routers/secops.py`, `audit.py`):** Non-blocking tenant-scoped correlation engine (`(owner_id, run_id|identity|ip)`) grouping prompt injections, guardrail blocks, PII/secret detections, MCP denials/pin mismatches, direct port access, unattributed GPU load, and auth failures into chronological `SecurityIncident` timelines under **System › Audit history**.
- **Port Direct Access Traces (`services/port_access_service.py`, `observability/collect/poller.py`, `observability/ingest.py`):** Moved the **Port access** view from **Data sources** into **Observe › Infrastructure › Port direct access traces** (`/observe/infrastructure?tab=port-access` with `/data-sources?tab=port-access` redirect compatibility). Added `DirectPortTraceStore` (`MAX_DIRECT_TRACES=500`, `gw:port_access:traces` Redis mirroring), background snapshot recording, `GET /admin/observability/port-access/traces`, and filterable UI trace table.
- **Conman (`deziss/conman`) Container & Kubernetes Control (`services/conman_client.py`, `routers/conman.py`, `docker-compose*.yml`, `.env.example`):** Added SSRF-hardened Conman integration with Fernet-encrypted DB runtime configuration (`PUT /admin/conman/config`, `POST /admin/conman/test`), container start/stop/restart/logs/inspect, Compose stacks lifecycle, K8s scope detail, pod logs, Deployment/StatefulSet scale & rollout restart, Swarm replica scaling, **Deployments** cross-linking, and cooldown-guarded remediation (`CONMAN_AUTO_REMEDIATE_ENABLED`).

## [3.1.0] - 2026-12-25

Release Notes: **`v3.1.0`** adds the unified **AI Infrastructure Control Center**, **Cost & Capacity `"auto"` Model Optimizer** (`X-Gateway-Optimizer`), **End-to-End Agent Execution Waterfall** (`POST /v1/agents/steps`), **10-Scenario Automated Failure-Injection Suite**, and **Official Python (`0.2.0`) & TypeScript (`0.1.0`) SDKs** ([docs/SDK.md](docs/SDK.md)). No database migration is required (`alembic_version` stays at `035_throttle_policy`).

### ✨ Added

- **AI Infrastructure Control Center (`observability/fleet_control.py`, `GET /admin/observability/fleet-control`):** Unified live view under **Observe › Infrastructure › Control center** (enabled in Community live mode) combining GPU/VRAM inventory, process-to-GPU attribution, KV-cache/queue depth, K8s workload readiness, quarantines, circuit breakers, and concurrent-agent capacity estimates (`estimated_max_concurrent_agents`).
- **AI Cost & Capacity `"auto"` Model Optimizer (`routing/model_optimizer.py`, `routers/optimizer.py`):** Multi-objective selector supporting `model="auto"` / `"smart-route"` / `"auto-router"` across cost, latency, quality, and capacity headroom with budget ceilings, `balanced`/`cost_first`/`latency_first`/`quality_first`/`custom` presets, `OPTIMIZER_POLICY_JSON` persistence, `POST /admin/optimizer/simulate`, and `X-Gateway-Optimizer` response diagnostics (`SpendBasisMiddleware`).
- **End-to-End Agent Execution Waterfall (`observability/agents.py`, `routers/agent_steps.py`):** Added `POST /v1/agents/steps` (`202 Accepted`) and `GET /admin/observability/agent-runs/{run_id}/timeline` correlating LLM requests, MCP calls, SDK-reported client spans (`tool`, `db`, `mcp`, `compact`, `handoff`, `cache`, `llm`), and subagent child runs in **Observe › Traces**.
- **Failure-Injection Verification Suite (`tests/test_failure_injection.py`):** Added automated resilience verification across Redis outages, crashed backends, 429/500 storms, OOM/KV pressure spill, stream cancellation slot release, async spend requeue, license server outage, and multi-tenant isolation.
- **Official Python & TypeScript SDKs (`sdk/python/`, `sdk/typescript/`, `docs/SDK.md`):** Added `llm-gateway-sdk` (`0.2.0`, `llm_gateway_sdk` / `deziss_gateway`) and `@deziss/gateway` (`0.1.0`) with sync/async clients, SSE streaming, `Retry-After` retries, typed errors, optimizer metadata, and `withAgentRun` / `reportStep` telemetry.

## [3.0.0] - 2026-12-24

Release Notes: **`v3.0.0` (GA)** completes the Rust + PostgreSQL 19 refresh with **compiled Docker verification and live PG 19.0 + Redis 8.12 benchmarks**: `llm-secure-gateway` runtime image **`158 MB`** (`granian 2.8.10` + `llm_gateway_core 0.1.0`, **`28.7×` faster** 100 KB `RegexSet` scan), standalone `llm-secure-gateway-rust-proxy` **`16.8 MB`** (**`790.9 RPS`** at `c=10`, **`498.8 RPS`** at `c=500`, **`+1.29 ms`** added p50 at `c=1`, `2,610/2,610` usage events captured in Redis), and `granian w=4` on live PG19 + Redis reaching **`450.3 RPS`** (`20.18 ms` p50 at `c=10`). Cleans up temporary Push 2 migration services from `docker-compose.prod.yml` and adds a step-by-step manual PG18 → PG19 migration guide.

### ✨ Highlights (since `v2.14.1`)

- **Rust Default Runtime & Core (`granian` + `llm_gateway_core`):** Built & verified inside Docker (`158 MB`), wired into `prefix_aware.py` and `guardrails_service.py` with automatic pure-Python fallback (`GATEWAY_SERVER=uvicorn` optional).
- **Standalone Rust Data-Plane Proxy (`rust/llm_gateway_proxy/`, `--profile rust-proxy`):** Built & verified (`16.8 MB`), synced via Redis (`gw:dp:*` / `gw:dp:invalidate` / `gw:dp:usage`) and `/admin/dataplane/*`.
- **PostgreSQL 19 (`postgres:19-alpine`):** Cleaned up `docker-compose.prod.yml` (removed temporary `postgres-18` / `pg-migrate-18-to-19` services and old `postgres18_*` volumes), removed stale `.dockerignore` entries for deleted root scripts, and added a full **Manual PostgreSQL 18 → 19 Migration** guide in `docs/DATABASE_MIGRATION.md`.
- **Hot-Path SQL `16 → 2 → 1 → 0`:** `owner.flags` TTL cache (`0` warm `SELECT`s) + opt-in `SPEND_ASYNC_FLUSH=true` (`0` sync SQL queries).
- **Enterprise Readiness:** 3-state provider verification + `CustomProviderTransport`, MCP Streamable HTTP `POST` SSE (`9/9` conformance), K8s / vLLM KV-events (`POST /admin/routing/kv-events/vllm`), global `POST /admin/users/revoke-all-sessions`, and draft dual-licensing docs (`NOTICE`, `COMMERCIAL_LICENSE.md`, `CLA.md`, `THIRD_PARTY_NOTICES.md`).
- **Live Benchmarks (`docs/GATEWAY_COMPARISON.md`, `docs/RUST_ACCELERATION.md`):** Recorded idle-host `c=1..500` sweep plus live PG 19.0 + Redis 8.12 multi-worker Granian and standalone `rust-proxy` measurements.

## [3.0.0-alpha.2] - 2026-12-24

Release Notes: **`v3.0.0-alpha.2` (Push 2 — Pre-Release)** switches the primary database to **PostgreSQL 19 (`postgres:19-alpine`, `postgres19_data`)**, runs **`postgres-18` (`postgres18_data`) side-by-side** for instant rollback, and gates `migrate` / `gateway-1` / `gateway-2` on the double-guarded run-once **`pg-migrate-18-to-19`** container. Alembic `001`–`035` are kept intact until production `alembic_version` is confirmed at `035_throttle_policy` before squashing for GA.

### 🔄 Changed

- **PostgreSQL 18 → 19 cutover (`docker-compose.prod.yml`)**:
  - Kept `postgres-18` (`postgres:18-alpine`, `postgres18_data`) side-by-side.
  - Switched `postgres` to `postgres:19-alpine` (`postgres19_data`) and `postgres-replica` to `postgres:19-alpine` (`postgres19_replica_data`).
  - Replaced `pg-prebackup` with one-shot `pg-migrate-18-to-19` (`scripts/pg_backup_and_migrate.sh migrate-18-to-19`), gated on both `postgres-18` and `postgres` healthy.
  - Gated `migrate`, `gateway-1`, and `gateway-2` on `pg-migrate-18-to-19: service_completed_successfully`.
- **Dev, test & deploy Compose stacks**: updated `docker-compose.yml`, `docker-compose.fresh-test.yml`, `deploy/docker-compose.yml`, and `deploy/postgres/replica-entrypoint.sh` (`PGDATA=/var/lib/postgresql/19/docker`) to `postgres:19-alpine`.
- **Docs**: added Push 2 cutover and rollback instructions to `UPGRADE.md`.

> **Cutover command:** `docker compose -f docker-compose.prod.yml stop gateway-1 gateway-2 postgres && docker compose -f docker-compose.prod.yml --profile gpu --profile redis --profile context-redis --profile rust-proxy up -d --build`

## [3.0.0-alpha.1] - 2026-12-24

Release Notes: **`v3.0.0-alpha.1` (Push 1 — Pre-Release)** makes **Rust (`granian` + `llm_gateway_core`) the default runtime** (keeping `uvicorn` and pure-Python fallback optional), eliminates the last sync SQL queries on warm chat (`SPEND_ASYNC_FLUSH`), scaffolds **Phase 3 (`rust/llm_gateway_proxy/` + Redis snapshot sync + `--profile rust-proxy`)**, adds **one-shot PG18 pre-migration backup (`pg-prebackup`, `scripts/pg_backup_and_migrate.sh`)** ahead of Push 2's PG19 cutover, adds **3-state provider verification / `CustomProviderTransport` / MCP POST SSE (9/9 conformance) / K8s vLLM KV-events / global session revocation**, publishes **idle-host `c=1..500` benchmarks**, and adds **draft dual-licensing docs (`NOTICE`, `COMMERCIAL_LICENSE.md`, `CLA.md`, `THIRD_PARTY_NOTICES.md`)**. PostgreSQL stays on `postgres:18-alpine` in Push 1.

### ✨ Added

- **PostgreSQL 18 → 19 Push 1 (`scripts/pg_backup_and_migrate.sh`, `docker-compose.prod.yml`, `docs/DATABASE_MIGRATION.md`, `UPGRADE.md`)**:
  - One-shot `pg-prebackup` service (`postgres:19-alpine` binaries, no `-t`, custom binary `-Fc -Z 6`, SHA-256 + `pg18_manifest.json` + `alembic_version` + run-once sentinel) writing into `pg_backups` (overridable via `PG_BACKUP_DIR`).
  - Removed obsolete root scripts (`dump_db.sh`, `import_db.sh`, `upgrade_pg_15_to_17.sh`, `upgrade_pg_15_to_18.sh`).
- **Rust Default Runtime & Core (`Dockerfile`, `scripts/entrypoint.sh`, `pyproject.toml`, `rust/llm_gateway_core/`, `src/llm_gateway/rust_core.py`, `Dockerfile.rust-core`)**:
  - Switched default ASGI server to `granian>=2.8.10` (`uvicorn` kept as optional fallback via `GATEWAY_SERVER=uvicorn`; `GATEWAY_WORKERS` left empty by default to preserve `UVICORN_WORKERS`).
  - Added `rust-core-builder` multi-stage build (`INSTALL_RUST_CORE=true`) and wired `rust_core` into `prefix_aware.py` (`_h`, `rendezvous_rank`) and `guardrails_service.py` (`RegexSetScanner`, mixed-case safe) with automatic pure-Python fallback.
- **Hot-Path SQL `2 → 0` (`owner_service.py`, `routers/owners.py`, `spend_service.py`, `routers/proxy.py`, `routers/v2_proxy.py`, `main.py`)**:
  - Added `owner.flags` TTL cache (`cache_bus`-backed) removing the last warm `SELECT` (`1 → 0` SELECTs).
  - Added opt-in bounded `AsyncSpendWriter` (`SPEND_ASYNC_FLUSH=true`, default `false`) taking warm chat to `0` sync SQL queries with at-least-once re-queue and shutdown flush.
- **Phase 3 Standalone Rust Proxy Scaffold (`rust/llm_gateway_proxy/`, `Dockerfile.rust-proxy`, `services/dataplane_sync.py`, `routers/dataplane.py`, `docker-compose.prod.yml`)**:
  - Versioned Redis snapshot contract (`gw:dp:meta|keys|routes|policies`, `gw:dp:invalidate`, `gw:dp:usage`), admin `/admin/dataplane/*` endpoints, zero-copy SSE Axum proxy scaffold, and `--profile rust-proxy`.
- **Provider Verification, Custom Adapter, MCP POST SSE, K8s KV-Events & Global Session Revocation**:
  - 3-state provider verification (`providers/verify.py`, `routers/provider_verify.py`) testing both `/models` and real minimal inference, plus `CustomProviderTransport` (`adapter_protocol: "custom_http"`).
  - MCP Streamable HTTP `POST` SSE wrapping (`mcp/proxy.py`) and expanded `scripts/mcp_conformance.py` (`9/9` checks).
  - K8s / vLLM KV-events normalization (`routing/k8s_kv_sync.py`, `POST /admin/routing/kv-events/vllm` bearer-protected) and health-aware filtering in `prefix_aware.py`.
  - Global admin session revocation (`POST /admin/users/revoke-all-sessions`).
- **Dual-Licensing Documentation (`NOTICE`, `COMMERCIAL_LICENSE.md`, `CLA.md`, `THIRD_PARTY_NOTICES.md`, `README.md`, `CONTRIBUTING.md`, `docs/LICENSING.md`)**:
  - Clarified `AGPL-3.0-or-later` Community vs. separate commercial agreements (draft templates marked for legal counsel review).
- **Controlled Benchmark (`scripts/benchmark_gateway.py`, `docs/GATEWAY_COMPARISON.md`)**:
  - Added CPU % / RSS MB / high-concurrency support and recorded idle-host `c=1..500` sweep (`guardrails=off|on`, `SPEND_ASYNC_FLUSH=false|true`).

> **Note:** `cargo build` / full Docker image builds for `Dockerfile`, `Dockerfile.rust-core`, and `Dockerfile.rust-proxy` were not executed on the dev host (`rustc`/`cargo`/`maturin` are not installed locally). CI Docker publish will compile them.

## [2.14.1] - 2026-12-23

Release Notes: Fixes for **blank uPlot charts & CSP errors**, **Port access `egress —` / `0 hits` blind spots** (`sock.getsockname()`, Redis-shared `url_ledger`, `ESTABLISHED` `active_peers` & `TIME_WAIT` short-lived peer tracking, **unattributed GPU load** detection), **Ray Serve / process `ENGINE` labeling** (`VLLM::Worker_*`, `EngineCore`, `StageEngine`), plus the P2 live wiring of `guardrail_external.py` and `kv_events` API/`prefix_aware` routing (`9e10feb`). Gateway, frontend and `llm-gpu-agent` are 2.14.1; no migration.

### 🐛 Fixed

- **Port access `egress_ip_for()` always returning `None` (`src/llm_gateway/services/port_access_service.py`)**: replaced `getattr(sock, "sockname", ("", 0))[0]` with `sock.getsockname()[0]` (keeping `OSError` route fallback).
- **Keep-alive & short-lived connection blindness (`agent/llm_gpu_agent/portwatch.py`, `port_access_service.py`)**:
  - Tracked and classified `active_peers` (`ESTABLISHED`, `active_connections`) and `time_wait_peers` (`TIME_WAIT`/`SYN_RECV`, `recent_time_wait`) immediately — including on the first poll and when `hits == 0`.
  - Unwrapped IPv4-mapped IPv6 addresses (`::ffff:10.7.10.25` → `10.7.10.25`) in `normalize_ip()` / `is_trusted()` and handled `LISTEN6`.
- **Multi-replica `url_ledger` blind spot (`src/llm_gateway/services/url_ledger.py`)**: mirrored routed URLs non-blockingly into bounded Redis sorted set `gw:url_ledger` (fail-open to in-memory deque) and merged deduplicated entries across replicas.
- **Unattributed GPU load & unwatched port hints (`port_access_service.py`, `tab-alerts.tsx`)**: added `detect_unattributed_gpu_load()` flagging GPUs at `util_pct >= 80%` with near-zero gateway-side traffic (elevates severity to `unattributed_gpu_load`), and surfaced `port_watch_hint` for unwatched server ports (e.g. `Kokoro159 :8002`).
- **Process `ENGINE` column & Ray Serve discovery (`agent/llm_gpu_agent/procs.py`, `app.py`, `engines.py`)**: added `engine_hint()` / `resolve_engine()` fallback (when `engines is not None`) so `VLLM::Worker_*`, `EngineCore`, and `StageEngine` display `vllm`; added `"serve start"`, raised `MAX_WALK_PIDS` (`400 → 2048`) and `MAX_PROBES_PER_REFRESH` (`8 → 16`), and skipped HTTP-probing Ray internal ports (`6379`, `8265`, `10001`).
- **Blank uPlot charts & CSP errors (`frontend/src/components/chart/uplot-chart.tsx`, `charts.tsx`, `model-detail-page.tsx`, `main.tsx`)**:
  - Added `minHeight: height`, non-zero `ResizeObserver` guard (prevents `0px` canvas collapse), `sanitizeData()`, `try/catch` + `.catch()` error fallback, guarded `barsPath`/`smoothPath`, and `rgbaToken()` replacing `color-mix(in oklab, ...)` canvas fills.
  - Enabled Zod v4 `z.config({ jitless: true })` before dynamic `import("@/router")` so `script-src 'self'` stays strict without Firefox `Missing 'unsafe-eval'` errors.

### ✨ Added (from `9e10feb`)

- Wired `evaluate_external_guardrail` (`GUARDRAIL_EXTERNAL_URL`) after local `evaluate_guardrail` on all 4 `PRE_CALL` proxy paths (`routers/proxy.py`, `routers/v2_proxy.py`).
- Added `GET/POST /admin/routing/kv-events` (`routers/kv_events.py`) and integrated `KvEventStore` lookup into `prefix_aware` routing (`routing/prefix_aware.py`).

## [2.14.0] - 2026-12-22

Release Notes: Selective **password-session revocation on SSO-only** (+ `POST /admin/users/{id}/revoke-sessions`, zero migration), **MCP `/mcp` aggregation** of `prompts/*` and `resources/*` (+ optional `@modelcontextprotocol/inspector` CI job), **103/117** provider presets verified (`3` deprecated, `11` unverified), zero-dep **external ML guardrail sidecar adapter** (`guardrail_external.py`) and **KV-events tracker** (`routing/kv_events.py`), plus `docs/COMPLIANCE_MAPPING.md` and synced `docs/GATEWAY_COMPARISON.md`. Gateway, frontend and `llm-gpu-agent` are 2.14.0; no new migration.

### ✨ Added

- **Selective password-session revocation (`auth/users.py`, `auth/sso/{router,saml_router}.py`, `routers/users.py`)**:
  - `GatewayJWTStrategy` embeds `iat` and `auth_method` (`"password"` | `"sso"`). Enabling `sso_only` records `SSO_ONLY_ACTIVATED_AT` and rejects prior password/legacy cookies for non-break-glass users while keeping SSO cookies active.
  - Added admin `POST /admin/users/{user_id}/revoke-sessions` (`USER_SESSION_REVOKED_AT_JSON` with Postgres `with_for_update()` and `cache_bus` invalidation).
- **MCP `/mcp` `prompts/*` & `resources/*` aggregation (`mcp/registry.py`, `mcp/proxy.py`, `.github/workflows/mcp-conformance.yml`)**:
  - Aggregated `prompts/list` & `prompts/get` as `<slug>__<prompt>` and `resources/list`, `resources/templates/list` & `resources/read` using reversible `gw+mcp://<slug>/<encoded-uri>` (leaving `/mcp/<slug>` untouched).
  - Added optional `workflow_dispatch` `@modelcontextprotocol/inspector` CLI job.
- **Provider catalog (`providers/catalog.py`, `docs/PROVIDERS.md`)**:
  - Added `deprecated: bool = False` to `ProviderSpec`; promoted 4 more presets (`103/117` verified), marked 3 deprecated (`kluster`, `glhf`, `openpipe`), left 11 unverified.
- **Extension hooks (`services/guardrail_external.py`, `routing/kv_events.py`)**:
  - Added SSRF-guarded async external ML guardrail sidecar adapter (`GUARDRAIL_EXTERNAL_URL`, fail-open/closed, 32 KB cap).
  - Added thread-safe bounded-LRU `KvEventStore` for serving-layer KV-cache block events.
- **Docs (`docs/COMPLIANCE_MAPPING.md`, `docs/GATEWAY_COMPARISON.md`, `docs/MCP.md`, `docs/SSO.md`, `docs/API_REFERENCE.md`, `README.md`)**:
  - Added SOC 2 / HIPAA / ISO 27001 control mapping (no external attestation claimed) and synced stale comparison bullets.
  - Synced `docs/MCP.md` with what actually shipped (client-facing SSE streaming and `subscriptions/listen`,
    aggregated `prompts/*` / `resources/*` on `/mcp`, the inspector job's real status), documented per-user
    session revocation in `docs/SSO.md` and `docs/API_REFERENCE.md`, and added the `COMPLIANCE_MAPPING.md`
    row to the README documentation directory.

## [2.13.1] - 2026-12-22

Release Notes: Post-2.13.0 security hardening, **−87.5% warm chat SQL queries** (`16 → 2` via `cache_bus`-backed TTL caches, **1.8×–2.65×** higher single-worker throughput), **MCP M6** (client-facing SSE streaming, `subscriptions/listen`, CI conformance workflow), and **99/117** provider presets verified against official vendor docs (8 URL/path/port fixes). Gateway, frontend and `llm-gpu-agent` are 2.13.1; no new migration.

### 🔒 Security & Bug Fixes

- **SAML 2.0 & SCIM 2.0 (`auth/sso/saml.py`, `scim.py`, `saml_router.py`)**:
  - Added server-side SAML replay guard (`nonce` + Assertion `@ID` via Redis `SET NX EX` with bounded TTL fallback).
  - Blocked SCIM `PUT`/`PATCH` from deactivating or mutating `email` on `is_superuser` accounts (`403`).
  - Required Assertion `Issuer` when `Response` is unsigned, rejected missing `SubjectConfirmationData`, validated IdP X.509 certificate validity dates, added Postgres `with_for_update()` locking on JSON `SystemSetting` writes, fixed `\\\\"` filter unescaping, and normalized SCIM timestamps to UTC `Z`.
- **Throttling (`routers/throttle.py`, `services/throttle_service.py`)**:
  - Fixed `GET /admin/throttle/status` reading `queue.by_backend` (was `queue.depths`, which reported `0` queued).
  - Probed fallback candidates non-blockingly (`queue_timeout_s=0.0`) to avoid sequential timeout stalls.
  - Added bounded idle-key eviction (`_MAX_CONTROLLER_KEYS = 512`) in `ThrottleController`.
- **MCP `stdio` & streaming guardrail audit (`routers/mcp_admin.py`, `proxy_helpers.py`)**:
  - Restricted `transport == "stdio"` creation/modification to `ADMIN`/superuser accounts (`403` for managers).
  - Accepted optional `owner_id` on `output_guardrail_kwargs` for tenant attribution on streaming output violations.

### ⚡ Performance

- **Hot-path SQL caching (`16 → 2` queries per warm `POST /v1/chat/completions`)**:
  - Added `cache_bus`-registered TTL caches with mutation invalidation across `fallback_service.py` (`config.aliases`), `spend_service.py` (`spend.pricing`, `spend.owner_budget`, `spend.key_budget`), `spend_authority.py`, `owner_service.py` (`owner.provider_keys`, encrypted values only), `config_service.py` (`config.backends`), `proxy_helpers.py` (`owner.permissions`), `context/settings.py` (`context.{project,key}_override`), and `throttle_service.py` (`throttle.project_override`).
  - Measured on `v2.13.0` → `2.13.1` (`scripts/benchmark_gateway.py --requests 200 --with-guardrails`): chat p50 dropped `49.7 → 28.0 ms` (`c=1`, `1.80×` RPS) and `371.6 → 145.1 ms` (`c=10`, `2.65×` RPS); updated `docs/GATEWAY_COMPARISON.md`.

### ✨ Added

- **MCP M6 (`mcp/subscriptions.py`, `mcp/proxy.py`, `scripts/mcp_conformance.py`, `.github/workflows/mcp-conformance.yml`)**:
  - Client-facing SSE streaming on `GET /mcp` and `GET /mcp/{slug}` (`MCP_MAX_SSE_STREAMS=100`, 15s keep-alives, `Last-Event-ID` tolerance) plus `subscriptions/listen`.
  - Zero-extra-deps conformance suite (`6/6` checks) and GitHub Actions CI workflow.
- **Provider preset verification (`providers/catalog.py`, `docs/PROVIDERS.md`)**:
  - Verified **+63** presets against official vendor docs (**`99/117` verified**; Self-hosted & local `15/15`, Enterprise & private `6/6`) and fixed 8 URL/path/port mismatches (`liquid`, `oci-genai`, `ibm-watsonx`, `exoscale`, `coreweave`, `martian`, `triton-inference`, `gpustack`).

## [2.13.0] - 2026-12-22

Release Notes: 3-tier **Context Management overrides** (global → project → key) with project attribution in context history, **Adaptive GPU-aware request throttling & forecasting** (Gradient2 / Little's Law, fair priority queue, Holt DES + seasonal `gpu_metrics_1h` baselines, permission-safe server/model fallback), **MCP transport parity** (sandboxed `stdio` + legacy HTTP+`sse` upstream bridges + UI), **Enterprise SSO** (pure-Python **SAML 2.0 SP** + **SCIM 2.0** provisioning + admin UI), **117 provider presets** (up from 38), **10 opt-in bundled guardrail packs** wired into all proxy paths + Settings UI, and a reproducible v2.12+ latency benchmark script. Gateway, frontend and `llm-gpu-agent` are 2.13.0; needs migrations `034_context_project_key_config` and `035_throttle_policy` ([UPGRADE.md](UPGRADE.md)).

### ✨ Added

- **3-tier Context Management overrides (`034_context_project_key_config`)**:
  - Added per-project and per-API-key context management overrides resolving `global` → `project` → `key` across `context/{store,settings,manager}.py` and `/admin/context/*`.
  - Surfaces project name/ID in context history and adds override dialogs in Projects, API keys, and Observe › Context.
- **Adaptive throttling, GPU forecasting & fallback (`035_throttle_policy`)**:
  - Added `Owner.throttle_config`, `GpuForecaster` (`services/gpu_forecaster.py`: Holt DES + `gpu_metrics_1h` seasonal baselines), `Gradient2Limiter`, `FairAdmissionQueue`, and `ThrottleController` (`services/throttle_service.py`).
  - Added `/admin/throttle/{status,forecasts,settings,projects/{owner_id}/config}` with RBAC, audit logging, and `cache_bus` invalidation.
  - Wired fail-open `admit_or_fallback` into `routers/proxy.py` and `routers/v2_proxy.py` (supports alternate healthy server spillover and cross-model fallback chains; `THROTTLE_MODE` defaults to `observe` in `docker-compose.prod.yml` and `.env.example`).
  - Added live status panel, global settings form, and per-project throttling dialog (`frontend/src/features/throttle/`).
- **MCP parity (`stdio` + legacy HTTP+`sse` + UI)**:
  - Added sandboxed `McpStdioTransport` (`src/llm_gateway/mcp/stdio.py`, off by default behind `MCP_ALLOW_STDIO_UPSTREAMS=true` + required `MCP_STDIO_ALLOWED_COMMANDS`, minimal sanitized env, encrypted `stdio_env`).
  - Added legacy HTTP+SSE `McpSseTransport` (`src/llm_gateway/mcp/sse_client.py`) with `PinnedTransport` SSRF protection, strict same-origin `endpoint` validation, and single 401 OAuth token-refresh retry.
  - Verified existing upstream OAuth (`client_credentials`, `oauth_user`, RFC 8693 `token_exchange`) end-to-end; added transport selector, `stdio_*` fields, and `HTTP`/`SSE`/`stdio` badges to `/mcp-servers`.
- **Enterprise SSO: SAML 2.0 SP & SCIM 2.0 (`auth/sso/saml.py`, `scim.py`, `saml_router.py`)**:
  - Pure-Python SAML 2.0 SP (metadata, HTTP-Redirect `AuthnRequest`, XXE/billion-laughs-safe XML parsing, Exclusive/Inclusive C14N, `cryptography` XMLDSig verification, XSW guards; no `xmlsec` binary and zero new dependencies).
  - RFC 7643/7644 SCIM 2.0 provisioning under `/scim/v2` (`ServiceProviderConfig`, `Schemas`, `ResourceTypes`, `Users` CRUD, safe `filter`, `PatchOp`, deactivate-on-`DELETE`) with constant-time SHA-256 hashed bearer tokens shown once on creation.
  - Persisted in `SystemSetting` (zero extra migrations); added `SamlProvidersPanel` and `ScimTokensPanel` under **Settings › Single sign-on**.
- **Provider catalog (38 → 117 presets) & 10 bundled guardrail packs**:
  - Expanded `src/llm_gateway/providers/catalog.py` to **117 unique presets** across 7 groups (preserving all 38 original specs, excluding retired providers, marking unverified entries `verified=False`).
  - Added 10 zero-dependency opt-in guardrail packs (`src/llm_gateway/services/guardrail_packs.py`, `GUARDRAIL_PACKS`, default `""`), wired into all 4 `PRE_CALL` sites and both `POST_CALL` output paths, exposed via `GET /admin/settings/guardrail-packs`, and toggleable under **Settings › Compliance**.
- **Benchmark & docs refresh (`scripts/benchmark_gateway.py`, `docs/`)**:
  - Added zero-extra-deps 3-process loopback benchmark script measuring direct mock vLLM vs full gateway overhead.
  - Updated `docs/GATEWAY_COMPARISON.md`, `docs/MCP.md`, `docs/SSO.md`, `docs/PROVIDERS.md`, and `docs/GUARDRAIL_CONFORMANCE.md` to eliminate stale `2.2.8`, `v0.19.0`, `38 presets`, and MCP/SSO drift.

## [2.12.0] - 2026-12-21

Release Notes: Public **Docs & guides** hub at `/guides` (Quickstart, API reference, Virtual models & routing, Guidelines, Support & contact), sidebar `Resources` group, topbar `Docs` and `Help` icon links, quick links in Settings, and admin-editable contact & support details exposed via `UIContext`. Gateway, frontend and `llm-gpu-agent` are 2.12.0; no migration.

### ✨ Added

- **Public Docs & guides hub (`/guides`) (`frontend/src/features/docs/`, `frontend/src/routes/guides.tsx`)**:
  - Accessible without signing in (uses a clean public header shell with theme switcher and Sign in button when logged out; renders inside the normal `AppShell` when signed in).
  - Five URL-synced tabs: **Quickstart**, **API reference** (with live `/docs` Swagger & `/redoc` links), **Virtual models & routing** (aliases, fallback chains, built-in `auto`/`smart-route`/`auto-router`, routing strategies), **Guidelines** (thinking models, tool-call guard, coding-agent isolation headers, rate limits/`max_concurrency`), and **Support & contact** (links, troubleshooting checklist, copyable diagnostic snippet).
  - Registered `/guides` in `SPA_EXACT_ROUTES` / `_PAGE_ROUTES` (`src/llm_gateway/routers/spa.py`) and `nginx.conf` so reloads serve the React app while keeping `/docs` on FastAPI Swagger.
- **Navigation & Settings links (`nav.ts`, `topbar.tsx`, `general-tab.tsx`)**:
  - Added **Resources › Docs & guides** to the sidebar (visible to all roles).
  - Added compact `Docs` link and `HelpCircle` icon button (`/guides?tab=support`) in the topbar and public `/guides` header.
  - Added **Help, docs & support** quick-links panel under **Settings › General**.
- **Admin-editable contact & support details (`src/llm_gateway/routers/settings.py`, `spa.py`, `support-panel.tsx`)**:
  - Added `SUPPORT_CONTACT_NAME`, `SUPPORT_EMAIL`, `SUPPORT_URL`, `SUPPORT_DOCS_URL`, and `SUPPORT_NOTES` settings (with env fallbacks and HTTP `422` validation on length, email format, and URL scheme).
  - Exposed `support` (`UISupport`) on public `GET /admin/ui/context` so logged-out visitors see configured contact details live.

## [2.11.2] - 2026-12-21

Release Notes: Reliability & capacity fixes from production load testing — thinking models hitting `max_tokens` (`finish_reason=length` inside `reasoning_content`) no longer trigger redundant replays or `502` errors, Redis RPM limiting uses an atomic Lua sliding-window counter to eliminate `2×` minute-boundary bursts, non-GET `/v1/models` returns `405 Allow: GET`, `docker-compose.prod.yml` defaults `ROUTING_STRATEGY=prefix_aware`, and documentation is updated across `docs/` and `README.md`. Gateway, frontend and `llm-gpu-agent` are 2.11.2; no migration.

### 🐛 Fixed

- **Thinking-model `502` on short `max_tokens` / `min_tokens` (`src/llm_gateway/services/empty_reply_recovery.py`)**: when a reasoning model exhausts `max_tokens` inside `reasoning_content` (`finish_reason == "length"` with empty visible `content` and non-empty `reasoning`), the gateway skips the wasteful second GPU replay and passes the upstream `200` through cleanly (`X-Gateway-Empty-Retry: truncated-reasoning`). Two-attempt failures now surface `reasoning_tokens` and an explicit `max_tokens` / thinking hint in the error message.
- **2× minute-boundary RPM burst (`src/llm_gateway/rate_limit.py`)**: replaced fixed-minute `INCR` with an atomic Lua sliding-window counter (`_SLIDING_RPM_LUA`) in `RedisRateLimiter.check_rate_limit_async`, and added a startup warning when `GATEWAY_REPLICAS > 1` with `REDIS_URL` unset.
- **`POST /v1/models` returning `403` (`routers/proxy.py`, `routers/v2_proxy.py`)**: non-GET methods on `/v1/models` and `/provider/{provider}/v1/models` now return `405 Method Not Allowed` (`Allow: GET`) instead of falling through to backend permission checks.

### ⚙️ Changed & Docs

- **Production routing default (`docker-compose.prod.yml`, `.env.example`)**: defaulted `ROUTING_STRATEGY=${ROUTING_STRATEGY:-prefix_aware}` so multi-backend pools use KV prefix affinity and `gpu_aware` queue-depth spillover instead of static weighted round-robin.
- **Documentation (`docs/ROUTING.md`, `docs/SCALING.md`, `docs/API_REFERENCE.md`, `docs/GATEWAY_COMPARISON.md`, `README.md`)**: documented Lua sliding-window rate limits, multi-replica Redis/concurrency tuning, `ROUTING_STRATEGY=prefix_aware` Compose default, `405` on `/v1/models`, `X-Gateway-Empty-Retry: truncated-reasoning`, `X-Gateway-Tool-Guard`, and `/admin/context/*` endpoints including `DELETE /admin/context/tenants/{owner_id}`.

## [2.11.1] - 2026-12-21

Release Notes: Fixed live `tok/s` displaying `0.0` across the Dashboard FleetBoard, Models table, Groups totals, and Model detail page when the engine reported `server_tok_s: 0.0` while gateway traffic was actively streaming. Gateway, frontend and `llm-gpu-agent` are 2.11.1; no migration.

### 🐛 Fixed

- **Live `tok/s` fallback (`frontend/src/features/dashboard/fleet.ts`, `models-page.tsx`, `model-detail-page.tsx`, `types.ts`)**: added `pickLiveTokS(m)` preferring positive `server_tok_s` → positive `tok_s_throughput_live` (10 s) → positive `tok_s_throughput` (60 s), instead of `server_tok_s ?? tok_s_throughput` which stopped at `0.0`. Added `1s` history summary fallback on the Model detail **Live tok/s** KPI tile.
- **Groups view totals (`src/llm_gateway/observability/api.py`)**: updated `_best()` inside `_totals()` so a `0.0` engine metric falls back to the positive gateway-measured value.

## [2.11.0] - 2026-12-19

Release Notes: Enterprise hardening for the Redis Context Manager (RCM) and tool-call guard — atomic Lua lock release, Fernet blob encryption at rest, Redis-backed HA compaction queue with DLQ, `CONTEXT_SUMMARY_MODEL` LLM summarization, streaming & non-streaming tool-name guard, prefix-cache hit tracking, RBAC owner scoping, audit logging, and GDPR tenant purge. Gateway, frontend and `llm-gpu-agent` are 2.11.0; needs migration `033_context_hardening` ([UPGRADE.md](UPGRADE.md)).

### ✨ Added

- **Context Store hardening (`src/llm_gateway/context/store.py`, `models.py`, `config.py`)**:
  - Atomic Lua compare-and-delete in `release_compaction_lock` (`_RELEASE_LOCK_LUA`, matching `observability/leader.py`) with fallback for environments without `eval`.
  - Fernet encryption at rest for archived blobs (`enc1:` prefix in Postgres, `enc:v1:` envelope in Redis) with graceful read fallback for legacy unencrypted zlib blobs, plus optional PII redaction via `CONTEXT_BLOB_REDACT_PII` (default `false`).
  - Persisted `prefix_len` on `ContextSession` and atomic `tokens_saved_total` increments (Redis `HINCRBY` + SQL `UPDATE ... + delta`) with `increment_tokens_saved(...)`.
  - Per-tenant quota helpers (`CONTEXT_MAX_SESSIONS_PER_OWNER=500`, `CONTEXT_MAX_BLOBS_PER_SESSION=200`), module-level GDPR purge `delete_tenant(owner_id, db=...)`, and Redis lifecycle helpers (`check_redis_policy()` warning on eviction policies, `close_redis_client()` wired into `main.py` lifespan).
- **HA compaction queue & LLM summarizer (`src/llm_gateway/context/compactor.py`, `manager.py`)**:
  - Replaced the process-local queue with a shared Redis list queue (`ctx:jobs:compact`) consumed by the leader worker, retrying up to 3 attempts before pushing to `ctx:jobs:compact:dlq` (falls back to local `asyncio.Queue` only when Redis is unavailable).
  - Added `build_llm_summarize_fn(model=...)` using `CONTEXT_SUMMARY_MODEL` via `try_backend_with_fallback` + `record_internal_llm_call`, cleanly falling back to `extractive_summary` when unset or on error; wired into both background and manual compaction.
  - Reserved `max_completion_tokens` / `max_tokens` (capped so usable budget never drops below half the window) when computing `util_pct` in `prepare_context`.
- **Tool-name guard (non-streaming & streaming) (`src/llm_gateway/services/tool_name_guard.py`)**:
  - Validates OpenAI/Anthropic `tool_calls` / `tool_use` names against `body["tools"]`, safely auto-aliasing unique normalized matches (e.g. `readFile` → `read_file`), emitting `gateway_invalid_tool_calls_total{model, tool, outcome}` and `X-Gateway-Tool-Guard`.
  - Added `StreamToolNameGuard` / `guard_sse_stream(...)` for `stream: true` responses with immediate passthrough of text deltas and minimal buffering only for split tool-call name fragments.
  - Stub guard in `tool_clear.py`, `compactor.py`, and `manager.py` only advertises `gateway_context_retrieve` when actually declared in `body["tools"]`.
- **Upstream prefix-cache telemetry**: wired `record_upstream_cache_usage` in `routers/proxy.py` and `routers/v2_proxy.py` for both non-streaming JSON responses and streaming SSE final usage chunks (OpenAI `prompt_tokens_details.cached_tokens` and Anthropic `cache_read_input_tokens`).
- **Admin Context API governance (`src/llm_gateway/routers/context.py`)**:
  - Structured `audit.py` logging on `PUT /settings`, `POST /sessions/{id}/compact`, `POST /sessions/{id}/retrieve`, `DELETE /sessions/{id}`, and `DELETE /tenants/{owner_id}`.
  - Strict RBAC owner scoping for `manager` callers (HTTP 403 for unassigned owners; admins see all).
  - New admin-only GDPR purge endpoint `DELETE /admin/context/tenants/{owner_id}`.
- **Database migration `033_context_hardening`**: adds `prefix_len` (`INTEGER NOT NULL DEFAULT 0`) to `context_sessions` (idempotent, SQLite + Postgres compatible, downgrade supported).

### 🐛 Fixed

- Fixed `await is_leader()` → sync `is_leader()` in `compaction_loop()` (`src/llm_gateway/context/compactor.py`).
- Fixed pre-existing `NameError` in `_proxy_request_core` (`proxy.py`) and `dynamic_proxy` (`v2_proxy.py`) where `is_streaming` was referenced before assignment.

## [2.10.0] - 2026-12-19

Release Notes: Redis Context Manager (RCM) for long-horizon coding agents with per-agent/per-subagent context isolation, reversible tool-result clearing, epoch-pinned compaction, hybrid retrieval, built-in MCP recall tool (`gateway_context_retrieve`), and the **Observe › Context** UI panel (`/observe/context`). Gateway, frontend and `llm-gpu-agent` are 2.10.0; needs migration `032_context_sessions` ([UPGRADE.md](UPGRADE.md)).

### ✨ Added

- **Redis Context Manager (`src/llm_gateway/context/`)**:
  - Tenant-isolated (`owner_id` / `tenant_hash`) hybrid Redis 8 + PostgreSQL store with Redis Streams (`MAXLEN ~ 2000`), atomic Lua CAS epoch promotion (`memory_version`), distributed compaction locks, zlib-compressed durable blob archive (`context_blobs`), and fail-open degradation when Redis is unreachable.
  - **Per-agent & per-subagent isolation** (`CONTEXT_ISOLATE_AGENTS=true`): namespaces session keys by `parent_agent`, `agent`, and explicit `run_id` so parent coding agents and their subagents never collide or pollute each other's context even when sharing `x-llm-gateway-session-id`.
  - **Tier 1 reversible tool-result clearing** (`tool_clear.py`): replaces stale large OpenAI `role="tool"` and Anthropic `tool_result` outputs with compact `ref_id` stubs without breaking `tool_call_id` / `tool_use_id` pairs (zero LLM call).
  - **Tier 2 epoch-pinned compaction** (`compactor.py`): preserves an immutable system prefix and updates working summaries only at versioned epoch boundaries to protect vLLM Automatic Prefix Caching, with deterministic extractive fallback and a leader-gated background `compaction_loop`.
  - **Tier 3 hybrid retrieval** (`retrieval.py`): exact identifier/path/URL matching + tag filters + optional cosine vector similarity with MemTrace-style provenance tags (`ref=`, `repo_rev=`, `captured=`), tail-appended before the final user message.
  - **Admin API & MCP recall**: registered `/admin/context/{metrics,settings,sessions,sessions/{session_id},sessions/{session_id}/compact,sessions/{session_id}/retrieve}` and exposed `gateway_context_retrieve` on `POST /mcp` when `CONTEXT_MEMORY_MODE != "off"`.
  - **Observe › Context UI** (`/observe/context`): KPI strip, searchable/sortable sessions table, detail drawer with epoch summary, hybrid / `ref_id` retrieval, event audit trail, admin delete, and full settings form.
  - **Retention & prod Compose defaults**: added `CONTEXT_RETENTION_DAYS` (default `30`) to `retention_service.py`, added the optional `context-redis` service profile (`redis:8.12.0-alpine`, `--appendonly yes --maxmemory-policy noeviction`), and tuned `docker-compose.prod.yml` / `.env.example` for 155K coding-agent requests on 262K models (`CONTEXT_MEMORY_MODE=compact`, `CONTEXT_BG_SUMMARY_PCT=55`, `CONTEXT_COMPACT_TRIGGER_PCT=65`, `CONTEXT_TARGET_PCT=45`).
- **Database migration `032_context_sessions`**: adds `context_sessions`, `context_blobs`, and `context_events` (idempotent, downgrade supported).

## [2.9.2] - 2026-12-16

Release Notes: paired form fields line up again. A Field with a hint next to one without pushed the second field's input down by a row — most visible in Edit project, where **Type** sat below **Contact email**. Gateway, frontend and `llm-gpu-agent` are 2.9.2; no migration. This release is frontend-only.

### 🐛 Fixed

- **Two-column forms align again.** The shared `Field` component now pins its rows to the top of its grid cell (`content-start`). Because grid columns share row lines, a sibling's hint or error row stretched the taller cell and CSS handed the surplus to the *smaller* Field's rows — growing its label row and sliding its control down. Every dialog built on `Field` had this (project form, server form, MCP dialogs, SSO settings, …), not just the one that was reported.

## [2.9.1] - 2026-12-16

Release Notes: time-of-day is shown on the viewer's clock again. The **Live traffic · 15 min** chart was stamped with the gateway container's (UTC) clock, and Reports › Custom range sent the browser's local wall time to the API as if it were UTC, shifting every custom window by the operator's offset. Gateway, frontend and `llm-gpu-agent` are 2.9.1; no migration.

### 🐛 Fixed

- **Live Traffic axis is local time.** `get_traffic_history` no longer formats HH:MM with `time.localtime()` — a container running UTC printed 05:30 for an operator at 11:00. Each bucket now carries `minute` (epoch seconds); the API still ships a UTC `label` as a fallback, and the dashboard formats `minute` with the browser's own zone, matching the Inference Telemetry chart above it.
- **Reports › Custom range means what it shows.** The From/To clock inputs are labelled "Your local time" and converted to the naive-UTC bounds the backend expects. Before, an IST operator picking "last hour at 11:00" got the window at 05:30 UTC — five and a half hours of nothing (or the wrong day near midnight).

## [2.9.0] - 2026-12-16

Release Notes: rate limits are now set per project and per API key, with a gateway default behind them: `DEFAULT_RATE_LIMIT_RPM` (60), `DEFAULT_RATE_LIMIT_TPM` and `DEFAULT_MAX_CONCURRENCY` (both unlimited) replace the hardcoded 60 requests/minute. A project's limits are shared by all its keys, so a project cannot exceed them by spreading load across keys. Gateway, frontend and `llm-gpu-agent` are 2.9.0; needs migration `031_owner_rate_limits` ([UPGRADE.md](UPGRADE.md)).

### ✨ Added

- **Rate limits on a project.** `rate_limit_rpm`, `rate_limit_tpm` and `max_concurrency` on a project (Admin › Projects, `PATCH /admin/projects/{id}`) cap every request its keys make **together** — the counters are per project, so ten keys at 60 rpm each still stop at a 300 rpm project ceiling. `0` is unlimited, blank inherits the gateway default. Only admins and managers can change them, as with budgets.
- **Gateway rate-limit defaults.** `DEFAULT_RATE_LIMIT_RPM` (default 60), `DEFAULT_RATE_LIMIT_TPM` and `DEFAULT_MAX_CONCURRENCY` (both 0 = unlimited), in Settings › Access or `PATCH /admin/settings/{key}`, with env fallbacks of the same names. This is the first place an operator can lift or tighten the 60 rpm every key used to get hardcoded. Changing a limit is refused with `422` unless it is a whole number in range.
- **Limits resolve key → project → gateway.** A key's own value wins; otherwise its project's; otherwise the default. `null` inherits, `0` means unlimited at that tier, so a key can be tightened below its project but never above it. `PATCH /admin/keys/{prefix}` now accepts `null` to clear a key's limit and hand it back to the project. Per-key limits can be edited from the UI: each key row has a limits action (managers and admins).
- **Which tier refused.** A `429` now says `API key rate limit exceeded` or `Project rate limit exceeded` in `detail` (`Retry-After` as before), so a client can tell "slow down" from "your project is at its cap".
- **Concurrency on `/direct/*` and `/provider/*` releases properly.** Those routes took a concurrency slot and never gave it back (Redis masked it after an hour); the slot is now released when the response finishes, streamed replies included.

### 🔧 Changed

- A key created without `rate_limit_rpm` now inherits instead of getting `60` stored in its row. Existing keys are untouched — their stored value (60 included) keeps applying. Pass `60` explicitly to pin today's behaviour on new keys.
- With `REDIS_URL` set, project counters (`rl:owner:<id>`, `tpm:owner:<id>`, `concurrency:owner:<id>`) are shared across replicas like key counters are; without it they are per replica. Project limits are cached 60 s per replica and the cache is busted by the pub/sub channel on edit.

## [2.8.1] - 2026-12-14

Release Notes: the live (1s) charts no longer empty themselves a few seconds after traffic; each poll is merged into the seconds already on screen. The favicon no longer 403s when `SERVE_UI=false`. Gateway, frontend and `llm-gpu-agent` are 2.8.1; no migration. See [UPGRADE.md](UPGRADE.md) for the Redis switch that also fixes this server-side.

### 🐛 Fixed

- **Live (1s) charts keep what they already drew.** Each poll replaced the whole chart with only what that reply carried, so a reply from a second gateway replica (or any reply that came back lighter) blanked seconds that were already on screen: bars and TTFT/ITL/Tok-s disappeared while Queue stayed, and panels went empty a few seconds after requests. Both live views now merge each poll into the window they hold: counts and deltas keep the larger value, latencies and gauges keep the last real sample, and the window is trimmed to the newest 30 seconds. Switching model, server or timeframe starts a fresh window.
- **No more 403s for the favicon.** The page asked for `/app/favicon.png`, which the gateway refuses when `SERVE_UI=false` (the load balancer and frontend containers serve `/favicon.png`); it now asks for `/favicon.png`.

## [2.8.0] - 2026-12-14

### ✨ Added

- **Admin UI as a separate container.** `frontend/Dockerfile` builds the React UI and serves it with nginx; every non-UI path (API, `/v1`, `/mcp`, `/auth`, `/admin/*`, OAuth, health) is proxied to the gateway (`GATEWAY_UPSTREAM`, default `gateway:8000`), with the same security headers and no-store HTML caching the gateway used. Both compose files run it as the `frontend` service: dev publishes it on 6130 (the gateway's own port moves to 6131), and in `docker-compose.prod.yml` the load balancer sends UI pages and `/assets/` to it and everything else to the gateways. CI publishes `ghcr.io/deziss/llm-secure-gateway-frontend` (amd64 and arm64) with the gateway's tags.
- **`SERVE_UI`** (default `true`): with `SERVE_UI=false` the gateway answers only `/admin/ui/context` for the UI and no longer serves pages or bundles. The compose files set it to `false`; the gateway image still contains the UI, so a single gateway container keeps working unchanged.
- **Tool-call loop breaker for coding agents.** When an agent keeps repeating one tool call with the same arguments (for example 40 identical "Find files matching **/governor.rs" calls), the gateway now steps in on `/v1/chat/completions` and `/v1/messages`. Each call is fingerprinted by tool name and canonical arguments. Once the newest call has been made 3 times with the same result, a short note is appended to the last tool result telling the model to use what it has or change approach. At 6, the gateway does not call the model and answers with a final assistant message (no tool calls, `finish_reason: stop`, streamed when the request streams) explaining why the step was stopped. Calls whose result keeps changing (polling a running command) get twice the room. The response carries `X-Gateway-Loop-Guard: warned|broken; tool=…; repeats=…`. On by default; switch it off in Settings → Routing → System resilience or with `LOOP_GUARD_ENABLED=false`, tune it with `LOOP_GUARD_WARN_AT`, `LOOP_GUARD_BREAK_AT` and `LOOP_GUARD_WINDOW`, or skip it per request with `X-Gateway-Loop-Guard: off`. See docs/ROUTING.md.

### 🐛 Fixed

- **Live charts no longer restart mid-view.** The gateway image now keeps idle connections for 75 s (`UVICORN_TIMEOUT_KEEP_ALIVE=75`). uvicorn's 5 s default closed them before nginx (60 s upstream keepalive) stopped reusing them, so nginx hit "Connection reset by peer", retried on the other replica, and the admin UI briefly showed that replica's in-memory per-second data: lines redrawn from the start and bars with only recent requests.
- **The 1s view is the same on every replica.** With `REDIS_URL` set, each replica publishes its per-second window every second while a 1s view is open (`obs:h1s:*`, idle otherwise), and the history endpoint merges them: counts and token rates summed, latencies averaged, server gauges taken from the replica that scraped them.
- **Per-second timestamps are whole wall-clock seconds,** stable from one poll to the next (no x-axis jitter) and equal across replicas.
- **MCP servers that need credentials say so.** A 401/403 without a JSON-RPC body now reads "Upstream requires authentication (HTTP 401): <upstream text>. Set Upstream auth on this server: …", or that the configured auth was rejected; other bodies are quoted in the error.

## [2.7.3] - 2026-12-14

Release Notes: the live (1s) model view now fills every chart: TTFT, inter-token latency, KV cache and queue depth, with throughput as real generated tokens per second. History is unaffected. Gateway, frontend and `llm-gpu-agent` are 2.7.3; no migration.

### 🐛 Fixed

- **Live model charts were empty for TTFT, ITL, KV cache and queue depth.** The per-second window carried only requests, tokens and a TTFT recorded when the request finished (often a minute later, outside the 30 s view). TTFT is now recorded in the second the first token arrives (minute rollups unchanged), each second carries its average/p50/p90 TTFT and gateway-measured ITL, and the server's running/waiting/KV-cache gauges are filled per second from the latest scrape (blank after 30 s without one, and blank when the engine never reports them).
- **Live throughput is real tokens per second.** The 1s view's Tok/s now counts tokens generated in each second (streamed progress included) instead of the decode speed of requests that happened to finish that second.
- **"Requests (1s)" read as one second.** The live stat now says "Requests (30 s)", matching the window drawn.

## [2.7.2] - 2026-12-14

Release Notes: prompts too long for a model now get a fallback model, optional trimming or a clear `context_length_exceeded` error instead of a bare vLLM 400; agent steps show the upstream's error message; streaming replies that are checked for emptiness no longer go silent (keep-alives, a 20 s cap, a shorter replay); text-only model memory is shared across replicas; KV-cache and queue charts show gaps instead of a false 0. Gateway, frontend and `llm-gpu-agent` are 2.7.2; migration 030.

### 🐛 Fixed

- **Coding agents no longer stall on a reply the gateway is checking for emptiness.** A streaming reply was held with nothing sent until text or a tool call arrived, and an empty one was then replayed without streaming, so Copilot subagents saw silence for up to two whole generations and cancelled. Now the reply is judged for at most `EMPTY_REPLY_HOLD_S` (2 s) before the response starts; after that the gateway sends `: gateway-keepalive` SSE comments every `EMPTY_REPLY_KEEPALIVE_S` (5 s), releases the held bytes unchecked after `EMPTY_REPLY_PEEK_MAX_S` (20 s), and keeps sending keep-alives during a replay. A replay error after the response has started arrives as an SSE `error` event. Keep-alives do not count as the first token in telemetry.
- **Shorter empty-reply replay.** The replay's `max_tokens` is capped at twice what the first attempt generated (at least 2048, never above the request's own limit).

- **Gauges a server never reports show as no data, not 0.** A vLLM production-stack router has no KV-cache or queue-depth series, so the Models charts drew a flat 0% KV line and 0 waiting. They now show a gap and a short note, and the averages (per bucket and in the summary) skip samples that were never reported. Rows written before this release are averaged the same way as before.

### ✨ Added

- **Per-model options on a model server.** `model_options` sets, per model, `text_only` (describe images before sending), `max_context` and `context_fallback`. The server form has a "Per-model options" section, and the admin API validates the values. Needs migration `030_model_options_scrape_counts` ([UPGRADE.md](UPGRADE.md)).
- **Upstream error reason in Traces.** When an upstream answers 4xx/5xx, the provider's message (vLLM, OpenAI, Anthropic, Ollama and FastAPI bodies) is sanitised and kept after the error class: the agent step error reads `bad_request: This model's maximum context length is ...`. The Traces Error column shows the class and expands to the message. The message is also logged once at WARNING with server, model and status.
- **Text-only model memory shared across replicas.** A model learned to reject images is remembered in Redis when `REDIS_URL` is set (`gw:textonly:<server>:<model>`, same 6 h TTL), so a second replica or a restart skips the failed round trip. Without Redis, or on a Redis error, it stays per process.
- **`model_options.text_only` is honoured before the first call.** Images are described (or dropped) up front for a model marked text-only, with no upstream 400.
- **Context-window handling.** A prompt that cannot fit the model's window now follows one chain: `model_options.context_fallback` (once, if that model is bigger), then opt-in middle trim (`CONTEXT_TRIM_ENABLED`, or `X-Gateway-Context-Strategy: trim`), then the opt-in digest, then a clear `400 context_length_exceeded` (Anthropic shape on `/v1/messages`). The window comes from `model_options.max_context`, the upstream's `max_model_len`, or an earlier context-length error. Pre-flight rejection skips the upstream wait. `X-Gateway-Context-Strategy: none` disables fallback, trim and digest for one request. See [docs/REQUEST_SIZE_LIMITS.md](docs/REQUEST_SIZE_LIMITS.md).

### 🔧 Changed

- **Per-request routing choice logs at DEBUG.** The "selected backend" lines (least-busy, smart, cost-aware, GPU-aware, prefix-aware) and the complexity-router line no longer print at INFO on every request.

## [2.7.1] - 2026-12-14

Release Notes: the model graphs no longer poll stored history every 30 seconds, and the live per-second view keeps only the last 30 seconds on screen. Gateway, frontend and `llm-gpu-agent` are 2.7.1; no migration.

### 🔧 Changed

- **Live model graphs show the last 30 seconds.** On the model detail page and the model dialog, the 1s range now draws only the newest 30 seconds of per-second data and still updates every second. Older points are dropped from the chart only; the metrics are still stored and the longer ranges read them as before.
- **Stored history is no longer polled.** The 1h–30d ranges load once when the page opens or the range changes, instead of refetching every 30 seconds. The badge under the graphs now says which of the two you are looking at.

## [2.7.0] - 2026-12-12

Release Notes: MCP gateway (beta) with OAuth for MCP clients and upstream servers, OIDC single sign-on (Pro), prefix-cache-aware routing, live observability on Community, and a provider catalog with Azure OpenAI, AWS Bedrock and Google Vertex adapters. Two security fixes: backend API keys and the browser session no longer leak to other upstreams. Gateway, frontend and `llm-gpu-agent` are 2.7.0; migrations 027–029.

### 🔒 Security

- **Fallback chains no longer send one backend's API key to another.** When the primary backend failed and a fallback-chain target answered, the request to that target carried the primary backend's `Authorization` header (for example an OpenAI key sent to Groq). Each chain target now gets only its own key (or the project's key for it), and recovery replays after a fallback use the target's key too.

- **Session cookie and CSRF token no longer reach model backends.** Requests made from the admin UI or playground forwarded the browser's `Cookie` (the gateway login session) and `X-CSRF-Token` headers to every upstream (OpenAI, Anthropic, vLLM...). Both are now stripped together with `Authorization` and `x-api-key`.
- **Bring-your-own provider keys on fallback**: a fallback-chain target now uses the project's own key for that provider (looked up by provider type, like the primary path), not the operator's shared key.

### 🔌 MCP gateway (beta)

- **`/mcp` (aggregated, tools named `server__tool`) and `/mcp/{slug}` (passthrough)** for MCP servers registered under **MCP servers** in the admin UI. Spec 2026-07-28 (`server/discover`, `Mcp-Method`/`Mcp-Name` headers) and legacy clients (`initialize` + signed stateless `Mcp-Session-Id`).
- **Governance**: per-API-key and per-project tool allow/deny rules (deny wins, default deny; a denied tool looks like an unknown one), tool-definition pinning (a changed tool is hidden until an operator approves the diff), rate limits, `mcp:tools` key scope (existing keys get no MCP access until granted), audit events, and every call recorded as an `mcp` step in Agent runs with a W3C `traceparent`.
- **OAuth 2.1 for MCP clients** (needs an https `MCP_PUBLIC_URL`): protected-resource and authorization-server metadata, PKCE S256 only, client ID metadata documents (CIMD), pre-registered clients, optional DCR (`MCP_OAUTH_DCR_ENABLED`, off), consent page, single-use codes, rotating refresh tokens (reuse revokes the grant), ES256 access tokens bound to the exact resource, **Connected apps** page to revoke. Tokens are never passed through to upstream servers, and the login cookie is never accepted on `/mcp`.
- **Upstream servers**: no auth, a static header/token, OAuth client credentials, per-user OAuth accounts (each user connects once under **Connected apps**; tokens encrypted, refreshed once on a 401, removed when the user is deleted) or RFC 8693 token exchange. Users who haven't connected get a connect link (URL-mode elicitation where the client supports it). MCP clients can also sign in with an enterprise ID-JAG (`jwt-bearer` grant, `MCP_TRUSTED_ISSUERS`). Self-registered (DCR) clients need a manager's approval. Every outbound URL goes through an SSRF guard (private, link-local and metadata addresses refused unless allowed per server and by `MCP_ALLOW_PRIVATE_UPSTREAMS`).
- **Community**: up to 2 MCP servers; Pro and Enterprise unlimited. See [docs/MCP.md](docs/MCP.md).

### 🔑 Single sign-on (OIDC) — Pro and Enterprise

- Sign in with Keycloak, Entra ID, Okta, Google, Authentik or any OIDC provider (**Settings › SSO**): authorization code + PKCE, signature/issuer/audience/nonce checks (asymmetric algorithms only), group-to-role mapping, allowed email domains and Entra tenants, linking by verified email (never for admin or manager accounts), optional automatic account creation (off by default; needs a domain or tenant allowlist).
- **SSO only** mode with break-glass administrator sign-in (`SSO_BREAK_GLASS_EMAILS`, `SSO_EMERGENCY_PASSWORD_LOGIN`). Changing a provider's issuer or client resets its account links. See [docs/SSO.md](docs/SSO.md).

### 🧭 Prefix-cache-aware routing

- New `ROUTING_STRATEGY=prefix_aware`: requests that share a conversation prefix (or `x-llm-gateway-session-id`) go to the backend that already holds it in its KV cache, with a load guard that spills to the next backend when KV use or the queue is high, and falls back to `gpu_aware` when no backend has prefix caching. Affinity is per tenant and shared across replicas through Redis. Settings › Routing has the strategy picker; `X-Gateway-Route-Reason` is shown to admin UI callers. See [docs/ROUTING.md](docs/ROUTING.md).

### 📊 Community: live observability

- The Community tier now gets the live **Models** and **GPU** boards (1 GPU host). History ranges, traces, agent runs, nodes, Kubernetes and integrations stay Pro; Community stores no observability history. Hosts beyond the plan show `plan_limit`.

### 🌐 Provider catalog

- 38 provider presets (Mistral, DeepSeek, xAI, Together, Fireworks, OpenRouter, Cerebras, Perplexity, DeepInfra, Nebius, SambaNova, Moonshot, Z.ai, DashScope, NVIDIA, Hugging Face, Cloudflare, Databricks and more) picked from a searchable list when adding a server, with each provider's auth style and parameter quirks.
- **Native adapters**: Azure OpenAI (deployment or v1 URLs, api-key or Entra ID), AWS Bedrock (Converse/ConverseStream with SigV4 or a Bedrock API key, tool calls, streaming, embeddings) and Google Vertex AI (service account or metadata server). See [docs/PROVIDERS.md](docs/PROVIDERS.md).

### 🗄️ Database

- Migrations `027_sso`, `028_mcp_gateway`, `029_provider_catalog` (additive; downgrade supported).

## [2.2.8] - 2026-12-11

Release Notes: LLM calls the gateway makes itself — vision descriptions, audio transcription/synthesis, recovery replays and report narration — now show up in Traces marked `internal`, with their own filter. Gateway, frontend and `llm-gpu-agent` are 2.2.8; no migrations or new settings.

### 🔍 Internal LLM calls in Traces

- **`kind="internal"` traces**: the vision bridge (image descriptions), audio bridge (STT/TTS), recovery replays (image-free, empty-reply, context compression) and report narration each record a `RequestTrace` with `kind: "internal"`, a `gateway.<component>` phase, status, duration and token usage. Proxied client traffic keeps `kind: "model"`.
- **Traces filter + badge**: the traces table gained an All / Model / Internal filter and an `internal` badge on the model column, so gateway self-inflicted load is no longer invisible.
- Recording is best-effort (`observability/internal_llm.py`): a telemetry failure never reaches the user's reply.

## [2.2.7] - 2026-12-11

Release Notes: coding models that answer with nothing (seen with qwen3-coder-next in VS Code Copilot) are replayed in a way that avoids the same failure, tool calls written as text become real tool calls, and the error says what came back. Gateway, frontend and `llm-gpu-agent` are 2.2.7; no migrations or new settings.

### 🩹 Empty replies from self-hosted coding models

- **Smarter replay**: when a chat completion comes back with no text and no tool calls, the replay is now sent non-streaming (vLLM's whole-reply tool parser returns the raw text when a call does not parse, where the streaming parser drops it), with a fresh vLLM `cache_salt` (no reuse of a bad prefix-cache entry) and a temperature of at least 0.6 (a greedy decode that ended at once is not repeated token for token). A streaming client gets the replay as SSE.
- **Tool calls written as text** (Qwen3-Coder `<function=...>` XML, Hermes `<tool_call>{json}</tool_call>`) are converted to real `tool_calls` when the tool was offered in the request.
- **Reasoning-only replies**: when the replay is still empty but the model wrote reasoning (and was not cut off by `max_tokens`), that reasoning is served as the answer (`X-Gateway-Empty-Retry: salvaged`).
- The `502 empty_upstream_reply` message and the gateway log now say what came back on each attempt (finish reason, completion tokens, reasoning length).

## [2.2.6] - 2026-12-11

Release Notes: smaller images (gateway on Alpine without gRPC, psycopg2 or typer; GPU agent on distroless), OWASP Argon2id password parameters, and dependency, base-image and CI updates. Gateway, frontend and `llm-gpu-agent` are 2.2.6; no migrations or new settings.

### 🧹 Smaller images

- **Gateway image**: Alpine (musl) base instead of Debian slim; every locked dependency ships musllinux wheels for amd64 and arm64, and the build now refuses source builds (`--only-binary`). The venv drops bundled tests, type stubs and C sources, and its extension modules are stripped. Dependencies are no longer precompiled to `.pyc` (the app's own code still is).
- **Fewer dependencies**: `grpcio` and `arize-phoenix-otel` are gone from the runtime (per-tenant Phoenix projects now use the plain OTLP/HTTP exporter, which is what `phoenix.otel.register` already used for `/v1/traces` endpoints); `psycopg2-binary` is gone (migrations run on asyncpg, the app's own driver, so a `DATABASE_URL` with `?ssl=...` now works for migrations too); `typer`, `rich` and `pygments` are gone (`python -m llm_gateway.cli` uses argparse, same options).
- **GPU agent image**: two-stage build on `gcr.io/distroless/python3-debian12` (Python 3.11, glibc for NVML), with only the agent, `psutil` and `nvidia-ml-py`. No shell in the image: use `docker exec <agent> python3 -c ...` to inspect it.
- The gateway image has `sh` but no `bash`: use `docker exec -it llm-gateway sh`.

### 🔒 Security

- **Password hashing uses OWASP's Argon2id parameters** (t=2, m=19 MiB, p=1) instead of the library default (t=3, m=64 MiB, p=4), so a burst of logins no longer needs 64 MiB each. Existing hashes keep working; bcrypt hashes and Argon2 hashes with other parameters are re-hashed at the user's next login. Unused `import bcrypt` removed from startup.

### ⬆️ Dependencies

- Python: OpenTelemetry 1.46.1 / 0.67b1, `cryptography` 51, FastAPI 0.167, uvicorn 0.56, uvloop 0.24, httpx2 2.18 and patch updates. `sqlalchemy` 2.1.9, `pwdlib` 0.4.2 and `email-validator` 2.4.0 stay pinned above `fastapi-users`' declared caps, as before.
- Base images: Python 3.14.11, uv 0.13.14. Frontend: patch updates (TanStack Query/Virtual, Vite 8.4.2, lucide-react, marked).
- CI: `actions/checkout`, `setup-node`, `setup-python` v7; Docker `login` v4, `metadata` v6, `setup-buildx` and `setup-qemu` v4.

## [2.2.5] - 2026-12-11

Release Notes: response-cache controls: cache scope (per project, per API key or shared), a namespace header, optional vLLM prefix-cache isolation and a Clear cache action. Gateway, frontend and `llm-gpu-agent` are 2.2.5; no migrations. See [docs/CACHING.md](docs/CACHING.md).

### ✨ Features

- **Cache scope** (Settings › Caching, `CACHE_SCOPE`): `project` (default), `key` (one cache per API key, so teams inside a project do not share answers) or `shared` (one cache for everyone, for public FAQ-style answers; confirmed before it is turned on).
- **`X-Gateway-Cache-Namespace` header**: a caller can narrow its cache partition further, for example per end user. It only narrows, never reaches another project.
- **Isolate vLLM prefix cache** (`VLLM_CACHE_SALT`, off by default): sends vLLM a per-partition `cache_salt` (HMAC of the partition, keyed by `AUTH_SECRET`), so a project cannot detect another's prompts from time-to-first-token. Sent only to `vllm` servers.
- **Clear cache**: Settings › Caching button and `POST /admin/cache/purge` delete every cached answer (Redis, database, each replica's memory; audited). After an upgrade that changes the cache key, old entries are cleared once at startup.

See [docs/CACHING.md](docs/CACHING.md).

## [2.2.4] - 2026-12-11

Release Notes: security fix for the response cache (answers are now isolated per project and only served after the model-permission check), a one-time replay for empty model replies, and Ray Serve / UI fixes. Gateway, frontend and `llm-gpu-agent` are 2.2.4; no migrations. Cached entries from earlier versions are not reused (new cache key).

### 🔒 Security

- **Response cache isolation**: cached answers were shared across projects. The exact and semantic caches had no project in their key, so one project's cached reply could be served to another that sent the same prompt, and the lookup ran before the model-permission check, so a key without access to a model could still read its cached replies. The cache is now partitioned per project, and the lookup runs only after authentication, model and endpoint permission and the input guardrails (core and `/v2` dynamic routes).
- **Cache key covers every field that changes the answer**: `tools`, `tool_choice`, `response_format`, `top_p`, `seed`, `stop`, `n`, `max_completion_tokens`, penalties, `logit_bias`, reasoning settings and more are now part of the key (previously only model, messages, temperature and `max_tokens`), so a JSON-mode or tool call no longer receives a plain-text answer cached for the same messages. Transport fields (`stream`, `user`, `metadata`) stay out. Existing cache entries are not reused after upgrade (new key format).
- **Semantic cache skips tool and structured-output turns**: requests with tools, functions, `tool_choice`, `response_format` or tool-result messages only use the exact cache.

### 🐛 Fixes

- **Empty model replies ("returned an empty response with no text or tool calls")**: a self-hosted model sometimes answers `200` with nothing usable (vLLM's tool-call parser dropped a malformed call, or the whole answer went to `reasoning_content`), and VS Code Copilot then fails with a 422. For chat completions the gateway now holds the start of the reply until the first text or tool-call delta (reasoning is held only for its first 2,000 characters, so thinking models are not delayed), replays the request once when the reply ends empty, and returns a `502` with code `empty_upstream_reply` when the replay is empty too. Header `X-Gateway-Empty-Retry`; turn off with `EMPTY_REPLY_RETRY=false`.
- **Settings › Scope policy: the Endpoint prefix field sat lower than Required scope** (and the Add rule button with it): the scope's help line under the select pulled the row out of line. Rows with a hint or error now align their inputs at the top; the same fix applies to alias priority targets. New `FieldAction` wrapper keeps an unlabelled button on the inputs' line.
- **Repeated `ERROR … Failed to fetch models from standard backend` for Ray Serve apps**: model federation polled `GET /v1/models` on custom Ray Serve apps (a Kokoro TTS app served at `/tts`), which have none, and logged an error every cycle. It now falls back to the Serve proxy's `/-/routes` (same as model sync) and logs at debug level when neither lists models.

## [2.2.3] - 2026-12-10

Release Notes: Ray Serve model sync from `/-/routes` and Ray Serve replica counts on Model servers and Deployments. Gateway, frontend and `llm-gpu-agent` are 2.2.3; no migrations or new settings.

### 🐛 Fixes

- **Windows CI**: the agent's Docker permission hint no longer calls POSIX-only `os.getgroups`/`os.getgid` unguarded, and its unix-socket test is skipped on Windows (2.2.2's Windows job failed on it).

### ✨ Features

- **Ray Serve replicas**: Model servers has a **Replicas** column (running/target, plus replicas starting or recovering) for Ray Serve servers, and Observe › Infrastructure › Deployments shows per-deployment replica states and the nodes they run on. The dashboard's `target_num_replicas` / `deployment_config.num_replicas` and replica list are read. A Ray Serve server with no metrics or dashboard URL is now probed at the dashboard's default `:8265` on its own host, so replicas appear without extra configuration.
- **Model sync for custom Ray Serve apps**: a Ray Serve server without `/v1/models` (a Kokoro TTS, Whisper or embedding app) now gets its model names from the Serve proxy's `GET /-/routes` (`{"/tts": "kokoro"}` → model `kokoro`). When the base URL points at one route (`http://host:8002/tts`), only that route's application is added.

## [2.2.2] - 2026-12-10

Release Notes: fixes the Data sources › Integrations crash, model sync for Ray Serve and other newer server types, and endpoint-style servers (a Ray Serve app at `/tts`); Docker discovery and port-watch problems now say how to fix them. Gateway, frontend and `llm-gpu-agent` are 2.2.2.

### 🐛 Fixes

- **Data sources › Integrations crashed** ("Something went wrong"): the page reused the dashboard's live query (`topics=models,servers,deployments`), whose payload has no `sinks`, so the Export sinks panel read `undefined.length`. It now requests `topics=sinks` and tolerates a missing list.
- **Docker discovery `PermissionError` says how to fix it** (agent): the agent runs as uid 10001 and reaches the Docker socket through `group_add: ${DOCKER_GID:-999}`. When the socket's group differs, the error now names it: `socket group is 998 ...; set DOCKER_GID=998 and recreate the agent` (or points at SELinux/AppArmor when the group already matches).
- **Sync models returned 502 for Ray Serve, SGLang, TGI, NIM and other newer server types**: `POST /admin/servers/{name}/sync-models` only listed models for ollama, vLLM, llama.cpp and the cloud types, so every other type got "returned no models". All non-Ollama types now use `GET /v1/models`, and the error names the URL tried and its HTTP status. A server whose base URL is an endpoint with no model list (a Ray Serve app at `/tts`) is no longer an error: sync keeps its configured models and says so, and "Sync all" counts it as kept, not failed.
- **Health check for endpoint-style base URLs**: besides `/api/tags`, `/v1/models`, `/health` and `/`, the probe now also tries the base URL itself and the server root (`/-/healthz`, `/health`), all in parallel within the same 6 s budget.
- **Port access "agent did not report port data"** now says what to set: `GPU_AGENT_WATCH_PORTS` and `GPU_AGENT_TRUSTED_IPS` in that host's agent environment, then recreate the container.

## [2.2.1] - 2026-12-10

Release Notes: fixes adding a model server (and creating users or projects) failing on Postgres with `invalid input value for enum backendtype` or `type "backendtype" does not exist`, ships the `024` migration some 2.2.0 databases were already stamped with, and fixes the observability leader's Postgres lock connection holding a transaction open. Adds media bridges (vision, speech-to-text, text-to-speech) for text-only models, recovery when a text-only model rejects images, and per-client-agent output profiles.

### ✨ Features

- **Images and audio for text-only models.** A coding agent that attaches a screenshot or a voice clip to a text-only model (VS Code Copilot with `qwen3-coder-next`: `400 qwen3-coder-next is not a multimodal model`, then `Agent completed but produced no response`) no longer fails:
  - **Recovery (on by default):** when the upstream rejects images or audio as unsupported, the gateway replaces each part with a short note, replays once, and remembers the model as text-only for 6 h so later requests skip the failed round trip. Header `X-Gateway-Images-Removed` / `X-Gateway-Audio-Removed`. Turn off with `STRIP_IMAGES_FOR_TEXT_MODELS=false`.
  - **Vision bridge** (Settings › Routing › Media bridges): a vision model describes each image (text transcribed exactly) and the text model gets the description. Mode *Only text-only models* or *Every request with images*. Descriptions are cached by image. Header `X-Gateway-Images-Described`.
  - **Speech-to-text bridge:** `input_audio` parts are transcribed through a `/v1/audio/transcriptions` model (Whisper, faster-whisper, Speaches, `gpt-4o-transcribe`) with an optional language hint. Header `X-Gateway-Audio-Transcribed`.
  - **Text-to-speech bridge:** a chat request asking for spoken output (`"modalities": ["text","audio"]`, `"audio": {"voice","format"}`) to a model that cannot speak is answered as text by that model, read out by a `/v1/audio/speech` model, and returned as `choices[0].message.audio` (`id`, base64 `data`, `transcript`, `expires_at`); streaming requests get one `delta.audio` chunk before `[DONE]`. Header `X-Gateway-Audio-Synthesized`.
  - A bridge that fails never fails the request: the part becomes a note, or the answer comes back without audio. Bridges apply on `/v1/chat/completions`, `/v2/direct/...` and `/v2/provider/...`; the vision bridge also on `/v1/messages`.
- **Client-agent profiles** (Settings › Routing › Client agents, and per project from the Projects table): output shaping per detected client (Claude Code, Codex, Gemini CLI, Antigravity, Copilot, ChatGPT, OpenCode, OpenClaw, Cursor, Cline, Aider, Continue, OpenAI SDK, other). Each has an on/off switch and: reasoning output (pass through, move to `reasoning_content`, remove), token usage on streams, request parameters to drop, a concise-answers instruction and an output-token cap. Clients are detected from the User-Agent or the `x-llm-gateway-client` header. API: `GET/PUT /admin/client-profiles`, `GET/PUT /admin/projects/{id}/client-profiles`.

### 🗄️ Database

- **Migration `026_policy_client_profiles`**: adds the nullable JSON column `policy_profiles.client_profiles` for per-project client-agent overrides.

- **Adding a server failed on Postgres** (`invalid input value for enum backendtype: "RAY_SERVE"`, or `type "backendtype" does not exist` on a database built only by migrations): `ModelServer.backend_type`, `Owner.type` and `User.role` were mapped as native Postgres enums, so every insert cast the value to `::backendtype` / `::ownertype` / `::role`. Migrations always created these columns as VARCHAR, so the type was missing on migrated databases and stale (no newer server types) on ones first built by `create_all`. The models now use non-native enums (VARCHAR holding the same member names, no stored values change).
- **Migration `025_enum_columns_to_varchar`**: converts any of those three columns still typed as a native enum to `VARCHAR(32)`, keeping data and defaults. No-op where they are already VARCHAR and on SQLite. The old enum types are left in place, unused.
- **Migration `024_backendtype_enum_values`**: adds every current server type (`OLLAMA`, `VLLM`, `LLAMACPP`, `RAY_SERVE`, `SGLANG`, `TGI`, `TRITON`, `LMDEPLOY`, `NIM`, `XINFERENCE`, `LOCALAI`, `KSERVE`, `OPENAI`, `ANTHROPIC`, `GOOGLE`, `GROQ`, `CUSTOM`) to the Postgres `backendtype` enum when that type exists. Databases first created with `create_all` before migrations existed can have an enum-typed `backend_type` column that rejects newer server types until this runs. It is idempotent (`ADD VALUE IF NOT EXISTS`) and a no-op on SQLite or where the enum does not exist. It also fixes `migrate` failing with `Can't locate revision 024_backendtype_enum_values` on databases already stamped at `024`.

### 🐛 Fixes

- **Audit history filters were misaligned**: the Search field's hint pushed its label above the Event, Decision and Time labels. Fields now align at the top.
- **Readable errors for OpenAI-style 403s**: the UI showed only `Request failed (403)` for errors shaped `{"detail": {"error": {"message": ...}}}`; it now shows the message.
- **Observability pages flipped between full and empty with 2 replicas and no Redis** (the default `docker-compose.prod.yml`): only the replica holding the leader lock scraped servers, GPU hosts and nodes, and the other one had no way to get the data without Redis, so Infrastructure showed 0 GPU hosts / 0 model servers whenever nginx sent the request there. A follower now scrapes for its own pages whenever the leader's shared snapshot is not available; only the leader records GPU/node history, so it is not written twice. With Redis, `poller.get_snapshot()` on a follower now returns the leader's scrape, so GPU-aware and cost-aware routing, model history notes, Prometheus server gauges and Port Access see the same data on every replica (before, they read an empty local snapshot on followers) (`observability/collect/poller.py`).
- **Traces page showed only one replica's requests**: each replica keeps its own trace buffer. With Redis, replicas publish it (`obs:traces:<instance>`, 120 s TTL) and `/admin/observability/traces` merges them.
- **nginx keeps a browser on one replica**: `nginx.conf` sends cookie-authenticated (browser) requests to a consistent-hash upstream keyed on the CSRF cookie and client address, so admin pages no longer alternate between replicas whose in-memory state differs. Requests with an API key or `Authorization` header still use `least_conn`. A session moves to the other replica if its replica fails. Enabling Redis (`--profile redis`, `REDIS_URL=redis://redis:6379/0`) is still recommended: one scrape for the cluster and shared limits.
- **Leader lock connection stayed "idle in transaction"**: the pinned connection holding the `obs:leader` Postgres advisory lock was opened in a transaction, so it held back VACUUM's xmin horizon for as long as the replica led, and a server-side `idle_in_transaction_session_timeout` would kill it and drop the lock. It now runs in autocommit (`observability/leader.py`).
- **Agent compose and env examples carry Port Access settings**: `GPU_AGENT_WATCH_PORTS`, `GPU_AGENT_TRUSTED_IPS` and `GPU_AGENT_DOCKER` are passed to `llm-gpu-agent` in `docker-compose.yml`, `docker-compose.prod.yml` and `agent/docker-compose.yml`, and documented in `.env.example`, `deploy/.env.example` and the new `agent/.env.example`. Without `GPU_AGENT_WATCH_PORTS` the panel shows "agent did not report port data".
- **`GPU_AGENT_WATCH_PORTS` accepts ranges** (agent 2.2.1): `13313,8000-8010`, inclusive, capped at 32 ports in total.
- **Leader fallback is logged**: the first failed Redis lease check now logs a warning naming the error before falling back to the Postgres lock.

## [2.2.0] - 2026-12-10

Release Notes: security and correctness fixes from the v1.2.0–2.1.3 code review, observability data fixes, a GPU agent restart fix, and multi-replica operation (leader election, shared push state, cross-replica cache invalidation) plus an optional read replica, HA failover and PgBouncer hardening. Scaling guide: [docs/SCALING.md](docs/SCALING.md).

### 🔒 Security & Correctness Fixes

- **Unauthenticated writes on SPA paths**: `AuthMiddleware` and `PolicyMiddleware` (`src/llm_gateway/middleware.py`) skipped every HTTP method on SPA page paths, so an unauthenticated `POST /reports` reached the proxy catch-all as anonymous. Only `GET` and `HEAD` skip auth now.
- **Project owners could lift their own limits**: `PATCH /admin/keys/{prefix}` now returns `403` for an actual change to `monthly_budget_usd`, `rate_limit_rpm`, `rate_limit_tpm` or `max_concurrency` by a non-admin/non-manager. `PATCH /admin/projects/{id}` (alias `/admin/owners/{id}`, the project record) does the same for `max_keys`, `monthly_budget_usd`, `block_endpoints` and `is_active` (`src/llm_gateway/routers/owners.py`). Resending unchanged values is allowed.
- **Open redirect in the legacy `/app` bridge**: `/app/%5Cevil.com`, `/app//evil.com` and `/app/%09/evil.com` no longer redirect off-site (`routers/spa.py`).
- **PDF reports with non-ASCII text**: a report title or metadata containing non-ASCII characters returned `500`; fixed in `services/report_pdf.py`.
- **Pricing updates wiped fields**: `POST /admin/pricing` cleared `description` and `cached_input_cost_per_1m` when omitted. Omitted fields are kept now; an explicit `null` still clears them.
- **Port-access explain key**: `POST /admin/observability/port-access/explain` takes `{"key": ...}` in the body, so the key stays out of URLs and logs. `GET` on the same path still works and is deprecated.
- **Pushed node samples**: a pushed sample can no longer overwrite the gateway-owned `name`, `status` or `mode` fields (`observability/ingest.py`).
- **Frontend**: Settings › Access invites call `/admin/invites` (they used the wrong path). A `sessionStorage` failure no longer breaks the fleet board.

### 📊 Observability Data Fixes

- **6 h history RPS was inflated about 12x**: hourly rows were summed into 5-minute bins. The tier is now chosen by bin size (`observability/api.py`, `services/telemetry_rollup.py`).
- **The just-closed hour and rollup outages read as zero**: each tier is read up to its watermark and the finer tier fills the rest, for model and GPU/node history.
- **Rollup job rebuilt all retained history every 5 minutes**: it now starts at the watermark minus a lookback (3 h for 1 h tiers, 2 days for 1 d tiers). This also fixes partial buckets at the retention cutoff.
- **Ray Serve replica counts**: replicas tagged for one app were also counted for sibling deployments.
- **Retention with `0`**: `OBS_RETENTION_*=0` crashed the retention loop. `0` now means keep forever, and an invalid ordering is logged instead of stopping the loop (`services/retention_service.py`).
- **Live stream reconnects**: SSE event ids are `<epoch>.<rev>` (`observability/live_hub.py`). A reconnect to another replica, or after a restart, gets a full snapshot instead of a patch against the wrong base.

### 🖥️ GPU Agent 2.2.0

- **Restarted agents were deduplicated**: the sequence number is seeded from wall-clock milliseconds, so a restarted agent is not dropped by the gateway. Agents older than 2.2.0 restart at `0`; upgrade them (see [UPGRADE.md](UPGRADE.md)).
- **Spool directory**: the default is per user, `llm-gpu-agent-spool-<uid>` in the temp dir, created `0700` with `0600` files. A symlinked or foreign spool directory is refused and a private directory is used instead (`agent/llm_gpu_agent/push.py`).
- **Name collisions**: gateway deduplication is per `(kind, host)`, so a GPU host and a node with the same name no longer collide (`observability/ingest.py`).

### 🔁 Multi-Replica Operation

Several gateway app replicas can share one database. Details, sizing and verification are in [docs/SCALING.md](docs/SCALING.md).

- **Leader election** (`observability/leader.py`): the Redis lease holder must also hold the Postgres advisory lock. On a Redis error a replica uses the Postgres lock at once, so a full Redis outage has no gap and no second leader. On SQLite a replica stands down for 2 × TTL, then assumes it is the only process. The leader lock always uses a direct `DATABASE_URL` connection, never PgBouncer.
- **Every replica flushes its own GPU/node 1-minute aggregates** (`flush_hardware_rollups`). Pushes land on any replica and upserts merge weighted averages.
- **Shared push state**: pushed host and node snapshots are stored in Redis under `obs:push_host:<name>` and `obs:push_node:<name>` (60 s TTL). Every replica overlays the freshest copy and advances its live stream when shared state changes. Deleting a host removes its key.
- **Cross-replica cache invalidation** (`src/llm_gateway/cache_bus.py`): Redis pub/sub on `gw:cache:invalidate` for API keys (revoke, rotate, edit), settings, scope rules and policy profiles. Before this, a revoked key could keep working for up to 60 s on other replicas. Without Redis, caches expire by TTL (30–60 s).
- **Key rotation**: the replacement key is claimed atomically, so two replicas rotating together do not create two replacement keys. The rotation reminder sweep and retention cleanup run on the leader only, and reminders are claimed so each owner is notified once a day.
- **Startup warning**: `GATEWAY_REPLICAS > 1` without `REDIS_URL` logs a warning that rate limits, concurrency caps, spend holds and cache invalidation are per replica (`main.py`).
- **Licensing**: replicas that lose the first-boot race adopt the stored hardware ID, so the stack uses one seat. With `GATEWAY_REPLICAS > 1`, shutdown no longer releases the shared seat; release it from Settings › License. Set `LICENCIA_HARDWARE_ID` explicitly for multi-replica deployments (`licensing/manager.py`).

### 🗄️ Database Scaling

- **Streaming read replica** (`DATABASE_READ_URL`, `src/llm_gateway/database.py`): lag-tolerant `GET` reads use the replica. That covers the dashboard (`/admin/dashboard/*`), spend summary and by-model, audit list, event types and compliance report, reports data, and observability `/history` and `/gpu-history`. Auth, keys, policy, writes and the live stream stay on the primary. Reads fall back to the primary when the replica is down or more than `DATABASE_READ_MAX_LAG_S` (default 30) behind; the check runs at most every 5 s.
- **HA failover**: `DATABASE_URL` may list several hosts. Multi-host URLs get `target_session_attrs=read-write` (override with `DATABASE_TARGET_SESSION_ATTRS`). A `read-only transaction` error is treated as a dropped connection, so the pool reconnects to the new primary. Writes are not retried automatically.
- **PgBouncer**: with `PGBOUNCER_URL` the asyncpg statement cache is off and prepared-statement names are unique, which fixes `prepared statement already exists` errors. Session-level locks use a direct connection.
- **Connection pool**: `DB_POOL_SIZE` (10), `DB_MAX_OVERFLOW` (20), `DB_POOL_TIMEOUT` (5), `DB_POOL_RECYCLE` (1800).
- **Startup schema handling** (`init_db`): no `create_all` on a migrated Postgres database (one with `alembic_version`). A never-migrated database gets `create_all` once under an advisory lock. `DB_CREATE_ALL=true` restores the old behaviour.
- **Concurrent migrations**: `alembic/env.py` takes a Postgres advisory lock, so several replicas or pods can run `migrate` at once.
- **Compose**: `docker-compose.prod.yml` adds the optional `replica` profile (`postgres-replica`, a `pg_basebackup` clone with a hot standby; see `deploy/postgres/replica-entrypoint.sh`). The primary creates the `replicator` role on a fresh volume (`deploy/postgres/10-replication.sh`) and keeps `wal_keep_size=512MB`. `DATABASE_READ_URL`, the `DB_POOL_*` variables, `GATEWAY_REPLICAS` and `REPLICATION_PASSWORD` are passed through. `docker-compose.yml` passes `DATABASE_READ_URL`, `DB_POOL_SIZE` and `DB_MAX_OVERFLOW`.

### ⚠️ Known Limitations

- The project quota check is not atomic: two concurrent creates can both pass the last slot.
- The ingest rate limiter and sequence dedupe are per replica (in memory).
- The TTFT histogram can lose an update when two replicas flush the same minute (sums stay exact). A flush taking more than 5 minutes can double count.
- A pushed host that stops pushing stays `ok` on the replica that last received it.
- Migration `023` (shipped in 2.1.0) deletes duplicate firing incidents and builds its indexes non-concurrently.

See [UPGRADE.md](UPGRADE.md#upgrading-to-v220-scaling-replicas--security-fixes) for upgrade steps and behaviour changes.

## [2.1.3] - 2026-12-10

Release Notes: Ray Serve & GPU host replica/VRAM tracking in Deployments, and always-visible Observe Models list across 1s live and history ranges.

### ✨ Added & Fixed

- **Ray Serve & GPU host replica/VRAM tracking**:
  - `Discovery._group` (`agent/llm_gpu_agent/engines.py`) groups `ray::ServeReplica:<app>:<deployment>` processes by deployment so they are not merged into a shared `raylet` alongside other engines.
  - `build_deployments` (`src/llm_gateway/observability/api.py`) enriches `ray_apps` deployments with `gpu_replicas`, `vram_used_mib`, and `gpus`, and adds `deployments.host_models` summarizing per-host replica counts and VRAM usage for Ray Serve and all other models.
  - **Observe › Infrastructure › Deployments** (`tab-deployments.tsx`) adds the **Models & replicas on GPU hosts** panel and inline replica/VRAM details on `ray_apps` rows.
- **Observe › Models (`1s` & history)**:
  - `ModelsPage` (`models-page.tsx`) merges `live.data.models`, `hist.data.models`, and server `models` / `loaded_models` / `model_stats` so the models list is always displayed even when idle or before live data arrives, and updates in place when data arrives.
  - `useLiveTopic` (`use-live-topic.ts`) scopes its TanStack Query cache key per topic set, and `history?timeframe=1s` (`api.py`) zero-fills `loaded_models` and `model_stats` alongside `srv.models`.

## [2.1.2] - 2026-12-09

Release Notes: Keep Dashboard FleetBoard Models/Servers tabs visible and scope dashboard live query topics.

### 🐛 Fixed

- **Dashboard FleetBoard**: Kept the **Models** and **Servers** view tabs visible whenever the board has data or is loading, defaulting to **Models** while loading or when model rows exist (`fleet-board.tsx`), and scoped `obsLiveQuery` to `?topics=models,servers,deployments` (`fleet.ts`).

## [2.1.1] - 2026-12-09

Release Notes: Ray Serve & multi-engine deployed model tracking, port access deployed-servers panel, live topic/history polish, and Docker socket discovery defaults.

### 🐛 Fixed & Improved

- **Ray Serve & multi-engine deployed model tracking**:
  - `parse_ray_serve` now copies `loaded_models` from embedded `ray_vllm*` metrics and derives deployed models & per-deployment `model_stats` from `ray_apps` (including `deployment_config.user_config` `model_id` / `model_name` / `model` in `merge_ray_dashboard`, skipping proxy/router deployments).
  - `parse_vllm_samples`, `_scrape_router`, `parse_spec` (SGLang, LMDeploy, TGI, TRT-LLM), and `parse_triton` now populate `loaded_models` from `model_stats`; `scrape_server` falls back to a best-effort `GET /v1/models` probe when metrics omit per-model series (such as TGI or llama.cpp).
  - `with_server_rows`, `build_deployments`, and `record_poll_metrics` surface and record `loaded_models` alongside `models` and `model_stats`.
  - `llm-gpu-agent` (`2.1.1`) extracts `ray::ServeReplica:<app>:<deployment>` model names on GPU processes without listening ports and falls back to `GET /info` (`model_id`) for TGI when `/v1/models` is unavailable.
- **Port Access & Live Observability**:
  - Added `DeployedServersPortPanel` in **Port access** (`tab-alerts.tsx`) and server/container port matching in `port_access_service.py`.
  - Improved `LiveHub` delta/snapshot handling (`live_hub.py`), `useLiveTopic` reconnect/resync (`use-live-topic.ts`), and GPU/Node history host labels in **Observe › Infrastructure** (`infrastructure-page.tsx`).
- **Docker Compose**:
  - Enabled read-only Docker socket mount (`DOCKER_SOCK_PATH`) and `DOCKER_GID` by default in `docker-compose.yml`, `docker-compose.prod.yml`, and `agent/docker-compose.yml` for out-of-the-box container discovery.

## [2.1.0] - 2026-12-08

Release Notes: Observability 2.1 — split Observe pages, operational Reports with LLM-narrated PDFs, tiered Postgres rollups, push-mode GPU agents (v2.1.0), topic-scoped SSE delta streams, table/nav UI polish, Community 1-project quota, and 2.0 form/API gap closures.

### ✨ Added: Observability 2.1 (UI split, tiered storage & fast live path)

- **Observe navigation & page split**:
  - **Observe › Models** (`/observe/models`): fleet KPI strip, worst-first models board, Models/Groups toggle, and drill-down detail page (`/observe/models/<server>/<model>`) with TTFT (avg/p50/p90), ITL, KV cache %, queue depth, and tok/s charts across `1h / 6h / 24h / 7d / 30d`.
  - **Observe › Infrastructure** (`/observe/infrastructure`): GPUs and Nodes (now with historical charts via `/admin/observability/gpu-history`), Deployments, and Gateway tabs.
  - **Observe › Traces** (`/observe/traces`): live traces waterfall and Agent Intelligence runs.
  - **Observe › Alerts** (`/observe/alerts`): Incidents, Rules, and Com0 notification inbox (`admin` + `alert_center`).
  - **System › Data sources** (`/data-sources`): GPU hosts, Node hosts, Kubernetes clusters, Export integrations, and Port Access (admins edit, managers read-only). Legacy `/app/*`, `/observability?tab=...`, and `/admin/observability` redirect seamlessly.
  - **Observe › Reports** (`/reports`, manager+): one table set for servers, models, GPUs and Nodes over `1h / 24h / 7d / 30d` **or a custom date-and-time range** (naive UTC bounds, 60 s–366 d span), with a `MiB / GB / GiB` memory unit toggle. `GET /admin/reports/data` builds it from the stored rollups (cost measured per model from `spend_records`, apportioned across servers by token share), and `POST /admin/reports/pdf` returns a dependency-free A4 PDF whose narrative is written by a model you pick from the configured generators (`generator: {server, model}`); any narrative failure degrades to a tables-only PDF (`mode: "table"`, `generated_by: null`) instead of failing the download.
- **Per-second live mode in the UI**: `GET /admin/observability/history?timeframe=1s` returns 60 rolling one-second buckets from the in-memory live stats (no rollup read, configured-but-idle models zero-filled), and **Observe › Models** plus the model drill-down gained a `1s` range that refetches every second.
- **Tiered Postgres storage & unified retention** (`023_obs_tiers`):
  - Added `model_telemetry_1h`, `model_telemetry_1d`, `gpu_metrics_1m`, `gpu_metrics_1h`, `node_metrics_1m`, and `node_metrics_1h` tables, fixed-bucket `ttft_hist` for composable percentiles, Postgres BRIN indexes on `bucket_time`, and immediate eviction of confirmed closed minute buckets.
  - Leader-only `services/telemetry_rollup.py` performs batched multi-row 1m inserts, idempotent 1h/1d rollups every 5 minutes, and tiered query planning (`<= 6h` → 1m, `<= 7d` → 1h, else 1d) with in-memory open-minute merging (reads never flush/write).
  - Consolidated all retention into `retention_service.py` (`OBS_RETENTION_1M_DAYS=7`, `OBS_RETENTION_1H_DAYS=90`, `OBS_RETENTION_1D_DAYS=400`, `OBS_RETENTION_GPU_1M_DAYS=3`, `OBS_RETENTION_INCIDENTS_DAYS=90`) with startup ordering validation and 5k-id batched deletes.
- **Push-mode agents (`llm-gpu-agent` 2.1.0) & HA leader election**:
  - `POST /api/v1/agents/ingest`: per-host SHA-256 Bearer auth, per-token rate limiting, gzip decompression with 256 KB / 1 MB limits, `(host, seq)` idempotency, live state + hardware rollup recording, and Data sources per-host token generation UI. Pull stays default.
  - `llm-gpu-agent` 2.1.0 adds an opt-in gzip push thread (`GPU_AGENT_PUSH_URL`, `GPU_AGENT_PUSH_TOKEN`, batching up to 30 samples, exponential backoff, bounded 10 MB on-disk FIFO spool).
  - Multi-replica leader lease (`obs:leader` via Redis NX / Postgres advisory lock) ensures a single replica scrapes pull targets, evaluates alerts, and runs tier rollups, paired with partial unique index `uq_alert_incidents_firing`.
- **Fast topic-scoped SSE delta streams**:
  - New `LiveHub` builds one shared snapshot per revision (coalescing concurrent clients), filters `/admin/observability/live` and `/stream` by `?topics=...`, strips redundant `model_stats` from `deployments.engines`, emits incremental `patch` frames + 30 s full snapshots + 15 s heartbeats, and supports `Last-Event-ID` resync.
  - Frontend `useLiveTopic` batches SSE frames into `requestAnimationFrame` with structural sharing, displays `"Updated Ns ago"` (amber when stale), and virtualizes large tables (`> 100` rows) via `@tanstack/react-virtual`.

### 🎨 UI Polish & Bundle Optimization

- Unified compact 32 px `RowActions` icon buttons with Base UI tooltips, tone-aware hover colours, and automatic `…` overflow menu (`>= 4` actions) across all 15+ tables and dialog tables.
- Fixed active nav, `Tabs`, and `Segmented` hover styling using `cn()` so active states keep crisp contrast on hover.
- Lazy-loaded `uplot` and split vendor chunks (`react-vendor`, `tanstack-vendor`, `baseui-vendor`, `icons-vendor`), keeping the main entry chunk at ~145 kB raw (~42 kB gzip).
- Dashboard **Refresh** selector offers `Off / 10s / 30s / 1m / 5m / 15m` and defaults to **10 s** (still floored by each endpoint's server-side minimum), and the fleet panel now switches between "Models by status" and "Servers by status" with in-panel tabs instead of two separate boards.
- Mobile shows the brand in the top bar (the sidebar is a drawer there); on desktop the sidebar collapses to an icon rail, remembered in `localStorage` (`nav.collapsed`).

### 🔑 Licensing & 2.0 Gap Closures

- **Community 1-project quota**: Community tier now enables `projects` out of the box with a limit of **1 active project** (`402` on second create; edit/delete/keys stay open), surfaced in the Projects & Servers headers with upgrade links.
- Exposed `LLMBotResponse.webhook_url` (admin-only copy button), explicit `null` clearing on `PUT /admin/pricing/{id}`, editable `server_type`/`backend_type` on `PATCH /admin/servers/{name}` (with scraper cache reset), and `monthly_budget_usd` on projects and API keys (`APIKeyCreate`, `PATCH /admin/keys/{prefix}`, `OwnerUpdate`/`OwnerResponse`).
- Fixed `agents.py` `flush_agent_records()` to drop queued runs/steps only after DB commit succeeds and replaced N+1 per-run lookups with batched `IN` queries.

## [2.0.0] - 2026-12-08

Release Notes: a new admin UI. The Jinja/jQuery pages are replaced by a React app at `/app`.

### ✨ New admin UI

- **One app at `/app`** (React 19, Vite 8, TanStack Router and Query, Tailwind CSS 4, Base UI, uPlot),
  built from `frontend/` and served by the gateway. No Node process in production, no CDN: fonts
  and every library are bundled.
- **Fleet board dashboard**: every model on one board with a split-flap status (DOWN, SLOW, ERR,
  OK, IDLE), worst first, with TTFT, KV cache, queue, tokens/s and when the status last changed;
  KPI tiles whose top rule turns amber or red; a "Needs attention" strip for down servers,
  budgets at 80 % or more and keys expiring within 7 days.
- Every page ported: model servers, projects & keys, spend, aliases, the four playgrounds,
  observability, users, audit history, settings, register / forgot / reset password.
- Light, dark and system themes; works at phone width; WCAG 2.2 AA targets.

### 🔒 Security

- The CSP is now `script-src 'self'` everywhere (no `'unsafe-inline'`): the new UI ships no inline
  script.

### 🐛 Fixed

- Password-reset emails linked to `/auth/reset_password`, a page that never existed. They now link
  to `/app/reset-password?token=…`, and the old path redirects there.
- The reset page called a nonexistent `GET /auth/verify-reset-token`; it now uses
  `POST /auth/verify-forgot-password-token`.
- Observability no longer shows "cost avoidance" figures the old page computed client-side from
  invented prices.

### 💥 Changed

- Old page URLs (`/`, `/admin/dashboard`, `/admin/view/*`, `/admin/observability`, `/auth/login`,
  `/auth/register`, `/auth/forgot-password`, `/auth/reset-password`) redirect to their `/app` routes,
  query string kept.
- Removed: Jinja admin templates, `static/js`, `static/css`, the vendored jQuery / DataTables /
  Chart.js / lucide bundles, `build-css.sh`, the root `package.json` and the Tailwind 3 config.
  Email templates are unchanged.
- Docker: new `frontend` build stage (`node:24-alpine`); Node does not reach the runtime image.
- CI: new `frontend` job (Biome, TypeScript, Vitest, build). `make frontend`, `make frontend-dev`,
  `make frontend-check`.

## [1.2.0] - 2026-12-08

Release Notes: Ray Serve and every popular inference engine monitored, plus models tracked on Docker and Kubernetes.

### ✨ Added: Ray Serve and every popular inference engine monitored

- **New model-server types** with their own metrics scrapers: Ray Serve / Ray Serve LLM, SGLang,
  Hugging Face TGI, NVIDIA Triton and TensorRT-LLM, LMDeploy, plus NVIDIA NIM, KServe, Xinference,
  LocalAI and "Other OpenAI-compatible", which auto-detect the engine behind them from its metric
  names. Previously only vLLM, llama.cpp and Ollama were monitored; anything else showed
  `unsupported`.
- **Ray Serve tracking**: per application and deployment status, healthy/target replicas, ongoing and
  queued requests, request/error rate and latency from Ray's metrics export (one URL per node) and
  the Ray dashboard; Ray Serve LLM's embedded vLLM metrics feed the Models tab.
- Model servers gain optional **Metrics URL** and **Ray dashboard URL** (migration
  `021_server_metrics_url`).
### ☸️ Added: models deployed on Kubernetes and Docker tracked

- **Kubernetes**: register clusters (read-only token or `in-cluster`, migration `022_k8s_cluster`).
  The gateway discovers KServe InferenceServices, KubeRay RayServices, NIMServices,
  LeaderWorkerSets and engine pods, tracks replicas, restarts, OOM kills, CrashLoopBackOff,
  unschedulable pods and GPU requests, and reads engine metrics through the API-server pod proxy.
- **Docker**: the GPU agent (1.2.0) optionally lists inference containers through a read-only
  Docker socket: engine, model, image, state/health, restarts, OOM, GPUs, compose labels; GPU
  processes are attributed to their container. Container environments are never read.
### 📊 Added: Deployments tab, gauges and alerts

- New **Deployments** tab, `llm_k8s_*` / `llm_docker_*` / `llm_ray_serve_*` gauges, and three default
  alert rules (deployment unhealthy, restarting, OOMKilled).
- Agent: LMDeploy, Xinference, LocalAI and Triton process detection; Ray Serve controller/proxy
  recognised.

### 🩹 Fixed: agent engine discovery in Docker, model auto-discovery, server edits

- Port 23333 was mapped to SGLang in agent engine discovery; it is LMDeploy's default (SGLang uses
  30000).
- The GPU agent's compose services ran on the bridge network, so its loopback engine probes never
  reached the host's engines. They now use `network_mode: host`.
- Auto-discovery of models when a server is registered always failed silently (wrong call
  signature); models now populate on create.
- Editing a model server dropped its translation mode and "normalize thinking" settings.

## [1.1.0] - 2026-12-09

Release Notes: Hardening release — spend authority stops budgets being raced past, a real guardrail bypass on `/direct/*` is closed, Windows Server/11 is a first-class deploy target, disconnect-cancellation is proven end to end, and every published image carries SLSA provenance plus an SBOM.

### 🔒 Security: guardrails now run on `/direct/*` (real bypass closed)

`/direct/{backend}/{path}` forwarded prompts without ever running the PRE_CALL
guardrail scan — the route the Port Access tab exists to police was also dodging
content safety. The input scan now runs exactly as on every other proxy route.
New executable conformance suite (14 tests over every proxied path, streaming
and non-streaming) proves the claim, and `docs/GUARDRAIL_CONFORMANCE.md`
documents it.

### 💸 Added: spend authority

`check_budget` compared only *committed* spend, so N concurrent requests each
passing the ceiling check could collectively overshoot the budget before any
cost was recorded. Spend authority reserves an estimate of every in-flight
request against the owner/key ceilings (per-bucket locks locally, Lua
compare-and-set in Redis) and refuses with 402 when a reservation would exceed
the ceiling. Settlement is piggybacked on the concurrency release path, so the
hold is released exactly once on every completion path — normal end, error, or
cancellation. `X-Gateway-Spend-Basis` tells clients whether the figures they
bill from are actual or estimated (`docs/SPEND_BASIS.md`).

### 🪟 Added: Windows Server 2019+ and Windows 11 support

GPU hosts are frequently Windows. The agent runs there as a service/scheduled
task — GPU sampling (NVML), engine discovery, the port watcher and hit
counting all work; workload attribution falls back to psutil process
enumeration and optional sanitized command lines (`GPU_AGENT_WORKLOAD_CMDLINE`)
where `/proc`, cgroups and kubelet logs don't exist. The gateway runs natively;
the offline license lease moved from a POSIX `/tmp` default (which silently
breaks on Windows) to the OS temp dir. `docs/WINDOWS.md` covers install and an
honest table of degradation; a new CI job runs both suites on a Windows runner.

### 🧪 Fixed: disconnect-cancellation proven end to end

Client hangs are now proven by tests to cancel upstream generation, close the
upstream response and HTTP client, fire the completion callback exactly once
with `cancelled=True`, settle the spend hold and free the concurrency slot —
against the real pinned Starlette/uvicorn ASGI task-group semantics, from raw
transport through the actual proxy handler with a real spend store and real
rate limiter.

### 📦 Improved: supply chain

Both GHCR images ship with `provenance: mode=max` and `sbom: true` — signed
SLSA build provenance (source commit, workflow, builder; bound to the Actions
OIDC identity) plus a CycloneDX SBOM in the registry. Every version tag also
uploads CycloneDX SBOMs for both images' exact runtime dependency sets to the
GitHub Release. Verification commands and scope notes: `docs/SUPPLY_CHAIN.md`.

---

## [1.0.0] - 2026-12-07

Release Notes: First stable release. Port-access observability — the GPU agent counts every hit on model-serving ports (direct or via nginx/any proxy) with requester IP and time, the gateway joins it with API-key/owner/model attribution and container/Kubernetes workload provenance, and a new Port Access panel in Observability shows exactly which traffic bypassed the gateway. Plus honesty fixes: the fake MCP service (with an `eval()`) is gone, and time-bomb tests are dead.

### 🚀 Added: Port Access — catch traffic that bypasses the gateway

A model port is a control-plane gap: anyone who can open a TCP connection to a
vLLM endpoint gets the model with no auth, no budget and no audit — straight to
the port or through nginx. In v1.0.0 the gateway makes that visible end to end:

* **`llm-gpu-agent` port watcher** (`GPU_AGENT_WATCH_PORTS` / `--watch-ports`,
  `GPU_AGENT_TRUSTED_IPS` / `--trusted-ips`): every poll reads the kernel socket
  table and counts each *new* connection to a watched port (engine-discovered
  model ports are watched automatically), attributed to requester IP with
  first/last/recent timestamps and a trusted/unapproved split. Socket-level
  only — the agent never reads payloads, so it can never see a key or a prompt.
* **Workload provenance**: each watched port is annotated with what actually
  serves it — Docker/Podman container (name, image, published ports),
  Kubernetes pod + namespace (cgroup ids plus kubelet pod log dirs), host
  process, or `docker-proxy` — budget-bounded per poll and never blocking.
  Opt-in redacted log tails via `GPU_AGENT_WORKLOAD_LOGS=1`.
* **Gateway attribution**: the proxy layers record every upstream URL the
  gateway routes to together with the calling key (hash/prefix only), owner,
  model and the client IP it saw. The new Port Access panel joins the two:
  each requester gets a verdict (`gateway`, `trusted_proxy`, `trusted_by_agent`,
  `local`, or `unexplained`) with token details — key prefix, owner, model and
  counts — attached per IP. Unexplained hits are exactly the traffic that
  reached the model *without* going through the gateway.
* **Ops surface**: Prometheus series `llm_gpu_port_*`, a manager-only
  `/admin/observability/port-access` report endpoint, severity rollup
  (`unexplained_hits` etc.) and a Port Access tab in the Observability page.

### 🔒 Removed: fake MCP service

`services/mcp_service.py` pretended to speak MCP while its parameter coercion
ran `eval()` on tool arguments. It was never wired into a request path; the
module and its tests are deleted. A real MCP surface is on the post-1.0.0
roadmap (see the standout-positioning plan, 2026-12-05).

### 🩹 Fixed: time-bomb and argv test bugs

The telemetry-rollup pruning test hardcoded a date that quietly aged out of the
retention window (green until one Tuesday, red forever after); it now anchors to
the present. The dashboard date-formatting test read the wrong `process.argv`
slot. Both pass on any date and in any invocation order.

### 🩹 Fixed: dashboard, pricing form and release-page polish

- Dashboard KPI count-up no longer paints decimal numbers mid-animation.
  `DC.countTo` now rounds every frame of an integer-to-integer tween (the
  Requests card froze on values like `249.081` because the raw float was
  formatted with the locale default of up to 3 fraction digits), clamps
  fractional tweens (money, compact) to the final value's decimal count, and
  snaps the last frame to the exact formatted value. Spend and Today-tokens
  KPIs rotate through the same `setNum` path and are covered by the new
  `tests/test_js_count_to.py`.
- The pricing "Add / Override Model Rate" form now surfaces connected servers
  and their models: it fetches `/admin/backends` once and turns it into (1) an
  autocomplete `<datalist>` on the Model field, filtered to the selected
  provider, (2) a "Connected servers" panel listing each running server with
  clickable model chips that fill Model + Provider, and (3) a "Connected
  servers" optgroup in the Provider dropdown for engine types the static list
  omitted. `google`-type backends map to the `gemini` pricing key, and editing
  a rule whose provider is unknown (or `*`) adds a fallback option instead of
  silently switching providers. Guarded by
  `tests/test_admin_ui.py::test_pricing_modal_offers_connected_servers_and_models`.
- Release pages no longer repeat the release title inside the body: GitHub
  renders the release name as the page heading, so `scripts/release_notes.py`
  drops the leading `# title` and italic summary echo (highlights now lead).
  Existing releases were re-formatted in place.

## [0.24.6] - 2026-12-05

Release Notes: Reliability patch: server deletes no longer 500, dashboard auto-refresh, copy-pasteable install commands.

### 🩹 Fixed: model-server deletes returned 500

Every registered server accumulates owner-permission rows (and aliases point at it)
via foreign keys without `ON DELETE CASCADE`, so `DELETE /admin/backends/{name}`
died with a `ForeignKeyViolation` ("Failed to delete backend" toast, HTTP 500) as
soon as a server had ever been used by a project. Deleting a server now removes its
owner permissions and aliases in the same transaction, and any unanticipated FK
conflict answers with a clear `409` instead of a stack trace. Covered by
`tests/test_backend_delete.py` and verified end-to-end against a live database.

### 🩹 Fixed: dashboard cards that never refreshed

The cache scheduler only armed its timer inside `start()`, so tasks registered
after startup — the transport-driven KPI/edge connectivity refetches added in
v0.24.x — never ticked until the tab lost and regained focus. KPI tiles, Live
Traffic and Edge Connectivity sat empty on a freshly loaded dashboard.
`makeScheduler.add()` now arms the timer immediately when the scheduler is
already running, so every card populates within its own cadence.

### 🩹 Fixed: release install commands pulled a tag that doesn't exist

`scripts/release_notes.py` built the **Installation** snippet of every release body
as `docker pull ghcr.io/…/llm-secure-gateway:vX.Y.Z` — with the `v` prefix. CI tags
images from the bare semver, so the published tags are `X.Y.Z` / `latest` and the
copy-pasted instruction failed with `manifest unknown`. The snippet now omits the
prefix and a test pins the exact line; the v0.24.5 release notes were corrected in
place. Release pages also gained a summary line, category-tagged highlights, and
bullets reflowed into prose.

### 📚 Docs: v0.24.x features finally have one home each

- `docs/API_REFERENCE.md`: the dashboard's per-card data endpoints
  (`/overview`, `/traffic-24h?range=…`, `/top-models`, `/spend`, SSE
  `/admin/metrics/stream` + polling `/admin/metrics/live`) were undocumented;
  added a table with each card's default and minimum refresh cadence.
- `UPGRADE.md`: was missing the v0.20–v0.24 era entirely — new section for
  v0.24.x covering migrations `018–020` (incl. the efficiency rollup columns), the
  v0.24.4 `migrate` one-shot on the HA stack, what the v0.24.5 at-least-once rollup
  flush means operationally (the rate-limited warning and the 1 h catch-up window),
  and the per-card dashboard cadences.
- `README.md` rebuilt around the current dashboard, with fresh dark-theme
  screenshots and duplicated feature lists consolidated.

## [0.24.5] - 2026-12-01

Release Notes: Telemetry rollups persisted at-least-once: a failed DB flush no longer erases that minute's data.

### 🩹 Fixed: Telemetry rollups persisted at-least-once

The dashboard's "24-Hour Inference Telemetry" chart goes completely blank on the 1h
timeframe (Requests = 0, "▼ 100% vs prev 1h") while "Tokens Today" is fine. That
pattern means the last ~60 minutes of `model_telemetry_rollups` rows never landed.
The rollup pipeline was lossy: the poller **cleared the in-memory minute buckets
before** the database write, and every flush error was swallowed at debug level, so
while the gateway was running against an unmigrated schema (pre-v0.24.4), every tick
destroyed the minute it had just drained. Tearing the gateway down for a rebuild
discarded the current minute too — there was no shutdown flush.

Rollup persistence is now at-least-once. `flush_telemetry_rollups()` snapshots the
pending counters, upserts them, and only then confirms them as stored; on any failure
— including cancellation during shutdown — the counters are released back and retried
on the next tick. The DB upsert stays additive, and each bucket remembers what is
already confirmed, so retries write a delta, never a double count. A best-effort
flush runs on graceful shutdown, so a `docker compose up -d` no longer loses the
partial minute. Persistent flush failures now surface as a rate-limited **warning**
instead of a debug line:

```
observability: rollup flush failed (telemetry cards may be empty; data is
retried until it lands): …
```

Already-destroyed minutes can't be recovered; after deploying 0.24.5 the 1m/1h
window fills again as fresh traffic is durably recorded.

## [0.24.4] - 2026-12-01

### 🩹 Fixed: HA compose stack (`docker-compose.prod.yml`) never ran migrations

The HA/production stack defined no `migrate` one-shot, unlike the single-node
`deploy/docker-compose.yml`. Deploys that only did `pull` + rolling
`up -d --no-deps gateway-N` left the Postgres schema behind the code — the
exact setup where v0.24.3's dashboard 500s on
`model_telemetry_rollups.prefix_hit_pct_sum does not exist` came from. The prod
stack now has a `migrate` service (same image, `python scripts/migrate.py`)
that both gateways `depends_on` with `service_completed_successfully`, and the
header's rolling-deploy recipe runs `run --rm migrate` between `pull` and the
first gateway swap.

### 🎨 Changed: RPS overlay on the 24-hour timeline is filled Phoenix red

The RPS line on the dashboard's 24-Hour Inference Telemetry chart was a sky-blue
outline floating over the amber bars. It now uses the brand's ember red
(`--accent-2`, #DC2626 light / #EF4444 dark) as a **filled sparkline** — a soft
translucent area under the curve, dimmed slightly in dark mode so it doesn't
glare on the charcoal canvas. The chart still rebuilds on theme switch, so both
themes pick up the right red and fill strength.

### 🧹 Removed: "Tokens / sec by model" card grid from Observability → Models

The per-model card grid repeated columns the model table already renders on the same
screen — `tok/s live`, `Δ events/s` and `tok/s total` (window average) — one entry per
model, doubling the page height for zero new information. The grid and its renderer are
gone; the table remains the single source, and the header still carries the fleet-wide
**LIVE** (instantaneous tok/s) and **AVG** chips. No behaviour was lost: live rate,
decode rate and delta-events-per-second are all still visible per model in the table,
with their tooltips intact.

## [0.24.3] - 2026-12-01

### 🩹 Fixed: A database that hasn't migrated yet degrades instead of erroring

On deployments where Postgres predates the telemetry-rollup migrations, `/overview`
and `/traffic-24h` returned HTTP 500 (blank KPI cards) while `/spend` and
`/top-models` kept working — only the rollup queries were unguarded. The rollup
read/write paths in `dashboard.py` now catch the missing-schema error, log a
one-time warning naming the migration job (`scripts/migrate.py` /
`alembic upgrade head`), roll the transaction back cleanly and return empty
rollups. Affected cards show "—" instead of the whole endpoint failing. Run the
migration job on redeploy and the KPI and telemetry cards fill in as before.

### 🎨 Fixed: Charts no longer paint indigo gridlines in dark mode

`dashboard.js` builds its charts before `DashWidgets` exists (script order), so the
token helper silently fell back to hard-coded indigo — blue gridlines and bars on
the amber dark theme. `tokenColor()` now reads CSS variables directly
(`getComputedStyle`), with an explicit grey fallback. Dark-mode y-gridlines render
at 30% hairline alpha, and the 24h RPS line is dimmed to 55% sky-blue opacity.

### ✨ Changed: The refresh cue is a hairline sweep, not a full-card flash

The 0.8s accent tint that flood-lit a card on fresh data is replaced by a 2px
accent hairline that sweeps along the card's top edge in 0.65s and fades. Same
triggers (genuinely fresh data only), same preference and reduced-motion gating.

## [0.24.2] - 2026-12-01

### ⚡ Changed: The dashboard refreshes card by card, on schedules you control

Every 30 seconds the whole dashboard re-fetched one fat `/summary` payload and
repainted all ten cards — including a 14-day spend chart that only changes once a
day, while the "live" traffic chart waited on the same clock. The page now has no
shared refresh at all: **each card owns its data, its cache and its cadence**, and
each has a floor it refuses to go faster than.

- **Split endpoints.** `GET /admin/dashboard/summary` became three endpoints with
  per-card HTTP caching: `/overview` (headline, alerts, cache, security, health —
  `max-age=10`), `/spend` (daily rollups — `max-age=3600`, served from a
  long-duration browser cache; historical days never change) and `/top-models`
  (`max-age=300`). `/summary` still works for API consumers.
- **Live actually means live.** The metrics SSE stream pushes every second instead
  of every three, and the Live Traffic panel says so. In poll-fallback mode the
  poll follows your Live setting rather than a fixed 30s.
- **Per-card cadences, user-tunable down to a floor.** Customise → *Refresh rate*:
  Key metrics ≥10s (default 30s), Telemetry timeline ≥1 min (default 2 min), Top
  models ≥5 min (default 10 min), Spend ≥1h (default 24h). Hidden cards don't
  fetch; another tab's fresh fetch repaints only the matching card.
- **Motion belongs to the card that changed.** A ~0.8s single-shot accent tint
  marks genuinely fresh data (never cache repaints), one breathing dot marks a
  connected stream, cards get a one-time entrance — all behind the animations
  preference and the OS reduced-motion setting. Density and spacing tightened:
  ~20% less chrome per card, chart heights trimmed.

## [0.24.1] - 2026-12-01

### 🪪 Fixed: License tab entitlements now tell the truth about your plan

An Enterprise seat showed "Backends Quota **0 max**" and ticked ✗ on features the
gateway actually gates. Two display contracts were wrong, and a display that lies
about a paid plan is a support ticket waiting to happen.

- **Quotas:** in this gateway a limit of `0` means *unlimited*, but Settings printed
  it literally — Enterprise (and any `0` cap) read as "0 max". `GET /admin/license/status`
  now returns `effective_limits` resolved the same way the `402` quota checks resolve
  them — a number, or `null` for unlimited, falling back to the 2/5 tier defaults when
  the entitlements blob omits a key — and the UI renders `null` as **Unlimited**. The
  page can no longer promise unlimited where enforcement would reject the next backend
  or key, nor the reverse.
- **Active Features:** the checklist was four hardcoded legacy flags (`semantic_cache`,
  `complexity_routing`, `live_traces`, `audit_logs`) that no gate in the product
  consults — it disagreed with reality on every plan. The status endpoint returns the
  six real gate answers (`capabilities` + `capability_labels`: observability, alert
  center, integrations, registration, invites, projects), and the tab renders those,
  so what you see is exactly what the license unlocks.

## [0.24.0] - 2026-12-01

### 🧭 New: Edge Connectivity shows who is actually calling

The dashboard's Edge Connectivity panel listed socket IPs and a timestamp, which behind
nginx or a docker bridge meant `127.0.0.1` and `192.168.48.6` instead of the real
requester, and said nothing about *what* was calling. The tracker now keeps per-IP
detail for the active window and the panel shows it.

- **Real client IP** — the left-most `X-Forwarded-For` hop (or `X-Real-IP`) replaces the
  socket address, with a "Forwarded via …" tooltip recording the path it took.
- **Client tool detection** from the User-Agent: `openai-python`, `curl`, `langchain`,
  `llama-index`, `ollama`, `vscode/cursor`, `postman`, browsers and more, shown in a
  second line with the request count and the models each IP called (e.g.
  `openai-python · 12 reqs · qwen3-30b-fp8`).
- All of it rides on the existing `/admin/metrics`, `/admin/metrics/live` and SSE
  payloads (`active_ips` gains `real_ip`, `ip_display`, `user_agent`, `client_tool`,
  `request_count`, `last_method`, `last_path`, `models`), and memory stays bounded:
  capped strings, 3 models and 10,000 IPs maximum with oldest-first eviction.

### 🛰️ New: the GPU agent reports what each engine was *launched* with

Pairing "is prefix caching paying off" with "was it even turned on" — the agent now
parses deployment settings from engine command lines and the gateway uses them to
explain efficiency cells that have no counters.

- The agent's engine records carry `deploy_flags` (vLLM: `enable_prefix_caching` from
  `--enable/--no-enable-prefix-caching`, `speculative_decoding` from `--speculative-config`
  and friends), and `/metrics` exports `llm_gpu_engine_prefix_caching_enabled` and
  `llm_gpu_engine_speculative_decoding_enabled` gauges for plain Prometheus scrapes.
- The gateway attributes those flags to model servers (same process/model matching as
  GPU attribution) and sharpens the metric notes: counters absent with the flag **on**
  now reads "enabled at launch, but this vLLM build publishes no counters (version
  skew)" — distinct from "prefix caching was disabled at launch
  (`--no-enable-prefix-caching`)", and a speculative-config launch with no acceptance
  counters is called out as a flag/version mismatch.

### 🚀 New: prefix-cache and speculative-decoding efficiency in Observability

You can turn on prefix caching or launch an engine with `--speculative-config`, but nothing
told you whether it was paying off after deployment. The model-server scraper now derives the
efficiency ratios from each engine's own counters, live and in history.

- **Prefix cache %** per model and per router engine — hit ratio from `vllm:prefix_cache_*`
  counters (all historical name variants, both plain engines and production-stack routers,
  including gauge-only routers that expose only `gpu_prefix_cache_hit_rate`). Live cells show
  the ratio over the last scrape window so the number tracks *current* traffic, with the
  since-engine-start cumulative ratio behind it; counter resets never produce a bogus window.
- **Spec decode %** — accepted/draft token ratio plus mean acceptance length (tokens per
  drafting round) in the tooltip, windowed first, cumulative as backup. Only appears when the
  engine publishes `vllm:spec_decode_*` counters, and a dash is explained: speculation off,
  or enabled with no drafting traffic yet.
- Both ratios roll into minute telemetry (new `prefix_hit_*` / `spec_accept_*` rollup columns
  with their own sample counts — engines that report none don't dilute the average), flow
  through the history API, and join the KV-cache axis of the model deep-dive chart.
- vLLM, vLLM routers, llama.cpp and Ollama each get `metric_notes` explanations for every
  efficiency cell they cannot produce, so a blank is never a mystery.

## [0.23.0] - 2026-12-01

### 🪪 Fixed: custom Licencia plan slugs no longer drop the gateway to Community

Activating a paid key on a plan whose slug the gateway didn't literally recognise
(`llm-secure-owner`, `enterprise-annual`, `pro-monthly`) blew up while reading the response —
*after* Licencia had already approved the key. The bad payload was reported as a networking fault
("could not reach the licensing server"), and the gateway settled on Community. Silent downgrade:
the sale was valid, the seat was consumed, and the box ran on community quotas while pointing at
the licensor.

- Every plan slug now maps onto a tier before validation: `community`, `free`, `starter`, `hobby`
  and an empty value → community; anything containing `enterprise`, `owner`, `unlimited`,
  `internal` or `business` → enterprise; anything containing `pro` → pro; any other paid slug → pro.
  Enterprise keywords are matched first, so `enterprise-annual` never resolves to pro.
- Unknown slugs resolve upward to pro rather than collapsing to community, and their real
  entitlements still come from the response's explicit `features` and `limits`, so a new plan needs
  no gateway release — granular control stays on the licensing server.
- A response that is merely *odd* also stops failing: a missing or `null` `entitlements` block,
  `features`/`limits`/`metered` sent as anything but an object and `softLimits` as anything but a
  list are coerced to empty rather than raising, and unrecognised fields in the payload are
  explicitly ignored. A genuinely malformed body says so ("unexpected response payload") instead of
  claiming the server was unreachable. The same normalisation runs when an offline lease is loaded
  from disk, so a cached paid lease no longer fails to restore either.
- Nothing to do on the box: the corrected tier appears on the next check-in, or at once from
  **Settings → License & Subscription → Refresh** (`POST /admin/license/refresh`). **If a key is
  reported `valid` while the gateway sits in Community — `is_community=true` with
  `tier="community"` in `GET /admin/license/status` — and its Licencia plan slug is not literally
  `community`, `pro` or `enterprise`, that key was affected.**

### 🪪 Fixed: the hardware fingerprint survives container rebuilds

A redeployed container gets a new hostname and a new MAC, so the fingerprint the license is bound
to changed on every rebuild: the new install burned the only activation on a `maxActivations=1`
license, came back Community, and left a stale seat checked out against a container that no longer
existed. The fingerprint is now stable across rebuilds, resolved in this order:

- `LICENCIA_HARDWARE_ID` environment variable — if set, it wins outright. This is how you pin a
  fingerprint deliberately, e.g. to take a seat over from a machine that no longer exists.
- The ID written to the database (`SystemSettings` key `LICENCIA_HARDWARE_ID`) on first start and
  reused from then on, so any deployment whose database survives a redeploy keeps the same seat.
- Hostname + MAC hash, as before — computed on a fresh install and then persisted, so the fallback
  is what gets remembered.

No manual step. An existing single-seat box adopts its current fingerprint once and keeps it from
that point on; a box that has already burned its seat still needs the stale activation released in
Licencia (or the new **Replace existing seat** option) once.

### 🪪 Added: seat transfer from the Upgrade dialog ("Replace existing seat")

Upgrading a running gateway to a paid key failed whenever the plan still carried a seat, and Licencia
answered "max activations reached". The gateway threw that message away, and its rollback re-validated
the *old* key with a second request: if that call hiccuped, the live license came back Community, and
the useful reason was overwritten on the way to the UI. The Upgrade dialog now has a
**Replace existing seat** checkbox.

- With it ticked, the request goes to Licencia's `POST /api/v1/licenses/reactivate` instead of
  `/validate`, which transfers the plan's existing seat to this gateway rather than asking for an
  extra activation.
- A `MAX_ACTIVATIONS_REACHED` refusal is reported exactly as the server said it: its message and
  code in the `400` body's `detail`, the code again in the `X-License-Error-Code` response header,
  and the gateway's current fingerprint alongside it — so it can be compared with the seat Licencia
  has on file. Other server messages are passed through too, code and reason included.
- On that error the dialog pre-ticks **Replace existing seat** and tells the operator to click
  **Validate & Upgrade** again, making a retry two clicks; the checkbox ticks itself back off after
  a successful upgrade.
- A failed attempt no longer touches the running license: the previously validated key, tier,
  entitlements and lease stay exactly as they were, no second request goes to Licencia, and the
  rejection reason still surfaces — the dialog prints it from the `400` response
  (`detail` + `X-License-Error-Code`), and from Community it also lands in `last_error` /
  `last_error_code`.
- **Note:** a failed attempt still clears the offline lease file on disk. The live license keeps
  running, but it needs one successful online check-in before it can ride out an outage offline.

### 🧰 Added: `LICENCIA_COMMUNITY_UNLIMITED` for self-hosted boxes

Community deployments running many local engines (e.g. a homelab with several vLLM/Ollama servers)
were capped at 2 model servers by the seat quota with no way out short of buying a seat. Setting
`LICENCIA_COMMUNITY_UNLIMITED=true` lifts just the community *seat quotas* (`max_backends`,
`max_keys`) on an unlicensed gateway. It has no effect while a license key is configured — paid,
expired and revoked states stay fully enforced — and it does not unlock any gated feature.

### 🪪 Added: Licencia feature gating

Licensing used to decide only seat quotas. It now also decides which product areas are on, from
one primitive (`licensing/gate.py`), so an operator can hand a customer a smaller gateway without
a code change — and Community is a deployment, not a broken install.

- Six capabilities: `observability`, `alert_center`, `integrations`, `registration`, `invites`,
  `projects`. Resolution per capability: `enterprise` → on; an explicit `features` entry in the
  entitlements blob wins; `pro` → on; `community` → off. Unknown gate names and a raising
  licensing layer both fail **closed**, so a typo cannot open a gate and licensing can never take
  proxying down.
- Locked surfaces answer `403` naming the capability, the current plan and
  **Settings > License & Subscription**. The poller re-reads its two gates every tick, so an
  upgrade (or a downgrade) takes effect without a restart.
- Never gated: proxy traffic, `GET /metrics` and the Prometheus card (pull scraping is `OBS_*`
  env config, not a license), virtual API keys, dashboard, audit, the license endpoints
  themselves (`/admin/license/*` — a gateway can always be activated), sign-in, password reset and
  admin-created users. `integrations`, `invites` and `projects` are **write** gates, so a community
  gateway still explains what it has: `GET /admin/invites` lists codes, existing projects keep
  serving traffic, and `GET /integrations` (with `observability` on) degrades to the Prometheus
  card marked `"gated": true`.
- `GET /auth/register` redirects to sign-in on Community so the page and `POST /auth/register`
  give the same answer.
- Docs: **[docs/LICENSING.md](docs/LICENSING.md)** holds the gate matrix, resolution rules and
  lease semantics; README links it and carries the plan summary only.
- Tests: 14 new cases in `tests/test_licensing_gate.py` (gate resolution, the `403`s, `/metrics`
  and Prometheus staying open) plus 10 regressions in `test_access_control.py`,
  `test_auth_role_escalation.py`, `test_licencia_client.py` and `test_licencia_lifecycle.py`.
  `tests/conftest.py` unlocks every gate by default (enterprise) so unrelated suites keep running
  against a fully licensed gateway.

### ⏱️ Fixed: license check-ins ignored the server and a `429` dropped the lease

A licence configured for 24 h check-ins was re-validated every 6 h anyway — the loop's startup
interval beat the `checkInInterval` the licensor returned. And a transient `429` was treated like
a revocation, so a rate-limited gateway fell back to Community mid-shift.

- `LicenciaClient.check_in_interval_hours` records what the server last said (6 h when the
  response omits it); `licencia_checkin_loop()` re-reads it each sleep, so a server-side change
  applies on the next check without a restart.
- `429` now behaves like `5xx`/network failure: the cached offline lease is kept and survives
  until `leaseExpiresAt` + `onlineGracePeriod`. Any other `4xx` still deletes
  `LICENCIA_LEASE_FILE` (and clears the stored interval), so a revoked key can never be
  resurrected offline.

### 📣 Com0 notifications: outbound alert channel and gateway inbox

Alerts could only leave the gateway via webhook or SMTP. The alert engine now
speaks to [Com0](https://com0.deziss.com), which fans a notification out to
in-app inbox, email, SMS, WhatsApp or push from one integration.

- New alert channel token `com0` — tick it on any rule alongside webhook /
  email. Delivery goes through `POST /v1/messages` (EMAIL/SMS/PUSH/WHATSAPP)
  with the whitelisted nested-body payload and an idempotency key derived from
  the incident, so a retry never double-pages; IN_APP uses the documented
  inbox workflow fan-out (`/v1/projects/{id}/inbox/notifications`).
- Com0 provider card in **Observability → Alert Center**: enable flag, delivery
  channel, project id, inbox workflow key, recipients, sender, base URL and the
  API key — encrypted at rest (`enc:v1:`), never returned by the API (only
  `has_api_key`), blank-on-save keeps the stored key, and a **Send test**
  button reports `{ok, stage, message, latency}` without exposing the key.
- Gateway inbox panel: alert notifications addressed to the signed-in admin's
  subscriber land in a real list with unread count, mark-read and mark-all-read.
  The browser only ever talks to the gateway; subscriber JWTs are minted and
  cached server-side, so the com0 API key never reaches the client.
- Env fallbacks (`COM0_API_KEY`, `COM0_PROJECT_ID`, `COM0_ALERT_CHANNEL`, …)
  for headless setups — see `.env.example`.
- New APIs under `/admin/notifications`: `GET/PUT /com0`, `POST /com0/test`,
  `GET /inbox`, `POST /inbox/{id}/op`, `POST /inbox/read-all`
  (reads manager, writes admin). 29 tests cover payload shape, failure modes,
  key-redaction, token caching and the admin round-trip.


### 🔍 Agent intelligence: baselines, anomaly surfacing, leaderboards

Agent runs were shown but never interpreted — a runaway loop, a stalled poll or
a 20x cost spike looked identical to a normal run unless you diffed rows by
hand. The Agents tab now answers "is this run weird?" on its own.

- New `observability.insights` module: robust per-agent baselines (log-space
  median ± 1.4826·MAD, min n=20 runs over ≤21 days, no opinion below that) plus
  four policy detectors over stored steps — repeated-step **loops** (counters,
  not thresholds), **error bursts**, **stalled** runs (idle gap vs the run's own
  median step gap) and **cost spikes** (≥5x the agent's median run cost).
- Detectors feed the alerts engine as synthetic rules (`agent_loop`,
  `agent_error_burst`, `agent_stuck`, `agent_cost_spike`) on every poll tick —
  findings open incidents through the normal webhook/cooldown path and
  auto-resolve when the anomaly clears. Disable with
  `AGENT_ANOMALY_ALERTS=false`.
- New APIs: `GET /admin/observability/agent-insights` (anomalies + leaderboards
  for the window) and `GET /admin/observability/agent-runs/{id}/compare`
  (this run's duration/cost/tokens vs the agent's trailing baseline).
- Agents tab gains an **Insights** section: clickable anomaly chips (jump
  straight to the run's waterfall), a tool/MCP leaderboard (Wilson lower-bound
  ordering, so 19/20 successes outranks a lucky 1/1), spend-by-agent with cost
  per *completed* run and wasted spend on failed runs, and a model-reliability
  board with explicit minimum-sample rules. Expanded run rows now show
  `dur ×N / cost ×N / tokens ×N` chips against the agent median, hot ones in
  warning colour.

### 🎨 Agent Runs waterfall: colour per step kind + grouped repeats

The step waterfall drew every bar in the same amber (tool reused the warning
colour, which equalled the accent in dark mode), and long agent runs with 300+
repeating steps were an unscrollable wall of identical rows.

- Step bars now use dedicated chart tokens — `--step-llm` (amber, brand),
  `--step-tool` (teal), `--step-mcp` (violet), `--step-other` (stone) — in both
  themes, with a matching legend. Global status tokens are untouched, so
  "tool" no longer reads as "warning".
- Runs with ≥24 steps collapse consecutive identical (kind, target) steps into
  one `×N` row: summed duration and time-span in the tooltip, failed members
  ring the group red. The `×N` chip expands just that group.

### 🧭 Models tab: blanks are explained, live ITL measured

vLLM production-stack **routers** expose no queue-depth samples, no KV-cache
series, and a `-1` placeholder for `avg_itl`, so those cells showed unexplained
dashes — the notes lookup keyed on `vllm-router` had no entry.

- `metric_notes("vllm-router")` now explains the waiting, KV-cache and ITL
  cells; notes ride along on live rows **and** historical timeframe rows
  (`/history`), and the run/wait and KV-cache cells show the note on hover.
- The gateway now measures inter-token latency from its own streaming traffic
  (explicit `itl_ms` or decode-time ÷ token gaps) into the live second buckets;
  `snapshot()` and the 1 s history summaries report `itl_ms`. Engine-reported
  ITL still wins when present; engine-less fallback rows keep the measured one.

### ✏️ Naming: `deziss` removed from headers, SDK, and identifiers

Internal identifiers used the old `deziss` brand instead of the project's own
name. Everything user-facing now follows the `llm-gateway` / `llm_gateway`
convention already used by the package, the `gateway` service and `X-Gateway-*`
response headers. **Nothing breaks: every old name is still accepted.**

- Run-attribution headers are now `x-llm-gateway-run-id`, `x-llm-gateway-agent`,
  `x-llm-gateway-parent-agent`, `x-llm-gateway-session-id`. The previous
  `x-deziss-*` spellings keep working for deployed clients.
- The Python SDK is renamed `deziss-sdk` → `llm-gateway-sdk` (import
  `llm_gateway_sdk`, class `GatewayRun`); `from deziss import ...` and
  `DezissRun` remain as deprecated aliases. Env vars become
  `LLM_GATEWAY_RUN_ID` / `LLM_GATEWAY_SESSION_ID` / `LLM_GATEWAY_BASE_URL`,
  with `DEZISS_*` honoured as fallbacks.
- Alert-rules export format is `llm-gateway-alert-rules` (import accepts the
  legacy `deziss-alert-rules` documents); export filename prefix follows.
- Loggers `deziss.agents` / `deziss.alerts.*` → `llm_gateway.agents` /
  `llm_gateway.alerts.*`, matching the rest of the codebase.
- Docs and UI wording say "LLM Secure Gateway". Untouched by design: the real
  external locations — `github.com/deziss/llm-secure-gateway`,
  `ghcr.io/deziss/…` image paths, and the `licencia.deziss.com` licensing host.

### 🕵️ Agent Runs: attribution for plain API-key clients + honest status

The Agent Runs tab only grouped requests that carried a session identifier and an agent
name, so traffic from coding apps that send neither (plain OpenAI-compatible clients)
was invisible, and idle runs displayed "active" forever.

- New opt-in `AGENT_RUN_FALLBACK_KEYS=true`: requests from a known API key with no
  session signal are folded into a rolling per-(key, agent) run for
  `AGENT_RUN_FALLBACK_WINDOW_MIN` minutes (default 60). Anonymous traffic is still not
  grouped (no noise). Documented in `docs/OBSERVABILITY.md` with header/body examples.
- Run status is now derived when the list/detail/summary is read: an `active` run whose
  last step is older than the 5-minute idle window reports `completed` instead of
  looking stuck in the UI.

## [0.22.0] - 2026-11-30

### 📦 Request size limits: JSON `413` and opt-in context recovery

Coding agents send very large prompts, and they used to fail with `502 … 413 <html>` — nginx's `client_max_body_size` still had its 1 MiB default, so the request was refused with an HTML page before the gateway ever saw the body, and clients blindly retried it.

- `nginx.conf` now sets `client_max_body_size 20m`. The limits are coupled and documented: `nginx client_max_body_size >= MAX_REQUEST_HARD_BYTES >= MAX_REQUEST_BYTES`.
- New `RequestBodyLimitMiddleware` guards inference paths only (`/v1/*`, `/direct/*`, Anthropic routes), decides from `Content-Length` so it never buffers, and answers with a rich JSON error (`type: request_too_large`, `limit_bytes`, `actual_bytes`, `recovery_enabled`, `recovery_model`) plus security headers. Chunked bodies are bounded by an aggregate cap instead of being read without limit.
- New `MAX_REQUEST_BYTES` (8 MiB) and `MAX_REQUEST_HARD_BYTES` (32 MiB).
- **Context recovery** (`CONTEXT_RECOVERY_ENABLED=false` by default): when the backend itself reports the prompt is too large (`400/413/422`), the gateway splits the conversation into byte-budgeted pieces, has a helper model digest the older ones, and retries with the verbatim live question attached. Lossy map-reduce by design, capped at `CONTEXT_RECOVERY_MAX_CHUNKS`; `CONTEXT_RECOVERY_MODEL` may point at any cheap fast model. Responses report what happened in `X-Gateway-Context-*` headers, and compressed requests are never written to the prompt cache.
- New [`docs/REQUEST_SIZE_LIMITS.md`](docs/REQUEST_SIZE_LIMITS.md) covers the nginx↔gateway coupling, the full config table, helper-model guidance and verification commands; `README.md` and `USER_GUIDE.md` §10 link to it.
- `services/body_budget.py`, `services/context_recovery.py` and `services/context_recovery_dispatch.py` ship with focused unit tests plus end-to-end tests that run the recovery map-reduce over a real loopback socket against a stub engine, so every digest call and the compressed retry are proven on the wire.

### 🖥 GPU agent: engine attribution and a faster live path

- The agent now detects which inference engine owns each process (`agent/llm_gpu_agent/engines.py`): vLLM, Ollama, llama.cpp/llama-server, Ray Serve / Ray vLLM, TGI, TensorRT-LLM and SGLang are recognised from the command line, and each model's memory and utilisation is attributed to the engine actually serving it instead of to "unknown".
- The gateway persists and displays the result: an **Engine** column on the Observability GPUs tab, and per-metric tooltips explain why a field is empty. KV-cache, TTFT and ITL now show data when the engine exposes it and state the reason (engine does not publish it, endpoint unreachable, …) instead of rendering a blank cell — `metric_notes` travels with the sample.
- Split-cadence polling: GPU hosts are polled every `OBS_GPU_POLL_INTERVAL` (2 s, clamped to `OBS_POLL_INTERVAL`) while model servers keep the slower interval, so the dashboard is visibly fresher without extra load. The agent answers `/v1/gpu` from cache in milliseconds.

### 🧹 Docs: one home per fact

- `TELEMETRY_GUIDE.md` no longer duplicates the `OBS_*` variable table and the multi-tenant matrix from `docs/OBSERVABILITY.md` (the copies had already drifted — they were missing `OBS_GPU_POLL_INTERVAL`); `docs/OBSERVABILITY.md` links back for the platform-by-platform detail instead of restating it.
- README's telemetry and troubleshooting blocks point at the detail docs rather than repeating them; the duplicated "empty admin tables" and "upstream 500/502" prose now exists once, in `USER_GUIDE.md` §10.
- Removed `CLAUDE.md` (agent scratch instructions, not user-facing documentation).

### 🔥 Phoenix color scheme

- Every design token now resolves to the Phoenix palette: a warm parchment canvas (`#FCFAF8`) with white panels and warm-charcoal ink in light mode, and a low-lightness warm charcoal (`#0D0B0A`) world in dark mode. Brand accent is amber (`#D97706` light / `#F59E0B` dark) with an ember-red secondary (`#DC2626` / `#EF4444`); `--phoenix-gradient` carries the amber→ember ramp.
- Status colours are semantic, not decorative: `ok`, `warn` and `down` tokens replace the ad-hoc emerald / amber / rose classes, each with an `*-ink` counterpart so text on a solid status colour keeps its contrast in both themes.
- Roughly 470 hard-coded Tailwind hue classes across 21 templates and 12 scripts were migrated to the semantic tokens (`text-ink-muted` instead of `text-slate-500 dark:text-slate-300`, and so on), which also removed almost every remaining per-element `dark:` pair.
- Charts, sparklines and canvas drawings draw from a warm ramp (`#D97706`, `#E8590C`, `#DC2626`, `#EAB308`, …) instead of the old blue/purple/pink set; categorical palettes that encode identity (embedding scatter points) stay multi-hue on purpose.
- Selection, caret and scrollbar colours now follow the accent, `meta[name=theme-color]` tracks the in-app theme switch, and markdown code blocks use a warm-dark chrome that matches the palette rather than GitHub's blue-black.

### 🧹 Dashboard badges and Alert Center toolbar

- Removed the always-on "Cluster Online" and uptime pills from the Operations Dashboard header; the timeframe control and "Updated …" timestamp remain. The "LIVE" indicator on the Connected Clients card is unchanged.
- Alert Center: Firing / Resolved 24h / Enabled rules are now compact chips on the toolbar row (left of Severity and Refresh) instead of three large cards; Refresh and Severity sit on the right and share one row with the stats.
- Live Traces and Agent Intelligence Refresh buttons dropped their remaining 44px minimum so they match the inputs beside them.

### 🎨 Action columns and table tooltips

- Pricing table actions now use the same edit / trash icon buttons as servers, users, projects, aliases and bots; tooltips (`title`) and screen-reader labels name the action and the model.
- GPU host and node lists in Observability use the same icon buttons instead of "Edit" / "Delete" text.
- Cells that can truncate (per-models Server/Model, GPU name, container name/id, spend model and owner) now show their full text in a native tooltip.
- Clear buttons on the Models, Groups and Live Traces toolbars match the height of the inputs beside them.

### 🐛 Pricing page CSRF fix

- Catalog sync, price upsert and price delete now send the `X-CSRF-Token` header (via `fetchWithCsrf`); previously every click returned 403 "Failed to sync catalog." for cookie-authenticated admins.
- Sync failures now surface the server's error detail instead of a generic message.

### 🎛 Observability & settings polish

- Toolbar controls (timeframe switch, Clear, Refresh) dropped from a 44px minimum to 36px, matching the height of the inputs beside them.
- The per-models table now pins Server and Model columns while the metric columns scroll horizontally; columns have fixed widths so the pinned cells align.
- Feature Laboratory toggles render three per row on wide screens (one on mobile, two on tablet).

### 🐛 Dashboard edge table

- Edge Connectivity rows now show the origin IP: `dashboard.js` filled only the "Last Activity" cell, leaving the "Origin IP" cell permanently blank. The empty-state message also targets a dedicated element instead of the cell's last child (the loading spinner).

### 🧪 Test and async correctness

- Fixed key rotation to await SQLAlchemy's async refresh calls.
- Removed legacy pytest event-loop fixtures, fixed mock AsyncSession result types, and resolved duplicate proxy operation IDs and test-only deprecation/security warnings.
- The development Compose service now starts Uvicorn explicitly while retaining the CI image's test tooling.

### 🖥 GPU agent in Compose

- Development and production Compose files include an optional `llm-gpu-agent` service (build context `./agent`, NVIDIA GPU reservations, `pid: host`) gated behind `--profile gpu`, mirroring the standalone `agent/docker-compose.yml`.

### 🧰 Redis

- Updated development, production, and deployment Compose files to the pinned `redis:8.12.0-alpine` image.
- Production gateway services explicitly build the Dockerfile's `runtime` target so Compose starts Uvicorn rather than the CI test command.
- Documented the safe dev-to-production Compose switch: remove the old containers and network without deleting named database volumes.

## [0.21.0] - 2026-11-28

### 📊 Operations dashboard

Refreshing the dashboard no longer blanks and re-loads everything. The page now paints immediately from a **versioned stale-while-revalidate cache in localStorage** and refreshes quietly in the background.

- **New `static/js/dash-cache.js`** (no dependencies): localStorage SWR cache keyed by URL with an index + byte-budget LRU eviction, per-user tagging (cache cleared on logout/401), ETag `If-None-Match` revalidation (server `304`s bump freshness without re-downloading), single-flight request de-duplication, cross-tab invalidation over `BroadcastChannel`, one visibility/offline-aware scheduler with full-jitter backoff for every poller, prefs store (`llmgw:prefs:v1`, kept separate from the data namespace), count-up number animation (first paint stays instant; respects `prefers-reduced-motion` and the per-user animations toggle), and delayed skeletons (~250 ms — fast loads never flash them).
- **Customise menu in the header**: show/hide and reorder every dashboard widget, Comfortable/Compact density, and chart/animation toggle — all persisted per browser and resettable. A segmented **time-range control (1h / 24h / 7d / 30d)** now scopes the summary and telemetry timeline, and a **Live cadence select (Off / 30s / 1m / 5m)** is the pause control required by WCAG 2.2.2 for auto-updating content.
- **Three new above-the-fold KPIs from a new backend `headline` block**: requests in the selected range (with % delta vs the previous equal window), error rate (with error/request counts, red at ≥5%), and p90 time-to-first-token (with ~p50/avg footnote). A gateway uptime chip and an "Updated HH:MM:SS / Showing saved data · updates failing" freshness label sit in the header.
- **Backend (`routers/dashboard.py`)**: `?range=` on `/admin/dashboard/summary` and `/traffic-24h`, bucketing that scales 1m/1h/1d instead of emitting hundreds of buckets for long ranges, TTFT p50/p90 roll-ups, and `ETag` + `Cache-Control: private, max-age=10, stale-while-revalidate=45` with real 304 responses. New `/admin/metrics/live` serves the SSE payload without backend probes for poll-mode clients.
- **Robustness & a11y**: the edge-IP table updates rows keyed by IP instead of re-rendering via `innerHTML` (no XSS surface, no focus/scroll loss), charts update with `update('none')` on background ticks (never destroyed/recreated), theme switches rebuild chart colours from tokens, exactly one `aria-live` region announces load completion (per-tile regions were removed), live SSE/poll traffic pauses with tab visibility *and* the user's pause preference, and the SSE fallback to polling now recovers automatically.
- Tests: `tests/test_dashboard_summary.py` covers the headline block, uptime, range bucketing and traffic shape (87 dashboard/offline-asset tests pass; full suite 925 passed).
- **Observability space cleanup**: the two full-width "Live / Average Tokens per sec (all models)" stat cards were removed and merged into compact inline chips (**Live … tok/s**, **Avg … tok/s**) that now sit beside the Timeframe selector row on the Models tab — one row of vertical space reclaimed, tooltips retained for context.
- **Observability GPU tab layout & popups**: each GPU host card is now two side-by-side boxes (GPU table | combined per-process table) with capped height, independent scrolling and sticky headers — the old stack of per-GPU `<details>` sections is gone. The "GPU hosts" form and the "Link a model server to GPUs" form moved out of the page into **Add server / Add link popup dialogs** built on the shared `AdminModal` (focus trap, Escape, click-outside close, scroll lock); Edit still opens the same popup prefilled.
- **Integrations cards responsive**: the tool-card grid now shows 3 cards per row by default (2 on tablet, 1 on mobile), and the card you open (Configure / How to connect) spans the full row so its form and instructions are never squeezed into a single column.

### 🪪 Licencia diagnostics

"Upgrade Failed — Could not validate the new license key" previously blamed the licensing server even when the gateway never contacted it. Investigation of a failed upgrade showed the real cause was a missing `LICENCIA_API_KEY` on the gateway (the provider was up and answering — not a `licencia.deziss.com` outage).

- `LicenseState.last_error` records **why** a validation/upgrade failed (missing API key → "the server was NOT contacted"; HTTP 4xx → key/credential rejected; HTTP 5xx / unreachable → server/network problem) and the `/admin/license/upgrade` 400 now leads with that specific reason. Gateway logs warn, not just info, when licensing is unconfigured.
- The "Hardware fingerprint for activation" shown in the Upgrade dialog was the literal string `localhost` in Community mode — operators could activate the wrong seat with it. It is now the real SHA-256 fingerprint (`hostname:MAC`) whenever no license is active.
- Default `LICENCIA_URL` for an unset env var changed from the LAN dev box `http://172.20.0.11:3000` to the production `https://licencia.deziss.com`; `.env.example` documents all four `LICENCIA_*` variables. (Changes take effect on next container restart.)
- Tests: 3 new regression tests in `tests/test_licencia_client.py` (fail-fast without API key proves no HTTP call is made; real fingerprint in Community mode; rejection reason recorded) — 37 licensing/settings tests pass.

### 🐳 Smaller deployment image

The published image is now built by a multi-stage, [uv](https://docs.astral.sh/uv/)-based `Dockerfile` (`uv` -> `base` -> `builder` -> `test-builder` -> `runtime` -> `ci`) and is **312 MB** instead of 500 MB, with a full `--no-cache` cold build at ~10 s versus 45.7 s previously.

- **`arize-phoenix-evals` moved to a new optional `[evals]` extra.** It was the only reason `pandas` (83 MB) and `numpy` (43 MB + 23 MB of vendored libs) were in production: nothing in `src/`, `tests/` or `sdk/` imports `pandas`, `numpy` or `arize_phoenix_evals`. If you ran LLM-as-judge evals from the gateway container, install `llm-secure-gateway[evals]` (or `uv pip install arize-phoenix-evals`) — the base install no longer pulls them.
- **`requirements.base.txt` / `requirements.test.txt` are committed uv locks** (`uv pip compile`, generated *inside* `python:3.14.7-slim` — see each file header). Production installs `--no-deps -r requirements.base.txt`, CI layers `requirements.test.txt` on top, so CI exercises the exact production dependency set plus pytest instead of a looser `[test]` resolution.
- **`pip`, `setuptools` and `wheel` are gone** from the image (uv installs straight into `/opt/venv`), as are `tests/` and `sdk/` — both live only in the `ci` stage. Bytecode is precompiled (`UV_COMPILE_BYTECODE=1`) for faster startup.
- **`grpcio` is deliberately retained** (19 MB): `phoenix/otel/otel.py` imports the OTLP *gRPC* exporter at module scope, so `--no-emit-package grpcio` breaks `import phoenix.otel` and therefore `llm_gateway.main`, even though the gateway exports over HTTP.
- **`.dockerignore` written from scratch** (it was 14 bytes). The build context no longer carries `.git`, `node_modules`, `.env*`, browser/agent state, `docs/`, `grafana/`, `otel/` or compose files — dropping it from ~26 MB to ~12 MB and, more importantly, keeping `.env` and `.git` out of any image layer.
- **The image `CMD` no longer bakes in `--loop uvloop`** — uvicorn is started plain so `UVICORN_LOOP`/`UVICORN_WORKERS` actually work (uvicorn's click CLI uses `auto_envvar_prefix=UVICORN`, so an explicit flag silently overrides them). uvloop is still the loop you get: `--loop auto` picks it whenever it is installed. See [UPGRADE.md](./UPGRADE.md).
- **Image `HEALTHCHECK` is stdlib-only** (`python -c "import urllib.request; ..."` on `/health`). It previously relied on `curl`, which does not exist in `python:3.14.7-slim`.

### 🛡️ Deployment health checks

- **`docker-compose.prod.yml`: the gateway healthcheck could never pass.** It tested `curl`, which isn't in the slim base image, so the containers stayed `starting` forever and nginx — which now waits on `condition: service_healthy` — never started. Both healthchecks are the stdlib probe now, with `start_period: 20s` and `stop_grace_period: 120s` so in-flight LLM streams drain on redeploy. Also added: `nginx:1.29-alpine` (was untagged `latest`), `depends_on` health gating, `image:` names for rolling deploys, pinned `redis:7.4-alpine` and `edoburu/pgbouncer:v1.26.1-p0`, a fixed multi-line `DATABASE_URL` scalar, and removal of `UVICORN_LOOP=asyncio` so uvloop is used.
- **`nginx.conf` rewritten for real passive HA:** `least_conn` with `max_fails=3 fail_timeout=15s` on both upstreams, `keepalive 64` / `keepalive_requests 1000` to the backends, `proxy_next_upstream error timeout http_502 http_503 http_504` so a dying gateway is skipped instead of surfaced, `proxy_request_buffering off` for streaming, and `worker_connections 2048` / `backlog=4096`.
- **`deploy/docker-compose.yml` (GHCR pull-and-run) and `docker-compose.yml` / `docker-compose.fresh-test.yml` / `docker-compose.test.yml`** got the same health gating, a `redis-cli ping` healthcheck plus `maxmemory 128mb allkeys-lru` on Redis, explicit `build.target:` per service (`fresh-test` now builds `runtime`, i.e. what users actually run), and `up -d --wait` documentation. The dev stack's `gateway` targets `ci` so pytest/`sdk/` remain available in-place.
- **`k8s-manifest.yaml`** gained `readinessProbe`/`livenessProbe` on `/health` (a Deployment with no probes routes traffic to pods whose migrations haven't finished), a pinned `ghcr.io/deziss/llm-secure-gateway` image instead of `:latest`, `envFrom` a Secret, non-root/dropped-capabilities `securityContext`, a soft pod anti-affinity, and `terminationGracePeriodSeconds: 130`.
- **CI** (`ci.yml`) builds the explicit `target: ci`, fails if the published `runtime` image exceeds ~346 MB, and validates every compose file (`config --quiet`, so secrets aren't logged), `nginx.conf -t`, and the k8s manifests.

### 📝 Docs

- `UPGRADE.md`: corrected the stale "Event loop is now uvloop (`--loop uvloop` in the image CMD)" note for the new `CMD`.


### 📦 Alert rule import and export

- **`GET /admin/alerts/rules/export`** streams a portable JSON document (`format: "deziss-alert-rules"`, `format_version: 1`) of all alert rules with a `Content-Disposition` filename (`deziss-alert-rules-<timestamp>.json`); `?custom_only=true` limits it to user-created rules. Derived fields (`custom`, `target_kind`) are excluded so documents stay portable.
- **`POST /admin/alerts/rules/import`** applies such a document: rules are matched by `id` then by name; built-in rules are updated in place (never re-keyed) when `update_existing` is true (default) and skipped when false; new rules always get freshly generated custom ids so a document can never overwrite a built-in id. Per-rule results (`created` / `updated` / `skipped` / `errors`) are reported and one bad entry never aborts the batch. Guards: foreign `format` values and too-new `format_version` are rejected with 422, per-entry validation via the same `_validate_rule_fields` used by the create endpoint, max 200 rules per import.
- **UI**: Export / Import buttons on the Alert rules toolbar (file picker → confirm → import, toast summary, rules table reload). Toolbar row re-aligned: the *via* channel select now shares the 44px `min-h-touch` control height with its buttons, a divider groups test-alert vs rule-management controls, and the description line gets proper top/bottom padding (it previously sat cramped under the row).

## [0.20.1] - 2026-11-26

### 🔌 WAF-safe upstream serialization (opaque 502 on HTML-looking payloads)

Requests whose JSON body contains HTML/XSS-looking markup (`<script>alert(1)</script>`, `<svg onload=...>`, `<img src=x onerror=...>`, and even entity-encoded `&lt;script&gt;`) were being RST by an intermediary WAF / API edge in front of some backends — before any HTTP response was produced. httpx surfaced this as an empty `ReadError('')` retried twice, tripping the circuit breaker for that backend and returning an opaque `502 Upstream provider error`.

- **`serialize_json_body()` now escapes `<`, `>` and `&` as `\u003c` / `\u003e` / `\u0026`** (on top of the existing `ensure_ascii=True`). This is fully lossless — every JSON parser decodes them back to the original characters, so the model receives byte-identical content — but the wire bytes no longer match XSS signatures. Verified live end-to-end against a production vLLM endpoint behind such a WAF: the exact adversarial payload now returns `200` in ~0.4 s instead of a retried 502, on both non-stream and streaming paths. Applied on all proxy planes (`/v1/chat/completions`, `/v1/messages`, both `/v2` planes, audio, bots relay).
- **Actionable terminal error**: when every URL/attempt still dies before headers, the bare `ReadError('')` is replaced by `UpstreamConnectionReset` (subclass of `httpx.ReadError`, so all existing handlers/tests keep working) carrying the upstream URL and the likely causes (edge/WAF rejection, stale keep-alive, upstream restart) — visible in logs, traces and the client 502 message instead of an empty string.

## [0.20.0] - 2026-11-26

### 🛡 Streaming output guardrails

- **POST_CALL guardrails on responses**: assistant text is now scanned on both proxy planes — non-stream JSON bodies are checked (and replaced with a `[GUARDRAIL_NOTICE]` body) and **live SSE streams are checked incrementally** (per-line carry buffer, Anthropic and OpenAI event shapes). `GUARDRAIL_OUTPUT_ENABLED` defaults to `ENABLE_GUARDRAILS`; `GUARDRAIL_OUTPUT_ACTION` is `block` (replacement stream/body, audit `guardrail_violation` where=`stream_output`/`messages_output`) or `warn` (audit + forward). When disabled the stream is byte-identical to pre-v0.20 output.
- `helpers`: `output_guardrail_kwargs()` / `check_response_guardrail()` / `redacted_openai_body()` / `redacted_anthropic_body()` in `proxy_helpers`; violations set span attribute `llm.guardrail_output_block`.

### 🔑 Key rotation automation

- **Rotation policy on keys**: `rotate_interval_days`, `rotation_grace_days`, `rotated_at`, `rotated_from`, `rotation_notified_at` (migration 018).
- **Background sweep** (`services/rotation_service.py`, 6 h loop): rotation-due keys notify owners via webhooks (`key_rotation_due`), reminded at most once per day per key.
- **`POST /admin/keys/{prefix}/rotate`**: mints a replacement that inherits owner, scopes, quotas and rotation policy; the old key survives a configurable grace window (zero-downtime overlap), is marked rotated (double-rotation rejected), and both validation caches are invalidated so the switch applies immediately. Raw replacement key shown once; `api_key_rotated` audit event + `key_rotated` webhook.

### 🧠 Semantic prompt validation

- **Exemplar-similarity gate** (new `promptexemplar` table, migration 019): each request's prompt is embedded with the same sparse n-gram embedding used by the semantic cache and scored against active good/bad exemplars (in-process 60 s cache, invalidated on CRUD). Modes `denylist` (flag near known-bad), `allowlist` (require near-approved), `both`; `PROMPT_VALIDATION_THRESHOLD` (default 0.60); action `flag` (audit `semantic_prompt_validation` + proceed) or `block` (400 before any upstream call). Fails open on any internal error — a broken exemplar store never takes the gateway down.
- **Admin CRUD**: `GET/POST /admin/prompt-exemplars`, `DELETE /admin/prompt-exemplars/{id}`, and `POST /admin/prompt-exemplars/validate` (dry-run scorer returning nearest-exemplar similarities) — enable the gate without sending live traffic.
- Wired into `POST /v1/chat/completions`, `POST /v1/messages` and both `/v2` planes.

### 🕵 PII masking, both directions

- **Response-side masking**: `GUARDRAIL_OUTPUT_PII_MASKING` masks assistant output (streamed deltas masked field-by-field with a carry window so PII split across chunks is caught; whole JSON bodies masked atomically). Masked text is what on-complete hooks, response caches and spans see — raw PII never enters the cache. Span attribute `llm.pii_response_masked`, audit `pii_response_masked`.
- **PII scanner upgrades**: overlap-safe redaction (contiguous/enclosed spans merged), categories (`financial`, `identity`, `contact`, `credentials`) with per-request filtering via `PII_MASK_CATEGORIES`, JSON-configurable patterns via SystemSetting `PII_PATTERNS` (hot-swappable, validated, falls back to built-ins), and a new incremental `PIIScrubber` (feed/flush) purpose-built for token streams.
- Request-side masking now honours DB-custom patterns (`get_pii_scanner_async`), previously built-ins only.

### ✅ Testing & docs

- 909 tests passing (was 879): scrubber carry-window/PII-split-across-chunks unit tests, SSE masking (terminal `[DONE]` ordering, whole-body JSON, disabled passthrough, callback audit), output-guardrail block/warn/untouched streams, rotate-key service semantics (unknown prefix, revoked, double-rotate), exemplar compare modes (denylist/allowlist/both), fail-open, settings-default paths.
- README guardrails/PII/prompt-validation/key-rotation reference tables; `.env.example` guardrail & validation block; API_REFERENCE governance endpoints; comparison doc rows flipped to shipped.

## [0.19.0] - 2026-11-26

### 🛡 Governance: per-tenant policies, retention, compliance evidence

- **Per-tenant policy profiles** (`policy_profiles` table, migration 017): tri-state owner-scoped overrides — `allowed_models`, `denied_models` (prefix wildcards + `*` deny-all, deny wins) and informational `daily_budget_usd` — merged into every policy decision (denial code `model_not_allowed_by_policy_profile`). TTL-cached, admin CRUD at `/admin/policy-profiles`.
- **Observability capture levels**: `OBSERVABILITY_CAPTURE_LEVEL=metadata|redacted|full` (default `metadata` — content capture is opt-in per OTel GenAI semconv), `OBSERVABILITY_MAX_CONTENT_CHARS` truncation cap after redaction (redact-then-truncate at span finish).
- **Retention tiers**: `RETENTION_DAYS_AUDIT|TRACES|SPEND_METRICS` (`0` = keep forever) with a background sweep plus manual `POST /admin/retention/run` (migration 016).
- **Compliance report**: `GET /admin/audit/compliance-report?days=N` — denials by code, budget/governance events and spend per owner, for audit evidence export.
- **Structured denial codes**: governance rejections return `{"error": {"code", "message", "param"}}` (e.g. `model_not_allowed_by_policy_profile`, `budget_exceeded`) instead of prose.
- **Budget soft warnings**: at ≥80% of `monthly_budget_usd` responses carry `X-Budget-Status` and a one-time `budget_warning` audit event; the block itself stays `429 budget_exceeded`.

### 🔐 Security

- **`X-Spiffe-ID` fails closed**: the header is ignored unless `SPIFFE_TRUSTED_HEADER=true` and `SPIFFE_SIDECAR_TOKEN` matches (`X-Spiffe-Token`), i.e. only behind a trusted mesh sidecar; workload identities are additionally checked against a per-backend allowlist.
- **Role-escalation closed**: `UserManager.create` forces `Role.VIEWER`; `UserCreate.role` can no longer mint admins. New regression tests (`tests/test_auth_role_escalation.py`).
- **Backend API keys encrypted at rest**: `llmbackend.api_key` stored Fernet-encrypted (`enc:v1:`) under `GATEWAY_SECRET_KEY` (fallback chain `ENCRYPTION_KEY` → `SECRET_KEY` → `AUTH_SECRET` → ephemeral), masked in admin responses, one-call upgrade endpoint `POST /admin/backends/encrypt-keys`.
- **Circuit breaker hardening**: 5xx responses trip circuits even with retries disabled; half-open admits a single probe with stale-probe auto-release; thresholds via `CIRCUIT_BREAKER_FAILURE_THRESHOLD` / `CIRCUIT_BREAKER_RECOVERY_TIMEOUT`; `get_failure_counts()` exposed for alerting.

### ⚡ Latency (pure gateway hot path)

- **Pure-ASGI middleware stack**: all seven middlewares rewritten off `BaseHTTPMiddleware` — no per-request task-group/body buffering; streaming responses forward frames untouched. `BackpressureMiddleware` now holds its slot until a streamed body completes. +8 middleware tests.
- **uvloop** in the container CMD (`uvicorn --loop uvloop`).
- **Non-blocking Redis**: `RedisRateLimiter` and the prompt cache move to `redis.asyncio`; `apply_rate_limit`/`release_rate_limit_concurrency` are async end-to-end through both proxy planes (BackgroundTask callbacks await).
- Measured (pooled keep-alive, governance plane on): `/health` p50 3.4 / p95 5.1 ms; authenticated `/v1/models` p50 8.3 / p95 ~10 ms — down from p95 25.5 / 13.7 ms.

### 🧰 Misc

- `/api/version` now reports the real gateway version instead of a hard-coded `0.13.0`.
- New `docs/GATEWAY_COMPARISON.md`: DEZISS vs Respan, Bifrost, LiteLLM, Agent Router, Vercel, Cloudflare, OpenRouter, Portkey, TrueFoundry, Kong — pricing, speed, and a feature scorecard.
- Docs refresh: README governance/perf configuration tables, ARCHITECTURE middleware chain + 22-table data model, OBSERVABILITY capture/retention, API_REFERENCE governance endpoints, UPGRADE v0.19.0 notes. 15 new env vars documented in `.env.example`.

### ✅ Testing

- 879 tests passing (was 788): pure-ASGI streaming/state, role-escalation, policy-profile tenancy, retention sweeps, key crypto round-trips, breaker half-open/5xx behaviour, async-redis fail-open + slot release.

## [0.18.0] - 2026-11-26

### 🔧 Customizable Alert Rules

- **Target filters**: every rule takes glob patterns (`wardha*`, `vllm-42:llama3`, `*/gpu[0-3]`; a plain term like `wardha` also matches `wardha/gpu0` and `wardha:llama3`), so one metric rule can be scoped to a single host, server, or model. Changing a filter auto-resolves incidents whose target no longer matches.
- **Create/delete rules from the UI or API**: `POST /admin/alerts/rules` creates rules over any catalog metric; `DELETE` removes custom rules and closes their open incidents; built-in rules are edit/toggle-only (405 on delete). `GET /admin/alerts/metrics` returns the metric catalog for form dropdowns.
- **Rule testing**: `POST /admin/alerts/rules/{id}/test` dry-runs a rule against live telemetry (which targets currently violate + the live target list) and can send a real `[TEST]` notification without creating incidents; `POST /admin/alerts/test-alert` pings webhook/email/URL channels.
- **Per-rule webhook URLs**: channel lists now accept `https://…` endpoints (Slack/Discord/Teams incoming webhooks), delivered HMAC-signed like the global webhook.
- **Richer editing**: PATCH now covers name, comparator, target filter, description, cooldown and channels, with validating 422s that list the valid options.
- Alert Center UI: New-rule form with metric dropdown, per-row Edit / Test / Delete, target-filter and description columns, and a channel-aware "Send test alert".
- Migration `015_alert_rule_customise`: `alert_rules.target_filter` + `description`.

### 🚀 Release Automation

- **GitHub Releases are now automated for every tag**: `.github/workflows/release.yml` creates/refreshes the release via `scripts/release_notes.py`, which generates the release **title** and a highlighted **"What's inside"** summary from the CHANGELOG section (tag message wins for the title when present), followed by the full section and pull instructions. A tag pushed without a matching CHANGELOG section fails the workflow with a clear error.
- `scripts/release_notes.py` doubles as a local preview CLI: `python3 scripts/release_notes.py --latest --print`.

### 🐛 Fixes

- `sdk/` is now `COPY`'d into the gateway image (compose bind-mounted it, so only image builds/CI missed it, breaking `tests/test_deziss_sdk.py` collection).

### ✅ Testing

- 788 tests passing: alert customization (filters, engine scoping, filtered auto-resolve, id helpers), release-notes generator, SDK contract.

## [0.17.0] - 2026-11-25

### 🤖 Agent Intelligence (Phase 3)

- **Agent Run Correlation (`observability/agents.py`)**: gateway requests are stitched into *runs* — one agent workflow, many LLM calls — derived from `x-deziss-run-id`, `x-deziss-agent`, `x-deziss-parent-agent`, `x-deziss-session-id` headers, or from body session signals (`user`, `metadata.session_id`/`user_id`), which yield a deterministic `ses-…` pseudo-run with no client changes. Unattributed requests are intentionally not grouped (no noise).
- **Steps & Handoffs**: every dispatched request records an LLM step (kind, agent, model, server, status, duration, TTFT, tokens, error) via `RequestTracker.finish()` — fire-and-forget, so it can never break the request path. Agent identity changes mid-run are recorded as handoff edges; a run with ≥50% errors is marked failed, an idle run completed.
- **Storage & Flushing**: new `agent_runs` / `agent_steps` tables (migration 014). Steps batch in a bounded in-memory queue and are flushed by the observability poller tick, so the request path never blocks on the database.
- **Admin APIs**: `GET /admin/observability/agent-runs`, `GET /admin/observability/agent-runs/{run_id}` (run + step waterfall), `GET /admin/observability/agents/summary`.
- **Agent Intelligence tab** in Observability: runs table, expandable per-step waterfalls, per-agent summary cards.
- **`deziss-sdk` (`sdk/python`)**: zero-dependency Python SDK — `agent_run()` context manager, `run.handoff()`, `run.child()`, mapping duck-typing for OpenAI `extra_headers`, and `DEZISS_RUN_ID`/`DEZISS_SESSION_ID` env propagation across processes.

### 🖥 Infrastructure & GPU Intelligence (Phase 2)

- **Alert & Incident Engine (`alerts/`)**: declarative rules (metric, comparator, threshold, window, severity, cooldown, target kind) evaluated against live telemetry each poll tick; firing requires a sustained breach, recovery uses hysteresis; incidents dedupe per (rule, target) episode with notification cooldowns. Alert acknowledgement + incident history, and notification delivery over webhooks (HMAC-signed) and email. 10 default rules seeded (`backend_down`, KV-cache saturation, inference queue, GPU memory/temperature, TTFT degradation, gateway error rate, throughput collapse, …). New **Alert Center** UI tab; admin API `GET/PATCH /admin/alerts/rules`, `GET /admin/alerts/incidents`, `POST /admin/alerts/incidents/{id}/ack`.
- **Event-style alerting**: window-0 `>=` rules (e.g. GPU XID errors) fire on the instant sample and resolve when the value drops.
- **GPU extended telemetry**: DCGM parsers now collect XID errors, cumulative double-bit ECC errors, SM/memory clocks and power limits (clock/ECC fields also from the nvidia-smi exporter); XID present-and-non-zero maps to `xid_error=1`. Fields flow into the observability payload automatically. Rules `gpu_temp_high` and `gpu_xid_error` ship enabled, plus new `gpu_ecc_dbe_error`.
- **Host & container telemetry (`collect/hosts.py`)**: scrape Node Exporter / cAdvisor endpoints registered as node hosts (CRUD at `/admin/observability/node-hosts`); CPU per-core/load, RAM/swap, disk I/O & capacity, network throughput, TCP retransmits, container CPU/memory limits, restarts and OOM kills surface in the payload and feed alerts. New **Infrastructure** tab.

### 🧭 Routing & Observability

- **Cost-aware routing (`ROUTING_STRATEGY=cost_aware`)**: ranks candidate backends by the estimated dollar cost of the request from `model_pricing` (per model/provider with `*` wildcard; 30 s TTL cache, 250 ms hard DB cap so routing never stalls), with latency/queue tiebreakers, poller health penalties, and local engines (vLLM/Ollama/…) counted as marginal-cost free. Falls back to capacity scoring when nothing is priced.
- **GPU/infrastructure-aware routing (`ROUTING_STRATEGY=gpu_aware`)**: scores backends on KV-cache pressure, queue depth, free-VRAM headroom, GPU util/temperature, gateway-measured latency and health — with a human-readable rationale in the routing log line. Missing signals degrade to neutral instead of breaking selection.
- **Live throughput**: avg & live tokens/sec per model during streaming (counting vLLM `delta.reasoning` so reasoning models update), plus SSE delta (chunk) events-per-second per model.

### 🐛 Fixes

- Equal-jitter retry backoff and a keepalive race that surfaced as `httpx.ReadError` on pooled connections.
- Available-models popup on click in the models list, and a license plan upgrade flow in the license card.
- Timezone handling standardized to explicit UTC serialization with local rendering across the admin UI.

### ✅ Testing

- 775 tests passing (was ~720 at v0.16.2): new suites for alert rules/engine/incidents/notifications, GPU extended telemetry parsing, event-style alerts, cost-aware routing, GPU-aware routing, node telemetry, agent recorder correlation, and the SDK header contract.

## [0.16.2] - 2026-11-19

### 🌐 Unified Local Timezone Rendering & UTC Standardization

- **Global Client-Side Timezone Utilities (`globals.js`)**:
  - Implemented `window.parseIsoDate()`, `window.formatTime()`, `window.formatDate()`, `window.formatDateTime()`, and `window.formatRelTime()` across the admin application.
  - Resolved UTC vs local timezone display discrepancy where Live Traces previously sliced raw UTC strings (`t.timestamp.split("T")[1].substring(0, 8)`), showing UTC instead of the operator's local time (e.g. IST / UTC+05:30).
  - Protected against ECMAScript local date parsing hazards by automatically normalizing naive ISO strings without timezone offsets to UTC (`+ "Z"`), and parsing calendar date-only strings without cross-day timezone shifts.

- **Unified UI Component Localization**:
  - **Live Traces Table**: Formatted timestamp column to 24-hour local time (`HH:mm:ss`) with localized full date/time tooltips on hover.
  - **Trace Waterfall Drawer**: Displayed localized timestamps in drawer headers and error diagnostic summaries.
  - **Dashboard & Charts**: Localized 24-hour traffic and spend chart X-axis labels and last updated badges.
  - **Users, Audit, Owners & Settings**: Localized `Joined`, `Last Login`, audit events, API key dates, invite tokens, and lease expirations.

- **Explicit Backend UTC Serialization**:
  - Enforced explicit UTC serialization with `Z` or `+00:00` across `users.py` and `observability/api.py`.

### 📚 Documentation, Troubleshooting & Diagnostics

- **Comprehensive Upstream `httpx.ReadError` & Connection Reset Troubleshooting**:
  - Added dedicated troubleshooting guides across `USER_GUIDE.md`, `docs/VLLM_API_SUPPORT.md`, `docs/VLLM_INTEGRATION_ANALYSIS.md`, and `docs/OBSERVABILITY.md`.
  - Documented root causes for sub-50ms upstream socket termination: raw multi-byte UTF-8 typographic characters in coding agent prompts (VS Code Copilot SDK, Cline, Roo Code), replayed assistant thinking history crashing Jinja templates, and hop-by-hop header poisoning.
  - Clarified mitigation steps: pure ASCII JSON encoding (`\uXXXX` escaping), thinking field sanitization, and connection header normalization.

- **Admin UI Table Rendering & Cache Busting Troubleshooting**:
  - Documented browser cache invalidation procedures for empty data tables on Model Servers (`/admin/view/servers`) and Projects (`/admin/view/projects`).
  - Added verification steps for dynamic `?v={{ asset_v }}` asset tokens and browser hard refresh shortcuts (`Ctrl+Shift+R` / `Cmd+Shift+R`).

- **Observability Live Traces & Waterfall Diagnostics**:
  - Added diagnostic matrix in `TELEMETRY_GUIDE.md` and `docs/OBSERVABILITY.md` for interpreting `500 Upstream Err` vs `502 Bad Gateway` vs `429 Rate Limit` in Live Traces and Arize Phoenix traces.

## [0.16.1] - 2026-11-19

### 🐛 Upstream vLLM/Local Backend Stability & Coding Agent Reliability

- **ASCII-Safe JSON Serialization (`ensure_ascii=True`)**:
  - Implemented `serialize_json_body()` to force pure ASCII JSON encoding (`\uXXXX` escaping) across all upstream proxy dispatch paths (`try_backend_with_fallback`, Anthropic translation, and TTS endpoints).
  - Resolved critical `httpx.ReadError` / `Connection reset by peer` (Errno 104) where upstream vLLM and local C++ tokenizers/parsers abruptly terminated TCP sockets when processing large payloads containing raw multi-byte UTF-8 typographical characters (em-dashes `—`, en-dashes `–`, curved quotes `“` `”`, arrows `→`, and math symbols `≤`, `≥`) common in agent tool definitions and system prompts.
  - Enforced explicit `Content-Length` and `Content-Type: application/json` headers on serialized request bodies.

- **Agent Conversation History Sanitization**:
  - Automatically stripped non-standard thinking/reasoning history fields (`reasoning`, `reasoning_content`, `cot_id`, `cot_summary`) replayed by multi-turn coding agents (VS Code Copilot SDK, Cline, Roo Code) before dispatching to vLLM, Ollama, and llama.cpp backends.
  - Automatically deserialized stringified `tool_calls` into standard JSON lists and ensured valid `role` assignment across all conversation turns.
  - Fixed Jinja chat template rendering crashes and instant socket resets on vLLM backends.

- **RFC 7230/9110 Hop-by-Hop Header Stripping**:
  - Stripped all hop-by-hop headers (`connection`, `keep-alive`, `proxy-authenticate`, `proxy-authorization`, `te`, `trailers`, `transfer-encoding`, `upgrade`) from forwarded backend requests, preventing client `Connection: close` headers from poisoning persistent HTTPX connection pools.

- **Circuit Breaker & Fallback Exception Safety**:
  - Guaranteed valid `BaseException` instantiation in `try_backend_with_fallback` and fallback re-raise paths, resolving `TypeError: exceptions must derive from BaseException`.
  - Added half-open probe fallback to prevent deadlocks when all target URLs are in open circuit breaker states.

- **Admin UI Table Rendering & Asset Cache Invalidation**:
  - Restored data table rendering on `/admin/view/servers` and `/admin/view/projects` by adding comprehensive compatibility shims for `$.fn.dataTable`, `$.fn.DataTable`, `rows().invalidate()`, `.draw()`, and `.api()`.
  - Enforced dynamic per-render asset cache busting `?v={{ asset_v }}` to prevent stale browser disk caching.
  - Capped OpenTelemetry flattened attributes to prevent span buffer overflow drops.

## [0.16.0] - 2026-11-19

### 🚀 Enterprise UI Revamp & Licencia Licensing

- **Modernized Enterprise UI/UX**:
  - Full aesthetic and architectural overhaul of the Gateway admin interface using unslop design tokens, semantic borders, and cohesive dark-theme typography.
  - Zero-dependency client-side table system (`gateway-table.js`) supporting instant fuzzy search, multi-column sorting, and responsive pagination across Backends, Users, and Owners.
  - Redesigned authentication and recovery workflows (login, registration, forgot/reset password) with accessible form styling and responsive layouts.
  - Live Traces Waterfall Explorer on the Observability page featuring real-time span execution timelines, status inspection, and token cost avoidance visualization.

- **Licencia Enterprise Licensing Integration**:
  - Offline-first cryptographic lease caching (`LicenciaClient`) with persistent filesystem backup (`/tmp/gateway_license_lease.json`).
  - Multi-factor hardware fingerprinting (`generate_hardware_id`) using CPU model, motherboard UUID, machine-id, and MAC addresses with automated local subnet / loopback bypass.
  - Periodic background check-in loop (configurable interval, default 6 hours) with graceful degradation to cached offline leases.
  - Dynamic tier entitlement enforcement (`Community`, `Team`, `Enterprise`) for registered backend limits, API key quotas, and rate limiting ceilings.
  - Administrative License Portal under Settings for one-click key activation, status verification, lease renewal, and seat deactivation.

- **Dynamic Complexity-Based Routing**:
  - Multi-tier prompt complexity classification (`ComplexityTier.TIER_1_FAST`, `TIER_2_STANDARD`, `TIER_3_REASONING`) evaluating token lengths, syntax markers (code blocks, markdown, mathematical LaTeX), and cognitive indicators.
  - Transparent virtual model resolution for `auto`, `smart-route`, and `auto-router` requests to optimal downstream model backends.
  - Automated request payload rewriting ensuring upstream providers receive valid physical model identifiers.

- **Multi-Provider Fallback Cascade Ranking**:
  - Prioritized fallback matrix ranking (`rank_fallback_targets`) dynamically sorting cross-provider targets based on availability and configured tier weights.

- **OpenTelemetry GenAI Semantic Conventions (v1.30+)**:
  - Standardized tracing attributes strictly conforming to OTel GenAI SemConv v1.30+ (`gen_ai.system`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`).
  - Standardized error taxonomy mapping upstream HTTP errors to OpenTelemetry exception events and canonical error classifications.
  - In-memory trace ring buffer (`TraceRingBuffer`) capturing full request dispatch metadata with authenticated `/traces` REST endpoint.

- **Security & Caching Enhancements**:
  - Pre-call prompt injection shield enforcement via `evaluate_guardrail` in standard and v2 proxy pipelines.
  - Automatic injection of Anthropic prompt caching headers (`anthropic-beta: prompt-caching-2024-07-31`) for Claude backends.

## [0.15.1] - 2026-11-18

### 🐛 Fixed & Resilient Networking

- **Upstream Connection Keep-Alive & ReadError Resilience**:
  - Proactive keep-alive connection expiration (`keepalive_expiry=15.0s`) on persistent HTTPX client pools, preventing socket reuse races where upstream vLLM/Uvicorn servers close idle TCP connections.
  - Comprehensive transport exception handling in `try_backend_with_fallback`: catches `httpx.ReadError`, `httpx.RemoteProtocolError`, `httpx.WriteError`, `httpx.WriteTimeout`, `httpx.PoolTimeout`, and all `httpx.TransportError` subclasses.
  - Automatic client pool eviction (`_reset_client`): immediately purges and closes dead pooled connections upon transport failure, guaranteeing subsequent attempts and retries establish a clean TCP handshake.
  - Contextual diagnostic logging on `httpx.ReadError` capturing target URL, HTTP method, backend name, attempt count, and elapsed duration before header failure.
  - Automatic transient recovery: allows at least 2 attempts by default (and up to 3 with exponential backoff when `ENABLE_RETRY_BACKOFF=true`), preventing transient keepalive resets from surfacing as 502 Bad Gateway to clients.
  - Configurable upstream request timeout (`UPSTREAM_TIMEOUT`, default 120.0s) to support long reasoning / thinking token generation.

- **Arize Phoenix & OpenTelemetry Model Tracing**:
  - Suppressed internal FastAPI framework HTTP route spans (`GET /v1/models`, `GET /admin/dashboard`) from cluttering the default Arize Phoenix project.
  - Captured full prompt messages in OpenInference span `input.value` and `input.mime_type = "application/json"`, restoring visibility of user inputs in the Phoenix UI.
  - Standardized OpenInference span names to `chat {model}` for clean multi-model trace observability.

- **GPU & Observability UI Fixes**:
  - Prevented GPU host polling timeouts from blocking cluster metrics by maintaining cached GPU states with exponential backoff on unreachable hosts.
  - Removed redundant Deep-Dive Telemetry column from the Observability models table, consolidating telemetry views into row click actions.
  - Added "Remember me" extended session option on the admin login page.

## [0.15.0] - 2026-11-05

### ✨ New

- **Historical Telemetry Aggregation Engine (1s, 1m, 1h, 6h, 12h, 24h)**:
  - Multi-scale historical aggregation across 1s (Live), 1m, 1h, 6h, 12h, and 24h horizons.
  - In-memory `_MinuteBucket` ring buffering with background PostgreSQL UPSERT aggregation (`model_telemetry_rollup`, database migration 010).
  - Adaptive timeseries downsampling and automatic 30-day retention pruning.
  - New timeseries endpoint: `GET /admin/observability/history` with server and model query filtering.
- **Interactive Multi-Scale Observability UI & Deep-Dive Modal**:
  - Timeframe selector toolbar `[ 1s (Live) | 1m | 1h | 6h | 12h | 24h ]` on the Observability page with dynamic header metrics and multi-hour SVG trend sparklines.
  - Model Telemetry Deep-Dive Modal with 4 interactive diagnostic charts: Traffic Volume & RPS, Latency Distribution (TTFT & ITL), Token Breakdown (Prompt vs. Completion), and Hardware/Cache Telemetry.
- **24-Hour Traffic Activity & Observability Dashboard**:
  - Executive 24-hour dual-axis bar and line timeline chart (`GET /admin/dashboard/traffic-24h`) displaying hourly request volume, RPS, peak load, P50 TTFT, and token consumption.
  - Responsive, compact full-width layout with balanced spacing, edge connectivity health monitoring, and live client telemetry.
- **Model Token Pricing & Cost Governance**:
  - Custom per-token and per-1M input/output pricing management (`/admin/spend/pricing`).
  - Provider cost auto-detection for OpenAI, Anthropic, Gemini, Groq, and DeepSeek backends.
  - Live cost calculation and per-tenant monthly spend tracking.
- **Full Native Anthropic `/v1/messages` Instrumentation**:
  - First-class support for Claude Code CLI, Cursor, Continue.dev, and Anthropic SDKs.
  - Bidirectional message translation to OpenAI and vLLM backends with OpenInference attributes (`openinference.span.kind = "LLM"`), TTFT, and token usage accounting.
- **Arize Phoenix Per-Tenant Project Isolation**:
  - Decoupled root spans (`PhoenixTraceManager.start_root_span`) automatically routing traces to dedicated per-tenant projects (`gateway-<tenant>-<provider>`).
- **Queue-Aware & Least-Busy Dynamic Load Balancing**:
  - Real-time traffic balancing across model backend replicas based on active in-flight requests from `LiveStats`, capacity weights, and rolling latency.
- **Multi-Dimensional Rate Limiting**:
  - Added Concurrency Semaphores (`max_concurrency`) and Tokens-Per-Minute (`rate_limit_tpm`) sliding window rate limiting alongside Requests-Per-Minute (`rate_limit_rpm`) with atomic Redis synchronization and local fallback (database migration 008).
- **One-Click Client Setup Snippets in Admin UI**:
  - Interactive tabbed modal in Projects / API keys to instantly copy tested configurations for Claude Code CLI, Cursor, Continue.dev, Python SDK (OpenAI & Anthropic), and cURL (`/api/client-snippets`).
- **Automatic Admin Password Synchronization**:
  - Automatically updates the default admin password hash in the database on boot whenever `DEFAULT_ADMIN_PASSWORD` changes in `.env`.

### 🐛 Fixed

- **Live Metrics Race Condition**: Resolved Temporal Dead Zone reference error in `dashboard.js` when `loadMetrics()` executed before chart initialization.
- **Same-Origin Relative URL Transport**: Replaced absolute `BASE_URL` fetches in dashboard scripts with relative paths to prevent cross-origin cookie omission when accessing via alternative hostnames or reverse proxies.
- **Target URL Path Deduplication**: Fixed URL normalization in proxy router to prevent duplicate segments during endpoint forwarding.

### 📜 License

- Explicitly maintained and confirmed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** across manifests and documentation.

---

## [0.14.2] - 2026-10-30

### ✨ New

- **Integrations tab is a control panel.** Pick a tool (Arize Phoenix / Arize AX, Langfuse, LangSmith, OpenObserve, SigNoz, Grafana, Datadog, Honeycomb, New Relic, Elastic, generic OTLP), read how to connect it, enter its endpoint and key, press **Test** (sends one real span and shows the backend's HTTP answer), then turn it on or off. Changes apply immediately, with no restart; other replicas follow within about 15 seconds. Credentials are stored Fernet-encrypted in the new `obs_integration` table (migration 007) and are never returned by the API. A Prometheus card shows a ready-made scrape config.
- **Per-tenant Phoenix projects from the UI.** "Separate project per gateway project and provider" sends traces to `gateway-<project>-<provider>`, as the environment setup does.
- **Filters and sorting.** Models: text, server, status. Groups: text, GPU data, traffic, sort. Click any column header to sort the Models table, the Groups list and the GPU tables.
- **Groups: compact cards and a List view** (the choice is remembered per browser).

### ✨ Changed

- **No double export.** When a tool is set both in `OBS_EXPORTERS` and in the UI, the UI settings win while enabled: the environment copy pauses (shown as "env (paused: set in UI)") and resumes when the UI integration is turned off or removed.
- **Models and Groups list every configured model**, not only those with traffic through the gateway, with server-side RPS, tok/s and ITL. vLLM production-stack routers are read per engine, and per-model series are read from plain vLLM.
- **GPU data is per model:** VRAM is the model's own process memory over its GPUs' capacity. A server on the same machine as a GPU host is linked automatically, and a model with no GPU process says why instead of showing the whole host.
- The gateway version is now 0.14.2 (GPU agent too).

### 🐛 Fixed

- Buttons inside dialogs did nothing (Revoke key, Delete permission, Delete model): the dialog panels swallowed the click.
- Editing a project never saved (the form sent `PUT`, the API only accepts `PATCH`), and its "block dangerous endpoints" checkbox was dropped.
- Revoked API keys still showed as active.
- A fallback chain with a single target could not be saved.
- GPU agent: `python -m <module>` was read as a model name (shown as "uvicorn").
- GPU table columns are aligned.

---

## [0.14.1] - 2026-10-29

### ✨ New

- **Show/hide password** button (eye icon) on the login, register and reset-password pages. It is keyboard-accessible and announces its state to screen readers.

### 🐛 Fixed

- **`agent/docker-compose.yml` is pull-only.** A failed GHCR pull used to fall back to `build: .` and fail with "open Dockerfile: no such file" on hosts that only had the compose file.

### ⬆️ Dependencies

- alembic >= 1.20.0, pydantic-settings >= 2.15.0, uvicorn[standard] >= 0.53.0, pyjwt >= 2.14.0, asyncpg >= 0.31.0.
- `docker/build-push-action` v5 → v7.
- These supersede dependabot PRs #12–#17.

---

## [0.14.0] - 2026-10-29

### ✨ New

- **Observability page** at `/admin/observability` (admins and managers). Tabs:
  - **Models:** per server and model, RPS over 10 s and 60 s, waiting and generating, tok/s (decode and throughput), TTFT p50, server queue and KV cache, with a sparkline.
  - **Groups:** one card per model group, with VRAM, GPU utilisation, and totals for RPS, tok/s and queue.
  - **GPUs:** per host, with utilisation, VRAM, temperature, power and per-process memory. Admins can manage GPU hosts and link servers to GPUs here.
  - **Gateway:** process RSS, USS, threads, tasks and CPU; per-thread CPU time; in-flight bytes per model; tracemalloc top 20 (admin toggle); admins can edit model group overrides.
  - **Integrations:** each telemetry sink's signals, last success, last error and counts.
  - Live updates over SSE every 3 s, falling back to polling. Both pause when the tab is hidden.
- **Prometheus `/metrics`** on the gateway, with an optional bearer token (`OBS_METRICS_TOKEN`). It exports per-model traffic, tokens, TTFT and tok/s, plus server-side and GPU gauges.
- **GPU agent** for GPU hosts (`--pid=host` and GPU device access). It reports per-process VRAM and maps it to the model server that owns it. DCGM, nvidia_gpu_exporter and AMD exporters are also supported as sources.
- **Export presets** via `OBS_EXPORTERS`: Phoenix (self-hosted, Phoenix Cloud and Arize AX), Langfuse, LangSmith, OpenObserve, SigNoz, Grafana, Datadog, Honeycomb, New Relic, Elastic, and generic OTLP.
- **Multi-replica view:** with `REDIS_URL` set, the admin page merges live stats across replicas (scope `cluster`).
- **Grafana dashboard and alert rules** rewritten to use only the emitted metric names, with group totals joined through `llm_model_group_info`. Prometheus config scrapes the gateway and GPU agents.
- **Docs:** new `docs/OBSERVABILITY.md` (architecture, presets, agent install, metric reference, known gaps). Updated `TELEMETRY_GUIDE.md` and `README.md`.

### ✨ Changed

- `ENABLE_TELEMETRY=true` still works as before. Other tools are selected with `OBS_EXPORTERS`.
- The gateway version is now 0.14.0.
- Release images on GHCR: `ghcr.io/deziss/llm-secure-gateway` and the new `ghcr.io/deziss/llm-secure-gateway-gpu-agent` (both linux/amd64 + arm64). `deploy/` holds a pull-and-run compose file and `.env.example`.
- The GPU agent now listens on port 9835, so it no longer clashes with dcgm-exporter on 9400.

---

## [0.13.0] - 2026-10-03

### 🔐 Security

- **Fixed a privilege escalation.** `PATCH /admin/users/{id}` required only MANAGER but wrote `role`, `is_superuser` and `is_active` unchecked, so a manager could make themselves admin. Now:
  - only admins change roles or the superuser flag, or edit admin, superuser or manager accounts;
  - managers may set DEVELOPER/VIEWER and toggle active on those accounts;
  - nobody can change their own role or state.
- **Viewers are read-only** on projects and API keys. The API used to accept their writes even though the page was hidden from them.

### ✨ Changed

- **"Backends" are now "Model servers".**
  - The page is `/admin/view/servers`; `/admin/view/backends` redirects there.
  - The API is `/admin/servers/*`; `/admin/backends/*` is deprecated but still works.
  - Responses add `server_type` next to `backend_type`, and requests accept either.
  - The Python class is `ModelServer`; `LLMBackend` remains as an alias.
  - **Database:** migration `005_model_server` renames table `llmbackend` to `model_server`. It is idempotent and drops an empty duplicate left by `create_all`. See UPGRADE.md.
  - **API tester:** the routing modes "Standard / Direct" are now "By type / Pick server", with an explanation; "Provider" selectors read "Server type" across the playgrounds.
- **"Owners" are now "Projects" everywhere in the UI, with the type options *Personal* and *Team or service*.
  - `/admin/projects/*` is the canonical API. `/admin/owners/*` still works and is marked deprecated in OpenAPI.
  - `/admin/view/owners` redirects to `/admin/view/projects`.
  - The Projects list shows each project's linked user (or "Service"), and the Users list shows each user's project count.
  - The README gains a Key Concepts section.
- **Manager access aligned with the UI.**
  - Managers get dashboard live metrics, Spend, the Bots tab, and backend edit, delete, health and sync.
  - Pulling and deleting models on an Ollama host stays admin-only, and its button is hidden for managers.
  - Developers and viewers see a playground workspace on the dashboard instead of empty cards.

---

## [0.12.0] - 2026-10-03

### ✨ New

- **Dashboard summary cards.** Spend this month (with change against the same point last month), tokens today, a 14-day spend chart, top models, a "Needs attention" list (budgets at 80% or more and keys expiring within 7 days), response-cache hits and tokens saved, denied and failed audit events in the last 24h, and a backend health strip built from live circuit-breaker state. Served by one new endpoint, `GET /admin/dashboard/summary` (admin/manager), which does no network I/O, so an unreachable backend cannot slow it down.
- **Audit history page** (`/admin/view/audit`, admin/manager). Filters by event type, decision, text and time window. Backed by `GET /admin/audit` and `GET /admin/audit/event-types`.
- **API tester:** request history (last 20, one-click restore or re-run, never stores keys); a timing bar with time to first byte, time to first token, total time, tokens in and out, and tokens/s; Body (text or highlighted JSON), Headers (gateway headers first, with explanations), Stream (every event with its timestamp) and Code tabs; copy-as-code for cURL, Python and JavaScript; Ctrl+Enter to send. Streamed chat requests now ask for `include_usage`.
- **Embedding Playground rebuilt.** PCA, t-SNE and UMAP layouts in a Web Worker, with animated transitions and explained variance; nearest/threshold similarity lines with optional scores; a detail panel with the top 10 neighbours; a similarity matrix with ordering and CSV export; meaning search and vector math (`dog - car + truck`); k-means clustering; cosine, dot and euclidean metrics; `text | label` input and .txt/.csv/.tsv upload; batched requests (64 texts per call); an IndexedDB embedding cache and saved session; JSON import and export; a demo provider that needs no backend. It now uses your sign-in when no API key is given. umap-js 1.4.0 (Apache-2.0) is vendored.
- **Chat:** a "thinking" panel that streams reasoning and collapses smoothly 3 seconds after it starts; token, context and speed details per message plus conversation totals; Markdown rendering with code copy buttons and safe links, shared with the Model Arena.
- **Model Arena:** an owner API key field, a dropdown that lists every model, and Raw/Rendered toggles.
- **`ALLOW_INSECURE_HTTP` dev mode** (off by default). Lets you sign in over plain `http://<lan-ip>` by dropping the `Secure` flag on the session and CSRF cookies and suppressing HSTS. Logs a startup warning and shows a top-bar badge. Without it, the login page now explains why sign-in will not stick over plain HTTP.

### 🎨 Admin panel

- Settings is split into tabs (General, Access, Routing, Caching, Compliance, Scope policy, Bots), and the selected tab is kept in the URL hash. The scope-policy add-rule form moved above the table with a scope dropdown.
- Bots moved into a Settings tab. `/admin/view/bots` now redirects to `/admin/view/settings#bots`.
- The sidebar has a "System" group (Users, Audit history, Settings).
- The theme switch moved to the top bar as a three-way toggle.
- Tables pin their name and action columns when they overflow; DataTables' black borders are gone.
- Modals are more compact; the "Created" column was added to API keys.
- The API tester and Embedding Playground settings panels are narrow fixed-width columns.
- Page headings and font sizes are consistent across pages.

### 🐛 Fixes

- **Embeddings returned corrupt JSON** with "normalize thinking" on: the stream rewriter split every network chunk on newlines and re-added them, putting a newline inside the JSON body and overrunning the upstream `Content-Length`. Plain JSON bodies now pass through unchanged, and SSE is line-buffered and UTF-8-safe. Upstream `Content-Length`/`Content-Encoding` are no longer copied onto rewritten responses.
- **`GET /admin/metrics` returned 500 (`DetachedInstanceError`).** Cached backend rows stayed bound to an old session and expired after a rollback. They are now detached before caching.
- **Direct-mode chat returned 500** (`NameError`: `fallback_chain_id`, `cache_key`).
- **Owner API keys got 403 "endpoint not allowed"** because of a `/v1` prefix mismatch. Endpoint matching is now canonical and segment-aware.
- **Audit log writes failed** with timezone-aware timestamps.
- **Model sync** handled base URLs ending in `/v1` incorrectly, and reported success when it found no models.
- **Admins could not edit settings.** Manager-only guards threw on admin-only fields.
- **Popups were slow and the close button did nothing**, because of an icon re-render loop and a backdrop blur.
- Chat send errors, the image-attach hit area, theme switching that only worked sometimes, and the "Back to API Tester" breadcrumbs were also fixed.

### 🧪 Tests

436 tests (up from 329), including real-SQLite dashboard aggregates, dev-mode cookie flags, stream rewriting with split chunks, endpoint whitelisting and a pyflakes undefined-name check.

---

## [0.11.1] - 2026-10-03

### 🐛 Fixes from a code review of the v0.11.0 redesign

- **Focus escaped stacked dialogs.** With the "New API Key Issued" dialog or the confirm dialog open on top of another modal, Tab moved focus back to the modal underneath, so keyboard users could not reach "Acknowledged" and could activate hidden controls. Focus now stays in the top-most dialog.
- **Escape closed every modal at once.** `backends.js`, `owners.js` and `users.js` each had a page-level Escape listener that closed all of that page's modals, including the one beneath an open dialog. Removed; `admin-modal.js` now closes only the top-most dialog, through its own Close button so page cleanup still runs.
- **Rotating a phone released a modal's scroll lock.** Crossing the 768px breakpoint ran the drawer's close routine even if the drawer had never opened, removing the page scroll lock an open modal relied on. The drawer now only undoes its own lock, and keeps it while a modal is open.
- **The closed mobile drawer stayed in the Tab order.** It was only translated off-screen, so ~14 hidden links preceded the page content and were announced by screen readers. It is now `inert` while closed below 768px.
- **Theme controls drifted apart.** The top-bar button and the Settings toggle now keep each other in sync.
- **Icons were re-rendered twice per theme click.** Now at most once, and not at all when the icon is unchanged.

---

## [0.11.0] - 2026-10-01

### 🎨 Admin panel redesign: responsive, themeable, accessible

The admin panel had one breakpoint (`md`), a top nav that overflowed and clipped "Logout" at 1238px, no design tokens, and tables that were clipped on phones.

- **New shell.** A sidebar replaces the top nav: full labels at ≥1024px, an icon rail at 768–1023px, and a slide-over drawer below 768px with a hamburger, backdrop, focus trap and Escape-to-close. Role gating is unchanged (admin/manager 12 links, developer 6, viewer 5). The Playground dropdown, which fought itself between CSS `:hover` and a JS toggle and was unusable on touch, is now a plain group of links. Adds a skip link and a `<main>` landmark.
- **Theme control in the top bar** for every role. It used to live only on Settings, which is admin/manager-only. `localStorage` access is now guarded (it threw in private windows).
- **Design tokens.** Colours are CSS variables surfaced through `tailwind.config.js` (`bg-surface-raised`, `text-ink`, `border-hairline`, `bg-accent`, `text-ok`/`warn`/`down`), so one class is correct in both themes. Also: two radii (`rounded-control`, `rounded-panel`), two elevations, named type steps replacing `text-[10px]`, and a 44px touch-target utility. The chat and embedding playgrounds, previously effectively dark-only, now render correctly in light mode.
- **Tables become cards below 768px.** Done once in CSS plus `admin-table.js`, so all seven tables and the tables inside modals are covered without touching any column renderer. DataTables writes an inline `width` and a `content-box` rule that both beat equal-specificity selectors; the card CSS overrides them with `!important` and a higher-specificity rule.
- **Every modal is now accessible.** `admin-modal.js` observes the `hidden` class on all ten dialogs and adds focus trap, scroll lock, Escape, focus restore, `role="dialog"` and an `aria-labelledby` taken from the heading, with no changes to the pages' own open/close code.
- **Responsive fixes per page:** KPI grids no longer jump from 1 to 3/4 columns at `md`; the chat and embedding sidebars collapse behind a toggle on phones and use `dvh` instead of `100vh`; compare-model panes no longer force 1120px of height; the toast fits a 320px screen; the Bots table no longer forces a 900px minimum width.

### 🔐 Security

- **Removed inline event handlers built from data.** Row actions used `onclick="fn('${id}')"` with a `replace(/'/g, "\'")` that was a no-op, and `escapeHtml` is not sufficient inside an inline handler because the browser HTML-decodes the attribute before JavaScript parses it. Buttons now carry `data-action`/`data-id` and are handled by delegated listeners. Covers Owners, Backends, Users, Bots, Aliases, Settings and both playgrounds.
- `escapeHtml` now also escapes `"` and `'`; it is used inside quoted attributes and previously did not.
- Settings: invite `code`/`used_by`/`created_by` were interpolated unescaped into HTML and an inline handler.
- The embedding playground inserted raw user text into `innerHTML`.

### ♿ Accessibility and polish

- 14 labels in `bots.html` and 6 in `aliases.html` had no `for`; all label/input pairs are now associated, and icon-only buttons have `aria-label`.
- Visible `:focus-visible` outline everywhere (previously used zero times); `prefers-reduced-motion` honoured globally (previously zero).
- Favicon reduced from 644 KB to 6 KB.
- Removed the hard-coded, incorrect "v2.4.0" from the login footer.
- Combobox ARIA on the Compare page (`role=combobox`/`listbox`/`option`, `aria-activedescendant`).

### ✅ Tests

- `tests/test_admin_ui.py` (new): sidebar role gating, one shell for every page, **no inline handlers interpolating data** in any JS or inline script, every dialog is named, `<label for>` targets exist, and the mobile table width override keeps its `!important`. **399 tests passing.**

---

## [0.10.2] - 2026-10-01

### 🔑 Fixed: login returned HTTP 500

Every password check succeeded and then died writing `last_login`:

```
sqlalchemy.exc.StatementError: (builtins.ValueError) Datetime values must have timezone information.
[SQL: UPDATE "user" SET last_login=$1::TIMESTAMP WITH TIME ZONE WHERE "user".id = $2::UUID]
```

All 23 timestamp columns in this schema are `TIMESTAMP WITHOUT TIME ZONE`, and all code writes naive UTC. sqlmodel 0.0.23+ changed a bare `datetime` annotation to map to `UTCDateTime(timezone=True)`, which rejects naive values outright. Because `pyproject.toml` pins only `sqlmodel>=0.0.22`, the change arrived silently through a dependency upgrade — the deployed container had drifted to 0.0.47.

- **Table fields now pin `sa_type=DateTime(timezone=False)`**, matching the existing schema. No migration is required and no stored data changes. `sa_type` is used rather than a `NaiveDatetime` annotation because it works across every sqlmodel version the project supports — `NaiveDatetime` does not exist in 0.0.37 and would have broken the declared floor.
- **Request/response schemas keep bare `datetime`**, so API clients may still send timezone-aware values.
- Replaced the deprecated `datetime.utcnow()` in the settings router with the shared `_utcnow()` helper.

### 🔇 Added: `ENABLE_TELEMETRY` on/off switch

Logs were flooded with OTLP retries against a collector that was never reachable:

```
Transient error HTTPConnectionPool(host='localhost', port=4318): ... [Errno 111] Connection refused ... retrying in 3.71s.
Failed to export metrics batch due to timeout, max retries or shutdown.
```

- **`ENABLE_TELEMETRY` (default `false`) is now the master switch** for all OpenTelemetry/Phoenix export, covering the global provider, `setup_phoenix_telemetry()` and the per-tenant `PhoenixTraceManager` tracers.
- **When off, exporter-free providers are installed explicitly.** Returning early was not sufficient: opentelemetry lazily auto-configures an SDK provider from `OTEL_EXPORTER_OTLP_ENDPOINT` the first time a meter is requested, which is what kept the exporter alive and retrying even with export nominally "off". The OTLP endpoint variables are also cleared and `OTEL_SDK_DISABLED=true` is set.
- **Fixed a wrong endpoint in `docker-compose.yml`**: `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`, commented "Points to host". Inside a container `localhost` is the container itself, so nothing ever listened. It is now `host.docker.internal:4318` and overridable.
- Exporter retry chatter is capped at `ERROR` when telemetry *is* enabled, so a collector going away mid-run no longer logs a warning per retry.

### ✅ Tests

- Added `tests/test_datetime_and_telemetry.py`: fails if any table timestamp column becomes timezone-aware (the login-500 regression), if `_utcnow()` stops being naive, or if the telemetry switch stops defaulting to off / stops clearing the OTLP endpoint variables. **329 tests passing.**

### ⚠️ Note

Changing `ENABLE_TELEMETRY` in `.env` requires `docker compose up -d`. `docker restart` reuses the container's existing environment and will appear to ignore the change.

---

## [0.10.1] - 2026-09-21

### 🐌 Fixed: admin UI and connection pool stalling on unreachable backends

Symptom: the Backends page froze, and with it the rest of the admin UI, whenever backends were configured on a network that silently drops packets (firewalled host, dead VLAN).

Root cause: `GET /admin/backends/{name}/health` probed four candidate paths (`/api/tags`, `/v1/models`, `/health`, `/`) **sequentially at a 10s timeout each**. An unreachable host never sends a TCP reset, so every path burned its full timeout — a measured **40.1 seconds per backend**. Meanwhile the request held a pooled DB connection for that entire duration, and the browser held one of its ~6 per-origin sockets. The page fired one health check per backend with no concurrency limit, and the dashboard's SSE stream permanently occupied another socket, so the browser ran out of connections and could not issue *any* further request to the gateway.

- **Bounded the probe budget**: 2s connect timeout with a 6s deadline across all candidate paths combined. Measured worst case for an unreachable backend drops from **40.1s to 6.00s**; eight backends probed concurrently now settle in **6.06s**.
- **The DB session is released before network I/O.** Backend fields are copied off the ORM object and the pooled connection is returned before any probing, so a slow backend can no longer pin a connection from a pool sized `pool_size=10, max_overflow=20, pool_timeout=5`.
- **Client-side health checks are throttled** to 3 concurrent, each with an 8s `AbortController` deadline, so the browser's connection budget is never saturated. A timed-out probe now renders `TIMEOUT` rather than hanging.
- **The SSE metrics stream no longer pins a DB connection.** `GET /admin/metrics/stream` resolves its auth through `get_session`, and FastAPI does not tear down `yield` dependencies until the response completes — which for an SSE stream means never. The session is now closed explicitly before streaming begins, so each open dashboard tab no longer holds a connection for its lifetime.
- **The model federation poller** (every 30s) now uses an explicit 2s connect / 5s read timeout instead of httpx defaults.

### ✅ Tests

- Added `tests/test_backend_health_budget.py`, which fails the build if the probe budget regresses, if the connect timeout grows, or if the deadline stops bounding the candidate-path loop.

---

## [0.10.0] - 2026-09-20

### 🔌 Fully Offline Admin UI — No CDN Dependency

The dashboard previously fetched Tailwind, jQuery, DataTables, marked and highlight.js from public CDNs. On an air-gapped host, behind an egress proxy, or during a CDN outage the UI loaded unstyled and — because DataTables never initialised — was unusable. Every front-end dependency is now vendored under `src/llm_gateway/static/`.

- **Vendored all remaining libraries**: `marked@12.0.2` and `highlight.js@11.9.0` (plus its `github-dark` theme) are served from `/static`. The Tailwind Play CDN script has been removed entirely in favour of the local compiled bundle.
- **Removed `document.write()` CDN fallbacks** for jQuery and DataTables from `base.html`. They defeated the purpose of vendoring and blocked rendering on a slow network.
- **Removed a dead `umap-js` script tag** from the embedding playground. Its CDN URL had been returning **404** and no code referenced the library.
- **Tailwind now compiles locally with `darkMode: 'class'`**. The setting previously lived only in an inline `tailwind.config` consumed by the CDN script, so a local-only build would have silently fallen back to `prefers-color-scheme` and ignored the in-app theme switcher. Vendored `*.min.js` files are excluded from content scanning.
- **Content-Security-Policy tightened to `'self'`**, with `base-uri` and `form-action` added. All five CDN origins were dropped from the whitelist. This makes the fix self-enforcing: a re-added `<script src="https://…">` is now blocked by the browser during development rather than shipping unnoticed.
- **Regression tests** (`tests/test_offline_assets.py`) fail the build if any template references an external origin, uses a `document.write()` fallback, points at a missing `/static` asset, or if the CSP regains an external host.

### 🔐 Session Expiry Handling

Symptom: an admin page left open past the one-hour cookie lifetime raised a bare browser alert reading `DataTables warning: table id=backendsTable - Ajax error`.

- **Authenticated HTML is now sent with `Cache-Control: no-store`.** Without it the browser re-displayed a fully rendered admin page from cache after the session cookie had expired (or after logout); the stale page then fired XHRs the server correctly rejected with 401. This also stops authenticated pages from lingering in the browser cache after sign-out.
- **DataTables `errMode` is set to `none`** with a global `error.dt` handler. A 401/403 now redirects to the login page; any other failure renders an inline, escaped error row stating the actual HTTP status instead of an opaque alert dialog.
- **`fetchWithCsrf()` detects 401** and routes through the same single-shot redirect, so every page shares one session-expiry path.

### 🧹 Fixes

- **Chat playground syntax highlighting**: removed the `highlight` callback passed to `marked.setOptions()`. marked dropped that option in v5, so it had been silently doing nothing; highlighting is applied after rendering via `hljs.highlightElement()`.

---

## [0.9.0] - 2026-09-17

### 🦙 llama.cpp & Granular Model Resilience
- **First-Class llama.cpp Integration**: Native `BackendType.LLAMACPP` provider with automatic alias normalization (`llama.cpp`, `llamacpp`). Registered default `llamacpp` provider in `provider_registry.py`, updated Admin UI with modal options and teal badge styling (`bg-teal-500/10`).
- **Dynamic Model & Context Discovery**: Enhanced `federation_service.py` to probe llama.cpp `/v1/models` with automatic fallback to native `/props`, extracting model IDs and `n_ctx` context window bounds.
- **Granular Model Quarantining**: Adopted path-specific blacklisting from `ollama_proxy_server`. Isolates failing `(backend, model)` routes with tiered cooldown periods (401/403: 1 hour, 429: 5 minutes, 503: 1 minute, 500/502: 30 seconds) so healthy models on the same backend remain fully operational.
- **Ollama Protocol Compatibility**: Added native `/api/version` handshake route for Ollama CLI, OpenWebUI, and third-party tools.

### 🛡️ Model Virtualization & Resilience UI
- **Fallback Chain Modal & Virtualization Fix**: Added the missing `#addChainModal` dialog and its corresponding JavaScript controller logic (`openAddChainModal`, `addChainTargetRow`, `submitCreateChain`) in the Model Virtualization view (`/admin/view/aliases`). Integrated CSRF protection (`window.fetchWithCsrf`) across all alias and fallback chain mutations, and replaced legacy icon classes with native Lucide SVGs.

---

## [0.8.1] - 2026-09-16

### 📜 Licensing

- **AGPL-3.0 License**: Officially relicensed under the GNU Affero General Public License v3.0 (`AGPL-3.0-or-later`), ensuring copyleft protections for network server environments and cloud-hosted LLM gateways. Added full [`LICENSE`](LICENSE) text and updated project metadata.

### 🚀 Production vLLM Integration & Cluster Support

- **vLLM-node1 Cluster Integration**: Added verified production vLLM cluster endpoint (`http://localhost:8000`) featuring 8 models:
  - `llama-3.1-8b` (Chat & Text Completions)
  - `qwen-2.5-14b` (Chat & Text Completions)
  - `llama-3.3-70b` (Large Reasoning & Coding)
  - `llama-4-scout` (High-efficiency Chat)
  - `llava-1.6-34b` (Multimodal Vision-Language)
  - `nemotron-3-nano-30b-a3b` (Chat with Thinking / Chain-of-Thought)
  - `bge-m3` (1024-dimension Dense Vector Embeddings)
  - `qwen-3-30b-a3b` (Chat with Reasoning)
- **Direct & Unified Routing**: Models accessible via both standard unified proxy (`/v1/chat/completions`, `/v1/embeddings`, `/v1/models`) and direct cluster targeting (`/direct/vllm-node1/...`).

### ⚔️ Side-by-Side Model Arena Enhancements

- **Backend Filter & Searchable Dropdown**: Enhanced the comparison arena (`/admin/view/playground/compare`) with backend-based filtering and instant search dropdowns, adopting developer-centric evaluation patterns from `inference-gateway`.
- **Live Comparison Execution**: Supports simultaneous prompt execution against two disparate models/backends with side-by-side latency (TTFT, total time), token speed, and full markdown rendering.

### 🎨 UI & Icon System Modernization

- **Fallback Chain Modal & Virtualization Fix**: Added the missing `#addChainModal` dialog and its corresponding JavaScript controller logic (`openAddChainModal`, `addChainTargetRow`, `submitCreateChain`) in the Model Virtualization view (`/admin/view/aliases`). Integrated CSRF protection (`window.fetchWithCsrf`) across all alias and fallback chain mutations, and replaced legacy icon classes with native Lucide SVGs.
- **100% Native Lucide SVGs**: Replaced all remaining legacy FontAwesome tags (`fas fa-*`) across Settings (`settings.html`), Spend (`spend.html`), and Chat Playground (`chat_playground.html`) with lightweight native Lucide SVG vectors.
- **Icon Adapter Expansion**: Expanded `faToLucideMap` in `icons.js` to cover all 96+ gateway icons (`palette`, `sun`, `moon`, `monitor`, `fingerprint`, `brain`, `shield-alert`, `flask-conical`, `clipboard-check`, `network`, `sparkles`, `coins`, `arrow-down`, `zap`, `image`), eliminating broken icon fallbacks across all views.
- **Responsive Top Metrics**: Streamlined top dashboard cards by removing the redundant system load card, establishing a balanced 3-column key performance layout.

### 👤 User Administration & Tenant Provisioning

- **Admin User Setup**: Provisioned administrator user `dev@example.com` with `ADMIN` role and superuser privileges.
- **Tenant & Permission Mapping**: Created dedicated Owner `anshu` mapped to Auth User ID, assigned wildcard permissions (`*`) to backend `vllm-node1`, and generated active gateway API keys.

---

## [0.8.0] - 2026-09-16

### 🛡️ Enterprise Security & Multi-Channel Bots

- **Data Protection & PII Masking**: Integrated `PIIService` for runtime detection and redaction of sensitive identifiers (credit cards, SSNs, phone numbers, email addresses, and API secret keys) before forwarding payloads to upstream providers.
- **Prompt Injection Guardrails**: Added `GuardrailsService` with regex-based heuristics and configurable sensitivity thresholds (low, medium, high) to intercept jailbreaks and adversarial inputs.
- **Discord Bot Platform**: Added Discord Interactions webhook handler supporting command dispatch, message verification, and proxy routing to any configured backend.
- **Slack Bot Platform**: Added Slack Events API handler supporting app mentions, direct messages, and team-isolated LLM proxy execution.
- **Side-by-Side Arena (Initial Release)**: Initial introduction of dual-model comparison arena.

---

## [0.7.0] - 2026-09-16

### ⚡ Performance & Semantic Caching

- **Exact Deterministic Caching**: Exact request/response caching powered by Redis with in-memory fallback for deterministic queries (temperature <= 0.1).
- **Semantic Caching Architecture**: Foundation for embedding-based semantic similarity caching utilizing PostgreSQL 18 with `pgvector` cosine similarity indexing.
- **Weighted Latency Balancing**: Added dynamic backend weight and rolling EWMA latency tracking to steer traffic to the fastest healthy providers.
- **Settings UI Expansion**: Added dedicated toggle cards for Performance, Response Caching, System Resilience, and Scope Policy Rules in `/admin/view/settings`.

---

## [0.6.0] - 2026-09-16

### 🚀 Resilience, Financial Governance & Performance

- **Cross-Provider Failover Chains**: Added `FallbackChain` and `try_with_cross_provider_fallback` to automatically reroute requests to secondary providers on 429 rate limit or 5xx outage errors.
- **Model Virtualization Aliases**: Added `ModelAlias` table and resolution service allowing clients to target virtual model aliases (e.g. `smart-model`, `fast-model`) that dynamically map to real backend targets.
- **Financial Governance & Spend Tracking**: Per-request cost metering via `SpendRecord` with built-in model pricing table (OpenAI, Anthropic, Gemini, Groq, local zero-cost). Supports monthly budget caps (`monthly_budget_usd`) on both Owner and API Key levels with HTTP 429 budget enforcement.
- **Spend Dashboard UI**: New interactive financial dashboard at `/admin/view/spend` displaying real-time monthly spend, token counts, and cost breakdowns by Owner and Model.
- **Aliases & Fallback Chains UI**: Dedicated management interface at `/admin/view/aliases` for managing virtual model aliases and target fallback sequences.
- **Response Caching (Redis & In-Memory)**: Deterministic exact response cache (`CachedResponse`) with latest Redis support (`redis:alpine`) and automatic in-memory TTL fallback for temperature <= 0.1 requests.
- **Weighted Load Balancing & Latency Tracking**: Added `LLMBackend.weight` column and rolling latency tracking to balance traffic across candidate backends proportionally to capacity.
- **Enterprise Guardrails & PII Redaction**: Built-in pattern-based prompt injection detection (with configurable sensitivity) and PII scanning/redaction (credit cards, SSNs, emails, API keys).
- **Multi-Channel Bot Support**: Extended bot platform to support Discord (Interactions API / slash commands) and Slack (Events API / app mentions).
- **Side-by-Side Model Arena**: New comparison playground at `/admin/view/playground/compare` allowing simultaneous evaluation of two models with identical prompts and latency/token comparisons.
- **Alembic Migration `004_roadmap_v060`**: Zero-downtime schema evolution adding `fallbackchain`, `modelalias`, `spendrecord`, `cachedresponse`, and budget/weight columns.

---

## [0.5.5] - 2026-09-16

### 🚀 Major Enhancements & Infrastructure

- **PostgreSQL 18 Upgrade**: Default database engine upgraded from PG15 to PostgreSQL 18 (`postgres:18-alpine`). Adapted storage directory layout to `/var/lib/postgresql` and added automated migration script `upgrade_pg_15_to_18.sh`.
- **Branch Convergence**: Consolidated features from `feat/vllm-0.5.1` and `v0.5.4`:
  - Native vLLM backend provider registration in `provider_registry.py`.
  - Non-blocking asynchronous background email dispatch with 5s timeout in `email_service.py`.
  - Path normalization (`clean_target_url`) preventing `/v1/v1` segment duplication.
  - Strict provider isolation in proxy routing preventing unintended fallback leakage.
  - Stateful Telegram bot platform with `/api/v1/bots` webhook routing and token verification.
  - Bidirectional OpenAI <-> Anthropic protocol translation and `<think>` reasoning block extraction.
  - Local fast-path synthetic responses.

### 🧹 Dependency Modernization & Cleanup

- Migrated deprecated `@app.on_event` handlers to modern FastAPI `lifespan` context manager.
- Pruned obsolete and incompatible packages: `passlib[bcrypt]` and `python-jose[cryptography]`.
- Explicitly pinned modern `bcrypt>=4.0.1`, `respx>=0.22.0`, `psycopg2-binary>=2.9.0`, and `aiosqlite>=0.20.0`.
- Updated frontend CDN libraries to latest stable releases with SHA-384 SRI hashes (jQuery 3.7.1, FontAwesome 6.7.2, DOMPurify 3.2.4, DataTables 1.13.11).

---

## [Unreleased] - 2026-04-03

### ✨ Features

- **Dark/Light Mode Theme Toggle**: Full theme support across all 13 UI templates. Users can choose Light, Dark, or System (OS preference) from a 3-way toggle on the Settings page.
  - Tailwind `darkMode: 'class'` configuration with FOUC prevention via inline `<head>` script.
  - Converted hardcoded dark classes (e.g. `bg-slate-900`, `text-white`, `border-slate-800`) to light defaults with `dark:` variants across all templates.
  - Light mode CSS overrides for inline-styled components (header nav, chat playground, embedding playground).
  - Theme preference persisted in `localStorage` with system-preference media query listener.
  - "User Preferences" card added to Settings page with Light / Dark / System toggle (accessible to all user roles).
  - Auth pages (login, register, forgot/reset password) updated with theme-aware gradient backgrounds.

---

## [0.5.0] - 2026-03-28

### 🔒 Security

- **XSS Hardening**: Applied `escapeHtml()` to all DataTable render functions across backends.js, owners.js, users.js, and dashboard.js. IP table now uses DOM API (`createElement`/`textContent`) instead of `innerHTML` interpolation.
- **Endpoint-aware scope checking**: Policy engine no longer hardcodes `"chat"` scope. Each proxy endpoint maps to its required scope (`chat`, `embeddings`, `read_only`). Admin and wildcard (`*`) scopes bypass checks.
- **EMBEDDINGS scope**: Added `APIKeyScope.EMBEDDINGS` to the enum — enables proper scope-based access control for embedding endpoints.

### ⚡ Performance

- **TTL caching layer**: New `cache.py` module. API key validation cached 60s, backend list 10s, system settings 30s. Reduces DB queries per proxy request from 7-8 to 2.
- **HTTPX connection pool**: Persistent `AsyncClient` per backend URL replaces per-request TCP connections. Shutdown hook closes all clients cleanly.
- **Database pool config**: Explicit `pool_size=10`, `max_overflow=20`, `pool_timeout=5`, `pool_pre_ping=True` on the SQLAlchemy engine.
- **Smart dashboard polling**: Metrics polling pauses when browser tab is hidden via `visibilitychange` API.

### 🏗️ Infrastructure

- **Optional Redis rate limiter**: Set `REDIS_URL` to enable cross-worker rate limiting. Falls back to in-process token bucket if Redis is unavailable or not configured.
- **Optional PgBouncer**: Set `PGBOUNCER_URL` for transaction-mode connection pooling via PgBouncer. Falls back to direct `DATABASE_URL` if not set.
- **Production docker-compose**: `docker-compose.prod.yml` with 2 gateway instances behind nginx load balancer. Redis and PgBouncer available via `--profile redis` / `--profile pgbouncer`.
- **Retry-After header**: 429 responses now include RFC 6585 `Retry-After` header with estimated seconds until next token.

### 🐛 Bug Fixes

- **False "PROTOCOL REJECTED" on login**: Tailwind CDN failure caused `.hidden` class to have no effect, making error div always visible. Added local Tailwind CSS build (43KB) as fallback.
- **`/health` intercepted by proxy**: Route ordering fixed — `/health` and `/` now registered before the catch-all `/{path:path}` proxy route.
- **`/favicon.ico` 401**: Added to auth + policy middleware skip lists.
- **PolicyMiddleware noise**: `/auth/*` and `/static/*` paths now skip policy evaluation entirely.

### ♿ Accessibility

- **Keyboard-accessible dropdown**: Playground nav dropdown converted from hover-only `<a>` to `<button>` with `aria-expanded`, `aria-haspopup`, `role="menu"/"menuitem"`, click toggle, and Escape dismiss.
- **Focus trap in modal**: Confirm modal now traps Tab between Cancel/Confirm, dismisses on Escape, and restores focus to trigger element on close.

### 🧪 Tests

- **102 tests passing** (up from ~80).
- New: `test_cache.py` (8 tests), `test_database.py` (3 tests).
- Updated: `test_policy.py` (+4 endpoint-aware scope tests), `test_rate_limit.py` (rewritten for `LocalRateLimiter` + factory), `test_middleware.py` (+5 path skip tests), `test_proxy_helpers.py` (+1 Retry-After header test).

### 🔧 Build

- **Local Tailwind CSS**: `build-css.sh` script + `tailwind.config.js` for building a static 43KB CSS bundle from templates/JS. CDN remains primary; local CSS is the fallback.

---

## [0.4.2] - 2026-03-20

### 🔒 Security

- **CSRF Protection**: Added double-submit cookie CSRF middleware for all cookie-authenticated mutations (`CSRFMiddleware`).
- **XSS Sanitization**: Added DOMPurify via `sanitizeHTML()` for AI-generated markdown content in chat playground.
- **Secret Leakage**: Replaced all `print()` calls with `logging`; removed tokens/URLs from log output.
- **Fail-fast AUTH_SECRET**: App raises `RuntimeError` on startup if `AUTH_SECRET` is missing (no more insecure default).
- **Junk File Removal**: Deleted `cookies.txt`, `*.sql` dumps, backup files, and misplaced test scripts from repository.
- **Error Sanitization**: All HTTP error responses now return generic messages; internal details logged server-side only.

### 🐛 Bug Fixes

- **Owner page modals broken**: Removed `sanitizeHTML()` (DOMPurify) wrapping from trusted app-generated HTML across 8 JS files. DOMPurify was stripping `onclick` handlers, breaking Manage API Keys table, Revoke buttons, Manage Permissions table, and other interactive elements. Kept sanitization only on `marked.parse()` output (AI responses) where XSS protection is needed.
- **Static files 401**: Added `/static` to `AuthMiddleware` skip list so JS/CSS assets load without authentication.
- **UI route type errors**: Removed invalid `Union[RedirectResponse, HTMLResponse]` return type annotations from all UI routes that caused FastAPI startup crash.
- **Admin login failure**: Fixed `is_verified=false` default for seed admin user preventing login.
- **Bare `except:` in telemetry**: Narrowed to specific exception types (`json.JSONDecodeError`, `KeyError`, `TypeError`).
- **Fragile exception check in backends**: Replaced string-based `"IntegrityError" in str(type(e))` with proper `isinstance` check.

### ✨ New Features

- **Pagination**: All list endpoints (`/admin/users`, `/admin/owners`, `/admin/backends`, `/admin/keys`, `/admin/models`, `/admin/invites`) now accept `?skip=0&limit=50` query parameters.
- **Accessibility (a11y)**: Added `aria-label`, `aria-hidden`, `sr-only` labels, `alt` text, and form labels across all 11 templates.
- **Static JS Assets**: Extracted ~3300 lines of inline JavaScript from templates into 10 static files under `static/js/`.

### 🔧 Refactor

- **Telemetry package split**: `telemetry.py` (438 lines) split into `telemetry/` package: `tracing.py`, `metrics.py`, `streaming.py`, `setup.py`.
- **Proxy helpers extracted**: Shared functions (`get_target_backend`, `try_backend_with_fallback`, `_get_all_urls`) moved to `proxy_helpers.py`.
- **Type hints**: Added return type annotations to all public functions across all Python modules.
- **Duplicate code removed**: Deleted duplicate `/admin/metrics` and `/admin/models` endpoints from `settings.py`.
- **Hardcoded template path fixed**: `ui.py` now uses `pathlib.Path` relative to module instead of `/app/src/...`.
- **Exception handlers narrowed**: Replaced `except Exception: pass` with specific catches across proxy, admin, and settings routers.
- **Console cleanup**: Removed `console.log`/`console.error` debug statements; replaced `alert()` with `showToast()` across all templates.
- **Test reorganization**: Moved non-pytest scripts to `tests/scripts/`; consolidated 5 duplicate `logging.Handler` subclasses in `test_audit.py`.
- **Print → logging**: All `print()` calls in `auth/manager.py`, `routers/backends.py`, `routers/owners.py`, `cli.py` replaced with `logger`.

### 🧪 Tests

- **73 new unit tests** (131 total): `test_middleware.py` (31), `test_pagination.py` (5), `test_provider_registry.py` (18), `test_email_service.py` (8), `test_federation_service.py` (13).
- Covers AuthMiddleware, CSRFMiddleware, PolicyMiddleware, pagination params, provider registry CRUD, email service, and federation service for all backend types.

### 📖 Documentation

- Updated `README.md`, `ARCHITECTURE.md`, `API_REFERENCE.md`, `TESTING.md` to reflect all v0.4.2 changes.

---

## [0.3.2] - 2026-03-19

### 🧪 Test Suite

- **57 unit tests passing** in Docker (`python -m pytest tests/ -v --tb=short`).
- **New test files**:
  - `tests/test_audit.py` — AuditLogger identity resolution (API key, SPIFFE, unknown), metadata defaults, singleton
  - `tests/test_proxy_helpers.py` — `get_owner_id_from_request` (6 identity cases), `apply_rate_limit` (allow/429/no-user), `check_owner_permissions` (wildcard, model-restricted, endpoint-blocked, empty whitelist, specific model)
- **Fixed `tests/test_tracking.py`** — rewritten to use `_active_ips`/`_last_cleanup` private state after refactor; added middleware dispatch and stale-IP cleanup tests.

### 🏗️ Infrastructure

- **`pyproject.toml`**: added `[test]` optional-dependencies group (`pytest`, `pytest-asyncio`, `aiosqlite`).
- **`Dockerfile`**: installs `.[test]` so `pytest` is available inside the image.
- **`docker-compose.test.yml`**: new isolated test-only compose service.
- **`docs/TESTING.md`**: new testing guide — how to run, coverage table, fixture reference, adding tests, CI snippet.

---

## [0.3.2-rc1] - 2026-03-19 (refactor / bug-fix batch)

### 🔧 Refactor & Code Quality

- **Shared Proxy Helpers**: Extracted `proxy_helpers.py` with `get_owner_id_from_request`, `apply_rate_limit`, `check_owner_permissions`, and `build_backend_auth_headers` — eliminated ~300 lines of duplication across `proxy.py` and `v2_proxy.py`.
- **Service Modularity**: Split `services/__init__.py` (3 unrelated classes, 185 lines) into focused modules: `config_service.py`, `auth_service.py`, `owner_service.py`. All existing imports unchanged via re-exports.
- **Session Management**: Promoted `sessionmaker` to a single module-level `_async_session` in `database.py`; `middleware.py` now imports it instead of creating its own copy on every request.
- **SQL Logging**: `echo=True` replaced with `SQL_ECHO` env var (defaults to `false`).

### 🔒 Security Fixes

- **Removed Hardcoded Credentials**: Admin email and password removed from `main.py`. Now read from `DEFAULT_ADMIN_EMAIL` and `DEFAULT_ADMIN_PASSWORD` env vars; skips creation with a warning if unset.

### 🐛 Bug Fixes

- **`OwnerService` crash on missing key**: `ENCRYPTION_KEY=None` previously caused a silent `pass` then an `AttributeError` on first use. Now raises `RuntimeError` with a clear message and key-generation instructions at startup.
- **Email login URL bug**: `send_welcome_email` was building login URLs from `EMAILS_FROM_EMAIL` (the sender address). Now uses `APP_BASE_URL` env var.
- **`isinstance(user, object)` always True**: `policy.py` scope check was bypassed because every Python object is an instance of `object`. Fixed to `hasattr(user, "scopes")`.
- **Mutable default argument**: `audit.py` `log()` used `metadata={}` — a classic Python bug where the dict is shared across calls. Fixed to `metadata: dict | None = None`.
- **Duplicate endpoint whitelist check**: `v2_proxy.py` `direct_proxy` checked `allowed_endpoints` twice. Removed the redundant second check.
- **Version mismatch**: Root endpoint returned `"version": "0.3.0"` while the FastAPI app declared `version="0.3.1"`. Both now read from a single `_VERSION` constant.

### ⚠️ Deprecation Fixes

- **`datetime.utcnow()`**: Replaced all uses in `audit.py`, `auth/models.py`, and `services/auth_service.py` with timezone-aware `datetime.now(timezone.utc)`.

### 🏗️ Infrastructure

- **`APP_BASE_URL`** env var added to `config.py` (default: `http://localhost:8000`).
- **`APP_VERSION`** env var read by `telemetry.py` for `service.version` resource attribute (was hardcoded `"0.3.0"`).
- **IP Tracking**: `tracking.py` module-level globals encapsulated; `get_active_ips()` function preserved for router compatibility.

### 📦 New Files

```
src/llm_gateway/
├── proxy_helpers.py             # Shared proxy utilities
└── services/
    ├── config_service.py        # ConfigService (extracted)
    ├── auth_service.py          # AuthService (extracted)
    └── owner_service.py         # OwnerService (extracted)
```

### 🔑 New Environment Variables

| Variable                 | Default                 | Purpose                                         |
| ------------------------ | ----------------------- | ----------------------------------------------- |
| `DEFAULT_ADMIN_EMAIL`    | —                       | Email for default admin user created on startup |
| `DEFAULT_ADMIN_PASSWORD` | —                       | Password for default admin user                 |
| `APP_BASE_URL`           | `http://localhost:8000` | Base URL used in email templates                |
| `APP_VERSION`            | `0.3.1`                 | Service version reported in telemetry           |
| `SQL_ECHO`               | `false`                 | Enable SQLAlchemy query logging                 |

---

## [0.3.1] - 2026-03-16

### ✨ New Features

- **Premium UI Components**: Integrated a global, glassmorphism-style **Confirmation Modal** and **Toast Notification** system across all administrative pages.
- **Improved Feedback**: Replaced standard browser `confirm()` and `alert()` calls with the new premium components for a more integrated user experience.

### 🔧 Improvements

- **Transaction Consistency**: Consolidated database transaction management (`session.commit()` and `session.refresh()`) into the router layer.
- **Service Decoupling**: Removed internal session commits from `ConfigService` and `OwnerService` to ensure reliable per-request transaction atomicity.

### 🐛 Bug Fixes

- **Backend Deletion Persistence**: Fixed a critical issue where backend and owner deletions were not persisting in the database due to missing transaction commits in the router layer.
- **Backends Page Fixes**: Resolved broken delete buttons and inconsistent UI state updates on the backends management page.

---

## [0.3.0] - 2026-03-09

### 🎉 Major Release: LLM Gateway v0.3.0

This is a complete rewrite and modernization of the original `llm-secure-gateway` project, adding enterprise-grade multi-tenancy, admin UI, enhanced observability, and improved routing.

---

### ⬆️ Breaking Changes

| Change                      | Migration                                           |
| --------------------------- | --------------------------------------------------- |
| Database schema redesigned  | Run new migrations, see UPGRADE.md                  |
| Config from env → database  | Register backends via Admin API                     |
| Auth moved to FastAPI-Users | New login endpoints at `/auth/jwt/...`              |
| V1 proxy deprecated         | Use V2 routes: `/direct/{backend}` or `/{provider}` |

---

### ✨ New Features

#### Multi-Tenancy & Ownership

- **Owner Model** - Create owners (users/projects) to group API keys
- **Provider Keys** - Store per-owner LLM provider API keys (encrypted)
- **API Key Scoping** - Keys scoped to specific owners with cascade delete
- **Owner Types** - `user` and `project` types for different use cases

#### Admin UI Dashboard

- **Web Interface** - Full admin panel at `/ui/`
- **Backend Management** - Add, edit, delete LLM backends
- **Owner Management** - Create owners, view API keys
- **Key Generation** - Create and revoke API keys
- **Real-time Metrics** - View active IPs, request stats

#### V2 Routing System

- **Direct Routing** - `/direct/{backend_name}/{path}` for explicit backend
- **Dynamic Routing** - `/{provider}/{path}` for provider-based routing
- **Endpoint Whitelisting** - Restrict allowed paths per backend
- **Improved Streaming** - Better SSE handling with telemetry

#### Enhanced Observability

- **Phoenix Integration** - Native Arize Phoenix OTEL support
- **OpenInference** - LLM-specific semantic conventions
- **Multi-tenant Tracing** - Per-owner project names in Phoenix
- **Token Tracking** - Capture prompt/completion token counts
- **Message Capture** - Input/output messages in traces (JSON array format)

#### Security Enhancements

- **Encrypted Provider Keys** - Fernet encryption for stored API keys
- **Cookie + JWT Auth** - Dual authentication backends
- **Password Reset** - Built-in password reset flow
- **Admin Roles** - Role-based access control

#### Infrastructure

- **IP Tracking** - Real-time active IP monitoring
- **Email Notifications** - Rate limit alerts, password reset
- **CLI Tool** - `cli.py` for admin operations
- **Performance Tests** - `perf.sh` and `stress_test.sh`

---

### 🔧 Improvements

#### Code Architecture

- **Services Package** - Refactored from single `services.py` to package
- **Modular Routers** - Split into `admin`, `proxy`, `v2_proxy`, `ui`, `auth_aux`
- **Type Safety** - Improved type hints throughout
- **Response Models** - Separate `OwnerResponse` for clean serialization

#### Database

- **New Tables** - `owner`, `providerkey` added
- **Relationships** - Proper FK relationships with cascades
- **Indexes** - Added indexes on frequently queried fields
- **Constraints** - Unique constraints for owner+provider keys

#### Telemetry

- **Reduced 401 Errors** - Fixed duplicate OTLP exporter without auth
- **Graceful Fallbacks** - Console exporter if OTLP endpoint unreachable
- **Dynamic Projects** - Tenant-specific Phoenix project names

---

### 🗑️ Removed

- Legacy middleware directory structure (consolidated)
- Old auth router (replaced with FastAPI-Users)
- Hardcoded endpoint configurations

---

### 📊 Comparison: V0.1.0 vs V0.3.0

| Feature            | V0.1.0 (llm-secure-gateway) | V0.3.0 (llm-gateway-v3)    |
| ------------------ | --------------------------- | -------------------------- |
| Multi-tenancy      | ❌                          | ✅ Owners + Provider Keys  |
| Admin UI           | ❌                          | ✅ Full Dashboard          |
| Routing            | Single v1/chat              | Direct + Dynamic           |
| Telemetry          | Basic OTEL                  | Phoenix + OpenInference    |
| Provider Keys      | ❌                          | ✅ Encrypted per-owner     |
| Endpoint Whitelist | ❌                          | ✅ Per-backend             |
| IP Tracking        | ❌                          | ✅ Real-time               |
| Auth               | Basic JWT                   | FastAPI-Users (Cookie+JWT) |
| Version            | 0.1.0                       | 0.3.0                      |

---

### 📁 File Changes Summary

#### New Files

```
src/llm_gateway/
├── cli.py               # Admin CLI tool
├── config.py            # Configuration management
├── provider_registry.py # Provider registration
├── tracking.py          # IP tracking middleware
├── templates/           # 15 HTML templates for Admin UI
├── services/            # Refactored services package
│   └── __init__.py
│   └── email_service.py
└── routers/
    ├── v2_proxy.py      # V2 routing (direct/dynamic)
    ├── ui.py            # Admin UI routes
    └── auth_aux.py      # Auth helper routes
```

#### Modified Files

```
main.py          - Version 0.3.0, new routers, telemetry setup
models.py        - Added Owner, OwnerType, ProviderKey, OwnerResponse
telemetry.py     - Phoenix + OpenInference integration
middleware.py    - Consolidated from directory
database.py      - Updated for new models
```

---

### 🧪 Testing

New test infrastructure:

- `tests/test_phoenix.py` - Telemetry tests
- `tests/verify_gateway.py` - E2E verification
- `tests/perf.sh` - Performance benchmarks
- `tests/stress_test.sh` - Load testing

---

## [0.1.0] - 2026-01-01

### Initial Release (llm-secure-gateway)

- Basic API key authentication
- Single backend proxy
- SPIFFE/mTLS support (SPIRE integration)
- Policy engine foundation
- Basic OTEL telemetry
