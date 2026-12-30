# Observability

Added in v0.14.0. The gateway measures proxied traffic, scrapes model servers and GPUs, and sends the same telemetry to the admin UI, Prometheus (`/metrics`), and OTLP sinks (`OBS_EXPORTERS`). Telemetry is configured via environment variables (no DB credentials), except UI-managed export integrations and Com0 settings which are Fernet-encrypted.

## Architecture

- **Collect (in-process, no network I/O):** `usage.py` (tokens, TTFT, tok/s), `requests.py` (waiting/generating, RPS), `process.py` (RSS, USS, threads, fds, tasks), `poller.py` (model servers every `OBS_POLL_INTERVAL`, default `5s`; GPU hosts every `OBS_GPU_POLL_INTERVAL`, default `2s`; one overall deadline per tick).
- **Store:** `LiveStats` (10s / 60s rings), `_MinuteBucket` (60 min buffer), PostgreSQL `model_telemetry_rollup` (UPSERT), and Redis `obs:live:{replica}` (10s TTL, only when `REDIS_URL` is set, merged by `/live`).
- **Export / UI:** `/metrics` (Prometheus), OTLP sinks (`OBS_EXPORTERS`), admin pages under `/observe/*` (SSE 3s / history API), and `/admin/dashboard` (24h timeline).

Notes:
- Browser never talks directly to model servers or GPU agents (CSP `'self'` only); all reads go through `/admin/observability/*`.
- Each tick uses one overall deadline so a black-holed backend cannot stall polling.
- Sinks are independent; a failing sink reports `last_error` on Integrations and never blocks requests.

## Historical Timeseries & Aggregation (v0.15.0+)

- **In-memory buffering:** requests, tokens, and latency update `LiveStats` and `_MinuteBucket` keyed by `(server, model, minute)`.
- **At-least-once DB UPSERT:** on each poll tick (`poller.py`), pending minute counters are snapshotted (`take` → `confirm` on commit, `release` on failure) and flushed via `ON CONFLICT (server, model, bucket_time) DO UPDATE` into `model_telemetry_rollup`. Failed writes retry next tick (since v0.24.5); best-effort flush also runs on graceful shutdown.
- **Pruning:** records older than 30 days are pruned on flush (see `OBS_RETENTION_*` below).
- **Adaptive downsampling:** `GET /admin/observability/history` returns 24–48 clean buckets (1m for `1h`, 10m for `6h`, 15m for `12h`, 30m/1h for `24h`).

### History & Trace Endpoints

| Endpoint | Behavior |
|---|---|
| `GET /admin/observability/history?timeframe={1s\|1m\|1h\|6h\|12h\|24h\|7d\|30d}` | Tiered planner: `<=6h` → `model_telemetry_rollups` (1m), `<=7d` → `model_telemetry_1h`, `>7d` → `model_telemetry_1d`. Merges open in-memory minute (read-only); returns up to ~300 buckets per `(server, model)` (requests, tokens, TTFT avg/p50/p90, ITL, KV%, queue depth, errors). |
| `GET /admin/observability/history?timeframe=1s` | Reads in-memory `LiveStats` ring only (no Postgres). Returns 60 per-second points (`bucket_interval_s: 1`, `sec_offset` −59…0), zero-filled for idle configured models. 60s lookback limit. |
| `GET /admin/observability/gpu-history?timeframe={1h\|6h\|24h\|7d\|30d}&host=&gpu_index=` | Min/avg/max GPU util, VRAM%, temp, power, XID/ECC maxima (`gpu_metrics_1m`/`gpu_metrics_1h`), and node CPU/RAM/disk/net (`node_metrics_1m`/`node_metrics_1h`), merging open in-memory samples. |
| `GET /admin/dashboard/traffic-24h` | Aggregated 24h request volume, token throughput, and latency distribution for the dashboard timeline. |
| `GET /admin/observability/traces` | Client proxy traffic has `kind="model"`. Gateway self-calls (vision bridge, audio STT/TTS, recovery replays, report narration) are recorded best-effort by `observability/internal_llm.py` (`record_internal_llm_call`) as `RequestTrace` with `kind="internal"` and phase `gateway.<component>`. Filterable by `kind`. |

Clicking a model row opens the deep-dive modal (Traffic/RPS, P50/P90 TTFT & ITL, prompt vs completion tokens, server concurrency/KV%/VRAM).

### Deployment Efficiency (Prefix Cache & Spec Decode)

