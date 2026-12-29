# Observability

Added in v0.14.0. The gateway measures what it proxies (per-model traffic, token throughput,
time to first token, queue depth), reads the state of the model servers and GPUs behind it, and
sends the same numbers to three places: the admin page, Prometheus, and any OTLP-compatible
tool you choose.

Telemetry is configured by environment variables only. No credentials are stored in the
database.

## Architecture

```
            requests / streams (proxy routers)
                         │
                         ▼
   ┌───────────────────────────────────────────────┐
   │ COLLECT (in process, cheap, no network I/O)   │
   │  usage.py      tokens, TTFT, tok/s            │
   │  requests.py   waiting / generating, rps      │
   │  process.py    RSS, USS, threads, fds, tasks  │
   │  poller.py     model server /metrics, GPU     │ ── model servers every OBS_POLL_INTERVAL
   │                hosts (one overall deadline)   │    (5 s), GPU hosts every
   │                                               │    OBS_GPU_POLL_INTERVAL (2 s)
   └───────────────┬───────────────────────────────┘
                   │
                   ▼
   ┌───────────────────────────────────────────────┐
   │ STORE                                          │
   │  LiveStats: 10 s / 60 s rings, in-process      │
   │  Minute Rollups: _MinuteBucket (60 min buffer) │
   │  PostgreSQL: model_telemetry_rollup (UPSERT)  │
   │  Redis (only if REDIS_URL): obs:live:{replica} │
   │  TTL 10 s, merged by /live for multi-replica   │
   └───────┬───────────────────────┬───────────────┘
           │                       │
           ▼                       ▼
   EXPORT                    ADMIN & TELEMETRY UI
   /metrics (Prometheus)     /admin/observability
   OTLP sinks (OBS_EXPORTERS)  Timeframe selector (1s, 1m, 1h, 6h, 12h, 24h)
   server + GPU gauges         SSE stream (3 s) / History API
                             /admin/dashboard (24h traffic timeline)
```

Notes:

- The browser never talks to model servers or GPU agents. CSP allows `'self'` only, so every
  read goes through `/admin/observability/*`.
- Model servers and GPU hosts are polled in the gateway process. A black-holed backend cannot
  hold up the rest of the poll, because each tick has one overall deadline.
- Sinks are independent. A failing sink shows its last error on the Integrations tab and never
  blocks a request.

## Historical Timeseries & Aggregation Engine (v0.15.0)

Since v0.15.0, the gateway stores multi-scale historical telemetry for every model and server behind it, enabling long-range analysis across **1s (Live)**, **1m**, **1h**, **6h**, **12h**, and **24h** horizons.

### Rollup & Persistence Lifecycle
1. **In-Memory Ring Buffering**: Every request, token increment, and latency measurement updates `LiveStats` and appends to an in-memory `_MinuteBucket` keyed by `(server, model, minute)`.
2. **At-Least-Once PostgreSQL UPSERT**: On each background poll tick (`poller.py`), pending minute-rollup counters are snapshotted (`take` → `confirm` on commit success, `release` on failure) and flushed to the `model_telemetry_rollup` table using an atomic `ON CONFLICT (server, model, bucket_time) DO UPDATE` query. Counters stay in memory until the commit is confirmed, so a failed write (DB down, aborted transaction, unmigrated schema, container restart) is retried by the next flush instead of discarding that minute. A best-effort flush also runs on graceful shutdown so a redeploy doesn't lose the current minute. Since v0.24.5 — earlier builds cleared the in-memory buckets *before* the write, permanently losing a minute's telemetry on every flush failure (empty "1h" telemetry charts after a DB error or rebuild).
3. **Automated Pruning**: Telemetry records older than 30 days are automatically pruned during the flush cycle.
4. **Adaptive Downsampling**: The `GET /admin/observability/history` endpoint downsamples timeseries data into 24-48 clean buckets depending on the requested timeframe (1-minute buckets for 1h, 10-minute buckets for 6h, 15-minute buckets for 12h, 30-minute/1-hour buckets for 24h).

### History API Endpoints

- **`GET /admin/observability/history?timeframe={1s|1m|1h|6h|12h|24h|7d|30d}`**:
  Uses the tiered query planner (`<= 6h` → 1m `model_telemetry_rollups`, `<= 7d` → `model_telemetry_1h`, `> 7d` → `model_telemetry_1d`), merges any open in-memory minute without writing on read, and returns up to ~300 downsampled buckets per `(server, model)` (including total requests, tokens, TTFT avg/p50/p90, ITL, KV cache %, queue depth, and errors).
- **`timeframe=1s` is the live path**: it reads the in-memory `LiveStats` ring, not Postgres, and answers one `start_time`/`end_time` window of `bucket_interval_s: 1` — 60 rolling per-second points (`sec_offset` −59…0) for every `(server, model)` that is configured or currently carrying traffic, zero-filled when a configured model received nothing in the window. Because it never touches the rollup tables it costs nothing extra to poll and needs no retention budget, but it can only ever look back 60 seconds.
- **`GET /admin/observability/gpu-history?timeframe={1h|6h|24h|7d|30d}&host=&gpu_index=`**:
  Returns historical min/avg/max GPU utilization, VRAM %, temperature, power, XID/ECC maxima (`gpu_metrics_1m` / `gpu_metrics_1h`), and node host CPU/RAM/disk/net timeseries (`node_metrics_1m` / `node_metrics_1h`), merging open in-memory minute samples.
- **`GET /admin/dashboard/traffic-24h`**:
  Returns aggregated timeline buckets of request volume, token throughput, and latency distribution powering the executive dashboard timeline via the tiered rollup planner.
- **Internal LLM calls appear in `GET /admin/observability/traces` with `kind="internal"`**: when the gateway is itself a client of its backends -- vision bridge image descriptions, audio bridge STT/TTS, recovery replays (image-free, empty-reply, context compression) and report narration -- each call is recorded as a `RequestTrace` with `kind: "internal"`, its `gateway.<component>` phase, status, duration and token usage.
  Proxy-served client traffic keeps `kind: "model"`; the traces table can filter by kind, so gateway self-inflicted load is no longer invisible.
  Recording lives in `observability/internal_llm.py` (`record_internal_llm_call`) and is best-effort: a telemetry failure never reaches the user's reply.

### Model Telemetry Deep-Dive Modal
Clicking any model row on the **Observability** page opens a multi-chart diagnostic modal:
1. **Traffic & Throughput**: Request volume and requests-per-second (RPS) over time.
2. **Latency Distribution**: P50/P90 Time-to-First-Token (TTFT) and Inter-Token Latency (ITL).
3. **Token Volume**: Prompt vs. Completion token breakdown.
4. **Server & GPU Telemetry**: Concurrency, KV cache usage, and VRAM attribution.

### Deployment efficiency: prefix cache & speculative decoding

Two **Prefix cache** and **Spec decode** columns answer "is the optimization this
model was deployed with actually paying off?" — derived at scrape time from each
engine's own counters (vLLM and vLLM routers; llama.cpp/Ollama explain they publish none):

- **Prefix cache %** — prompt-prefix hit ratio vLLM is serving (from
  `vllm:prefix_cache_queries/hits`, or the router's per-engine `gpu_prefix_cache_hit_rate`
  gauge when counters are absent). A healthy chat workload usually sits at 30%+; near 0%
  means keys aren't aligning (variable content early in the prompt) or prefix caching was
  switched off. The live cell shows the ratio over the *last scrape window*, so it
  reflects current traffic, not since-engine-start history; hovering a model row that
  reports cumulative-only still shows that.
- **Spec decode %** — accepted/draft token ratio when the engine runs with
  `--speculative-config`. A dash is explained: either speculation is off (no counters)
  or enabled but no drafting traffic yet. The tooltip adds mean acceptance length
  (tokens accepted per drafting round, windowed) — the number that predicts speedup.
- Both ratios also roll into minute history (`eff_prefix_hit_pct` / `eff_spec_accept_pct`
  in the history API and the deep-dive chart), averaged over the scrapes that actually
  reported them. Old rows pre-migration simply have no efficiency samples.
