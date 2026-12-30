# Upgrade Guide

## Upgrading to `3.7.0`: required production secrets & admin password handling

No database migration required.

- **`docker-compose.prod.yml` has no default passwords.** It refuses to start until `.env` sets `POSTGRES_PASSWORD`, `DEFAULT_ADMIN_EMAIL` and `DEFAULT_ADMIN_PASSWORD`. If you relied on the old defaults, your existing database still uses them:
  - Postgres reads `POSTGRES_PASSWORD` only when it creates the volume. Run `ALTER USER gateway PASSWORD '<new>';` in the `postgres` container first, then set the same value in `.env`.
  - If the admin password was `admin123`, change it in the UI or with the script below.
- **`REPLICATION_PASSWORD` has no default.** Set it to use `--profile replica`. If your `replicator` role still has the password `replicator`, run `ALTER ROLE replicator PASSWORD '<new>';`. With an existing replica, update the password in its `primary_conninfo` too.
- **`DEFAULT_ADMIN_PASSWORD` only creates the account.** Changing it in `.env` no longer changes the stored password at startup. To apply it: `docker compose -f docker-compose.prod.yml run --rm gateway-1 python scripts/reset_admin_password.py` (also signs out that user's sessions).
- **Compose healthchecks use `/health/ready`**, so a gateway shows `unhealthy` while Postgres, or Redis when `REDIS_URL` is set, is down.

## Upgrading to `3.6.0`: Inference Intelligence Agent, Context Integrity Engine & Transfer Lineage

No database migration required (`alembic_version` remains at `037_context_2_hierarchy`). Rebuild/restart `gateway` and `llm-gpu-agent` (optional).

- **Universal Inference Intelligence Agent**: `llm-gpu-agent` now exposes loopback-only engine/KV/prefix-cache telemetry at `GET /v1/inference` (disable with `GPU_AGENT_INFERENCE_METRICS=0`). Gateway exposes `/api/v1/inference/kv-cache/*` (`require_manager`) and `POST /api/v1/inference/kv-cache/ingest` (`require_admin`). `POST /snapshot` stays disabled (`403`) unless `INFERENCE_KV_SNAPSHOT_ENABLED=true`.
- **Context Integrity Engine**: Shipped alongside existing `context/` (`src/llm_gateway/context_intelligence/`) without altering live hybrid compaction yet; validate workloads using `tests/context_intelligence/`.
- **Agent Transfer Lineage**: Pure stdlib `observability/transfers.py` (`get_transfer_tracker()`) is ready for instrumentation with separated latencies and SHA-256 verification.

## Upgrading to `3.5.0`: Context 2.0, Trace Diagnostics, Theme Toggle & Kubernetes Helm

Additive database migration **`037_context_2_hierarchy`** adds `user.context_config` and creates `agent_context_profile` (idempotent — skipped if already created via `create_all`). Run `alembic upgrade head` (or let the `migrate` service / Helm `pre-upgrade` Job run), then rebuild/restart `gateway` and `frontend`.

- **Context 2.0 Inheritance**: Resolution order is `global → project → api_key → user → agent`. `mode="off"` at any non-global layer now **inherits** from lower layers; only global `mode="off"` disables context management. Explicit `false` on boolean fields remains a valid override.
- **Kubernetes Deployment**: Deploy via `deployments/helm/llm-gateway/` (see [docs/KUBERNETES.md](docs/KUBERNETES.md)). Separated probes are exposed at `/health/startup`, `/health/live`, and `/health/ready`.
- **Trace Diagnostics**: New `GET /admin/observability/port-access/diagnostics` and `GET /admin/observability/agents/health` endpoints power the **Direct trace diagnostics** and **Trace pipeline** UI panels.
- **Canonical Observability Paths**: All documentation is now normalized to `/admin/observability/...`.

## Upgrading to `3.4.5`: System › Conman, Playgrounds Dropdown & Direct Port Filtering

No database migration required (`alembic_version` remains at `036_permission_requests`). Rebuild/restart `gateway` and `frontend` (and restart `nginx` if using static upstreams).

- **System › Conman (`/conman`)**: Conman moved out of **Observe › Infrastructure › Control center** into its own **System** sidebar entry with `Stacks`, `Servers & containers`, `Kubernetes & Swarm`, and `Configuration` tabs.
- **Port Direct Access Traces & Dashboard `Direct` Badge**: Gateway self/egress traffic and registered-server GPU-load noise without external callers are excluded by default; external direct callers appear in **Dashboard › Edge connectivity** with a **`Direct`** badge.
- **Playgrounds & Chat**: `Playgrounds` is now a collapsible sidebar dropdown. **Chat** remembers the last selected options across page switches, adds a **Project** selector, and adds a **Chat history** on/off switch.

## Upgrading to `3.4.0`: Permission Approval Gate & Upsert Race Safety

Additive database migration **`036_permission_requests`** creates the `permission_request` table (idempotent — skipped if already created via `create_all`). Run `alembic upgrade head` (or let the `migrate` service run on restart), then rebuild/restart `gateway` and `frontend`.

- **Model Permission Approval Gate**: Users can request model server access with specific models and a comment from **Projects & keys › Permissions**. Admins review pending requests in the **Permission approval gate** panel on **Projects & keys** (or inside the project's permissions dialog) to **Approve** (upserts `OwnerPermission`), **Reject**, or **Revoke** (removes `OwnerPermission`).
- **Upsert & Race Safety**: Re-granting an existing `(owner_id, backend_name)` permission via `POST /admin/projects/{owner_id}/permissions` now updates `allowed_models` in place (`200`) instead of returning `500`. Concurrent `IntegrityError` handling is also added across `ProviderKey`, `ModelPricing`, `McpServer`, `McpOAuthConsent`, and `SystemSetting`.

## Upgrading to `3.3.0`: APC-Safe Compaction, 90s Empty-Reply Recovery & VRAM Thresholds

No database migration required (`alembic_version` remains at `035_throttle_policy`). Pull/rebuild `gateway` and `frontend` and restart both.

- **APC-safe Context Compaction (`context/manager.py`)**: In `compact` and `hybrid` modes, Tier-1 tool-result clearing now waits until context utilization reaches `CONTEXT_BG_SUMMARY_PCT` (`55%`), preserving vLLM's Automatic Prefix Cache (APC) across normal turns. `docker-compose.prod.yml` raises `CONTEXT_KEEP_RECENT_TOOL_PAIRS=12` (code default in `config.py` remains `4`).
- **90s Empty-Reply Recovery (`services/empty_reply_recovery.py`)**: `EMPTY_REPLY_PEEK_MAX_S` defaults to `90` (`90.0` seconds) before releasing held streaming bytes unchecked. Inline `<think>...</think>` reasoning-only `content` is extracted cleanly, and vLLM replays after reasoning-only responses inject `chat_template_kwargs: {"enable_thinking": false}` (when not already set).
- **Adaptive Throttling VRAM Thresholds (`services/throttle_service.py`, `services/gpu_forecaster.py`)**: Default `ThrottleConfig` thresholds raise `hard_vram_pct=99.5` (from `97.0`) and `soft_vram_pct=96.0` (from `85.0`) to reduce false-positive VRAM throttling on tightly packed inference hosts.

## Upgrading to `3.2.0`: SecOps Timeline, Port Direct Access Traces & Conman Orchestration

No database migration required. Pull/rebuild `gateway` and `frontend` and restart both.

- **Conman (`deziss/conman`) Integration (`services/conman_client.py`, `routers/conman.py`)**: Disabled and inert when `CONMAN_URL` is unset. Configure either via `CONMAN_*` environment variables (`CONMAN_URL`, `CONMAN_API_KEY`, `CONMAN_MASTER_KEY`, `CONMAN_TIMEOUT_S=5.0`, `CONMAN_AUTO_REMEDIATE_ENABLED=false`, `CONMAN_REMEDIATE_COOLDOWN_S=300`) or at runtime from **System › Conman › Configuration** (`/conman?tab=config`, `PUT /admin/conman/config`), which encrypts `CONMAN_API_KEY` and `CONMAN_MASTER_KEY` at rest in `SystemSetting` using `ENCRYPTION_KEY`/`GATEWAY_SECRET_KEY`.
- **SecOps Incident Correlation Timeline (`services/secops_service.py`, `routers/secops.py`)**: Automatically correlates high-signal audit events (prompt injections, guardrail blocks, PII/secret detections, MCP denials/pin mismatches, direct port access, unattributed GPU load, auth failures) into tenant-scoped `SecurityIncident` timelines under **System › Audit history** (`/admin/secops/*`).
- **Port Direct Access Traces (`DirectPortTraceStore`)**: Exposed at `GET /api/v1/observability/port-access/traces` and **Observe › Infrastructure › Port direct access traces**, with Redis multi-replica trace merging when `REDIS_URL` is set.

## Upgrading to `3.1.0`: Fleet Control Center, Model Optimizer, Agent Waterfall & Official SDKs

No database migration required. Pull/rebuild `gateway` and `frontend` and restart both.

- **Fleet Control Center (`observability/fleet_control.py`, `GET /api/v1/observability/fleet-control`)**: Enabled in **Observe › Infrastructure › Control center** (available in Community live mode) combining GPU/VRAM process attribution, KV/queue telemetry, K8s workloads, quarantines, circuit breakers, and concurrent agent capacity heuristics (`estimated_max_concurrent_agents`).
- **Cost & Capacity `"auto"` Model Optimizer (`routing/model_optimizer.py`, `/admin/optimizer/*`)**: `model="auto"` / `"smart-route"` / `"auto-router"` now routes via multi-objective optimization (`balanced` preset by default, persisted in `SystemSetting` key `OPTIMIZER_POLICY_JSON`, editable on **Aliases**) with automatic fallback to complexity tier routing if no candidate qualifies.
- **End-to-End Agent Execution Waterfall (`GET /api/v1/observability/agent-runs/{run_id}/timeline`, `POST /v1/agents/steps`)**: Correlates gateway LLM calls, MCP calls, SDK-reported spans (`tool`, `db`, `mcp`, `compact`, `handoff`, `cache`, `llm`), and child subagent runs under **Observe › Traces**.
- **Official Python & TypeScript SDKs ([docs/SDK.md](docs/SDK.md))**: Added `llm-gateway-sdk` (`0.2.0`, `llm_gateway_sdk`) in `sdk/python/` and `@deziss/gateway` (`0.1.0`) in `sdk/typescript/`.

## Upgrading to `3.0.0`: Rust Default Stack, PostgreSQL 19 & Verified Benchmarks

`v3.0.0` promotes the Rust-backed default runtime (**Granian `2.8.10` + compiled `llm_gateway_core`**), **PostgreSQL 19** (`postgres:19-alpine`), the optional **`--profile rust-proxy`** standalone data plane (`16.8 MB`), zero-sync-SQL hot path (`SPEND_ASYNC_FLUSH`), and dual-licensing docs to GA.

- **PostgreSQL 18 → 19:** `docker-compose.prod.yml` is cleaned up to run `postgres:19-alpine` directly (`postgres19_data`). If upgrading an existing PG18 deployment, follow the step-by-step **Manual PostgreSQL 18 → 19 Migration** guide in [docs/DATABASE_MIGRATION.md](docs/DATABASE_MIGRATION.md) using `scripts/pg_backup_and_migrate.sh`.
- **Optional Rust Data Plane:** Enable `--profile rust-proxy` and set `RUST_PROXY_ENABLED=true` (when `ENABLE_GUARDRAILS=false` on eligible backends) for direct zero-copy SSE proxying (**`790.9 RPS`** at `c=10`, **`498.8 RPS`** at `c=500`, **`+1.29 ms`** added p50 at `c=1`).
- **Uvicorn / pure-Python fallback:** Set `GATEWAY_SERVER=uvicorn` (or build with `--build-arg INSTALL_RUST_CORE=false`).

## Upgrading to `v3.0.0-alpha.2` (Push 2): PostgreSQL 18 → 19 Side-by-Side Cutover

Switches the primary database to **`postgres:19-alpine`** (`postgres19_data`) while keeping **`postgres-18`** (`postgres18_data`) running side-by-side for one-shot migration and instant rollback.

**Recommended cutover command** (stops the old `llm-gateway-postgres` container first so `postgres18_data` is never dual-mounted, and prevents writes during migration):

```bash
git pull
docker compose -f docker-compose.prod.yml stop gateway-1 gateway-2 postgres
docker compose -f docker-compose.prod.yml --profile gpu --profile redis --profile context-redis --profile rust-proxy up -d --build
```

- **Run-once migration (`pg-migrate-18-to-19`)**: checks `/backups/.pg18_to_19_migrated` and refuses to overwrite if PG19 already has core tables; takes a fresh dump from `postgres-18` (falling back to Push 1's dump), restores in one transaction, verifies exact per-table row counts, and runs `ANALYZE`.
- **Instant rollback**: stop `gateway-1`/`gateway-2`, point `DATABASE_URL` in `.env` at `postgres-18:5432` (`postgres18_data` is untouched), and restart the gateways.
- **Note on Alembic**: `001`–`035` remain intact in `alpha.2` until production `alembic_version` is confirmed at `035_throttle_policy` (recorded in `/backups/pg18_manifest.json`).

## Upgrading to `v3.0.0-alpha` (Push 1): PG18 → PG19 Pre-Migration Backup & Rust Default

No breaking schema change in Push 1. `postgres` remains on `postgres:18-alpine` (`postgres18_data`).

- **One-shot PG18 backup (`pg-prebackup`)**: deploying `docker-compose.prod.yml` automatically runs `pg-prebackup` (`postgres:19-alpine` binaries, custom binary format `pg_dump -Fc -Z 6`) once into the `pg_backups` volume (override with `PG_BACKUP_DIR=/host/path`) and records `alembic_version`, SHA-256, and per-table row counts in `/backups/pg18_manifest.json`.
- **Legacy scripts removed**: `dump_db.sh`, `import_db.sh`, `upgrade_pg_15_to_17.sh`, and `upgrade_pg_15_to_18.sh` are replaced by `scripts/pg_backup_and_migrate.sh`.
- **Next step (Push 2)**: see [docs/DATABASE_MIGRATION.md](docs/DATABASE_MIGRATION.md) for the side-by-side PG18 + PG19 cutover, run-once migration, instant rollback, and Alembic `001–035 → 001_baseline_v300` squash.

## Upgrading to 2.14.1: Chart/CSP Fixes, Port Access Active Peers, Unattributed GPU Alerts & P2 Wiring

No database migration required. Pull/rebuild **`gateway`, `frontend`, and `llm-gpu-agent`** and restart all three; gateway, frontend and `llm-gpu-agent` move to 2.14.1.

- **GPU agent watch ports**: if a model server port (such as Ray Serve `:8002`) is flagged as unwatched in **Data sources › Port access**, add it to `GPU_AGENT_WATCH_PORTS` (e.g. `GPU_AGENT_WATCH_PORTS=13313,8002`) on that host's agent.
- **Multi-replica `url_ledger`**: automatically shares routed-URL correlation across replicas when `REDIS_URL` is configured.
- **Strict CSP**: `script-src 'self'` stays strict with Zod `jitless: true` enabled at app boot.

## Upgrading to 2.14.0: SSO Session Revocation, MCP Aggregation, Verified Presets & Extension Hooks

No new database migration required. Pull/rebuild `gateway` and `frontend` and restart both; gateway, frontend and `llm-gpu-agent` move to 2.14.0.

- **SSO-only cutover**: turning on `sso_only` now automatically invalidates pre-existing password/legacy cookies for non-break-glass users while keeping SSO cookies active.
- **Per-user session revocation**: admins can call `POST /admin/users/{user_id}/revoke-sessions` to invalidate all active tokens for a user.
- **MCP `/mcp`**: now aggregates `prompts/*` and `resources/*` across active servers; `/mcp/<slug>` continues to serve unmodified names and URIs.

## Upgrading to 2.13.1: Security Hardening, SQL Caching, MCP M6 & Verified Presets

No new database migration required beyond `034`/`035` from `2.13.0`. Pull/rebuild `gateway` and `frontend` and restart both; gateway, frontend and `llm-gpu-agent` move to 2.13.1.

- **MCP `stdio` RBAC**: creating or modifying `transport="stdio"` MCP servers now requires `ADMIN`/superuser role (previously `MANAGER`).
- **MCP client SSE streaming**: `GET /mcp` and `GET /mcp/{slug}` now stream SSE when `Accept: text/event-stream` is sent (bounded by `MCP_MAX_SSE_STREAMS`, default `100`).
- **Hot-path caching**: multi-replica deployments automatically stay coherent via existing `cache_bus` invalidations when `REDIS_URL` is configured.

## Upgrading to 2.13.0: Context Overrides, Adaptive Throttling, MCP Transports, SAML/SCIM & Guardrail Packs

Run migrations (`python scripts/migrate.py`, or let the `migrate` container run on start):
- `034_context_project_key_config`: adds nullable JSON context override columns for projects and API keys (additive, SQLite + Postgres compatible).
- `035_throttle_policy`: adds nullable JSON `throttle_config` on `owner` (additive, SQLite + Postgres compatible).

Pull/rebuild `gateway` and `frontend` and restart both; gateway, frontend and `llm-gpu-agent` move to 2.13.0.

- **Adaptive throttling (`THROTTLE_MODE`)**: defaults to `observe` (scores pressure & forecasts without rejecting traffic). Switch to `queue` or `throttle_and_fallback` under **Settings › General** or per project when ready.
- **MCP `stdio` upstreams**: intentionally **off by default**. To enable, set `MCP_ALLOW_STDIO_UPSTREAMS=true` and a non-empty `MCP_STDIO_ALLOWED_COMMANDS` allowlist.
- **SAML 2.0 & SCIM 2.0**: zero extra migrations (stored in `SystemSetting`, gated by the `sso` capability). Configure under **Settings › Single sign-on**.
- **Bundled guardrail packs (`GUARDRAIL_PACKS`)**: opt-in, defaults to `""`. Enable individual packs (or `all`) under **Settings › Compliance** alongside `ENABLE_GUARDRAILS=true`.

## Upgrading to 2.12.0: Public Docs & guides hub and configurable Support details

No database migration required. Pull/rebuild `gateway`, `frontend` and reload `nginx` (for the new `/guides` SPA route rule); gateway, frontend and `llm-gpu-agent` move to 2.12.0.

- **Public documentation hub**: `/guides` is reachable with or without signing in (`?tab=quickstart|api|aliases|guidelines|support`). FastAPI's built-in Swagger UI remains at `/docs`.
- **Optional contact & support details**: configure `SUPPORT_CONTACT_NAME`, `SUPPORT_EMAIL`, `SUPPORT_URL`, `SUPPORT_DOCS_URL`, and `SUPPORT_NOTES` in **Settings › General › Contact & support details** (admin only) or via environment variables.

## Upgrading to 2.11.2: Thinking-model pass-through, sliding-window RPM & prod routing default

No database migration required. Pull/rebuild `gateway` and `frontend` and restart both; gateway, frontend and `llm-gpu-agent` move to 2.11.2.

- **Thinking models on short `max_tokens`**: requests that spend `max_tokens` inside reasoning (`finish_reason="length"`) now receive the upstream `200` with `reasoning_content` (`X-Gateway-Empty-Retry: truncated-reasoning`) rather than triggering a duplicate replay and a `502`.
- **Multi-backend routing (`docker-compose.prod.yml`)**: `ROUTING_STRATEGY` now defaults to `prefix_aware` (unless explicitly overridden in `.env`).
- **Two-replica deployments**: ensure `--profile redis` and `REDIS_URL=redis://redis:6379/0` are set in `.env`, and set `max_concurrency` on API keys/projects so a single tenant cannot queue excessive decodes.

## Upgrading to 2.11.1: Live tok/s fallback fix

No migration required. Pull the `gateway` and `frontend` images (or rebuild) and restart both; gateway, frontend and `llm-gpu-agent` move to 2.11.1.

## Upgrading to 2.11.0: RCM Enterprise Hardening & Tool-Name Guard

Run migrations (`python scripts/migrate.py`, or let the `migrate` container run on start): `033_context_hardening` adds `prefix_len` (`INTEGER NOT NULL DEFAULT 0`) to `context_sessions` (additive, SQLite + Postgres compatible, downgrade supported).

- **Existing archived blobs stay readable**: New blobs written to Postgres (`enc1:`) and Redis (`enc:v1:`) are encrypted with Fernet using `ENCRYPTION_KEY`. Pre-existing unencrypted zlib blobs continue to decode transparently.
- **New optional environment variables** (all have safe defaults):
  - `CONTEXT_BLOB_REDACT_PII=false`: set `true` to redact PII before archiving context blobs.
  - `CONTEXT_MAX_SESSIONS_PER_OWNER=500` (`0` = unlimited) and `CONTEXT_MAX_BLOBS_PER_SESSION=200` (`0` = unlimited).
- **Redis eviction policy warning**: On startup, the gateway checks `CONFIG GET maxmemory-policy` and logs a warning if an eviction policy (`allkeys-*` / `volatile-*`) is used for context storage.
- **No breaking API changes**: Managers are now strictly scoped to their assigned owners on `/admin/context/*`; admins retain full access and gain `DELETE /admin/context/tenants/{owner_id}` for GDPR purge.

## Upgrading to 2.10.0: Redis Context Manager (RCM)

Run migrations (`python scripts/migrate.py`, or let the `migrate` container run on start): `032_context_sessions` adds `context_sessions`, `context_blobs`, and `context_events` (additive, downgrade supported).

- **Redis isolation (recommended for prod)**: `docker-compose.prod.yml` adds an optional `--profile context-redis` service running `redis:8.12.0-alpine` with `--appendonly yes --maxmemory-policy noeviction` so active coding-agent sessions are never LRU-evicted by the cache instance. Enable it with `--profile context-redis` and set `CONTEXT_REDIS_URL=redis://context-redis:6379/0` in `.env`.
- **Defaults**:
  - `config.py` keeps `CONTEXT_MEMORY_MODE=off` for bare/dev checkouts (no unexpected prompt mutation).
  - `docker-compose.prod.yml` defaults to `CONTEXT_MEMORY_MODE=compact` and `CONTEXT_ISOLATE_AGENTS=true` with thresholds tuned for 155K coding-agent requests on 262K windows (`CONTEXT_BG_SUMMARY_PCT=55`, `CONTEXT_COMPACT_TRIGGER_PCT=65`, `CONTEXT_TARGET_PCT=45`, `CONTEXT_BLOB_MIN_BYTES=2048`).
  - Settings can also be tuned live at **Observe › Context › Settings** (admin only).
- **No breaking API changes**: Existing clients continue to work unchanged; sending `x-llm-gateway-session-id` (plus `x-llm-gateway-agent`, `x-llm-gateway-parent-agent`, and `x-llm-gateway-run-id` for subagents) gives each agent and subagent its own isolated memory.

## Upgrading to 2.9.2: form fields line up again

Frontend-only change. Pull the `frontend` image (or rebuild) and restart that service; the gateway and agent move to 2.9.2 with no behaviour change and no migration.

## Upgrading to 2.9.1: local time on the Live Traffic chart and custom reports

Nothing new to install and no migration. Pull the `gateway` and `frontend` images (or rebuild) and restart both.

- **Live Traffic · 15 min** now prints your browser's time zone like every other chart. The `/admin/metrics/live` payload gained a `minute` field (epoch seconds per bucket); the `label` it also sends is now explicitly UTC. Anything custom you built on that endpoint keeps working — `label` is still there, it just no longer lies about which clock it uses.
- **Reports › Custom range** sends the clock you typed as the UTC bound the API expects. Saved links or scripts that pass `start`/`end` are unaffected; only the UI's conversion changed, so the same picks now return the window you actually meant.

## Upgrading to 2.9.0: rate limits per project and per key

Run migrations (`python scripts/migrate.py`, or let the container do it on start): `031_owner_rate_limits`, additive with downgrade support. Nothing else changes for existing data.

- **Nothing tightens on upgrade.** Every existing key keeps the limit stored in its row (60 rpm included), and every project starts with blank limits, which mean "use the gateway default". Requests behave exactly as before until you set something.
- **The gateway default is now a setting.** Settings › Access › Gateway rate-limit defaults, or `DEFAULT_RATE_LIMIT_RPM` / `DEFAULT_RATE_LIMIT_TPM` / `DEFAULT_MAX_CONCURRENCY` (env also works). Raising RPM above 60 lifts every key that has no explicit limit of its own — existing keys that carry `60` in the database are not affected; clear their limit (Admin › project › keys › limits) to let them inherit.
- **Project limits are shared.** They count all of a project's traffic at once, so set them from what the project needs in total, not per key. With two or more replicas set `REDIS_URL`, or each replica enforces the cap on its own.
- **Downgrade is safe for data**: dropping those three columns leaves projects and keys otherwise intact; a pre-upgrade gateway ignores them.
- **`/direct/*` and `/provider/*` now release concurrency slots** when the response ends. If you had `max_concurrency` set on a key served through those routes, you may have seen requests refused for no reason; that stops.

## Upgrading to 2.8.1: live charts on more than one replica

Nothing new to install; the live (1s) views are fixed on both sides.

- **Frontend:** pull the `frontend` image (or rebuild it) and restart the service. Live charts now keep the seconds they already drew, so a poll that comes back lighter — typically the other gateway replica's empty window — cannot blank them any more. No Redis needed.
- **Gateway (optional, recommended with 2+ replicas):** the server-side merge added in 2.8.0 is only active with `REDIS_URL` set. In `docker-compose.prod.yml` that means `REDIS_URL=redis://redis:6379/0` and running docker compose with `--profile redis`. Check it works by opening a 1s view and running `redis-cli keys 'obs:h1s:*'`: keys appear while a view is open and disappear a few seconds after you close it.
- **Favicon:** the page requests `/favicon.png` now. If you proxy the UI yourself, serve that path (the included nginx configs do).

## Upgrading to 2.8.0: separate frontend container

- **Compose users:** pull or build the new `frontend` service (`docker compose -f docker-compose.prod.yml up -d --build`). Replace your `nginx.conf` with the new one (it adds the `frontend` upstream and UI locations) if you run your own copy. The gateways now run with `SERVE_UI=false`.
- **Dev compose:** the UI stays on `http://localhost:6130`; the gateway's direct port moves from 6130 to 6131.
- **Single container / your own proxy:** nothing changes. `SERVE_UI` defaults to `true`, so the gateway keeps serving the UI. To split it, run `ghcr.io/deziss/llm-secure-gateway-frontend` with `GATEWAY_UPSTREAM=<gateway host:port>` in front of the gateway and set `SERVE_UI=false`.
- **Live charts:** the gateway image now sets `UVICORN_TIMEOUT_KEEP_ALIVE=75`. If your own proxy keeps upstream keepalives longer than 75 s, lower it below that.

## Upgrading to v2.7.2: per-model options, KV and queue gaps

Gateway and frontend are `2.7.2`. Run migrations (`python scripts/migrate.py`, or let the container do it on start): `030_model_options_scrape_counts`, additive with downgrade support. It adds `model_server.model_options` and three sample counters to each telemetry rollup table. Restart every replica.

- **Existing history is kept.** Rollup rows written before the upgrade have zero sample counts. Their gauge averages are computed as before, so the old numbers do not change.
- **KV and queue panels change for engines that never report them.** Those panels now show a note and a gap instead of a flat 0%. This is the intended correction, not a regression.
- **Per-model options are empty until you set them.** Nothing changes in routing until a model has a `text_only`, `max_context` or `context_fallback` value.
- **Context-length 400s change shape.** An upstream "maximum context length" error is now answered with the gateway's own 400 (`code: context_length_exceeded`, upstream text appended), after trying `context_fallback` and, if enabled, `CONTEXT_TRIM_ENABLED` / digest. Clients that parsed vLLM's wording should read the `code` instead.
- **Streaming replies may carry SSE comment lines** (`: gateway-keepalive`) while the empty-reply check waits. SSE clients ignore comments; set `EMPTY_REPLY_RETRY=false` to turn the check off entirely.
- **Agent-step errors now read `<class>: <upstream message>`** (sanitised, at every capture level), and routing-choice logs moved to DEBUG.

## Upgrading to v2.7.0: MCP gateway, SSO, prefix-aware routing, provider catalog

Gateway, frontend and `llm-gpu-agent` are `2.7.0`. Run migrations (`python scripts/migrate.py`, or let the container do it on start): `027_sso`, `028_mcp_gateway`, `029_provider_catalog`, all additive with downgrade support. Restart every replica.

- **Nothing changes until you turn it on.** Routing stays on your current `ROUTING_STRATEGY`; set `prefix_aware` to try the new strategy ([docs/ROUTING.md](docs/ROUTING.md)). SSO, MCP servers and provider presets are empty until you add them.
- **API keys and MCP:** existing keys get no MCP access. Add the `mcp:tools` scope to a key to let it call `/mcp`.
- **MCP OAuth** (for Claude Desktop, VS Code and other OAuth clients) needs `MCP_PUBLIC_URL` set to the gateway's public https URL. Without it, `/mcp` accepts API keys only. See [docs/MCP.md](docs/MCP.md).
- **SSO** is a Pro/Enterprise feature. Before turning on SSO-only, make sure a break-glass administrator exists (`SSO_BREAK_GLASS_EMAILS`). Password sessions already open stay valid until they expire. See [docs/SSO.md](docs/SSO.md).
- **Community tier** now shows the live Models and GPU boards (1 GPU host); it stores no observability history. GPU hosts beyond the plan show `plan_limit`.
- **Upstream headers:** the gateway no longer forwards the browser `Cookie` and `X-CSRF-Token` headers to model backends, and fallback-chain targets receive only their own API key. If a backend relied on either, configure its key on the server instead.

## Upgrading to v2.2.8: internal LLM calls in Traces

Gateway, frontend and `llm-gpu-agent` are `2.2.8`; no migrations or new settings. Restart every replica.

- LLM calls the gateway makes itself (vision bridge, audio bridge STT/TTS, recovery replays, report narration) now appear in `GET /admin/observability/traces` with `kind: "internal"`; proxied client traffic keeps `kind: "model"`.
- The traces tab has an All / Model / Internal filter and shows an `internal` badge. Dashboards or exporters that consume `/traces` can filter on `kind` if they only want client traffic.

## Upgrading to v2.2.7: empty-reply recovery

Gateway, frontend and `llm-gpu-agent` are `2.2.7`; no migrations or new settings. Restart every replica.

- When a chat completion comes back empty, the replay is now non-streaming, carries a fresh `cache_salt` on vLLM backends, and uses a temperature of at least 0.6. `EMPTY_REPLY_RETRY=false` still turns the replay off.
- A `502 empty_upstream_reply` now names the finish reason and token counts of both attempts; check the gateway log line `returned an empty reply (...)` to see why a model answered with nothing.
- For Qwen3-Coder on vLLM, serve with `--enable-auto-tool-choice --tool-call-parser qwen3_coder`.

## Upgrading to v2.2.6: smaller images, Argon2id parameters

Gateway, frontend and `llm-gpu-agent` are `2.2.6`; no migrations or new settings. Restart every replica and update every GPU host's agent.

- **Gateway image is Alpine-based.** It has `sh` but not `bash` (`docker exec -it llm-gateway sh`). Roll out to one host first: musl libc can behave differently from glibc (for example DNS resolution).
- **GPU agent image is distroless.** It has no shell; inspect it with `docker exec <agent> python3 -c ...`. It still runs as uid 10001, so `group_add` for the Docker socket is unchanged.
- **Migrations run on asyncpg** (the app's own driver). `python scripts/migrate.py` works as before; a `DATABASE_URL` with `?ssl=...` now also applies to migrations.
- **Passwords:** new hashes use Argon2id at OWASP's parameters. Existing passwords keep working and are re-hashed at the next login; nobody needs to reset.
- **Admin CLI:** `python -m llm_gateway.cli create-superuser --email ... --password ...` keeps its options (argparse instead of typer).

## Upgrading to v2.2.5: cache scope and vLLM prefix-cache isolation

Gateway, frontend and `llm-gpu-agent` are `2.2.5`; no migrations. Restart every replica. Nothing changes until you choose otherwise: `CACHE_SCOPE` defaults to `project` (the 2.2.4 behaviour) and `VLLM_CACHE_SALT` to `false`. The first start clears cache entries from before 2.2.4 once. Before turning on **Isolate vLLM prefix cache**, check on one server that your vLLM version accepts `cache_salt`. See [docs/CACHING.md](docs/CACHING.md).

## Upgrading to v2.2.4: cache isolation, empty-reply retry

Gateway, frontend and `llm-gpu-agent` are `2.2.4`; no migrations. Restart every replica.

- **Response cache:** keys now include the project and every answer-changing request field, so entries written by earlier versions are not reused; they expire on their own TTL. If you run with `ENABLE_EXACT_CACHE` or `ENABLE_SEMANTIC_CACHE` on, expect a cold cache right after the upgrade.
- **New optional setting:** `EMPTY_REPLY_RETRY` (env, default `true`) replays a chat completion once when it comes back with no text and no tool calls, and returns `502 empty_upstream_reply` when the replay is empty too.

## Upgrading to v2.2.3: Ray Serve replicas

Gateway, frontend and `llm-gpu-agent` are `2.2.3`; no migrations or new settings. Restart every replica. To see Ray Serve replicas, the gateway must reach the server's Ray metrics port (set the server's **Metrics URL**, e.g. `http://<host>:8080`) or its dashboard (`:8265`, probed on the server's host automatically). Never expose the Ray dashboard publicly: its job API runs code on the host. See [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md).

## Upgrading to v2.2.2: fixes only

Gateway, frontend and `llm-gpu-agent` are `2.2.2`. No migrations beyond 2.2.1's (`024`–`026`) and no new settings.

1. Run `migrate` as usual if you skipped 2.2.1, then restart every replica.
2. Optional: upgrade the agents to 2.2.2 for the clearer Docker discovery error. 2.2.1 agents keep working.
3. If Data sources shows `Docker discovery: <host>: PermissionError`, set `DOCKER_GID` to the group of `/var/run/docker.sock` on that host (`stat -c %g /var/run/docker.sock`) and recreate the agent. If a host card says the agent is not watching ports, set `GPU_AGENT_WATCH_PORTS` and `GPU_AGENT_TRUSTED_IPS` for that agent.

## Upgrading to v2.2.1: migrations 024–026, leader lock fix, media bridges

Gateway, frontend and `llm-gpu-agent` are `2.2.1`. The agent change is small (`GPU_AGENT_WATCH_PORTS` accepts ranges); 2.2.0 agents keep working.

1. **Run the migrations.** 2.2.1 adds `024_backendtype_enum_values` (adds every server type to the Postgres `backendtype` enum where it exists) and `025_enum_columns_to_varchar` (turns `model_server.backend_type`, `owner.type` and `user.role` into VARCHAR where an old install left them as native enums). Both are idempotent and no-ops on SQLite. Same commands as below. This fixes `invalid input value for enum backendtype` when adding a Ray Serve, SGLang, TGI or other newer server. A database already stamped at `024` needs this release: older code fails `migrate` with `Can't locate revision`.
   2.2.1 also adds `026_policy_client_profiles` (a nullable JSON column for per-project client-agent profiles).
2. **Restart every replica.** No required configuration changes. New, all optional:
   - `STRIP_IMAGES_FOR_TEXT_MODELS` (env, default `true`): drop images and audio a text-only model rejects and replay once.
   - Settings › Routing › Media bridges (stored settings, off by default): `VISION_BRIDGE_ENABLED/MODEL/MODE/PROMPT`, `STT_BRIDGE_ENABLED/MODEL/MODE/LANGUAGE`, `TTS_BRIDGE_ENABLED/MODEL/MODE/VOICE`. Modes are `text_only` or `always`. The helper models must be registered on a model server like any other model.
   - Settings › Routing › Client agents (`CLIENT_PROFILES`): every profile starts off, so requests are unchanged until you switch one on.
3. **Optional, Port Access:** on each GPU host set `GPU_AGENT_WATCH_PORTS` (for example `13313`) and `GPU_AGENT_TRUSTED_IPS` (gateway egress and proxy IPs) for the agent; see `agent/.env.example`. The bundled compose files now pass them through.

## Upgrading to v2.2.0: scaling, replicas & security fixes

Gateway, frontend and `llm-gpu-agent` are all `2.2.0`. Scaling options are described in **[docs/SCALING.md](docs/SCALING.md)**; the new variables are in `.env.example`.

### Upgrade steps

1. **Run the migrations.** 2.2.0 adds no schema changes, but run `migrate` as usual so the database is at head.
   - Compose (standard): `docker compose -f docker-compose.prod.yml run --rm migrate`, or a full `up -d`, which runs `migrate` first.
   - Dev stack: `docker exec -w /app llm-gateway python scripts/migrate.py && docker restart llm-gateway`.
   - Several replicas or pods may run `migrate` at the same time; alembic takes an advisory lock.
2. **Upgrade the GPU agents on every host** to `llm-gpu-agent` 2.2.0. Agents older than 2.2.0 start their sequence number at `0` on every restart. The gateway acknowledges any batch whose `seq` is at or below the last one it accepted and drops it, so a restarted old agent sends data that is silently ignored until its counter passes the old value. The 2.2.0 agent seeds `seq` from wall-clock milliseconds. Agents that never restart keep working, but restart them after upgrading.
   - The default spool directory is now `llm-gpu-agent-spool-<uid>` under the temp dir (mode `0700`). A pre-existing spool in the old shared path is not read; batches in it stay there.
3. **Roll the gateway** if you run several replicas (section *Rolling deploy* in [docs/SCALING.md](docs/SCALING.md#7-migrations-rolling-deploys--licensing)): migrate, then `gateway-1`, then `gateway-2`, each with `--wait`.
4. **Add Redis** if you run more than one replica: `REDIS_URL=redis://redis:6379/0` and `--profile redis`. Without it each replica enforces rate limits and spend holds on its own, and a revoked key can keep working on other replicas for up to its cache TTL. The gateway logs a warning at startup in that case.
5. **Optional: read replica, PgBouncer, HA primary.** See [docs/SCALING.md](docs/SCALING.md#5-read-replica). On an existing database volume the `replicator` role and `pg_hba.conf` line must be created by hand (section 5.4 of that guide). No migration is needed for any of them.
6. **Licensing with replicas:** set `LICENCIA_HARDWARE_ID` explicitly (see [docs/LICENSING.md](docs/LICENSING.md)). Replicas share one seat.

### Behaviour changes

- **Owners can no longer change key or project guard-rails.** A project owner who is not an admin or manager gets `403` when an update changes:
  - on `PATCH /admin/keys/{prefix}`: `monthly_budget_usd`, `rate_limit_rpm`, `rate_limit_tpm`, `max_concurrency`;
  - on `PATCH /admin/projects/{id}` (alias `/admin/owners/{id}`, the project record): `max_keys`, `monthly_budget_usd`, `block_endpoints`, `is_active`.

  Resending the current value is still accepted, so an edit form that sends every field keeps working. Admins and managers are unaffected.
- **Unauthenticated writes on SPA paths are rejected.** Only `GET` and `HEAD` skip auth on SPA page paths (for example `/reports`). Other methods now go through authentication as the API does.
- **Port-access explain takes a POST body.** Call `POST /admin/observability/port-access/explain` with `{"key": "..."}`. Only `POST` is supported; the deprecated `GET` form has been removed because it put the key in the URL and in access logs.
- **Pricing updates keep omitted fields.** `POST /admin/pricing` no longer clears `description` or `cached_input_cost_per_1m` when they are left out. Send an explicit `null` to clear them.
- **`OBS_RETENTION_*=0` means keep forever.** Before 2.2.0 a `0` crashed the retention loop. Misordered windows are now logged as an error, not fatal. Check your values if you rely on pruning (see the table below).
- **Live stream event ids changed.** SSE `id:` values are now `<epoch>.<rev>` (for example `4f2a9c1b7d3e.812`), not a plain number. Clients that parse `Last-Event-ID` as an integer must treat it as an opaque string; a value minted by another process (restart, another replica) gets a full snapshot. The bundled UI handles this.
- **`init_db` no longer runs `create_all` on a migrated Postgres database** (one with `alembic_version`). Tables must come from migrations. To restore the old behaviour set `DB_CREATE_ALL=true`. A database that was never migrated still gets `create_all` once, under an advisory lock.
- **Licence seat is kept on shutdown when `GATEWAY_REPLICAS > 1`.** A rolling restart no longer deactivates the seat that all replicas share. Release it from **Settings › License** when you decommission the deployment. With `GATEWAY_REPLICAS=1` (the code default) shutdown still deactivates the seat as before. The production compose file sets `GATEWAY_REPLICAS=2` by default.
- **GPU host and node names may now match.** Gateway deduplication is per `(kind, host)`, so a GPU host and a node with the same name are tracked separately.
- **Pushed node samples cannot set `name`, `status` or `mode`.** These gateway-owned fields always win over the sample.
- **Redis carries new keys**: `gw:cache:invalidate` (pub/sub channel, no key), `obs:push_host:<name>` and `obs:push_node:<name>` (60 s TTL).

### New and changed environment variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `DATABASE_READ_URL` | empty | Streaming replica for lag-tolerant reads. Empty = primary only. |
| `DATABASE_READ_MAX_LAG_S` | `30` | Replay lag above which reads go back to the primary. |
| `DATABASE_TARGET_SESSION_ATTRS` | `read-write` for multi-host `DATABASE_URL` | libpq `target_session_attrs` override. |
| `DB_POOL_SIZE` | `10` | Pooled connections per engine per replica. |
| `DB_MAX_OVERFLOW` | `20` | Burst connections per engine per replica. Keep `replicas × (pool + overflow)` below Postgres `max_connections` minus headroom. |
| `DB_POOL_TIMEOUT` | `5` | Seconds to wait for a pooled connection. |
| `DB_POOL_RECYCLE` | `1800` | Seconds before a pooled connection is recycled. |
| `DB_CREATE_ALL` | `false` | `true` runs `create_all` on startup even for a migrated database. |
| `GATEWAY_REPLICAS` | `1` (code); `2` (`docker-compose.prod.yml`) | Replica count. Above 1 without `REDIS_URL`, a startup warning is logged; above 1 the licence seat is kept on shutdown. |
| `REPLICATION_PASSWORD` | `replicator` | Password for the `replicator` role used by the compose replica. Set your own. |
| `LICENCIA_HARDWARE_ID` | unset (existing) | Pins the licence seat. Recommended for multi-replica deployments. |

The existing `REDIS_URL` and `PGBOUNCER_URL` variables now have additional effects (cache invalidation, leader lease, shared push state; statement-cache handling). Their values do not change.

### Retention values

| Variable | 2.1.x | 2.2.0 |
| :--- | :--- | :--- |
| `OBS_RETENTION_1M_DAYS`, `OBS_RETENTION_1H_DAYS`, `OBS_RETENTION_1D_DAYS`, `OBS_RETENTION_GPU_1M_DAYS`, `OBS_RETENTION_INCIDENTS_DAYS` | `0` crashed the retention loop | `0` = keep forever |
| `RETENTION_DAYS_*` (audit, traces, spend) | `0` = keep forever | unchanged |

Defaults are unchanged (`OBS_RETENTION_1M_DAYS=7`, `OBS_RETENTION_1H_DAYS=90`, `OBS_RETENTION_1D_DAYS=400`, `OBS_RETENTION_GPU_1M_DAYS=3`, `OBS_RETENTION_INCIDENTS_DAYS=90`).

## Upgrading to v2.1.1: Engine model tracking, port access & live stream fixes

- **No database migration** is required when upgrading from `v2.1.0`.
- **Docker agent container discovery**: `docker-compose.yml`, `docker-compose.prod.yml`, and `agent/docker-compose.yml` now enable the read-only `/var/run/docker.sock` mount and `group_add: ["${DOCKER_GID:-999}"]` by default on the `llm-gpu-agent` service. Set `DOCKER_GID=$(getent group docker | cut -d: -f3)` if your host `docker` group ID differs from `999`, or remove the mount if you do not want Docker container discovery.
- **`llm-gpu-agent` v2.1.1**: Matches the gateway version (`2.1.1`) and adds `ray::ServeReplica:<app>:<deployment>` model extraction plus TGI `/info` fallback.

## Upgrading to v2.1.0: Observability 2.1, tiered rollups & push agents

- **Migration `023_obs_tiers`** adds `model_telemetry_1h`, `model_telemetry_1d`, `gpu_metrics_1m`, `gpu_metrics_1h`, `node_metrics_1m`, `node_metrics_1h`, `ttft_hist` and composite `(server, model, bucket_time)` + Postgres BRIN indexes on `model_telemetry_rollups`, `mode` + `token_hash` on `gpu_host` and `node_hosts`, and the partial unique index `uq_alert_incidents_firing` on `alert_incidents`.
  - Standard compose runs it automatically via `migrate`. On a dev stack:
    `docker exec -w /app llm-gateway python scripts/migrate.py && docker restart llm-gateway`
  - Rollback: `python scripts/migrate.py --downgrade` once.
- **UI routes served at root `/` & Observe split**: The admin UI moved from `/app` to `/` (`base: "/"`). Observability is now the **Observe** sidebar group (`/observe/models`, `/observe/infrastructure`, `/observe/traces`, `/observe/alerts`) plus **System › Data sources** (`/data-sources`). Legacy `/app/*`, `/observability?tab=...`, and `/admin/observability` URLs redirect automatically; reverse proxies routing static assets by path should expose `/assets/*` instead of `/app/assets/*` (keeping `/app/*` if serving old bookmarks directly).
- **Tiered retention** is unified in `retention_service` (the poller's hard-coded 30-day prune was removed). New env defaults: `OBS_RETENTION_1M_DAYS=7`, `OBS_RETENTION_1H_DAYS=90`, `OBS_RETENTION_1D_DAYS=400`, `OBS_RETENTION_GPU_1M_DAYS=3`, `OBS_RETENTION_INCIDENTS_DAYS=90`. See `docs/OBSERVABILITY.md`.
- **Push-mode GPU agents (`llm-gpu-agent` 2.1.0+)**: Pull remains default. To push behind NAT/firewalls, set host mode to `push` in **Data sources**, generate a per-host token, and set `GPU_AGENT_PUSH_URL=https://<gateway>/api/v1/agents/ingest` + `GPU_AGENT_PUSH_TOKEN=<token>`.
- **Reports**: new read-only feature at **Observe › Reports** (`/reports`) with `GET /admin/reports/data` and `POST /admin/reports/pdf`. No migration, no env var, no config. Reverse proxies that route the admin UI by path need `/reports` added next to the other UI paths; PDFs are returned inline as base64 JSON, so no extra buffering is required.
- **Community projects**: Community tier now enables **Projects & keys** with a quota of **1 active project** (HTTP `402` on creating a second). Paid tiers remain unlimited unless capped via `max_projects`.

## Upgrading to v2.0.0: new admin UI

- **The admin UI moved to `/app`.** Old URLs redirect, so bookmarks and links in sent emails keep
  working. Sign-in, sessions, roles, API keys and every JSON API are unchanged; no migration.
- **Reverse proxies**: if you route the admin UI by path, add `/app` (and `/app/assets`) next to
  `/admin` and `/auth`. Assets under `/app/assets/` are content-hashed and sent with a one-year
  `immutable` cache header; `index.html` is `no-store`.
- **Building from source** needs Node 24 and pnpm (via `corepack enable`) for `make frontend`, or
  just build the Docker image, which does it in a `frontend` stage. Running from a source checkout
  without building shows a 503 page at `/app` that says to run `make frontend`.
- **CSP is stricter** (`script-src 'self'`, no `'unsafe-inline'`). If you injected inline scripts
  into the old templates (analytics, banners), they no longer run; the templates are gone.
- Custom forks that edited `src/llm_gateway/templates/*.html` or `static/js/*.js` must port those
  changes to `frontend/src/`.

## Upgrading to v1.2.0: inference engines, Ray Serve, Docker and Kubernetes tracking

- **Migrations** `021_server_metrics_url` (nullable `metrics_url`, `dashboard_url` on
  `model_server`) and `022_k8s_cluster` (new table) are additive and run with the usual `migrate`
  step. On a dev stack where `docker-compose.override.yml` skips it:
  `docker exec -w /app llm-gateway python scripts/migrate.py && docker restart llm-gateway`.
  Rollback: `python scripts/migrate.py --downgrade` twice.
- **GPU agent 1.2.0 uses host networking** in every compose file (`network_mode: host`, no `ports:`).
  Engine discovery probes `127.0.0.1` and found nothing on the bridge network. If a GPU host is
  registered by a Docker service name, change it to the host address (or
  `http://host.docker.internal:9835` from a gateway container on the same machine). Port 9835 is
  now bound on every host interface: keep it on a private network or firewall it.
- **Docker discovery is opt-in**: mount `/var/run/docker.sock:ro` and `group_add` the docker gid.
  The socket is root-equivalent on that host.
- Servers registered as `custom` that expose engine metrics are now scraped (auto-detected)
  instead of showing `unsupported`. Existing types are unchanged.
- Three new default alert rules are seeded at startup: deployment unhealthy, restarting,
  OOMKilled.
- New optional env: `OBS_K8S_POLL_INTERVAL` (default 30 s).

## Upgrading to v0.24.x: efficiency rollups + at-least-once telemetry

Migrations `018` (key rotation), `019` (prompt exemplars) and `020`
(`prefix_hit_pct_sum` / `eff_prefix_hit_pct` / `eff_spec_accept_pct` columns on
`model_telemetry_rollups`) apply automatically at startup via the compose `migrate`
service. Notes:

- **The HA stack (`docker-compose.prod.yml`) has a `migrate` one-shot only since
  v0.24.4.** If you are upgrading an older HA deploy, pull the new compose file *and*
  run `docker compose run --rm migrate` before swapping gateway images — a gateway
  newer than the schema degrades (telemetry/chart cards show dashes, `/overview`
  rolls back its rollup read) but never 500s.
- **Telemetry rollup persistence is at-least-once since v0.24.5** — see
  `docs/OBSERVABILITY.md` § Rollup & Persistence Lifecycle. Nothing to do, but two
  operational notes: in-flight rollups now survive failed DB flushes and graceful
  restarts, and a *persistent* flush failure now logs a warning at most once every
  5 minutes ("rollup flush failed … data is retried until it lands"). If you see it,
  fix the DB/migration issue; the buffered minutes catch up automatically (they age
  out after 1 hour of continuous failure).
- The dashboard now refreshes **per card** on its own cadence (10 s floor for KPIs
  up to daily for spend) instead of one 30 s whole-page poll — see the dashboard
  endpoints table in `docs/API_REFERENCE.md`. No server configuration; cadences are
  per-browser preferences set in the dashboard's Customise menu.

## Upgrading to v0.19.0: governance hardening + async hot path

Migrations `016` (observability retention) and `017` (`policy_profiles`) apply automatically at startup (compose `migrate` service). Notes:

- **Backend API keys are now encrypted at rest.** Set `GATEWAY_SECRET_KEY` to a stable Fernet key *before* upgrading (or ensure `ENCRYPTION_KEY` / `SECRET_KEY` / `AUTH_SECRET` is stable — a fallback is derived from it). If only an ephemeral fallback is available, keys encrypt with a throwaway key and won't decrypt after restart. Upgrade existing plaintext keys with `POST /admin/backends/encrypt-keys`. After rotation of the secret, re-encrypt is required.
- **`X-Spiffe-ID` is no longer trusted by default.** Workload identity headers are only honoured when `SPIFFE_TRUSTED_HEADER=true` *and* the `X-Spiffe-Token` shared secret matches — deploy behind a trusted sidecar/mesh and set both variables.
- **Event loop is uvloop** and Redis ops (rate limits, prompt cache) are non-blocking async. Since the v0.20.1 image rework the CMD no longer passes `--loop uvloop`: uvicorn is started plain and resolves its loop from `UVICORN_LOOP` or, by default, `auto`, which already picks uvloop whenever it is installed (it is, in every image target). Set `UVICORN_LOOP=asyncio` to opt out; do not pin your own CMD with `--loop asyncio`, that flag now wins over the environment.
- New governance surfaces: `/admin/policy-profiles` (per-tenant policy), `POST /admin/retention/run` + `RETENTION_DAYS_*` tiers, `GET /admin/audit/compliance-report`, `OBSERVABILITY_CAPTURE_LEVEL` (default `metadata` — trace content capture is opt-in now).
- Performance: p95 overhead on authenticated API paths dropped from ~25 ms to ~10 ms; middleware is pure ASGI. `BackpressureMiddleware` now holds its concurrency slot until a streamed response completes (stricter, intended).

## Upgrading to v0.13.0: "backends" become "model servers"

Migration `005_model_server` renames the table `llmbackend` to `model_server`. Foreign keys from `ownerpermission`, `modelalias` and `llmbot` follow it automatically, and column names (`backend_name`, `backend_type`) are unchanged.

1. **Back up first:**
   ```bash
   docker exec llm-gateway-postgres pg_dump -U gateway -d gateway_db -Fc -f /tmp/pre_005.dump
   ```
2. **Run the migration before the new gateway code starts.** With the default `docker-compose.yml`, `docker compose up -d` already does this: the gateway waits for the `migrate` service. If an override removes that dependency (as `docker-compose.override.yml` does for the shared local stack), run:
   ```bash
   docker stop llm-gateway
   docker compose up migrate
   docker start llm-gateway
   ```
   If the gateway does start first, its startup `create_all` makes an empty `model_server` table. The migration drops that empty table and renames the real one; it aborts if both tables contain rows.

API clients need no changes: `/admin/backends/*` and `backend_type` keep working, alongside the new `/admin/servers/*` and `server_type`.


## Upgrading to v0.5.4 & PostgreSQL 18

LLM Secure Gateway v0.5.4 upgrades PostgreSQL from version 15 to **PostgreSQL 18** (`postgres:18-alpine`).

> **Note on PG18 Storage Layout**: PostgreSQL 18 uses a major-version-specific directory layout (`/var/lib/postgresql/18/docker`). The container volume must be mounted at `/var/lib/postgresql` (instead of the legacy `/var/lib/postgresql/data`).

### Automated Upgrade (PG15 -> PG18)

Run the automated upgrade script:
```bash
./upgrade_pg_15_to_18.sh
```

### Manual Upgrade Steps

1. **Backup existing PG15 database**:
   ```bash
   docker exec -t llm-gateway-postgres pg_dump -U gateway -d gateway_db -c -O -x > gateway_db_backup.sql
   ```

2. **Stop existing containers**:
   ```bash
   docker compose down
   ```

3. **Verify docker-compose.yml uses postgres:18-alpine and postgres18_data**:
   ```yaml
   postgres:
     image: postgres:18-alpine
     volumes:
       - postgres18_data:/var/lib/postgresql
   ```

4. **Start PostgreSQL 18 and apply schema migrations**:
   ```bash
   docker compose up -d postgres
   docker compose run --rm migrate
   ```

5. **(Optional) Restore backed-up data**:
   ```bash
   cat gateway_db_backup.sql | docker exec -i llm-gateway-postgres psql -U gateway -d gateway_db
   ```

6. **Start all services**:
   ```bash
   docker compose up -d
   ```

---

## Upgrading from `main-auth` branch to v0.5.0

If you are running the `main-auth` branch (where tables were created by `create_all`, no Alembic history), follow these steps.

### Prerequisites

```bash
# 1. Back up your database
docker exec llm-gateway-postgres pg_dump -U gateway gateway_db > backup_main_auth.sql

# 2. Note your current API keys and owners
docker exec llm-gateway-postgres psql -U gateway gateway_db -c "SELECT prefix, owner FROM apikey;"
docker exec llm-gateway-postgres psql -U gateway gateway_db -c "SELECT id, name FROM owner;"
```

### Step 1: Switch to v0.5.0 branch

```bash
git fetch origin
git checkout v0.4.2    # branch name is v0.4.2, version is 0.5.0
docker compose build
```

### Step 2: Initialize Alembic tracking

Since `main-auth` never used Alembic, stamp the database to tell Alembic where you are:

```bash
# Create the alembic_version table and stamp it at the base
docker exec llm-gateway alembic stamp base

# Then apply all migrations (001, 002, 003 — idempotent, safe to run)
docker exec llm-gateway alembic upgrade head
```

Migration `003` is specifically designed for `main-auth` upgrades — it checks each column/constraint before creating it, so it is safe even if your database is partially migrated.

### Step 3: Restart the gateway

```bash
docker compose down && docker compose up -d
```

### Step 4: Verify

```bash
# Check health
curl http://localhost:6130/health
# Expected: {"status":"ok","service":"llm-gateway","database":"up"}

# Check schema changes applied
docker exec llm-gateway-postgres psql -U gateway gateway_db -c "\d apikey" | grep owner_id
# Should show: owner_id | character varying | ...

docker exec llm-gateway-postgres psql -U gateway gateway_db -c "\d owner" | grep block_endpoints
# Should show: block_endpoints | boolean | not null default true
```

### What changed (schema)

| Table | Change | Default |
|---|---|---|
| `owner` | Added `block_endpoints` (bool) | `true` |
| `owner` | Added `is_active` (bool) | `true` |
| `owner` | Added `description` (text) | `null` |
| `owner` | Added `max_keys` (int) | `5` |
| `apikey` | Renamed `owner` → `owner_id` | — |
| `apikey` | Added FK to `owner.id` with CASCADE delete | — |
| `ownerpermission` | Added unique constraint `(owner_id, backend_name)` | — |

### What changed (application)

| Area | Change |
|---|---|
| **Policy engine** | Endpoint-aware scopes: `chat`, `embeddings`, `read_only`. Admin/wildcard bypass. |
| **Rate limiter** | Returns `Retry-After` header. Optional Redis backend via `REDIS_URL`. |
| **Database** | Optional PgBouncer via `PGBOUNCER_URL`. Connection pool tuning. |
| **Caching** | API keys (60s), backends (10s), settings (30s) cached in-memory. |
| **HTTPX** | Persistent connection pool per backend (no per-request TCP handshake). |
| **Frontend** | XSS fixes, keyboard nav, focus trap, local Tailwind CSS fallback. |
| **Infrastructure** | `docker-compose.prod.yml` with 2 gateways + nginx LB. |

### New environment variables (all optional)

| Variable | Purpose |
|---|---|
| `REDIS_URL` | Redis for cross-worker rate limiting. Falls back to in-process. |
| `PGBOUNCER_URL` | PgBouncer for connection pooling. Falls back to direct DB. |

### Rollback

```bash
# Restore from backup
docker exec -i llm-gateway-postgres psql -U gateway gateway_db < backup_main_auth.sql
git checkout main-auth
docker compose build && docker compose up -d
```

---

# Upgrade Guide: llm-secure-gateway → llm-gateway (Renamed)

This guide covers migrating from the original `llm-secure-gateway` to `llm-gateway`.

---

## Prerequisites

- Backup your existing database
- Note your current backend configurations
- Export API keys (they will need to be regenerated)

---

## Step 1: Database Migration

### Automated PostgreSQL 15 to 17 Upgrade

We provide ready-to-use scripts to effortlessly dump your data and upgrade the engine from PostgreSQL 15 to 17 safely.

```bash
# 1. Run the auto-upgrade script
./upgrade_pg_15_to_17.sh

# That's it! The script will automatically dump your PG15 database,
# swap the image in docker-compose, start PG17 on a fresh volume, and import your data!
```

### Manual Backup & Import Tools

If you want to manually migrate databases or create snapshots during your operation:

```bash
./dump_db.sh                      # Safely dumps gateway_db into a timestamped SQL file
./import_db.sh <backup_file.sql>  # Restores a SQL dump into the active postgres container
```

### Option A: Fresh Start (Recommended)

The v0.3.0 schema is significantly different. For a clean migration:

```bash
# Stop old gateway
docker compose down

# Remove old database (backup first!)
docker volume rm llm-secure-gateway_postgres_data

# Start v0.3.0
cd llm-gateway
docker compose up -d
```

### Option B: Manual Migration

If you need to preserve data, apply these SQL changes:

```sql
-- Add new tables
CREATE TYPE ownertype AS ENUM ('user', 'project');

CREATE TABLE owner (
    id VARCHAR PRIMARY KEY,
    type ownertype NOT NULL,
    name VARCHAR NOT NULL,
    email VARCHAR,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP
);

CREATE TABLE providerkey (
    id SERIAL PRIMARY KEY,
    owner_id VARCHAR REFERENCES owner(id) ON DELETE CASCADE,
    provider_id VARCHAR NOT NULL,
    encrypted_key VARCHAR NOT NULL,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP,
    UNIQUE(owner_id, provider_id)
);

-- Modify LLMBackend table
ALTER TABLE llmbackend
ADD COLUMN allowed_endpoints JSONB DEFAULT '[]';

-- Create indexes
CREATE INDEX idx_apikey_owner ON apikey(owner);
CREATE INDEX idx_apikey_prefix ON apikey(prefix);
CREATE INDEX idx_providerkey_owner ON providerkey(owner_id);
CREATE INDEX idx_providerkey_provider ON providerkey(provider_id);
```

---

## Step 2: Configuration Changes

### Environment Variables

| Old               | New                          | Notes                        |
| ----------------- | ---------------------------- | ---------------------------- |
| `OLLAMA_ENDPOINT` | Removed                      | Configure via Admin API      |
| `DATABASE_URL`    | Same                         | No change                    |
| -                 | `PHOENIX_COLLECTOR_ENDPOINT` | Phoenix telemetry endpoint   |
| -                 | `PHOENIX_API_KEY`            | Phoenix authentication       |
| -                 | `FERNET_KEY`                 | For encrypting provider keys |

### docker-compose.yml Changes

```yaml
# Old (llm-secure-gateway)
services:
  gateway:
    ports:
      - "6120:8000"

# New (llm-gateway)
services:
  gateway:
    ports:
      - "6130:8000"  # Different port to avoid conflicts
    environment:
      - PHOENIX_COLLECTOR_ENDPOINT=http://host.docker.internal:6006
      - PHOENIX_API_KEY=${PHOENIX_API_KEY:-}
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

---

## Step 3: Re-register Backends

Old backends need to be re-registered with new endpoint whitelisting:

### Old Way (V1)

```bash
curl -X POST http://localhost:6120/admin/backends \
  -H "Content-Type: application/json" \
  -d '{
    "name": "ollama",
    "base_url": "http://192.0.2.25:11434",
    "backend_type": "ollama",
    "models": ["llama3.2:latest"]
  }'
```

### New Way

```bash
# Login first
TOKEN=$(curl -s -X POST http://localhost:6130/auth/jwt/login \
  -d "username=admin@example.com&password=admin" | jq -r '.access_token')

# Register backend with endpoint whitelist
curl -X POST http://localhost:6130/admin/backends \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "ollama",
    "base_url": "http://192.0.2.25:11434",
    "backend_type": "ollama",
    "models": ["llama3.2:latest"],
    "allowed_endpoints": ["/api/chat", "/api/generate", "/v1/chat/completions"]
  }'
```

---

## Step 4: Create Owners

In latest v0.3.0 introduces the Owner concept. Create owners for your users/projects:

```bash
curl -X POST http://localhost:6130/admin/owners \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "my-project",
    "name": "My Project",
    "type": "project",
    "email": "project@example.com"
  }'
```

---

## Step 5: Regenerate API Keys

Old API keys are not compatible. Generate new ones:

```bash
curl -X POST http://localhost:6130/admin/keys \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "owner": "my-project",
    "scopes": ["chat"],
    "rate_limit_rpm": 60
  }'
```

---

## Step 6: Update API Endpoints

### Old Endpoints (V1)

```bash
# Chat completions
POST /v1/chat/completions
Authorization: Bearer sk-gateway-...
```

### New Endpoints (V2)

````bash
# Direct routing (explicit backend)
POST /direct/ollama/api/chat
X-API-Key: sk-gateway-...

# Dynamic routing (by provider)
POST /ollama/api/chat
X-API-Key: sk-gateway-...

```bash
# OpenAI-compatible (still supported)
POST /v1/chat/completions
Authorization: Bearer sk-gateway-...
````

> **For a full explanation of these routing strategies, see the [User Guide](USER_GUIDE.md).**

---

## Step 7: Optional - Set Provider Keys

If you want owners to use their own LLM API keys:

```bash
curl -X POST http://localhost:6130/admin/owners/my-project/keys \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "openai",
    "key": "sk-your-openai-key"
  }'
```

---

## Step 8: Verify Migration

Run the verification script:

```bash
# Inside container
docker exec -e GATEWAY_URL=http://localhost:8000 \
  llm-gateway-gateway-1 python3 /app/tests/verify_gateway.py v3
```

Or use the Admin UI at http://localhost:6130/auth/login/

---

## Breaking Changes Checklist

- [ ] Update `DATABASE_URL` if needed
- [ ] Re-register all backends with `allowed_endpoints`
- [ ] Create owners for existing users
- [ ] Regenerate all API keys
- [ ] Update client applications to use new endpoints
- [ ] Update authentication headers (`X-API-Key` or `Authorization`)
- [ ] Configure Phoenix telemetry (optional)
- [ ] Test all integrations

---

## Troubleshooting

### "Owner not found" errors

Create the owner first before creating API keys.

### "Endpoint not allowed" errors

Add the endpoint to the backend's `allowed_endpoints` list.

### Missing telemetry in Phoenix

Check `PHOENIX_API_KEY` and `PHOENIX_COLLECTOR_ENDPOINT` environment variables.

### 401 Unauthorized

- Verify API key is active
- Ensure correct header (`X-API-Key` or `Authorization: Bearer`)
- Check admin token hasn't expired

### Upstream `httpx.ReadError` / 502 Bad Gateway with Coding Agents

When upgrading from versions prior to 0.16.1, complex multi-turn coding agents (VS Code Copilot SDK, Cline, Roo Code) might encounter sudden connection resets on vLLM:
- **Solution**: The gateway automatically sanitizes conversation thinking fields and uses ASCII-safe JSON encoding (`ensure_ascii=True`) to avoid upstream tokenizer crashes. Ensure gateway is updated to `v0.16.2+`.

### Admin Tables Empty on Servers or Projects

If tables on `/admin/view/servers` or `/admin/view/projects` appear empty after an upgrade:
- **Solution**: Hard refresh your browser (`Ctrl+Shift+R` or `Cmd+Shift+R`) to bust cached JavaScript files from earlier versions. Asset URLs now feature dynamic cache busting `?v={{ asset_v }}`.

---

## Rollback Plan

If migration fails, restore your backup:

```bash
# Stop
docker compose down

# Restore old database backup
# ... your restore procedure ...

# Restart old gateway
cd ../llm-secure-gateway
docker compose up -d
```

---

## Support

For issues during migration:

1. Check logs: `docker logs llm-gateway-gateway-1`
2. Run verification: `python tests/verify_gateway.py v3`
3. Check Admin UI at `/ui/` for configuration issues