Derived at scrape time from engine counters (vLLM / vLLM routers; llama.cpp/Ollama publish none):
- **Prefix cache %:** from `vllm:prefix_cache_queries/hits` or router `gpu_prefix_cache_hit_rate` (last scrape window; healthy chat ~30%+, near 0% means misaligned keys or disabled).
- **Spec decode %:** accepted/draft token ratio when `--speculative-config` is set; tooltip shows mean acceptance length (windowed).
- Both roll into minute history (`eff_prefix_hit_pct`, `eff_spec_accept_pct`).
- With a GPU agent, `deploy_flags` in `/v1/gpu` (and `/metrics` gauges `llm_gpu_engine_prefix_caching_enabled` / `llm_gpu_engine_speculative_decoding_enabled`) parses `--enable-prefix-caching`, `--no-enable-prefix-caching`, and `--speculative-*` to distinguish version skew from disabled flags.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `OBS_EXPORTERS` | empty | Comma-separated presets (e.g. `langfuse,phoenix`). Empty disables OTLP export. |
| `ENABLE_TELEMETRY` | `false` | Legacy Phoenix toggle (works without `OBS_EXPORTERS`). |
| `PHOENIX_PROJECT_PER_TENANT` | `true` | `true`: `gateway-<project>-<provider>`; `false`: single `PHOENIX_PROJECT_NAME`. |
| `OBS_METRICS_TOKEN` | empty | Bearer token required for `/metrics` (`Authorization: Bearer <token>`). Unset → 403 unless `OBS_METRICS_ALLOW_ANONYMOUS=true`. |
| `OBS_METRICS_ALLOW_ANONYMOUS` | `false` | Allow unauthenticated `/metrics` (logs warning; keep on private network). |
| `OBS_POLL_INTERVAL` | `5` | Model-server poll interval in seconds (min `1`). |
| `OBS_GPU_POLL_INTERVAL` | `2` | GPU host poll interval in seconds (clamped to `OBS_POLL_INTERVAL`; set equal to disable fast tick). |
| `OBS_INSTANCE_ID` | hostname | Replica name in UI and `service.instance.id`. |
| `OBS_PROMETHEUS` | `true` | `false` returns 404 on `/metrics`. Independent of `ENABLE_TELEMETRY`. |
| `OBS_METRICS_INTERVAL_S` | `60` | OTLP metric export interval in seconds (min `1`). |
| `OBS_FORCE_STREAM_USAGE` | `false` | Adds `stream_options.include_usage` to vLLM/llama.cpp streams (adds extra `choices: []` chunk). |
| `REDIS_URL` | empty | Multi-replica merge (scope `cluster`), `obs:leader` election (paired with Postgres advisory lock), shared push snapshots (`obs:push_host:<name>` / `obs:push_node:<name>`, 60s TTL). Without it scope is `replica`. See [SCALING.md](SCALING.md). |
| `GPU_AGENT_TOKEN` | empty | Legacy shared bearer token for pull-mode GPU agents. Push hosts use per-host tokens from **System › Data sources**. |
| `OBS_RETENTION_1M_DAYS` | `7` | Retention for `model_telemetry_rollups` (`>=1`; `0` = keep forever since 2.2.0, applies to all `OBS_RETENTION_*`). |
| `OBS_RETENTION_1H_DAYS` | `90` | Retention for `model_telemetry_1h`, `gpu_metrics_1h`, `node_metrics_1h` (`>=2`). |
| `OBS_RETENTION_1D_DAYS` | `400` | Retention for `model_telemetry_1d`. |
| `OBS_RETENTION_GPU_1M_DAYS` | `3` | Retention for `gpu_metrics_1m`, `node_metrics_1m`. |
| `OBS_RETENTION_INCIDENTS_DAYS` | `90` | Retention for resolved `alert_incidents` (firing never pruned). |
| `OBS_PUSH_INTERVAL_S` | `5` | Recommended push cadence returned in `POST /api/v1/agents/ingest`. |
| `GPU_AGENT_PUSH_URL` | empty | *(Agent 2.1.0+)* Gateway ingest URL (e.g. `https://gateway/api/v1/agents/ingest`). |
| `GPU_AGENT_PUSH_TOKEN` | empty | *(Agent 2.1.0+)* Per-host Bearer token from **System › Data sources**. |
| `GPU_AGENT_PUSH_INTERVAL` | `5.0` | *(Agent 2.1.0+)* Seconds between gzipped batch pushes. |
| `GPU_AGENT_PUSH_BATCH_MAX` | `30` | *(Agent 2.1.0+)* Max samples per POST (256 KB compressed limit). |
| `GPU_AGENT_SPOOL_DIR` | `llm-gpu-agent-spool-<uid>` in temp dir | *(Agent 2.1.0+; `0700`/`0600` since 2.2.0)* On-disk FIFO spool during outages. Symlinked/foreign dir refused. |
| `GPU_AGENT_SPOOL_MAX_BYTES` | `10485760` | *(Agent 2.1.0+)* Max spool size (10 MB) before oldest eviction. |

## Export Presets

Missing required variables are logged and skipped without blocking startup. Presets marked "verify" in `presets.py` should be tested against a live collector.