- When a GPU **agent** is attached to the host, the gateway also knows what each engine
  was *launched* with: the agent parses `--enable-prefix-caching`,
  `--no-enable-prefix-caching` and the `--speculative-*` flags out of engine command
  lines (`deploy_flags` in `/v1/gpu`, also exported as
  `llm_gpu_engine_prefix_caching_enabled` / `llm_gpu_engine_speculative_decoding_enabled`
  on the agent's `/metrics`). That turns a counters-less dash into a precise answer:
  *"enabled at launch, but this vLLM build publishes no counters (version skew)"* vs.
  *"disabled at launch (`--no-enable-prefix-caching`)"*, and flags a launch with
  `--speculative-config` whose engine emits no acceptance counters.

## Turning it on

| Variable | Default | What it does |
|---|---|---|
| `OBS_EXPORTERS` | empty | Comma-separated presets to send to, e.g. `langfuse,phoenix`. Empty means no OTLP export. |
| `ENABLE_TELEMETRY` | `false` | Backward-compatible switch for the Phoenix path. Still works without `OBS_EXPORTERS`. |
| `PHOENIX_PROJECT_PER_TENANT` | `true` | When true, groups traces into `gateway-<project>-<provider>` in Phoenix; when false, routes all traces to `PHOENIX_PROJECT_NAME`. |
| `OBS_METRICS_TOKEN` | empty | If set, `/metrics` requires `Authorization: Bearer <token>` (exact `Bearer ` prefix). If unset, `/metrics` returns 403 unless `OBS_METRICS_ALLOW_ANONYMOUS=true`. |
| `OBS_METRICS_ALLOW_ANONYMOUS` | `false` | Serves `/metrics` without a token when `OBS_METRICS_TOKEN` is unset. Logs a startup warning; keep the port on a private network. |
| `OBS_POLL_INTERVAL` | `5` | Seconds between model-server polls (minimum 1). |
| `OBS_GPU_POLL_INTERVAL` | `2` | Seconds between GPU host polls. The agent answers `/v1/gpu` from its cache in milliseconds, so GPUs refresh faster than model servers without extra load. Clamped to `OBS_POLL_INTERVAL`; set it equal to disable the fast tick. |
| `OBS_INSTANCE_ID` | hostname | Stable name for this replica in the UI and as `service.instance.id`. |
| `OBS_PROMETHEUS` | `true` | Serves `/metrics`. `false` makes it return 404. Independent of `ENABLE_TELEMETRY`. |
| `OBS_METRICS_INTERVAL_S` | `60` | How often OTLP sinks export metrics (minimum 1 s). |
| `OBS_FORCE_STREAM_USAGE` | `false` | For vLLM and llama.cpp streams, adds `stream_options.include_usage` so exact token counts arrive. It adds one extra `choices: []` chunk the client did not ask for, which is why it is opt-in. |
| `REDIS_URL` | empty | With several gateway replicas, the admin page merges live stats from all of them (scope `cluster`), and `obs:leader` elects a single scraper/alert/rollup leader (the holder must also hold the Postgres advisory lock). Pushed GPU/node snapshots are shared through `obs:push_host:<name>` / `obs:push_node:<name>` (60 s TTL). Without it the scope is `replica`. See [SCALING.md](SCALING.md). |
| `GPU_AGENT_TOKEN` | empty | Legacy shared bearer token the gateway sends to pull-mode GPU agents (set the same value on the agent host). Push hosts use per-host tokens generated in **System › Data sources**. |
| `OBS_RETENTION_1M_DAYS` | `7` | Retention in days for 1-minute model rollups (`model_telemetry_rollups`). Must exceed 1h rollup lag (`>= 1`). `0` keeps the data forever (2.2.0; before, `0` crashed the retention loop). The same applies to every `OBS_RETENTION_*` value below. |
| `OBS_RETENTION_1H_DAYS` | `90` | Retention in days for 1-hour model/GPU/node rollups (`model_telemetry_1h`, `gpu_metrics_1h`, `node_metrics_1h`). Must exceed 1d rollup lag (`>= 2`). |
| `OBS_RETENTION_1D_DAYS` | `400` | Retention in days for 1-day model rollups (`model_telemetry_1d`). |
| `OBS_RETENTION_GPU_1M_DAYS` | `3` | Retention in days for 1-minute hardware rollups (`gpu_metrics_1m`, `node_metrics_1m`). |
| `OBS_RETENTION_INCIDENTS_DAYS` | `90` | Retention in days for resolved `alert_incidents` (firing incidents are never pruned). |
| `OBS_PUSH_INTERVAL_S` | `5` | Recommended push cadence (seconds) returned to agents in `POST /api/v1/agents/ingest`. |
| `GPU_AGENT_PUSH_URL` | empty | *(Agent 2.1.0+)* Gateway ingest URL (e.g. `https://gateway/api/v1/agents/ingest`). Enables push thread alongside pull endpoints. |
| `GPU_AGENT_PUSH_TOKEN` | empty | *(Agent 2.1.0+)* Per-host Bearer token minted in **System › Data sources** for push authentication. |
| `GPU_AGENT_PUSH_INTERVAL` | `5.0` | *(Agent 2.1.0+)* Seconds between gzipped batch pushes. |
| `GPU_AGENT_PUSH_BATCH_MAX` | `30` | *(Agent 2.1.0+)* Maximum samples included per push POST (payload limit 256 KB compressed). |
| `GPU_AGENT_SPOOL_DIR` | `llm-gpu-agent-spool-<uid>` in the system temp dir | *(Agent 2.1.0+; per-user default and `0700` / `0600` modes since 2.2.0)* On-disk FIFO spool directory used during gateway outages. A symlinked or foreign directory is refused and a private one is used instead. |
| `GPU_AGENT_SPOOL_MAX_BYTES` | `10485760` | *(Agent 2.1.0+)* Maximum on-disk spool size (10 MB) before oldest batches are evicted. |

Sink variables are listed per tool below. Each preset reads only its own variables, and a
missing required variable is logged and skipped. It does not stop the gateway.

## Export presets

Set `OBS_EXPORTERS` to one or more names. Each preset sends traces and/or metrics over OTLP/HTTP.

| Preset | Target | Required variables | Optional variables (default) |
|---|---|---|---|
| `phoenix` | Self-hosted Arize Phoenix | `PHOENIX_COLLECTOR_ENDPOINT` (`http://localhost:6006`), `PHOENIX_API_KEY` if auth is on | `PHOENIX_PROJECT_NAME` (`llm-gateway`), `PHOENIX_PROJECT_PER_TENANT` (`true`) |
| `phoenix` (Phoenix Cloud) | app.phoenix.arize.com | `PHOENIX_COLLECTOR_ENDPOINT`, `PHOENIX_API_KEY` | `PHOENIX_PROJECT_NAME`, `PHOENIX_PROJECT_PER_TENANT` (`true`) |
| `phoenix` (Arize AX) | Arize AX | `ARIZE_SPACE_ID`, `ARIZE_API_KEY` | `ARIZE_OTLP_ENDPOINT` (`https://otlp.arize.com/v1/traces`) |
| `langfuse` | Langfuse (cloud or self-hosted) | `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | none. Sent as Basic auth. |
| `langsmith` | LangSmith | `LANGSMITH_API_KEY` | `LANGSMITH_ENDPOINT` (`https://api.smith.langchain.com`), `LANGSMITH_PROJECT` (`llm-gateway`) |
| `openobserve` | OpenObserve | `ZO_URL`, `ZO_USER`, `ZO_TOKEN` | `ZO_ORG` (`default`), `ZO_STREAM` (`default`). Sent as Basic auth. |
| `signoz` | SigNoz Cloud | `SIGNOZ_INGESTION_KEY` | `SIGNOZ_REGION` (`us`) |
| `signoz` (self-hosted) | SigNoz OTel collector | `SIGNOZ_OTLP_ENDPOINT` (`http://localhost:4318`) | none |
| `grafana` | Grafana Cloud OTLP | `GRAFANA_OTLP_ENDPOINT`, `GRAFANA_OTLP_INSTANCE_ID`, `GRAFANA_OTLP_TOKEN` | none. Sent as Basic auth. |
| `grafana` (local) | Local Alloy or OTel collector | `GRAFANA_OTLP_ENDPOINT` (`http://localhost:4318`) | none |
| `datadog` | Datadog Agent (OTLP ingest) | `DD_OTLP_ENDPOINT` (`http://localhost:4318`) | none. The agent holds the API key. |
| `honeycomb` | Honeycomb | `HONEYCOMB_API_KEY` | `HONEYCOMB_ENDPOINT` (`https://api.honeycomb.io`) |
| `newrelic` | New Relic | `NEW_RELIC_LICENSE_KEY` | `NEW_RELIC_OTLP_ENDPOINT` (`https://otlp.nr-data.net`) |
| `elastic` | Elastic APM / Elastic Cloud OTLP | `ELASTIC_OTLP_ENDPOINT`, `ELASTIC_API_KEY` | none |
| `otlp` | Any OTLP/HTTP collector | `OTEL_EXPORTER_OTLP_ENDPOINT`, or the per-signal `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` / `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | `OTEL_EXPORTER_OTLP_HEADERS` (standard `k=v,k=v` form) |

Example:

```bash
OBS_EXPORTERS=langfuse,grafana
LANGFUSE_HOST=https://cloud.langfuse.com
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
GRAFANA_OTLP_ENDPOINT=https://otlp-gateway-prod-eu-west-2.grafana.net/otlp
GRAFANA_OTLP_INSTANCE_ID=123456
GRAFANA_OTLP_TOKEN=glc_...
```

Presets marked "verify" in the `presets.py` docstring are the least certain: their endpoint paths or
headers follow the vendor docs but were not checked against a live service. Confirm them against a
live collector before you rely on them.

To check a preset, set `OBS_EXPORTERS`, restart the gateway, send one streaming and one
non-streaming request, then look at the Integrations tab. `last_ok` should update within a
minute, and `failed` should stay at zero.

## Content capture & retention tiers (v0.19.0)

What trace/span content the gateway keeps is governed by two environment
variables, following the OTel GenAI semantic-convention stance that capturing
prompts and completions is explicitly opt-in:

| `OBSERVABILITY_CAPTURE_LEVEL` | Captures |
| :--- | :--- |
| `metadata` (default) | Model, token counts, latency, status — never prompt or completion text |
| `redacted` | Content after pattern redaction (keys, emails, IDs), truncated to `OBSERVABILITY_MAX_CONTENT_CHARS` (default 2000) |
| `full` | Full content, truncated |

Retention sweeps delete observability data per tier on a background loop
(or on demand via `POST /admin/retention/run`): `RETENTION_DAYS_TRACES`
(agent runs/steps + spans, default 90), `RETENTION_DAYS_SPEND_METRICS`
(rollups, default 0 = keep forever), and `RETENTION_DAYS_AUDIT` (audit log,
default 0 — audit entries are compliance evidence, keep them unless you have
a policy that says otherwise).

## The admin pages (v2.1+)

Observability is split into the **Observe** group (manager+; Alerts requires admin + `alert_center`) and **System › Data sources** (managers read-only, admins write). Bookmarks to `/admin/observability`, `/observability?tab=...`, or `/app/...` redirect automatically.

| Page / Route | Content | Writes (admin) |
|---|---|---|
| **Observe › Models** (`/observe/models`) | Fleet KPIs, per-model board (worst first) with Groups toggle, click-through to `/observe/models/<server>/<model>` multi-chart drill-down (TTFT, ITL, KV%, queue, tok/s across `1s / 1h / 6h / 24h / 7d / 30d`) | none |
| **Observe › Reports** (`/reports`) | Server / model / GPU / node tables for `1h`, `24h`, `7d`, `30d` or a custom date-and-time window, a MiB / GB / GiB memory toggle, and a PDF download narrated by a model you pick from the configured generators (falls back to tables-only). See [API_REFERENCE.md § Reports](API_REFERENCE.md#reports-v210) | none (read-only) |
| **Observe › Infrastructure** (`/observe/infrastructure`) | Control center (`fleet`), GPUs (with 1h–30d history), Nodes (with CPU/RAM/disk/net history), Deployments (engines, Docker, K8s + Conman links), Gateway process metrics, Port direct access traces (`port-access`, excludes gateway self/egress traffic & registered-server GPU noise by default) | tracemalloc toggle |
| **Observe › Traces** (`/observe/traces`) | Live in-memory request waterfall + Agent intelligence runs, execution waterfall & anomaly comparisons | none |
| **Observe › Alerts** (`/observe/alerts`) | Firing/resolved incidents, alert rule editor & dry-run test, Com0 notification inbox | rules, Com0 settings, ack, inbox ops |
| **Audit › SecOps** (`/audit?tab=secops`) | Correlated AI security incident timelines, severity/status filters, status transitions & notes | incident status updates (manager+) |
| **System › Conman** (`/conman`) | Dedicated Conman (`deziss/conman`) stack dashboard (`Stacks` with per-server filtering, `Servers & containers`, `Kubernetes & Swarm`, `Configuration`) | stack/container/K8s/Swarm/config actions (admin) |
| **System › Data sources** (`/data-sources`) | GPU hosts (`pull`/`push` mode + per-host token minting), Node hosts, Kubernetes clusters, Export integrations, Conman orchestrator config (`/data-sources?tab=port-access` redirects to `/observe/infrastructure?tab=port-access`) | host/cluster/integration/Conman CRUD |

Every percentage appears with its absolute value. A missing value is shown as `—`.

The scope badge says `replica` or `cluster`. With `REDIS_URL` set, `cluster` means the numbers are merged across replicas and a single elected leader handles target scraping, alert evaluation, and the 1 h / 1 d rollups. Since 2.2.0 every replica does its own work on data it received: it flushes its own GPU and node 1-minute aggregates (the upserts merge weighted averages), flushes its own model counters, and overlays pushed GPU/node snapshots read from Redis (`obs:push_host:*`, `obs:push_node:*`, 60 s TTL). A replica that sees shared Redis state change advances its live stream. Without Redis the leader is elected by the Postgres advisory lock alone. Multi-replica layout and verification: [SCALING.md](SCALING.md).

Live updates use `LiveHub` topic-filtered SSE streams (`/admin/observability/stream?topics=...`) emitting incremental `patch` frames plus periodic 30 s `snapshot` frames and `Last-Event-ID` resync (15 s heartbeats). Since 2.2.0 each SSE event `id:` is `<epoch>.<rev>`, where `epoch` is random per process. A `Last-Event-ID` from another process (after a restart or a reconnect to another replica) does not match and gets a full snapshot, not a patch against the wrong base. The frontend buffers updates via `requestAnimationFrame` with structural sharing and falls back to 5 s polling if SSE disconnects. Each page displays `"Updated Ns ago"`, turning amber when stale (`> 3×` interval).

**Observe › Models** and the model drill-down also carry a `1s` range (v2.1.0): it hits `history?timeframe=1s`, redraws the 60 per-second buckets, and re-polls every second while it is selected. It is the only range that polls; the others refetch on navigation. The dashboard's **Refresh** selector minuses the same idea one level up — `Off / 10s / 30s / 1m / 5m / 15m` with `10s` as the default, and every non-off cadence held to the 10 s server-side floor documented in [API_REFERENCE.md](API_REFERENCE.md#dashboard-data-endpoints).

On a phone the sidebar becomes a drawer, so the top bar carries the brand; on `lg` and wider the sidebar has a collapse control that leaves an icon rail (state remembered in `localStorage` under `nav.collapsed`). The top bar uses a **single-click theme toggle** button that cycles `light` → `dark` → `system` (replacing the 3-button segmented control). To keep small viewports uncluttered, the top-bar **Docs** and **Help** shortcuts (including the Help shortcut on `/guides`) and the sidebar **Resources** group render on `lg+` screens only (`hidden lg:inline-flex` / `hidden lg:block`).

### tracemalloc

tracemalloc records every Python allocation with its traceback. Turning it on adds roughly
10-30% CPU overhead. Use it briefly to find a leak, then turn it off. It is off by default,
and only admins can toggle it.

### Agent Runs: making your app's traffic show up

The Agent Runs tab groups requests into runs. A request is attributed when it carries
**a session identifier and an agent name**. In priority order:

1. **Headers** (first-class, what `llm-gateway-sdk` sends): `x-llm-gateway-session-id`
   (or `x-llm-gateway-run-id`), optionally `x-llm-gateway-agent` and
   `x-llm-gateway-parent-agent`. The older `x-deziss-*` spellings of these four headers
   are still accepted for clients built before the rename.
2. **Body fields**: OpenAI-style `user` or `metadata.session_id` / `metadata.user_id`.
   The agent name is auto-detected from `User-Agent` (claude-code, cursor, cline,
   aider, copilot, continue, opencode, langchain, llamaindex) or sent as
   `x-llm-gateway-agent`.
3. **Per-API-key fallback (opt-in)**: with `AGENT_RUN_FALLBACK_KEYS=true`, traffic from a
   known API key that sends no identifiers at all is folded into a rolling run per
   (key, agent) for `AGENT_RUN_FALLBACK_WINDOW_MIN` minutes (default 60). Use this for
   coding apps where you can't change the client; without it, unattributed requests are
   intentionally not grouped (no noise). Anonymous traffic never gets a fallback run.

Minimal examples:

```bash
curl -H "Authorization: Bearer $KEY" -H "x-llm-gateway-session-id: my-app-session-1" \
     -H "x-llm-gateway-agent: cursor" \
     -d '{"model":"llama-3.1-8b","messages":[{"role":"user","content":"hi"}]}' \
     http://localhost:8000/v1/chat/completions
```

or in any OpenAI-compatible client add `"user": "my-app-session-1"` to the request body.

Runs stop being "active" after 5 minutes without new steps; the status is derived when
the list is read, so idle runs never look stuck.

### Trace Pipeline Strip (`GET /admin/observability/agents/health`)

At the top of **Observe › Traces**, the **Trace pipeline** strip polls `GET /admin/observability/agents/health` every 15 s (manager+ role) to expose live in-memory `AgentRecorder` health:

- `obs_mode` — active observability entitlement mode (`full`, `live`, or `off`)
- `queue_depth` / `max_queue` — buffered agent steps awaiting DB flush
- `active_runs` — runs tracked in memory
- `steps_flushed_total`, `last_flush_count`, `last_flush_at` — flush progress
- `steps_dropped`, `flush_errors` — highlighted in red when non-zero
- `fallback_keys_enabled`, `fallback_window_min` — whether per-API-key fallback grouping is active

### Agent Insights: baselines, anomalies, leaderboards

The **Insights** block on the Agents tab interprets runs instead of just listing them
(`GET /admin/observability/agent-insights`, all bounded queries over `agent_steps`):

- **Anomalies** — four policy detectors over stored steps: repeated-step loops, error
  bursts, stalled runs (idle gap vs the run's own median step gap) and cost spikes
  (≥5x the agent's median run cost). Chips link straight to the run's waterfall, and each
  expanded run shows `dur / cost / tokens` ratios against the agent's trailing baseline
  (`GET /admin/observability/agent-runs/{id}/compare`; robust log-space median ± MAD,
  needs ≥20 runs of history or it stays silent).
- **Alerts** — the same detectors raise synthetic alert rules (`agent_loop`,
  `agent_error_burst`, `agent_stuck`, `agent_cost_spike`) on every poll tick; incidents
  open and auto-resolve through the normal alerts pipeline. Set
  `AGENT_ANOMALY_ALERTS=false` to disable just this source.
- **Leaderboards** — tool/MCP reliability ordered by Wilson lower bound (a tool that
  succeeded 19/20 outranks one that got lucky 1/1), spend per agent with cost per
  *completed* run and wasted spend on failed runs, and model reliability per agent.
  Every board states its minimum sample; below it, no ranking is shown.

## Prometheus `/metrics`

`GET /metrics` on the gateway port (8000 in the container; 6130 on the default host mapping)
exposes the OpenTelemetry instruments in Prometheus text format. Set `OBS_METRICS_TOKEN` and
send `Authorization: Bearer <token>`; with no token the endpoint answers 403 unless
`OBS_METRICS_ALLOW_ANONYMOUS=true`. The route is public to the auth middleware, and the token
is its only guard.

```bash
curl -s -H "Authorization: Bearer $OBS_METRICS_TOKEN" http://localhost:6130/metrics | grep llm_gateway_model
```

`prometheus/prometheus.yml` scrapes the gateway and the GPU agents. The Grafana dashboard
(`grafana/llm-gateway-dashboard.json`) and alert rules (`grafana/alerts.yml`) use only the names
below.

## GPU agent

The gateway cannot see GPU memory per process from the outside. The GPU agent runs on each GPU
host and exposes `llm_gpu_*` metrics on port 9835. It also reports the process list with the
model each process serves.

### Install with Docker

```bash
docker run -d --name gpu-agent --restart unless-stopped \
  --gpus all \
  --pid=host \
  -e GPU_AGENT_TOKEN=change-me \
  -p 9835:9835 \
  <your-registry>/llm-gateway-gpu-agent:1.0.0
```

- `--pid=host` lets the agent map a GPU process ID to the container or server that owns it. Without
  it you still get the totals, but no process-to-model attribution.
- `--gpus all` requires the NVIDIA Container Toolkit. For AMD use `--device=/dev/kfd --device=/dev/dri`
  instead.
- Set the same `GPU_AGENT_TOKEN` in the gateway's environment.

### Install with systemd

Run the agent as a service with the same flags, using `Restart=always`, and point the gateway at
`http://<gpu-host>:9835` (the agent serves `/healthz` and `/v1/gpu`). Keep port 9835 on a private network.

### Other exporters

If you cannot run the agent, use an existing exporter and register its host with the matching
source on the GPUs tab:

| Exporter | Source value | Per-process data |
|---|---|---|
| This project's GPU agent | `agent` | Yes |
| NVIDIA DCGM exporter | `dcgm` | Usually no |
| nvidia_gpu_exporter | `nvidia_smi_exporter` | Usually no |
| AMD exporter | `amd_exporter` | Depends on the exporter |

When the exporter has no per-process data, the GPUs tab shows
"n/a — exporter has no per-process data". Attribution then falls back to the host total.

### Do I need the agent?

- Only for per-process VRAM and model attribution, which is what the Groups tab uses for
  "per-process" and what the per-process panels in Grafana need.
- For totals alone (utilisation, VRAM used/total, temperature, power), DCGM or nvidia_gpu_exporter is
  enough. Register the host with the matching source.
- To attribute a whole GPU to one server, pin it on the GPUs tab (`gpu_attribution: pinned`). That
  works with any source and needs no agent.

## Inference engines, Docker and Kubernetes deployments

The **Deployments** tab on the observability page shows where every model is deployed and whether
that deployment is healthy, from three sources: model servers the gateway scrapes directly, inference
containers that GPU agents find in Docker, and workloads on registered Kubernetes clusters.

### Supported engines

Pick the engine as the model server's **Server type**. All of them are routed as OpenAI-compatible
servers; the type decides where the poller reads metrics. `custom` (Other OpenAI-compatible), `nim`,
`kserve`, `xinference` and `localai` detect the engine from the metric names they find, so a NIM
that wraps vLLM shows vLLM's full metric set.

| Engine | Server type | Metrics source | Turn metrics on |
|---|---|---|---|
| vLLM / production-stack router | `vllm` | `<server>/metrics` (`vllm:*`) | on by default |
| Ray Serve, Ray Serve LLM | `ray-serve` | **Metrics URL** = Ray metrics export port (`ray_serve_*`, `ray_vllm_*`); **Ray dashboard URL** for app/deployment status | `ray start --metrics-export-port=8080` (KubeRay sets a metrics port on every node); Serve LLM engine metrics on by default since Ray 2.51 (`log_engine_metrics`) |
| SGLang | `sglang` | `/metrics` (`sglang:*`) | `--enable-metrics` |
| Hugging Face TGI | `tgi` | `/metrics` (`tgi_*`) | on by default |
| NVIDIA Triton (+ TensorRT-LLM backend) | `triton` | `:8002/metrics` (`nv_inference_*`, `nv_trt_llm_*`) | on by default; set Metrics URL if remapped |
| TensorRT-LLM `trtllm-serve` | `triton` | `/prometheus/metrics` (`trtllm_*`) | see TensorRT-LLM docs |
| LMDeploy | `lmdeploy` | `/metrics` (`lmdeploy:*`) | `--enable-metrics` |
| llama.cpp | `llamacpp` | `/metrics` or `/slots` | `--metrics` |
| Ollama | `ollama` | `/api/ps` | always |
| NVIDIA NIM, KServe, Xinference, LocalAI, other | `nim`, `kserve`, `xinference`, `localai`, `custom` | `/metrics`, auto-detected | engine-specific |

Ray Serve notes:

- Ray exports metrics **per node**. Put one URL per node in Metrics URL, comma-separated
  (`http://head:8080, http://worker-1:8080`), or point it at a Prometheus federation endpoint.
- The dashboard URL (`http://head:8265`) adds authoritative status, replica states and failure
  messages from `GET /api/serve/applications/`. Either URL alone is enough to monitor; both is best.
  With neither set, the gateway tries the dashboard on the server's own host at `:8265`.
- Replicas: each deployment shows running/target replicas, replicas in other states (starting,
  recovering, stopping) and the node IPs they run on (from the dashboard's replica list, at most 32
  per deployment). Model servers lists the same total in its **Replicas** column.
- Each application and deployment appears under its server on the Deployments tab with status,
  healthy/target replicas, ongoing and queued requests, request and error rates, and mean latency.
  With Ray Serve LLM the Models tab also gets per-model KV cache, token rates and prefix-cache ratio.
- Deployed models are populated from `ray_vllm*` per-model metrics, dashboard
  `deployment_config.user_config` (`model_id` / `model_name` / `model`), non-proxy deployment names,
  or a best-effort `GET /v1/models` probe. On GPU hosts, the agent also attributes
  `ray::ServeReplica:<app>:<deployment>` processes to their app/deployment models.

Metric names drift between engine releases, so every lookup accepts the documented alternatives. A
blank cell carries a tooltip explaining what the engine does not publish.

### Docker-deployed models

The GPU agent can list inference containers through the Docker Engine API (read-only). It is
opt-in: mount the socket read-only into the agent container and leave `GPU_AGENT_DOCKER=auto`:

```yaml
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    group_add: ["<gid of the docker group on the host>"]
```

The agent runs as a non-root user (uid 10001), so it reads the socket only through the group in
`group_add`. The compose files set it from `DOCKER_GID` (default `999`). When the host's socket
belongs to another group, Data sources shows `Docker discovery: <host>: PermissionError on
/var/run/docker.sock: socket group is 998, agent is not in it; set DOCKER_GID=998 and recreate the
agent`. Fix it on that host:

```bash
stat -c %g /var/run/docker.sock        # the socket's group id
echo "DOCKER_GID=<that id>" >> .env
docker compose --profile gpu up -d --force-recreate llm-gpu-agent
```

If the group already matches, the message points at SELinux/AppArmor instead
(`security_opt: ["label=disable"]` on the agent service).

> **Security:** the Docker socket is root-equivalent on the host even when mounted read-only. Only
> enable this on hosts where the agent is trusted. The agent never copies container environment
> variables (they hold HF tokens and API keys); the model name comes from the command line.

Each container reports engine, model, image and tag, state and health, restart count, OOM kill, exit
code, published ports, GPU devices and its compose project/service. GPU processes inside a container
are attributed to it.

The agent compose services use `network_mode: host`: the agent probes engines on `127.0.0.1`, which
inside a bridge network is the agent's own loopback, so engine discovery found nothing. Register the
host on the GPUs tab as `http://<gpu-host>:9835` (or `http://host.docker.internal:9835` when the
gateway runs in Docker on the same machine).

### Kubernetes-deployed models

The gateway does not run on, or deploy to, these clusters. Register a cluster on the Deployments tab
(admin) with a read-only service-account token; the gateway lists inference workloads every
`OBS_K8S_POLL_INTERVAL` seconds (default 30):

- **Custom resources** when installed: KServe `InferenceService`, KubeRay `RayService` (Serve
  application/deployment status from its status), NVIDIA `NIMService`, `LeaderWorkerSet`.
- **Plain pods** whose image or command line names an engine (vLLM, SGLang, TGI, Triton, TensorRT-LLM,
  LMDeploy, Ollama, NIM, llama.cpp, Xinference, LocalAI, Ray), grouped by Deployment / StatefulSet.
- Per workload: desired vs ready replicas, restarts and restarts since the last check, last
  termination reason (`OOMKilled`), waiting reason (`CrashLoopBackOff`, `ImagePullBackOff`),
  unschedulable pods (e.g. insufficient `nvidia.com/gpu`), GPUs requested, nodes, CR readiness.
- **Engine metrics** from every ready pod through the API-server proxy
  (`/api/v1/namespaces/<ns>/pods/<pod>:<port>/proxy/metrics`), parsed like a directly configured
  server and summed per workload. Untick "Read engine metrics" to skip this.
- A model server whose URL host is a workload's Service DNS name (or KServe URL) shows that
  workload's health next to it.

Use `in-cluster` as the API URL when the gateway itself runs inside the cluster (it then uses the
pod's mounted service account).

Read-only RBAC for the token:

```yaml
apiVersion: v1
kind: ServiceAccount
metadata: {name: llm-gateway-observer, namespace: kube-system}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: llm-gateway-observer}
rules:
  - apiGroups: [""]
    resources: [pods, services]
    verbs: [get, list]
  - apiGroups: [""]
    resources: [pods/proxy]      # engine /metrics; drop to disable metrics reads
    verbs: [get]
  - apiGroups: [apps]
    resources: [deployments, statefulsets]
    verbs: [get, list]
  - apiGroups: [serving.kserve.io]
    resources: [inferenceservices]
    verbs: [get, list]
  - apiGroups: [ray.io]
    resources: [rayservices, rayclusters]
    verbs: [get, list]
  - apiGroups: [apps.nvidia.com]
    resources: [nimservices]
    verbs: [get, list]
  - apiGroups: [leaderworkerset.x-k8s.io]
    resources: [leaderworkersets]
    verbs: [get, list]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: {name: llm-gateway-observer}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: llm-gateway-observer}
subjects: [{kind: ServiceAccount, name: llm-gateway-observer, namespace: kube-system}]
```

```bash
kubectl apply -f observer-rbac.yaml
kubectl -n kube-system create token llm-gateway-observer --duration=8760h   # paste into the UI
```

Scope it with a namespaced `Role`/`RoleBinding` per namespace instead, and list those namespaces on
the cluster, if cluster-wide read is too broad. Missing permissions show as warnings on the cluster
badge rather than failing the refresh.

### Alerts

Three default rules (Alerts tab, editable): **Model deployment unhealthy** (k8s workload down or
degraded, Ray Serve deployment `UNHEALTHY`/`DEPLOY_FAILED`, Docker container restarting, unhealthy or
exited non-zero, for 2 minutes), **Model deployment restarting**, and **Model container OOMKilled**.

## Port Access & Direct Traces (v1.0.0–v3.3.0)

> **UI location:** **Observe › Infrastructure › Port direct access traces** (`/observe/infrastructure?tab=port-access`). The legacy `/data-sources?tab=port-access` route automatically redirects here (`range=1h`) for backward compatibility.

A model-serving port is a plain HTTP endpoint on the network: anyone who can open
a TCP connection to it gets the model with no auth, no budget and no audit —
straight to the port or through nginx. The Port Access panel answers *who hits
that port, when, from which address, and which API key the gateway says they
are*, so traffic that bypassed the gateway becomes visible instead of invisible.

How it works:

1. The GPU agent watches the ports it discovers engines on (plus
   `GPU_AGENT_WATCH_PORTS`) and counts every *new* connection per requester IP
   with timestamps. It reads the kernel socket table only — never payloads.
   See `agent/README.md` for the flags and workload provenance
   (container/pod/host detection).
2. The gateway keeps an in-memory **URL ledger**: every upstream URL it routed
   to, tagged with the calling key hash, owner, model and the client IP it saw
   (shared across replicas via Redis `gw:url_ledger` when `REDIS_URL` is set).
3. `/admin/observability/port-access` (manager or admin) joins the two. Each
   requester IP on each watched port gets a verdict — `gateway`,
   `trusted_proxy`, `trusted_by_agent`, `local`, or `unexplained` — with token
   details (key prefix, owner, model, count, last seen) attached by IP match, or
   labelled as port-level candidates when no IP match exists. The panel shows
   the same, host by host, alongside a **Deployed model servers · Nginx & direct port map**
   cross-checked against Docker and Kubernetes workloads.
4. **Background & live trace recording (`DirectPortTraceStore`)**: `record_background_snapshot`
   runs on every poller tick (`observability/collect/poller.py`) and agent push ingest
   (`observability/ingest.py`), as well as during live `/admin/observability/port-access`
   requests, so bypass traffic is captured even when no browser tab is open.
   - New direct/unexplained peer hits (`direct_port_hit`, `active_socket`) and unattributed
     GPU load events (`unattributed_gpu_load`, when GPU utilization is `>= 80%` with
     `in_flight=0`, `tok/s < 5`, and no routed URL ledger hits in the window) are stored
     in `DirectPortTraceStore` (thread-safe ring buffer, max `500` entries, deduplicated
     with `PORT_ACCESS_TRACE_COOLDOWN_S`, default `15`s).
   - When `REDIS_URL` is set, recorded traces are mirrored asynchronously to Redis list
     `gw:port_access:traces` (`LPUSH` + `LTRIM 0 499`) and merged on read by
     `GET /admin/observability/port-access/traces` and `GET /admin/observability/port-access`
     (`traces` array + `totals.direct_traces`).
   - Unexplained hits and unattributed GPU load events automatically emit `direct_port_access`
     and `unattributed_gpu_load` events into the **SecOps** correlation engine (`INFRA-ACCESS`,
     severity `high`).
5. **Direct trace diagnostics panel (`GET /admin/observability/port-access/diagnostics`)**:
   Under **Observe › Infrastructure › Port direct access traces**, the **Direct trace diagnostics**
   card summarizes the latest trace pass so operators can see why socket observations were recorded,
   deduplicated, or excluded: `hosts_reporting` / `hosts_total`, `ports_listening` /
   `ports_watched`, `active_socket_peers`, `routed_connections`, `direct_candidates`,
   `excluded_self_egress`, `excluded_trusted`, `excluded_gpu_noise`, `cooldown_suppressed`,
   `unexplained_connections`, `recorded_traces`, `redis_replication` (`configured` | `local-only`),
   and `last_snapshot_at`.

An **unexplained** hit is exactly what it says: the agent saw the connection and
nothing — the ledger, `TRUSTED_PROXY_CIDRS` / `PORT_ACCESS_TRUSTED_PROXY_CIDRS`,
the agent's own `GPU_AGENT_TRUSTED_IPS`, or the gateway's egress address — can
account for it. That is the bypass signal. `RATE_LIMIT_EXCLUDE_IPS` is surfaced
as evidence but never clears a hit on its own.

| Gateway env | Default | Meaning |
|---|---|---|
| `PORT_ACCESS_ENABLED` | `true` | Turns the report endpoint and panel data off when false. |
| `PORT_ACCESS_CACHE_TTL` | `10` | Seconds a built report is reused; `0` disables caching. |
| `PORT_ACCESS_WINDOW_SECONDS` | `300` | How far back the ledger explains hits. |
| `PORT_ACCESS_TRACE_COOLDOWN_S` | `15` | Minimum seconds between unchanged continuous direct-access trace records. |
| `PORT_ACCESS_TRUSTED_PROXY_CIDRS` | — | Extra CIDRs treated as legitimate front-ends (adds to `TRUSTED_PROXY_CIDRS`). |

A host card that says **"agent is not watching ports"** means that host's agent runs without
`GPU_AGENT_WATCH_PORTS`, so it sends no port data (its card then also shows "trusted none
configured"). Set `GPU_AGENT_WATCH_PORTS` (single ports or ranges, e.g. `13313,8000-8010`, at most
32) and `GPU_AGENT_TRUSTED_IPS` in that host's agent environment, recreate the container, and check
with `docker exec llm-gpu-agent python3 -c "import os; [print(k, v, sep='=') for k, v in sorted(os.environ.items()) if k.startswith('GPU_AGENT_')]"` (the agent image has no shell).

Honest limits, also stated in the UI: the ledger is per-process, so it is empty
right after a restart and multi-replica deployments only share what Redis
carries; the egress probe is meaningless in mesh/SPiffe setups; and a shared NAT
egress cannot distinguish two legitimate callers behind one address. Everything
here is a correlation hint, not proof.

Prometheus series: `llm_gpu_port_info`, `llm_gpu_port_hits`,
`llm_gpu_port_hits_unapproved`, `llm_gpu_port_peer_hits` (labels: `host`,
`port`, `engine`, `model`, and `ip` for the per-peer series).

## Health Probes (Kubernetes)

For container orchestrators, wire probes separately from `/metrics`:

- `GET /health/startup` — startup probe (bootstrap complete)
- `GET /health/live` — liveness probe (lightweight process check)
- `GET /health/ready` — readiness probe (dependency/DB readiness)

See [KUBERNETES.md](KUBERNETES.md#health-probes) and [API_REFERENCE.md](API_REFERENCE.md#health-probes).

## Fleet Control Center (v3.1.0–v3.3.0)

**Observe › Infrastructure › Control center** (`GET /admin/observability/fleet-control`) provides an operational control plane that is enabled in **Community live mode** as well as Pro/Enterprise.

It merges live GPU host telemetry (`poller.get_snapshot()`), process-to-model VRAM allocations, model server metrics (`LiveStats`), Kubernetes workload replicas, active model quarantines, and per-backend circuit-breaker states (`src/llm_gateway/observability/fleet_control.py`):

- **Model Capacity Matrix** — per-model `replicas`, `healthy_replicas`, `degraded_replicas`, `kv_cache_pct`, `waiting`/`running`/`queue_depth`, `ttft_p50_ms`/`ttft_p95_ms`, `tok_s`/`tps`, `rps`, `vram_allocated_mb`, Kubernetes `k8s_ready_replicas`/`k8s_desired_replicas`, `headroom_pct`, `capacity_status` (`optimal` | `constrained` | `saturated` | `degraded`), and `estimated_max_concurrent_agents` (computed from throughput and KV-cache headroom bounds).
- **Deterministic Recommendations** — prioritized actionable alerts (`critical`, `warn`, `info`) for `kv_cache_saturated` (>= 88% / 95%), `high_queue_depth` (>= 4 / 12 waiting or unbalanced replicas), `consolidation_candidate` (idle models holding >= 4096 MiB VRAM with 0 RPS), `circuit_breaker_open`, `model_quarantined`, `gpu_xid_error`, `gpu_high_temperature` (>= 83 °C / 90 °C), and `high_unattributed_gpu_load`.

## Agent Execution Waterfall (v3.2.0)

Under **Observe › Traces**, expanding an agent run displays its **Execution Waterfall** (`GET /admin/observability/agent-runs/{run_id}/timeline`, Pro/Enterprise):

- **Gantt Timeline & Span Kinds** — renders every recorded `AgentStep` with `offset_ms`, `dur_ms`, and `pct_of_total` across `llm`, `mcp`, `tool`, `db`, `compact`, `handoff`, and `cache` spans, plus linked `children` sub-agent runs.
- **Milestone Events** — surfaces `model_switch` (with `from_model -> to_model`), `compaction`, `handoff`, and `error` markers along the timeline, along with per-kind timing totals (`llm_ms`, `mcp_ms`, `tool_ms`, `db_ms`, `other_ms`) and `models_used`.
- **SDK Step Ingestion (`POST /v1/agents/steps`)** — Python (`Gateway.report_step` / `AsyncGateway.report_step`) and TypeScript (`gw.reportStep(...)`) SDKs—or any authenticated client—can post non-LLM tool, DB, MCP, compaction, cache, or handoff spans directly to `POST /v1/agents/steps` (`202 Accepted`) so local tool execution appears alongside gateway-proxied LLM calls in the waterfall.

## SecOps Incident Correlation Timeline (v3.2.0–v3.3.0)

**Audit › SecOps** (`/audit?tab=secops`) displays correlated multi-step security incidents built by `SecOpsEngine` (`src/llm_gateway/services/secops_service.py` and `src/llm_gateway/routers/secops.py`):

- **Correlated Categories** — classifies audit and infrastructure events into `OWASP-LLM01` (`prompt_injection`, `guardrail_block`, `guardrail_flag`), `OWASP-LLM06` (`pii_detected`, `secret_detected`, `guardrail_output_block`), `OWASP-LLM08` (`mcp_tool_denied`, `mcp_tool_pin_mismatch`, `dangerous_tool_args`), `GOV-POLICY` (`policy_eval` denials), and `INFRA-ACCESS` (`direct_port_access`, `unattributed_gpu_load`, `auth_failed`).
- **Tenant-Scoped Correlation** — groups events strictly per tenant using `(owner_id, run_id)`, `(owner_id, identity)`, and `(owner_id, ip_address)` keys within `SECOPS_CORRELATION_WINDOW_S` (default `300`s). Low/medium single events stage in a pending window until a second correlated event arrives; high/critical events (`secret_detected`, `guardrail_block`, `mcp_tool_pin_mismatch`, `direct_port_access`, `unattributed_gpu_load`) open an incident immediately. Cross-category chaining or 3+ correlated events escalate incident severity.
- **Notifications & Lifecycle** — deduplicates admin alerts (`llm_gateway.secops.alerts` logger and `security_incident` webhook) per correlation key via `SECOPS_NOTIFICATION_COOLDOWN_S` (default `300`s), firing immediately on severity escalation. Operators can filter by status, severity, category, or tenant and transition incidents (`open` → `acknowledged` → `resolved` / `false_positive`) with notes, writing `security_incident` audit rows.

## Conman Container & Kubernetes Fleet Controls (v3.3.0)

Optional integration with `deziss/conman` (`src/llm_gateway/services/conman_client.py`, `src/llm_gateway/routers/conman.py`) adds container, Compose stack, Swarm, and Kubernetes operational controls inside **Observe › Infrastructure › Control center** and **Deployments**, configured from **System › Data sources**:

- **Configuration & Security** — configured via DB settings (`PUT /admin/conman/config`, Fernet-encrypted secrets) or environment variables (`CONMAN_URL`, `CONMAN_API_KEY` sent via `X-API-Key`, `CONMAN_MASTER_KEY` sent via `X-Master-Key`, `CONMAN_TIMEOUT_S` default `5.0`, `CONMAN_AUTO_REMEDIATE_ENABLED` default `false`, `CONMAN_REMEDIATE_COOLDOWN_S` default `300.0` / min `60.0`). Completely inert when `CONMAN_URL` is unset; validates URLs against SSRF/cloud-metadata hosts and scrubs Conman keys/bearer tokens from error messages and tailed logs.
- **Fleet Inspection & Lifecycle Actions** — inspects Conman agents, containers (logs, runtime inspect, `start`/`stop`/`restart`), Compose stacks (`up`/`start`/`stop`/`restart`/`down`), Kubernetes scopes (workload detail, bounded pod logs, `kubectl` hints, `scale`/`restart`/`delete_pod`), Docker Swarm service scaling, cross-linked gateway servers (`GET /admin/conman/links`), and cooldown-guarded remediation (`POST /admin/conman/remediate`). All mutating operations require **admin** role and emit `conman.*` audit events.

## Metric reference

Names are final Prometheus names as emitted in v0.14.0.

### Gateway (`llm_gateway_*`)

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `llm_gateway_requests_total` | counter | `server`, `server_type`, `model`, plus existing `backend_url`, `endpoint_uri`, `user_name` | Requests started |
| `llm_gateway_requests_success_total` | counter | same | Requests that completed |
| `llm_gateway_requests_failed_total` | counter | same | Requests that failed or were cancelled upstream |
| `llm_gateway_prompt_tokens_total` | counter | `server`, `server_type`, `model` | Input tokens |
| `llm_gateway_completion_tokens_total` | counter | same | Output tokens |
| `llm_gateway_total_tokens_total` | counter | same | Input plus output |
| `llm_gateway_request_duration_seconds` | histogram | same | End-to-end duration |
| `llm_gateway_time_to_first_token_seconds` | histogram | same | Time to first token (streams) |
| `llm_gateway_generation_tokens_per_second` | histogram | same | Per-request decode speed |
| `llm_gateway_model_requests` | gauge | `server`, `model`, `state` (`waiting` / `generating`) | Live queue and active generation |
| `llm_gateway_model_output_tokens_per_second` | gauge | `server`, `model` | Aggregate output tok/s over 60 s |
| `llm_gateway_inflight_buffer_bytes` | gauge | `server`, `model` | Bytes buffered for in-flight responses |
| `llm_gateway_process_memory_bytes` | gauge | `type` (`rss` / `uss`) | Gateway process memory |
| `llm_gateway_process_threads` | gauge | | Thread count |
| `llm_gateway_asyncio_tasks` | gauge | | Live asyncio tasks |

The OpenTelemetry resource attribute `service.instance.id` becomes the Prometheus `instance` label
(or a `target_info` label). Use `instance` to tell replicas apart.

### Model servers (`llm_server_*`)

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `llm_server_requests` | gauge | `server`, `state` (`running` / `waiting`) | Server-side queue, from its own metrics |
| `llm_server_kv_cache_usage_ratio` | gauge | `server` | KV cache fill, 0 to 1 |
| `llm_server_generation_tokens_per_second` | gauge | `server` | Server-reported decode speed |
| `llm_server_up` | gauge | `server` | 1 when the last poll succeeded |
| `llm_server_engine_info` | gauge | `server`, `server_type`, `engine` | Detected engine (join helper, always 1) |
| `llm_ray_serve_deployment_healthy` | gauge | `server` or `cluster`/`namespace`/`workload`, `application`, `deployment`, `status` | 1 when HEALTHY/RUNNING |

### Deployments (`llm_k8s_*`, `llm_docker_*`)

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `llm_k8s_cluster_up` | gauge | `cluster` | 1 when the last cluster read succeeded |
| `llm_k8s_workload_replicas` | gauge | `cluster`, `namespace`, `kind`, `workload`, `engine`, `model`, `state` (`desired`/`ready`) | Replica counts |
| `llm_k8s_workload_healthy` | gauge | same + `status` | 1 when healthy or scaled to zero |
| `llm_k8s_workload_restarts` | gauge | same | Container restarts across the workload's pods |
| `llm_k8s_workload_gpus_requested` | gauge | same | GPUs requested by its pods |
| `llm_k8s_workload_requests_running` / `_waiting` | gauge | same | Engine queue, read through the pod proxy |
| `llm_k8s_workload_generation_tokens_per_second` | gauge | same | Engine decode rate |
| `llm_k8s_workload_kv_cache_usage_ratio` | gauge | same | Mean KV cache fill, 0 to 1 |
| `llm_docker_container_up` | gauge | `host`, `container`, `engine`, `model`, `state`, `health` | 1 when running and not unhealthy |
| `llm_docker_container_restarts` | gauge | `host`, `container`, `engine`, `model` | Docker restart count |
### GPUs (`llm_gpu_*`)

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `llm_gpu_utilization_ratio` | gauge | `host`, `gpu`, `uuid`, `name`, `vendor` | 0 to 1 |
| `llm_gpu_memory_used_bytes` | gauge | same | VRAM used |
| `llm_gpu_memory_total_bytes` | gauge | same | VRAM total |
| `llm_gpu_temperature_celsius` | gauge | same | Temperature |
| `llm_gpu_power_watts` | gauge | same | Power draw |
| `llm_gpu_process_memory_bytes` | gauge | `host`, `gpu`, `pid`, `process`, `model`, `server` | VRAM per process, mapped to the server that owns it |
| `llm_model_group_info` | gauge (always 1) | `server`, `model`, `group` | Join helper: `… * on (server, model) group_left(group)` |

The GPU agent exports the same `llm_gpu_*` names with `host` as a label.

### Grafana query patterns

```promql
# Requests per group (per-model rate, joined to its group)
sum by (group) (
  sum by (server, model) (rate(llm_gateway_requests_total[1m]))
  * on (server, model) group_left(group)
  max by (server, model, group) (llm_model_group_info)
)

# VRAM used by group (bytes)
sum by (group) (
  llm_gpu_process_memory_bytes
  * on (server, model) group_left(group)
  max by (server, model, group) (llm_model_group_info)
)

# VRAM percent per GPU
llm_gpu_memory_used_bytes / llm_gpu_memory_total_bytes * 100
```

## What is not instrumented

- **Text-to-speech** requests are not instrumented.
- **Bots** (Telegram, Slack, Discord, WhatsApp) are not instrumented.
- **Per-thread memory** cannot be measured from Python. The gateway has no per-thread allocator
  counters. The Gateway tab shows per-thread CPU time instead, plus process RSS and USS.
- **Token counts for some streams** are estimated when the upstream sends no usage block. Those
  rows show "≈ est. tokens". Set `OBS_FORCE_STREAM_USAGE=true` to ask for usage.
- **Circuit breaker state** is not in the metric list above. It is visible on the Model servers page.

> [!NOTE]
> Native Anthropic `/v1/messages` (Claude Code, Cursor, and Anthropic SDKs) is fully instrumented with OpenTelemetry root spans, OpenInference attributes, TTFT, token usage, live tracking, and per-tenant Phoenix project isolation.

## Troubleshooting

- **Live Traces show "500 Upstream Err" with low duration (20ms–50ms) and 0 tokens:**
  - Upstream LLM backend (e.g. vLLM or llama.cpp) aborted the TCP socket immediately before responding.
  - Check for non-ASCII typographical characters (`—`, `“`, `”`, `→`) or replayed agent thinking fields (`reasoning`, `cot_id`). The Gateway automatically escapes characters via `ensure_ascii=True` and sanitizes agent histories.
  - Verify upstream engine health via `curl http://<backend-host>:<port>/health`.
- **Live Traces timestamps and charts timezone:**
  - All backend traces and database metrics are stored and transferred in unambiguous UTC ISO 8601 (`+00:00` or `Z`).
  - The UI automatically parses backend UTC datetimes via `window.parseIsoDate()` and renders them in the operator's local browser timezone (e.g. IST / UTC+05:30) in 24-hour format (`HH:mm:ss`).
  - Hovering over any timestamp cell displays a tooltip with the complete localized date and time.
- **Admin tables (Servers, Projects, Users) show headers but no rows:**
  - Browser is holding stale cached scripts prior to the zero-dependency `GatewayTable` update.
  - Perform a hard refresh (**Ctrl+Shift+R** / **Cmd+Shift+R**) to download the latest cache-busted asset bundle (`?v={{ asset_v }}`).
- **Models tab empty:** no traffic has passed this replica since restart. Send a request.
- **Groups show "Not attributed":** the server has no GPU link. Pin it on the GPUs tab, or run an agent
  with `--pid=host`.
- **GPU host shows "stale":** the poll is older than 30 s. Check the agent and the token.
- **`/metrics` returns 403:** neither `OBS_METRICS_TOKEN` nor `OBS_METRICS_ALLOW_ANONYMOUS=true` is set.
- **`/metrics` returns 401:** `OBS_METRICS_TOKEN` is set and the request has no matching bearer token.
- **A sink's `last_error` says it cannot connect:** check the endpoint from inside the gateway
  container, not from your laptop.

## Managing integrations from the admin UI

Admin → Observability → **Integrations** lists every supported tool. Open a card to see how to connect it, fill in the endpoint and credentials, press **Test** (one real span is sent and the backend's HTTP answer is shown), then save. Turn a tool off without losing its settings, or remove it (deletes the stored credentials).

- Changes apply immediately; other gateway replicas pick them up within about 15 seconds.
- Credentials are stored Fernet-encrypted (`ENCRYPTION_KEY`) in the `obs_integration` table and are never returned by the API; leave a secret field blank to keep the stored value.
- Settings made in the environment (`OBS_EXPORTERS`) still work and show as source `env` in **Live export status**. If a tool is set in both places, the UI settings win while enabled there: the environment copy pauses (no double export) and resumes when the UI integration is turned off or removed.
- Integrations configured here export even when `ENABLE_TELEMETRY` is off.
- Phoenix: tick "Separate project per gateway project and provider" to send traces to `gateway-<project>-<provider>` projects (the environment setup's behaviour); leave it off for one project named by "Project name".
- Prometheus is pull-based and environment-controlled (`OBS_PROMETHEUS`, `OBS_METRICS_TOKEN`); its card shows a scrape config to copy.

The Models and Groups tabs have filters and column sorting; the Groups tab has Cards and List views.

## Notifications: Com0 (in-app inbox, email, SMS)

Alert rules deliver over `webhook`, `email`, any `https://` hook, and `com0`.
[Com0](https://com0.deziss.com) is a notification router: one integration,
many endpoints (in-app inbox, email, SMS, WhatsApp, push). Tick **com0** on a
rule next to webhook/email; delivery is per incident with an idempotency key
derived from the incident id, so gateway retries never double-page.

Setup (Observability → Alert Center → **Com0 notifications**):

1. In the Com0 dashboard create a project and a **project-scoped API key**
   (`com0_live_…`); for the in-app inbox also create an inbox workflow and
   copy its key, plus the project id.
2. Fill the card: channel (IN_APP/EMAIL/SMS/WHATSAPP/PUSH), recipients
   (comma-separated com0 addresses: emails, phone numbers or contact refs),
   optional verified sender. Save, then **Send test** — the test reports
   reachability separately from delivery so a key problem reads differently
   from a recipient problem.
3. Enable the checkbox; each alert tick honors rule cooldowns as before.

The **Gateway inbox** panel shows notifications addressed to the signed-in
admin (`subscriberRef = gw-<email>`): unread badge, mark read, mark all read.
The browser never sees the com0 key — the gateway mints short-lived subscriber
JWTs server-side and caches them until ~60 s before expiry.

Headless configuration via env (values are used only when the in-app setting
is empty): `COM0_ENABLED`, `COM0_API_KEY`, `COM0_BASE_URL` (default
`https://com0.deziss.com`), `COM0_PROJECT_ID`, `COM0_ALERT_CHANNEL`,
`COM0_ALERT_RECIPIENTS`, `COM0_INBOX_WORKFLOW`, `COM0_SENDER`.

APIs (`x-csrf-token` needed on writes; reads are manager, writes admin):
`GET/PUT /admin/notifications/com0`, `POST /admin/notifications/com0/test`,
`GET /admin/notifications/inbox`, `POST /admin/notifications/inbox/{id}/op`
(`read|unread|seen|archive`), `POST /admin/notifications/inbox/read-all`.
The API key is stored Fernet-encrypted like other secrets and is never
returned — clients see `has_api_key` only.

## Multi-Tenant Tracing & Project Isolation

Requests carry an `owner_id` (API key / user / team), and traces must not mix tenants. The gateway
creates every inference span with `PhoenixTraceManager.start_root_span(owner_id, provider, ...)` and
`context=trace.Context()`, which strips any ambient parent (FastAPI middleware spans, incoming W3C
`traceparent`). The tenant span is therefore always the trace root, so sinks that index by root span
route the whole trace to that tenant's project. `FastAPIInstrumentor` is deliberately not enabled.

Per-platform grouping (Phoenix projects, Langfuse key pairs, OpenObserve streams/orgs, Tempo
TraceQL) and ready-made query examples: **[TELEMETRY_GUIDE.md §2a](../TELEMETRY_GUIDE.md#2a-multi-tenant-tracing-across-observability-platforms)**.