| Preset | Target | Required | Optional (default) |
|---|---|---|---|
| `phoenix` | Self-hosted / Cloud Phoenix | `PHOENIX_COLLECTOR_ENDPOINT` (`http://localhost:6006`), `PHOENIX_API_KEY` (if auth) | `PHOENIX_PROJECT_NAME` (`llm-gateway`), `PHOENIX_PROJECT_PER_TENANT` (`true`) |
| `phoenix` (Arize AX) | Arize AX | `ARIZE_SPACE_ID`, `ARIZE_API_KEY` | `ARIZE_OTLP_ENDPOINT` (`https://otlp.arize.com/v1/traces`) |
| `langfuse` | Langfuse | `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Basic auth |
| `langsmith` | LangSmith | `LANGSMITH_API_KEY` | `LANGSMITH_ENDPOINT` (`https://api.smith.langchain.com`), `LANGSMITH_PROJECT` (`llm-gateway`) |
| `openobserve` | OpenObserve | `ZO_URL`, `ZO_USER`, `ZO_TOKEN` | `ZO_ORG` (`default`), `ZO_STREAM` (`default`). Basic auth |
| `signoz` | SigNoz Cloud | `SIGNOZ_INGESTION_KEY` | `SIGNOZ_REGION` (`us`) |
| `signoz` (self-hosted) | SigNoz OTel collector | `SIGNOZ_OTLP_ENDPOINT` (`http://localhost:4318`) | — |
| `grafana` | Grafana Cloud OTLP | `GRAFANA_OTLP_ENDPOINT`, `GRAFANA_OTLP_INSTANCE_ID`, `GRAFANA_OTLP_TOKEN` | Basic auth |
| `grafana` (local) | Alloy / OTel collector | `GRAFANA_OTLP_ENDPOINT` (`http://localhost:4318`) | — |
| `datadog` | Datadog Agent | `DD_OTLP_ENDPOINT` (`http://localhost:4318`) | Agent holds API key |
| `honeycomb` | Honeycomb | `HONEYCOMB_API_KEY` | `HONEYCOMB_ENDPOINT` (`https://api.honeycomb.io`) |
| `newrelic` | New Relic | `NEW_RELIC_LICENSE_KEY` | `NEW_RELIC_OTLP_ENDPOINT` (`https://otlp.nr-data.net`) |
| `elastic` | Elastic APM / Cloud | `ELASTIC_OTLP_ENDPOINT`, `ELASTIC_API_KEY` | — |
| `otlp` | Any OTLP/HTTP collector | `OTEL_EXPORTER_OTLP_ENDPOINT` or per-signal `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` / `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | `OTEL_EXPORTER_OTLP_HEADERS` (`k=v,k=v`) |

Verify after restart by sending one streaming and one non-streaming request and checking `last_ok` updates within 1 min with `failed=0` on Integrations.

## Content Capture & Retention Tiers (v0.19.0)

| `OBSERVABILITY_CAPTURE_LEVEL` | Captures |
|---|---|
| `metadata` (default) | Model, token counts, latency, status (no prompt/completion text) |
| `redacted` | Redacted content (keys, emails, IDs), truncated to `OBSERVABILITY_MAX_CONTENT_CHARS` (default `2000`) |
| `full` | Full content, truncated |

Background retention sweeps (or `POST /admin/retention/run`) use: `RETENTION_DAYS_TRACES` (default `90`), `RETENTION_DAYS_SPEND_METRICS` (default `0` = forever), `RETENTION_DAYS_AUDIT` (default `0` = compliance evidence, keep forever).

## Admin Pages (v2.1+)

**Observe** group requires manager+ (Alerts requires admin + `alert_center`). **System › Data sources**: manager read-only, admin write. Legacy `/admin/observability`, `/observability?tab=...`, and `/app/...` redirect automatically.

| Page / Route | Content | Admin Writes |
|---|---|---|
| **Observe › Models** (`/observe/models`) | Fleet KPIs, per-model board (worst first), Groups toggle, drill-down `/observe/models/<server>/<model>` (`1s / 1h / 6h / 24h / 7d / 30d`) | — |
| **Observe › Reports** (`/reports`) | Server/model/GPU/node tables (`1h / 24h / 7d / 30d` or custom), MiB/GB/GiB toggle, narrated PDF download. See [API_REFERENCE.md § Reports](API_REFERENCE.md#reports-v210) | — |
| **Observe › Infrastructure** (`/observe/infrastructure`) | Control center (`fleet`), GPUs, Nodes, Deployments (+ Conman links), Gateway process metrics, Port direct access traces (`port-access`) | `tracemalloc` toggle |
| **Observe › Traces** (`/observe/traces`) | Live in-memory waterfall + Agent runs, execution waterfall & anomaly comparisons | — |
| **Observe › Alerts** (`/observe/alerts`) | Firing/resolved incidents, rule editor & dry-run, Com0 inbox | rules, Com0, ack, inbox ops |
| **Audit › SecOps** (`/audit?tab=secops`) | Correlated AI security incident timelines, filters, transitions & notes | status updates (manager+) |
| **System › Conman** (`/conman`) | `deziss/conman` stacks, servers & containers, K8s & Swarm, config | lifecycle/config actions |
| **System › Data sources** (`/data-sources`) | GPU hosts (`pull`/`push` + token minting), Node hosts, K8s clusters, Export integrations, Conman config | CRUD |

- **Cluster scope & SSE:** badge shows `replica` or `cluster` (with `REDIS_URL`, see [SCALING.md](SCALING.md)). Every replica flushes its own received GPU/node/model aggregates and overlays pushed Redis snapshots (`obs:push_host:*`, `obs:push_node:*`, 60s TTL). `LiveHub` SSE (`/admin/observability/stream?topics=...`) emits incremental `patch` frames, 30s `snapshot` frames, 15s heartbeats, and `id: <epoch>.<rev>` (`epoch` random per process; mismatched `Last-Event-ID` gets a full snapshot). Falls back to 5s polling; `"Updated Ns ago"` turns amber at `>3×` interval.
- **`1s` live range / Refresh:** `history?timeframe=1s` polls every 1s only while selected. Dashboard **Refresh** selector offers `Off / 10s / 30s / 1m / 5m / 15m` (default `10s`, server floor `10s`; see [API_REFERENCE.md](API_REFERENCE.md#dashboard-data-endpoints)).
- **Layout:** collapsible sidebar (`localStorage` key `nav.collapsed`), single-click theme cycle (`light` → `dark` → `system`), Docs/Help shortcuts and Resources group `lg+` only.
- **`tracemalloc`:** off by default; admin-only toggle adds ~10–30% CPU overhead. Use briefly to diagnose leaks.

### Agent Runs & Attribution

Priority order to group requests into runs (idle runs expire after 5 min, derived on read):
1. **Headers:** `x-llm-gateway-session-id` (or `x-llm-gateway-run-id`), optional `x-llm-gateway-agent`, `x-llm-gateway-parent-agent`.
2. **Body fields:** `user` or `metadata.session_id` / `metadata.user_id`. Agent name auto-detected from `User-Agent` (claude-code, cursor, cline, aider, copilot, continue, opencode, langchain, llamaindex) or `x-llm-gateway-agent`.
3. **Per-API-key fallback (opt-in):** `AGENT_RUN_FALLBACK_KEYS=true` folds unattributed key traffic into a rolling run per `(key, agent)` for `AGENT_RUN_FALLBACK_WINDOW_MIN` minutes (default `60`). Anonymous traffic never gets a fallback run.

```bash
curl -H "Authorization: Bearer $KEY" -H "x-llm-gateway-session-id: my-app-session-1" \
     -H "x-llm-gateway-agent: cursor" \
     -d '{"model":"llama-3.1-8b","messages":[{"role":"user","content":"hi"}]}' \
     http://localhost:8000/v1/chat/completions
```

### Trace Pipeline Strip (`GET /admin/observability/agents/health`)

Polled every 15s (manager+) for `AgentRecorder` health: `obs_mode` (`full`/`live`/`off`), `queue_depth`/`max_queue`, `active_runs`, `steps_flushed_total`, `last_flush_count`, `last_flush_at`, `steps_dropped` / `flush_errors` (red when >0), `fallback_keys_enabled`, `fallback_window_min`.

### Agent Insights (`GET /admin/observability/agent-insights`)

- **Anomalies:** repeated-step loops, error bursts, stalled runs (idle gap vs median step gap), cost spikes (≥5× median run cost). Expanded runs show `dur / cost / tokens` vs trailing baseline (`GET /admin/observability/agent-runs/{id}/compare`, log-space median ± MAD, requires ≥20 runs).
- **Alerts:** synthetic rules `agent_loop`, `agent_error_burst`, `agent_stuck`, `agent_cost_spike` on every poll tick. Disable with `AGENT_ANOMALY_ALERTS=false`.
- **Leaderboards:** tool/MCP reliability (Wilson lower bound), spend per agent (cost per completed run, wasted failed spend), model reliability per agent. Minimum sample required before ranking.

## Prometheus `/metrics`

Served on gateway port (`8000` container / `6130` default host). Public to auth middleware; guarded solely by `OBS_METRICS_TOKEN` (`403` if unset and `OBS_METRICS_ALLOW_ANONYMOUS` is false; `401` on bad token).

```bash
curl -s -H "Authorization: Bearer $OBS_METRICS_TOKEN" http://localhost:6130/metrics | grep llm_gateway_model
```

`prometheus/prometheus.yml`, `grafana/llm-gateway-dashboard.json`, and `grafana/alerts.yml` consume the metrics below.

## GPU Agent

Runs on each GPU host (port `9835`, `/healthz`, `/v1/gpu`, `/metrics` with `llm_gpu_*` and per-process model mapping).

```bash
docker run -d --name gpu-agent --restart unless-stopped \
  --gpus all --pid=host \
  -e GPU_AGENT_TOKEN=change-me \
  -p 9835:9835 \
  <your-registry>/llm-gateway-gpu-agent:1.0.0
```

- `--pid=host` enables PID-to-container/model mapping. AMD: replace `--gpus all` with `--device=/dev/kfd --device=/dev/dri`.
- Systemd: same flags with `Restart=always`, keep port `9835` on a private network.
- Alternative exporters (register matching `source` on GPUs tab; no agent needed if only totals or pinned attribution via `gpu_attribution: pinned` are wanted):

| Exporter | Source | Per-process |
|---|---|---|
| This project's GPU agent | `agent` | Yes |
| NVIDIA DCGM exporter | `dcgm` | Usually no |
| `nvidia_gpu_exporter` | `nvidia_smi_exporter` | Usually no |
| AMD exporter | `amd_exporter` | Depends |

## Inference Engines, Docker & Kubernetes Deployments

### Supported Engines

| Engine | Server type | Metrics source | Enable flag |
|---|---|---|---|
| vLLM / production-stack router | `vllm` | `<server>/metrics` (`vllm:*`) | default on |
| Ray Serve / Ray Serve LLM | `ray-serve` | Metrics URL (`ray_serve_*`, `ray_vllm_*`); Dashboard URL (`:8265`, `/api/serve/applications/`) | `ray start --metrics-export-port=8080` |
| SGLang | `sglang` | `/metrics` (`sglang:*`) | `--enable-metrics` |
| Hugging Face TGI | `tgi` | `/metrics` (`tgi_*`) | default on |
| NVIDIA Triton (+ TRT-LLM) | `triton` | `:8002/metrics` (`nv_inference_*`, `nv_trt_llm_*`) | default on |
| TensorRT-LLM `trtllm-serve` | `triton` | `/prometheus/metrics` (`trtllm_*`) | see TRT-LLM docs |
| LMDeploy | `lmdeploy` | `/metrics` (`lmdeploy:*`) | `--enable-metrics` |
| llama.cpp | `llamacpp` | `/metrics` or `/slots` | `--metrics` |
| Ollama | `ollama` | `/api/ps` | always |
| NIM, KServe, Xinference, LocalAI, other | `nim`, `kserve`, `xinference`, `localai`, `custom` | `/metrics` (auto-detected) | engine-specific |

Ray Serve notes: pass comma-separated per-node Metrics URLs (`http://head:8080, http://worker-1:8080`) or a federation endpoint. Dashboard URL (`http://head:8265`, fallback to server host `:8265`) supplies status, replica states/node IPs (max 32/deployment), and model IDs (`user_config` / `ray_vllm*` / `GET /v1/models`). Agent attributes `ray::ServeReplica:<app>:<deployment>` processes.

### Docker Discovery

Opt-in on the GPU agent (`GPU_AGENT_DOCKER=auto`, non-root uid `10001`):

```yaml
volumes:
  - /var/run/docker.sock:/var/run/docker.sock:ro
group_add: ["<gid of the docker group on the host>"]
```

If socket permission fails, check host GID and recreate:

```bash
stat -c %g /var/run/docker.sock
echo "DOCKER_GID=<that id>" >> .env
docker compose --profile gpu up -d --force-recreate llm-gpu-agent
```

If the GID already matches, add `security_opt: ["label=disable"]` (SELinux/AppArmor). **Security:** Docker socket is root-equivalent even read-only; container env vars are never copied. Compose services use `network_mode: host` so the agent probes engines on `127.0.0.1`; register the host as `http://<gpu-host>:9835` (or `http://host.docker.internal:9835`).

### Kubernetes Discovery

Register external clusters on **Deployments** with a read-only SA token (or use `in-cluster`). Polled every `OBS_K8S_POLL_INTERVAL` (default `30s`):
- CRDs (if installed): KServe `InferenceService`, KubeRay `RayService`, NVIDIA `NIMService`, `LeaderWorkerSet`, plus plain pods matching engine images/commands grouped by Deployment/StatefulSet.
- Collects replica health, restarts, `OOMKilled`, `CrashLoopBackOff`/`ImagePullBackOff`, unschedulable pods, GPUs requested, nodes, CR readiness.
- Reads engine `/metrics` via `/api/v1/namespaces/<ns>/pods/<pod>:<port>/proxy/metrics` (toggleable via "Read engine metrics").

Minimal RBAC:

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
    resources: [pods/proxy]      # drop to disable engine /metrics reads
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
kubectl -n kube-system create token llm-gateway-observer --duration=8760h
```

Use namespaced `Role`/`RoleBinding` if cluster-wide read is too broad. Default editable alert rules: **Model deployment unhealthy** (2 min), **Model deployment restarting**, **Model container OOMKilled**.

## Port Access & Direct Traces (v1.0.0–v3.3.0)

Location: **Observe › Infrastructure › Port direct access traces** (`/observe/infrastructure?tab=port-access`; legacy `/data-sources?tab=port-access` redirects with `range=1h`).

Detects traffic hitting model ports directly (bypassing gateway auth/budget/audit):
1. GPU agent watches engine ports + `GPU_AGENT_WATCH_PORTS` (socket table only, never payloads; see `agent/README.md`).
2. Gateway keeps an in-memory **URL ledger** (key hash, owner, model, client IP; shared via Redis `gw:url_ledger` when `REDIS_URL` is set).
3. `GET /admin/observability/port-access` (manager+) joins both and assigns each peer verdict: `gateway`, `trusted_proxy`, `trusted_by_agent`, `local`, or `unexplained`. `RATE_LIMIT_EXCLUDE_IPS` is shown as evidence only and never clears a hit.
4. `DirectPortTraceStore` (ring buffer max `500`, deduped by `PORT_ACCESS_TRACE_COOLDOWN_S` default `15s`) runs on every poller tick (`poller.py`), push ingest (`ingest.py`), and live report read. Records `direct_port_hit`, `active_socket`, and `unattributed_gpu_load` (GPU `>=80%`, `in_flight=0`, `tok/s <5`, no ledger hits). Mirrors asynchronously to Redis list `gw:port_access:traces` (`LPUSH` + `LTRIM 0 499`), merged on read by `GET /admin/observability/port-access/traces`. Unexplained/unattributed events emit `direct_port_access` / `unattributed_gpu_load` into SecOps (`INFRA-ACCESS`, severity `high`).
5. `GET /admin/observability/port-access/diagnostics` returns `hosts_reporting`/`hosts_total`, `ports_listening`/`ports_watched`, `active_socket_peers`, `routed_connections`, `direct_candidates`, `excluded_self_egress`, `excluded_trusted`, `excluded_gpu_noise`, `cooldown_suppressed`, `unexplained_connections`, `recorded_traces`, `redis_replication` (`configured` | `local-only`), `last_snapshot_at`.

| Gateway env | Default | Meaning |
|---|---|---|
| `PORT_ACCESS_ENABLED` | `true` | Disable report endpoint and panel when `false`. |
| `PORT_ACCESS_CACHE_TTL` | `10` | Report reuse seconds (`0` disables cache). |
| `PORT_ACCESS_WINDOW_SECONDS` | `300` | Ledger lookback window. |
| `PORT_ACCESS_TRACE_COOLDOWN_S` | `15` | Min seconds between unchanged direct-access trace records. |
| `PORT_ACCESS_TRUSTED_PROXY_CIDRS` | — | Extra trusted front-end CIDRs (added to `TRUSTED_PROXY_CIDRS`). |

If a card shows **"agent is not watching ports"**, set `GPU_AGENT_WATCH_PORTS` (e.g. `13313,8000-8010`, max 32) and `GPU_AGENT_TRUSTED_IPS` on the agent and recreate it. Verify (image has no shell):

```bash
docker exec llm-gpu-agent python3 -c "import os; [print(k, v, sep='=') for k, v in sorted(os.environ.items()) if k.startswith('GPU_AGENT_')]"
```

Limits: ledger is per-process (empty after restart; shared only via Redis), egress probe is meaningless in mesh/SPIFFE, and shared NAT merges callers. Prometheus series: `llm_gpu_port_info`, `llm_gpu_port_hits`, `llm_gpu_port_hits_unapproved`, `llm_gpu_port_peer_hits` (`host`, `port`, `engine`, `model`, plus `ip` for peer series).

## Health Probes (Kubernetes)

- `GET /health/startup` — bootstrap complete
- `GET /health/live` — lightweight liveness
- `GET /health/ready` — DB/dependency readiness

See [KUBERNETES.md](KUBERNETES.md#health-probes) and [API_REFERENCE.md](API_REFERENCE.md#health-probes).

## Fleet Control Center (v3.1.0–v3.3.0)

**Observe › Infrastructure › Control center** (`GET /admin/observability/fleet-control`, enabled in Community live mode + Pro/Enterprise) merges GPU snapshots, process VRAM, `LiveStats`, K8s replicas, quarantines, and circuit breakers (`src/llm_gateway/observability/fleet_control.py`):
- **Model Capacity Matrix:** `replicas`, `healthy_replicas`, `degraded_replicas`, `kv_cache_pct`, `waiting`/`running`/`queue_depth`, `ttft_p50_ms`/`ttft_p95_ms`, `tok_s`/`tps`, `rps`, `vram_allocated_mb`, `k8s_ready_replicas`/`k8s_desired_replicas`, `headroom_pct`, `capacity_status` (`optimal` | `constrained` | `saturated` | `degraded`), `estimated_max_concurrent_agents`.
- **Deterministic Recommendations:** `critical`/`warn`/`info` for `kv_cache_saturated` (≥88%/95%), `high_queue_depth` (≥4/12 waiting or unbalanced replicas), `consolidation_candidate` (idle ≥4096 MiB VRAM, 0 RPS), `circuit_breaker_open`, `model_quarantined`, `gpu_xid_error`, `gpu_high_temperature` (≥83 °C / 90 °C), `high_unattributed_gpu_load`.

## Agent Execution Waterfall (v3.2.0)

Under **Observe › Traces**, expanding a run renders `GET /admin/observability/agent-runs/{run_id}/timeline` (Pro/Enterprise): Gantt `AgentStep` spans (`offset_ms`, `dur_ms`, `pct_of_total`) across `llm`, `mcp`, `tool`, `db`, `compact`, `handoff`, `cache`, linked `children` runs, milestone markers (`model_switch`, `compaction`, `handoff`, `error`), timing totals (`llm_ms`, `mcp_ms`, `tool_ms`, `db_ms`, `other_ms`), and `models_used`. Python (`Gateway.report_step` / `AsyncGateway.report_step`) and TS (`gw.reportStep(...)`) SDKs post non-LLM spans to `POST /v1/agents/steps` (`202 Accepted`).

## SecOps Incident Correlation (v3.2.0–v3.3.0)

**Audit › SecOps** (`/audit?tab=secops`, `src/llm_gateway/services/secops_service.py`, `routers/secops.py`):
- **Categories:** `OWASP-LLM01` (`prompt_injection`, `guardrail_block`, `guardrail_flag`), `OWASP-LLM06` (`pii_detected`, `secret_detected`, `guardrail_output_block`), `OWASP-LLM08` (`mcp_tool_denied`, `mcp_tool_pin_mismatch`, `dangerous_tool_args`), `GOV-POLICY` (`policy_eval` denials), `INFRA-ACCESS` (`direct_port_access`, `unattributed_gpu_load`, `auth_failed`).
- **Correlation:** tenant-scoped `(owner_id, run_id)`, `(owner_id, identity)`, `(owner_id, ip_address)` within `SECOPS_CORRELATION_WINDOW_S` (default `300s`). High/critical events (`secret_detected`, `guardrail_block`, `mcp_tool_pin_mismatch`, `direct_port_access`, `unattributed_gpu_load`) open immediately; low/medium stage until a second event. Cross-category or 3+ events escalate severity.
- **Lifecycle:** alerts deduplicated per key via `SECOPS_NOTIFICATION_COOLDOWN_S` (default `300s`, immediate on escalation) to `llm_gateway.secops.alerts` and `security_incident` webhook. Transitions: `open` → `acknowledged` → `resolved` / `false_positive` with notes and audit rows.

## Conman Fleet Controls (v3.3.0)

Optional `deziss/conman` integration (`services/conman_client.py`, `routers/conman.py`), configured via DB (`PUT /admin/conman/config`, Fernet-encrypted) or env: `CONMAN_URL` (inert when unset), `CONMAN_API_KEY` (`X-API-Key`), `CONMAN_MASTER_KEY` (`X-Master-Key`), `CONMAN_TIMEOUT_S` (`5.0`), `CONMAN_AUTO_REMEDIATE_ENABLED` (`false`), `CONMAN_REMEDIATE_COOLDOWN_S` (`300.0`, min `60.0`). SSRF-validated URL; scrubs keys/tokens from errors/logs. Supports agents, containers (logs, inspect, `start`/`stop`/`restart`), Compose stacks (`up`/`start`/`stop`/`restart`/`down`), K8s (logs, `kubectl` hints, `scale`/`restart`/`delete_pod`), Swarm scaling, links (`GET /admin/conman/links`), and cooldown-guarded remediation (`POST /admin/conman/remediate`). Mutating actions require admin and emit `conman.*` audit events.

## Metric Reference

`service.instance.id` becomes the Prometheus `instance` (or `target_info`) label.

### Gateway (`llm_gateway_*`)

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `llm_gateway_requests_total` | counter | `server`, `server_type`, `model`, `backend_url`, `endpoint_uri`, `user_name` | Requests started |
| `llm_gateway_requests_success_total` | counter | same | Completed requests |
| `llm_gateway_requests_failed_total` | counter | same | Failed / cancelled upstream |
| `llm_gateway_prompt_tokens_total` | counter | `server`, `server_type`, `model` | Input tokens |
| `llm_gateway_completion_tokens_total` | counter | same | Output tokens |
| `llm_gateway_total_tokens_total` | counter | same | Input + output |
| `llm_gateway_request_duration_seconds` | histogram | same | End-to-end duration |
| `llm_gateway_time_to_first_token_seconds` | histogram | same | TTFT (streams) |
| `llm_gateway_generation_tokens_per_second` | histogram | same | Per-request decode speed |
| `llm_gateway_model_requests` | gauge | `server`, `model`, `state` (`waiting`/`generating`) | Live queue & active gen |
| `llm_gateway_model_output_tokens_per_second` | gauge | `server`, `model` | Aggregate output tok/s (60s) |
| `llm_gateway_inflight_buffer_bytes` | gauge | `server`, `model` | In-flight response buffer bytes |
| `llm_gateway_process_memory_bytes` | gauge | `type` (`rss`/`uss`) | Gateway process memory |
| `llm_gateway_process_threads` | gauge | — | Thread count |
| `llm_gateway_asyncio_tasks` | gauge | — | Live asyncio tasks |

### Model Servers (`llm_server_*`), Deployments (`llm_k8s_*`, `llm_docker_*`) & GPUs (`llm_gpu_*`)

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `llm_server_requests` | gauge | `server`, `state` (`running`/`waiting`) | Server-side queue |
| `llm_server_kv_cache_usage_ratio` | gauge | `server` | KV cache fill (0–1) |
| `llm_server_generation_tokens_per_second` | gauge | `server` | Server-reported decode speed |
| `llm_server_up` | gauge | `server` | `1` when last poll succeeded |
| `llm_server_engine_info` | gauge | `server`, `server_type`, `engine` | Join helper (always `1`) |
| `llm_ray_serve_deployment_healthy` | gauge | `server` or `cluster`/`namespace`/`workload`, `application`, `deployment`, `status` | `1` when HEALTHY/RUNNING |
| `llm_k8s_cluster_up` | gauge | `cluster` | `1` when last read succeeded |
| `llm_k8s_workload_replicas` | gauge | `cluster`, `namespace`, `kind`, `workload`, `engine`, `model`, `state` (`desired`/`ready`) | Replica counts |
| `llm_k8s_workload_healthy` | gauge | same + `status` | `1` when healthy or scaled to 0 |
| `llm_k8s_workload_restarts` | gauge | same | Container restarts |
| `llm_k8s_workload_gpus_requested` | gauge | same | GPUs requested |
| `llm_k8s_workload_requests_running` / `_waiting` | gauge | same | Engine queue via pod proxy |
| `llm_k8s_workload_generation_tokens_per_second` | gauge | same | Engine decode rate |
| `llm_k8s_workload_kv_cache_usage_ratio` | gauge | same | Mean KV cache fill (0–1) |
| `llm_docker_container_up` | gauge | `host`, `container`, `engine`, `model`, `state`, `health` | `1` when running & healthy |
| `llm_docker_container_restarts` | gauge | `host`, `container`, `engine`, `model` | Docker restart count |
| `llm_gpu_utilization_ratio` | gauge | `host`, `gpu`, `uuid`, `name`, `vendor` | GPU util (0–1) |
| `llm_gpu_memory_used_bytes` / `_total_bytes` | gauge | same | VRAM used / total |
| `llm_gpu_temperature_celsius` | gauge | same | Temperature |
| `llm_gpu_power_watts` | gauge | same | Power draw |
| `llm_gpu_process_memory_bytes` | gauge | `host`, `gpu`, `pid`, `process`, `model`, `server` | Per-process VRAM |
| `llm_model_group_info` | gauge | `server`, `model`, `group` | Join helper (always `1`) |

### Grafana Query Patterns

```promql
# Requests per group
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

# VRAM % per GPU
llm_gpu_memory_used_bytes / llm_gpu_memory_total_bytes * 100
```

## Not Instrumented & Troubleshooting

Not instrumented: text-to-speech, bots (Telegram/Slack/Discord/WhatsApp), per-thread memory (per-thread CPU time + process RSS/USS shown instead), circuit breaker state (visible on Model servers page). Stream token counts without upstream usage show `≈ est. tokens` unless `OBS_FORCE_STREAM_USAGE=true`. Native Anthropic `/v1/messages` **is** fully instrumented (OTel root spans, OpenInference, TTFT, tokens, live tracking, tenant isolation).

| Symptom | Cause / Fix |
|---|---|
| Live Traces `500 Upstream Err` (20–50ms, 0 tokens) | Upstream aborted TCP before headers. Gateway escapes non-ASCII (`ensure_ascii=True`) and strips thinking fields (`reasoning`, `cot_id`); check upstream `/health`. |
| Trace timestamps look offset | Backend sends UTC ISO 8601; UI parses via `window.parseIsoDate()` into browser local 24h (`HH:mm:ss`); hover shows full date/time. |
| Admin tables show headers only | Stale cached JS; hard refresh (`Ctrl+Shift+R` / `Cmd+Shift+R`) for latest `?v={{ asset_v }}`. |
| Models tab empty | No traffic on this replica since restart; send a request. |
| Groups show `"Not attributed"` | Pin GPU on GPUs tab or run agent with `--pid=host`. |
| GPU host `"stale"` | Poll older than 30s; check agent and token. |
| `/metrics` 403 / 401 | 403: set `OBS_METRICS_TOKEN` or `OBS_METRICS_ALLOW_ANONYMOUS=true`. 401: invalid/missing bearer token. |
| Sink `last_error` cannot connect | Test endpoint from inside the gateway container. |

## UI-Managed Integrations & Com0 Notifications

**Integrations** (Admin → Observability → **Integrations**): Fernet-encrypted (`ENCRYPTION_KEY`) in `obs_integration`, never returned by API (blank secret keeps stored value). Live immediately and propagated to other replicas within ~15s. Works even with `ENABLE_TELEMETRY=false`; overrides matching `OBS_EXPORTERS` env entry while enabled (env copy pauses to prevent double export). Includes **Test** button (sends one real span). Prometheus card is env-only and shows a copyable scrape config.

**Com0 notifications** (Observability → Alert Center → **Com0 notifications**, [com0.deziss.com](https://com0.deziss.com)): delivers alert rules over `com0` alongside `webhook`/`email` with per-incident idempotency keys.
- Env fallbacks (used only when in-app setting is empty): `COM0_ENABLED`, `COM0_API_KEY`, `COM0_BASE_URL` (`https://com0.deziss.com`), `COM0_PROJECT_ID`, `COM0_ALERT_CHANNEL` (`IN_APP`/`EMAIL`/`SMS`/`WHATSAPP`/`PUSH`), `COM0_ALERT_RECIPIENTS`, `COM0_INBOX_WORKFLOW`, `COM0_SENDER`.
- Admin inbox uses `subscriberRef = gw-<email>` with server-minted short-lived subscriber JWTs (cached ~60s before expiry).
- APIs (`x-csrf-token` on writes; reads manager, writes admin): `GET/PUT /admin/notifications/com0`, `POST /admin/notifications/com0/test`, `GET /admin/notifications/inbox`, `POST /admin/notifications/inbox/{id}/op` (`read|unread|seen|archive`), `POST /admin/notifications/inbox/read-all`. Key is Fernet-encrypted (`has_api_key` only).

## Multi-Tenant Tracing & Project Isolation

Every inference span is created via `PhoenixTraceManager.start_root_span(owner_id, provider, ...)` with `context=trace.Context()`, stripping any ambient parent (FastAPI middleware spans, incoming W3C `traceparent`). `FastAPIInstrumentor` is deliberately disabled so tenant spans are always trace roots. Per-platform grouping and query examples: **[TELEMETRY_GUIDE.md §3](../TELEMETRY_GUIDE.md#cross-platform-multi-tenancy)**.
