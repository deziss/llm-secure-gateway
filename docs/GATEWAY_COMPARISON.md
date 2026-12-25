# LLM Secure Gateway vs. other self-hosted LLM gateways

This page compares the LLM Secure Gateway with the gateways teams most often shortlist when they
run models on their own hardware. The Gateway column describes release **3.3.0** (Rust default
runtime `granian 2.8.10` + `llm_gateway_core` PyO3 core, optional standalone `llm_gateway_proxy`
Axum data plane, PostgreSQL 19, hot-path SQL `16 → 2 → 1 → 0`, Fleet Control Center, `"auto"`
Model Optimizer, End-to-End Agent Execution Waterfall, SecOps Incident Correlation Timeline, Port
Direct Access Traces, optional Conman orchestration, Official Python & TypeScript SDKs, context
overrides `034`, adaptive throttling `035`, MCP `stdio`/`sse` + Streamable HTTP `POST` SSE,
SAML 2.0 / SCIM 2.0, 117-preset catalog with `103/117` verified + `CustomProviderTransport`, and
10 bundled guardrail packs + optional external ML classifier sidecar).

Competitor facts were checked against vendor documentation and announcements in December 2026 and
are linked. A claim marked (vendor) comes from the vendor's own page and has not been tested by us.
"None found" means the pages we read do not describe the feature. It is not proof that the feature
is absent, and the search was not an exhaustive audit. Products change fast, so check the linked
pages before you decide.

Hosted routers (OpenRouter, Vercel AI Gateway, Cloudflare AI Gateway) are out of scope. The
earlier pricing table for them was removed because it could not be re-verified.

## The field in December 2026

| Project | Stack and licence | State |
| :--- | :--- | :--- |
| LLM Secure Gateway | Python (FastAPI) on **Granian** (Rust ASGI) + compiled **`llm_gateway_core`** PyO3 wheel, optional standalone **Axum** Rust proxy (`--profile rust-proxy`), **PostgreSQL 19**. AGPL-3.0-or-later (Community free; Pro/Enterprise via Licencia; see [COMMERCIAL_LICENSE.md](../COMMERCIAL_LICENSE.md)) | **3.3.0** (v3.0.0 GA released 2026-12-24) |
| [LiteLLM](https://github.com/BerriAI/litellm) | Python proxy. README: "Open Source AI Gateway for 100+ LLMs" with a "Rust core with Python SDK"; some features sit under a separate commercial licence | v1.113.0 released 2026-12-08 ([release notes](https://docs.litellm.ai/release_notes/v1.113.0/v1-113-0)). The Rust core is rolling out behind per-provider flags with the Python path as fallback ([launch post](https://docs.litellm.ai/blog/litellm-rust-launch)). The maintainers reported that v1.107.0, published to PyPI and Docker on 2026-10-21, came from a compromised release pipeline and carried credential-stealing malware; they say the official source tag was clean and the private enterprise release was not affected ([incident report](https://docs.litellm.ai/blog/security-incident-oct-21-2026)) |
| [Bifrost](https://github.com/maximhq/bifrost) | Go, by Maxim. Apache-2.0 core plus an Enterprise tier | The [Enterprise page](https://docs.getbifrost.ai/enterprise/overview) lists adaptive routing, clustering, guardrails, OIDC identity federation, audit logs, RBAC and Virtual MCPs |
| [Portkey](https://github.com/Portkey-AI/gateway) | MIT repository | Palo Alto Networks announced the acquisition on 2026-04-30 and closed it on 2026-05-29; Portkey is now the AI Gateway for Prisma AIRS ([press release](https://www.paloaltonetworks.com/company/press/2026/palo-alto-networks-completes-acquisition-of-portkey-to-secure-ai-agents)). Portkey announced on 2026-03-24 that its full gateway is open source ([press release](https://www.globenewswire.com/news-release/2026/03/24/3261574/0/en/Portkey-s-Gateway-is-Now-Fully-Open-Source-Processing-over-1-Trillion-Tokens-Every-Day.html), vendor). The repository README still describes the enterprise gateway merge as the 2.0 pre-release and lists semantic caching as hosted or enterprise |
| Kong AI Gateway | Kong Gateway plugins | AI Gateway 2.0 announced 2026-07-16 ([Kong blog](https://konghq.com/blog/product-releases/kong-ai-gateway-2-0-agentic-ai)). The AI MCP Proxy, AI MCP OAuth2, AI Semantic Cache and AI Semantic Prompt Guard plugins are Enterprise only per Kong's docs ([MCP Proxy](https://developer.konghq.com/plugins/ai-mcp-proxy/), [MCP OAuth2](https://developer.konghq.com/plugins/ai-mcp-oauth2/), [Semantic Cache](https://developer.konghq.com/plugins/ai-semantic-cache/), [Semantic Prompt Guard](https://developer.konghq.com/plugins/ai-semantic-prompt-guard/)) |
| [Agent Router](https://github.com/envoyproxy/ai-gateway) (formerly Envoy AI Gateway) | Envoy-based, Apache-2.0, an Agentic AI Foundation project | Renamed, same code and maintainers. Supports InferencePool and custom endpoint pickers; its [inference page](https://theagentrouter.ai/docs/capabilities/inference/) does not mention prefix- or KV-cache-aware selection |
| llm-d and [GKE Inference Gateway](https://docs.cloud.google.com/kubernetes-engine/docs/concepts/about-gke-inference-gateway) | Kubernetes. llm-d is a CNCF sandbox project; GKE runs the llm-d router as a managed service | llm-d 1.0 announced 2026-10-21 ([Google Cloud blog](https://cloud.google.com/blog/topics/ai-infrastructure/llm-d-1-0-an-open-source-stack-for-distributed-inference)). Serving-layer scheduling, not a general API gateway |
| Helicone | Open-source observability and gateway | Mintlify acquired it on 2026-03-03 and said it "will continue operating in maintenance mode" ([Mintlify](https://www.mintlify.com/blog/mintlify-acquires-helicone)). Dealroom reported on 2026-12-06 that Experiential Labs bought it and will keep maintaining it ([Dealroom](https://dealroom.co/news/179168-experiential-labs-acquires-llm-observability-startup-helicone/)). Maintenance status is unsettled |
| [TensorZero](https://github.com/tensorzero/tensorzero) | Apache-2.0 | Repository archived by its owner on 2026-06-12 and read-only. No fixes should be expected |

## Feature comparison

| Capability | LLM Secure Gateway | What the others document |
| :--- | :--- | :--- |
| MCP gateway | `/mcp` aggregates every active server (tools named `server__tool`, prompts as `<slug>__<prompt>`, resources as `gw+mcp://<slug>/...`); `/mcp/{slug}` proxies one. Supports **Streamable HTTP** (`POST` SSE wrapping + `GET` SSE + `subscriptions/listen`), legacy **HTTP+SSE** (`transport="sse"`, same-origin SSRF-guarded), and sandboxed **stdio** (`transport="stdio"`, off by default behind `MCP_ALLOW_STDIO_UPSTREAMS` + `MCP_STDIO_ALLOWED_COMMANDS` allowlist and minimal sanitized env). Upstream auth supports none, static header, OAuth 2.0 `client_credentials`, per-user `oauth_user`, and RFC 8693 `token_exchange`. Per-key and per-project allow and deny rules, tool-definition pinning, rate limits, audit events, agent-run steps, SSRF guard on every outbound URL. Community: 2 servers. Automated CI conformance runs in `mcp-conformance.yml` (`scripts/mcp_conformance.py`, **9/9 checks passing**) ([MCP.md](MCP.md)) | LiteLLM: Streamable HTTP, SSE and stdio (stdio off by default), upstream OAuth 2.0 including `client_credentials`, token exchange and ID-JAG, permissions by key, team and organization ([docs](https://docs.litellm.ai/docs/mcp)), semantic tool search since v1.101.0 ([release notes](https://docs.litellm.ai/release_notes/v1.101.0/v1-101-0)). Bifrost: STDIO, HTTP and SSE upstreams, OAuth, tool filtering per request or virtual key, Code Mode ([docs](https://docs.getbifrost.ai/mcp/overview)); the README's enterprise paragraph also names "MCP gateway", so confirm which parts need the Enterprise build. Kong: Enterprise only. Portkey: MCP gateway with authentication, access control and observability per its README; the edition is not stated |
| OAuth for MCP clients, tool pinning | OAuth 2.1 authorization server for clients (needs an https `MCP_PUBLIC_URL`): PKCE S256 only, client ID metadata documents (CIMD), pre-registered clients, optional dynamic registration (off), ES256 access tokens bound to one resource, rotating refresh tokens, a Connected apps page. Tokens never reach upstream servers | LiteLLM documents client-side OAuth discovery and registration; Kong has the MCP OAuth2 plugin (Enterprise). Tool-definition pinning: none found |
| SSO & provisioning | **OIDC** (Keycloak, Entra ID, Okta, Google, Authentik, any OIDC provider: code flow with PKCE, asymmetric signatures only, group-to-role mapping, domain and tenant allowlists, SSO-only mode with break-glass admins), pure-Python **SAML 2.0 SP** (metadata, HTTP-Redirect AuthnRequest, XXE/XSW-hardened XMLDSig verification via `cryptography`), and **SCIM 2.0** (`/scim/v2/Users` CRUD, safe filters, PatchOp, SHA-256 hashed bearer tokens). Pro and Enterprise ([SSO.md](SSO.md)) | Bifrost lists OIDC identity federation (Okta, Entra, Keycloak, Zitadel, Google) under Enterprise. Not reviewed for the others |
| Prefix-aware routing | `ROUTING_STRATEGY=prefix_aware`: hashes the conversation prefix (or `x-llm-gateway-session-id`) and sends the next turn to the backend that served the previous one, accelerated by Rust `blake2b_parts` / `rendezvous_rank`. Also accepts pushed serving-layer KV events (`POST /admin/routing/kv-events` and bearer-protected `/admin/routing/kv-events/vllm` for Kubernetes / vLLM / `llm-d` pod-IP mapping) and filters out unhealthy backends. A load guard spills to the next backend when KV use reaches 90% or the queue is long ([ROUTING.md](ROUTING.md)) | llm-d's router tracks which replicas hold each cached prefix and weighs load and predicted latency; GKE Inference Gateway runs it managed and adds predicted-latency routing in preview. This works at the serving layer on Kubernetes and goes deeper than a gateway can. Agent Router: InferencePool and custom pickers, prefix awareness not mentioned. Not reviewed for LiteLLM, Bifrost, Portkey and Kong |
| Load and GPU-aware routing | `least_busy`, `weighted_random`, `gpu_aware` (KV cache, queue depth, free GPU memory, latency, health) and `cost_aware`. Circuit breaker per backend, model fallback chains, aliases | GKE Inference Gateway scores servers on KV-cache use and queue depth. Bifrost's adaptive load balancing is an Enterprise feature |
| Model Optimizer (`"auto"`) | Multi-objective `"auto"` / `"smart-route"` / `"auto-router"` selection across cost, latency, quality (`quality_tier` 1–5 + complexity tier), and capacity headroom (`balanced`, `cost_first`, `latency_first`, `quality_first`, `custom` presets + per-project overrides). Enforces context-window, tool-calling, vision, and tenant budget constraints; includes dry-run `/admin/optimizer/simulate` and `X-Gateway-Optimizer` header | LiteLLM supports complexity/cost routing strategies; Bifrost offers adaptive routing in Enterprise; no unified 4-dimension constraint+dry-run optimizer with local `$0.00` budget steering found |
| Provider breadth | **117 provider presets** across 7 groups (**103/117 verified**, 3 deprecated, 11 unverified), native adapters for Azure OpenAI, Amazon Bedrock Converse, Google Vertex AI, plus `CustomProviderTransport` (`adapter_protocol: "custom_http"`) and a 3-state automated verifier (`GET /admin/providers/verification`, `POST /admin/providers/{id}/verify`) testing both `/models` and real minimal inference ([PROVIDERS.md](PROVIDERS.md)) | LiteLLM: "100+ LLMs" (README, vendor). Portkey: access to "over 3,000 LLMs" ([Palo Alto Networks blog](https://paloaltonetworks.com/blog/2026/05/securing-and-governing-ai-agents-at-scale-through-a-unified-ai-gateway), vendor; it counts models, so it is not comparable to our provider count) |
| GPU, node & Fleet Control Center | A per-host agent (`llm-gpu-agent`) reports VRAM, utilization, temperature, power and XID errors; the gateway scrapes engine KV-cache and queue metrics. **Fleet Control Center** (`GET /api/v1/observability/fleet-control`, **Observe › Infrastructure › Control center**) unifies GPUs, process-to-model VRAM allocation, server health, K8s workloads, quarantines, circuit breakers, concurrent agent capacity heuristics (`estimated_max_concurrent_agents`), and recommendations. Community: live boards for 1 GPU host; history, node hosts and K8s are Pro | llm-d and GKE read model-server metrics inside the endpoint picker. None found for the API gateways |
| Conman container & K8s orchestration | Optional **`deziss/conman`** integration (`CONMAN_*` env or encrypted DB settings in `SystemSetting`, `/admin/conman/*`) for Docker/Podman containers, Compose stacks, Swarm scaling, Kubernetes scope/workload actions (`scale`, `restart`, `delete_pod`), log tailing, `kubectl` hints, and cooldown-guarded remediation | None found built into the API gateways (typically delegated to external Kubernetes/Docker tools) |
| Port-access auditing & traces | The agent counts connections to model-serving ports (direct or through any proxy) including `ESTABLISHED` and `TIME_WAIT` sockets; the gateway attributes each to a key, owner and model, or flags it as a bypass. `DirectPortTraceStore` (`GET /api/v1/observability/port-access/traces`, **Observe › Infrastructure › Port direct access traces**) records direct/unexplained hits and unattributed GPU load findings (Redis-merged across replicas) and feeds SecOps correlation. Available on Community | None found |
| Self-hosted quirk repair | Empty replies are held, peeked up to `EMPTY_REPLY_PEEK_MAX_S=90` s, replayed once (non-streaming, fresh `cache_salt`, `chat_template_kwargs: {"enable_thinking": false}` when reasoning-only on vLLM, temperature >= 0.6) and then served from reasoning or answered with `502 empty_upstream_reply` (surfacing `reasoning_tokens`). When a thinking model exhausts `max_tokens` inside reasoning (`finish_reason=length`), the `200` response passes straight through without wasting a replay (`X-Gateway-Empty-Retry: truncated-reasoning`). Invalid hallucinated tool-call names are rejected/flagged or auto-aliased (`X-Gateway-Tool-Guard`) on both JSON and SSE streams. Qwen3-Coder XML and Hermes `<tool_call>` text becomes real `tool_calls`. Opt-in context recovery for oversize prompts and APC-safe Redis Context Manager (`compact` mode defers tool clearing until `CONTEXT_BG_SUMMARY_PCT`, `CONTEXT_KEEP_RECENT_TOOL_PAIRS=12` in prod compose). Vision, speech-to-text and text-to-speech bridges for text-only models, plus image and audio stripping when a model rejects them. Per-client profiles (Claude Code, Codex, Copilot, Cursor and others) shape reasoning output, usage and dropped parameters | None found |
| Cache isolation | Response cache partitioned per project (or per key, or shared by choice), keyed on every field that changes the answer, read only after authentication, model permission and input guardrails. `X-Gateway-Cache-Namespace` narrows it further. Optional `VLLM_CACHE_SALT` sends vLLM a per-partition `cache_salt` so one project cannot time another's prompts ([CACHING.md](CACHING.md)) | CACHING.md lists how other gateways scope their caches. No gateway doc we read sets vLLM's `cache_salt` |
| Semantic cache, prompt validation | Exact and semantic cache (`ENABLE_SEMANTIC_CACHE`, threshold 0.85, plain chat only). Semantic prompt gate with allow and deny exemplars (`/admin/prompt-exemplars`). Not gated by licence | Kong's semantic cache and semantic prompt guard are Enterprise only. Portkey's README lists semantic caching as hosted or enterprise |
| Guardrails and PII | Input and output guardrails (regex injection detection, warn or block) on every proxy path, including incremental scanning of streamed output. Request and response PII masking. **10 opt-in zero-dependency bundled guardrail packs** (`GUARDRAIL_PACKS`: OWASP LLM Top 10, secrets/credentials, PII finance/health, strict prompt injection, jailbreak/adversarial, code/shell safety, data exfiltration, toxicity/harassment, SQL/NoSQL injection, compliance restricted topics) ([GUARDRAIL_CONFORMANCE.md](GUARDRAIL_CONFORMANCE.md)) | LiteLLM has a Guardrail Garden and policy templates ([v1.81.12](https://docs.litellm.ai/release_notes/v1.81.12/v1-81-12) notes). Bifrost lists guardrails as Enterprise. Portkey's README claims 40+ pre-built guardrails (vendor) |
| Alerting | Rules on gateway, GPU and node metrics, incident deduplication, acknowledge workflow, webhook (HMAC signed), SMTP and Com0 notifications, Alert Center. Pro | No comparable built-in rule engine found |
| SecOps Incident Timeline | `SecOpsEngine` (`services/secops_service.py`, `/admin/secops/*`, **System › Audit history**) correlates prompt injections, guardrail blocks, PII/secret detections, MCP denials/pin mismatches, direct port access, unattributed GPU load, and auth failures into tenant-scoped `SecurityIncident` timelines (`OWASP-LLM01`/`06`/`08`, `GOV-POLICY`, `INFRA-ACCESS`) with status workflows and webhooks | None found as an integrated cross-layer AI SecOps timeline |
| Agent runs & waterfall | Runs and steps are stitched from `x-llm-gateway-run-id` or body signals, with **End-to-End Agent Execution Waterfalls** (`GET /api/v1/observability/agent-runs/{run_id}/timeline`) combining gateway LLM calls, MCP calls (W3C `traceparent`), client-reported spans (`POST /v1/agents/steps`: `tool`, `db`, `mcp`, `compact`, `handoff`, `cache`, `llm`), and subagent child runs. Pro | None found |
| Official SDKs | First-party Python (`llm-gateway-sdk` `0.2.0` / `deziss_gateway` compat namespace, sync/async `Gateway` + zero-dep `agent_run`) and zero-dep TypeScript (`@deziss/gateway` `0.1.0` + `@deziss/gateway/node` `AsyncLocalStorage` attribution), alongside drop-in OpenAI & Anthropic SDK compatibility ([SDK.md](SDK.md)) | LiteLLM provides Python proxy/SDK; Portkey provides JS/Python SDKs; Bifrost uses OpenAI/Anthropic SDKs |
| Governance and key security | RBAC, scoped virtual keys with rotation policies and grace windows, per-project budgets with an 80% warning and `X-Budget-Status`, per-tenant policy profiles, compliance report endpoint, capture levels (`metadata`, `redacted`, `full`), audit log, backend keys Fernet-encrypted at rest. None of this is capability-gated except SSO; Community quotas still apply | Bifrost lists audit logs, RBAC and access profiles as Enterprise. Portkey's README lists governance and PII redaction as hosted or enterprise |
| Licensing tiers | AGPL-3.0-or-later code. Community: live boards, 1 project, 1 GPU host, 2 MCP servers, 2 model servers, 5 API keys. Pro: history, alerts, integrations, registration, invites, SSO and higher quotas. Enterprise: no quotas ([LICENSING.md](LICENSING.md)) | Bifrost: Apache-2.0 core plus Enterprise tier. LiteLLM: open core with a commercial licence for some features. Kong: the AI plugins above are Enterprise. Agent Router: Apache-2.0 |

## Latency

### Live Docker Benchmark: PostgreSQL 19.0 + Redis 8.12 + Rust Stack (`v3.0.0`)

Measured on an idle 12-core Linux host (`7.0.0-56-generic`, `x86_64`) against live containerized
**PostgreSQL 19.0** (`postgres:19-alpine`), **Redis 8.12** (`redis:8.12.0-alpine`), and a mock
vLLM HTTP upstream on a private Docker bridge network:

- **Main gateway image (`Dockerfile`, `--target runtime`):** **`158 MB`** (`granian 2.8.10` + compiled
  `llm_gateway_core 0.1.0` PyO3 wheel, `SPEND_ASYNC_FLUSH=true`).
- **`rust_core` micro-benchmark (100 KB prompt `RegexSet` scan, `200` runs):** Python `7.598 ms` →
  Rust **`0.265 ms`** (**`28.7×` faster**). `blake2b_parts` (16 KB): **`0.1420 ms`**.
- **Standalone Rust proxy (`Dockerfile.rust-proxy`):** **`16.8 MB`** (`axum` + `tokio` + `reqwest` +
  `rustls` + Redis Lua RPM limiter + SHA-256 auth + BLAKE2b routing + async `XADD gw:dp:usage`).

| Target (`POST /v1/chat/completions`) | Conc | p50 (ms) | p95 (ms) | p99 (ms) | RPS | Notes |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `direct-mock` (baseline) | 1 | 0.66 | 1.08 | 1.36 | 1,373.8 | Direct to mock vLLM |
| `direct-mock` (baseline) | 10 | 11.68 | 13.47 | 14.05 | 906.1 | Direct to mock vLLM |
| `direct-mock` (baseline) | 50 | 50.87 | 213.45 | 244.52 | 626.6 | Direct to mock vLLM |
| `direct-mock` (baseline) | 100 | 140.00 | 347.82 | 379.62 | 503.7 | Direct to mock vLLM |
| `granian` (`w=1`, PG19 + Redis + `rust_core`) | 1 | 6.05 | 10.29 | 13.51 | 151.6 | Full Python middleware + PG19/Redis |
| `granian` (`w=1`, PG19 + Redis + `rust_core`) | 10 | 69.53 | 101.92 | 108.92 | 135.8 | 1 worker CPU-bound |
| `granian` (`w=1`, PG19 + Redis + `rust_core`) | 50 | 330.99 | 652.11 | 887.22 | 133.5 | Queues cleanly |
| `granian` (`w=1`, PG19 + Redis + `rust_core`) | 100 | 488.54 | 1,125.07 | 1,229.88 | 158.6 | Queues cleanly |
| **`granian` (`w=4`, PG19 + Redis + `rust_core`)** | 1 | 6.22 | 9.14 | 9.58 | 149.0 | 4 workers, live PG19 + Redis |
| **`granian` (`w=4`, PG19 + Redis + `rust_core`)** | 10 | **20.18** | **34.46** | **39.66** | **450.3** | **+8.5 ms added p50** |
| **`granian` (`w=4`, PG19 + Redis + `rust_core`)** | 50 | 145.11 | 469.96 | 688.80 | 243.2 | 4 workers |
| **`granian` (`w=4`, PG19 + Redis + `rust_core`)** | 100 | 238.22 | 625.84 | 693.50 | 270.9 | 4 workers |
| **`granian` (`w=4`, PG19 + Redis + `rust_core`)** | 200 | 403.77 | 707.94 | 753.10 | 243.2 | 4 workers |
| **`rust-proxy`** (`rust_proxy_enabled=true`, Redis) | 1 | **1.95** | **3.19** | **3.73** | **477.4** | **+1.29 ms added p50** |
| **`rust-proxy`** (`rust_proxy_enabled=true`, Redis) | 10 | **11.45** | **24.55** | **28.22** | **790.9** | Near direct-mock parity |
| **`rust-proxy`** (`rust_proxy_enabled=true`, Redis) | 50 | 67.03 | 265.39 | 413.61 | **491.4** | 2,610/2,610 usage events in Redis |
| **`rust-proxy`** (`rust_proxy_enabled=true`, Redis) | 100 | 176.43 | 800.94 | 968.92 | **360.1** | Stream-verified |
| **`rust-proxy`** (`rust_proxy_enabled=true`, Redis) | 500 | **488.35** | **871.07** | **935.64** | **498.8** | **4.7× RPS vs single Python worker** |

*(When `rust_proxy_enabled=false`, `rust-proxy` transparently falls back through Python: `191.0 RPS`
at `c=10`, `49.76 ms` p50 at `c=1`. Note that the mock upstream shares the same 12-core host as
the load generator and servers, so multi-host dedicated-network deployments can achieve lower tail
latency.)*

### Idle-host single-worker sweep (post-`v2.14.1` working tree, `uvicorn 0.56.0`)

Measured on an idle 12-core Linux host (`7.0.0-56-generic`, `x86_64`, Python `3.14.11`,
`httpx 0.29.0`, `uvloop 0.24.0`, `httptools 0.9.0`; start/end load average **`0.74, 0.86, 0.98` →
`1.99, 1.36, 1.15`**) with [`scripts/benchmark_gateway.py`](../scripts/benchmark_gateway.py)
(`--requests 200 --concurrency 1,10,50,100,500 --with-guardrails`, warmup `min(max(20, c), 50)`,
3 isolated loopback OS processes, in-memory SQLite, Redis disabled, warm `x-api-key` cache,
`THROTTLE_MODE=observe`, `ENABLE_AUDIT_DB=false`, `ENABLE_SEMANTIC_CACHE=false`).

After adding the `owner.flags` TTL cache (`0` warm `SELECT`s) and optional `SPEND_ASYNC_FLUSH`
(`0` sync SQL queries, verified in
[`tests/test_hot_path_sql_budget.py`](../tests/test_hot_path_sql_budget.py)):

| `SPEND_ASYNC_FLUSH` | Guardrails | Conc | p50 (ms) | p95 (ms) | p99 (ms) | RPS | Added p50 (ms) | Added p95 (ms) | CPU % | RSS (MB) |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `false` (`1` sync INSERT) | off | 1 | 5.9 | 9.7 | 10.2 | 157.0 | 5.1 | 8.3 | 85.5 | 166.3 |
| `false` (`1` sync INSERT) | off | 10 | 68.5 | 124.4 | 234.1 | 126.4 | 49.4 | 100.0 | 102.4 | 167.7 |
| `false` (`1` sync INSERT) | off | 50 | 258.6 | 672.3 | 993.5 | 142.4 | 152.3 | 297.8 | 97.6 | 170.2 |
| `false` (`1` sync INSERT) | off | 100 | 490.2 | 1163.5 | 1359.1 | 143.4 | 249.7 | 550.0 | 92.5 | 170.4 |
| `false` (`1` sync INSERT) | off | 500 | 4059.3 | 6917.0 | 7218.3 | 68.7 | 1473.9 | 2849.9 | 50.1 | 207.4 |
| `false` (`1` sync INSERT) | on | 1 | 5.8 | 9.8 | 10.6 | 157.9 | 4.9 | 8.1 | 86.8 | 166.7 |
| `false` (`1` sync INSERT) | on | 10 | 52.6 | 63.4 | 75.5 | 188.5 | 35.2 | 44.7 | 102.7 | 168.1 |
| `false` (`1` sync INSERT) | on | 50 | 287.3 | 585.5 | 698.2 | 164.6 | 166.8 | 156.2 | 99.6 | 172.9 |
| `false` (`1` sync INSERT) | on | 100 | 626.5 | 1631.4 | 1672.7 | 115.9 | 262.3 | 763.9 | 94.4 | 172.9 |
| `false` (`1` sync INSERT) | on | 500 | 4477.8 | 7101.8 | 7509.9 | 66.0 | 2913.1 | 4325.5 | 53.8 | 205.9 |
| `true` (`0` sync SQL) | off | 1 | 7.3 | 10.6 | 12.2 | 131.7 | 6.4 | 9.0 | 86.9 | 166.9 |
| `true` (`0` sync SQL) | off | 10 | 44.7 | 71.4 | 119.1 | **202.4** | **27.1** | **51.9** | 101.2 | 168.2 |
| `true` (`0` sync SQL) | off | 50 | 183.5 | 559.5 | 717.7 | 192.7 | 105.7 | 286.3 | 94.4 | 169.1 |
| `true` (`0` sync SQL) | off | 100 | 426.3 | 1044.8 | 1081.5 | 173.3 | 119.7 | 255.7 | 96.2 | 174.3 |
| `true` (`0` sync SQL) | off | 500 | 1924.6 | 3955.2 | 4363.6 | 106.0 | 97.9 | 424.5 | 65.7 | 178.4 |
| `true` (`0` sync SQL) | on | 1 | 6.9 | 10.6 | 11.9 | 131.9 | 6.0 | 9.0 | 85.7 | 166.8 |
| `true` (`0` sync SQL) | on | 10 | 48.4 | 69.1 | 74.8 | 192.8 | 30.6 | 49.8 | 102.2 | 168.2 |
| `true` (`0` sync SQL) | on | 50 | 246.7 | 699.0 | 1080.2 | 141.8 | 80.2 | 112.2 | 90.8 | 170.3 |
| `true` (`0` sync SQL) | on | 100 | 391.3 | 1077.5 | 1137.8 | 166.8 | 101.4 | 439.4 | 94.2 | 170.4 |
| `true` (`0` sync SQL) | on | 500 | 1848.6 | 3021.5 | 3373.6 | 140.6 | 611.5 | 622.6 | 80.4 | 171.4 |

> **What this proves — and what it does NOT prove:**
> - A **single Python/Uvicorn worker** saturates 1 CPU core (`~100%`) around **`190–202 RPS`** at
>   `c=10–50`; beyond `c=50`, requests queue without errors and RSS stays flat (`166–178 MB` with
>   `SPEND_ASYNC_FLUSH=true`, `166–207 MB` with sync flush).
> - Enabling `SPEND_ASYNC_FLUSH=true` roughly **doubles `c=500` throughput** (`68.7 → 106.0 RPS`
>   off, `66.0 → 140.6 RPS` on) and halves `c=500` p50 latency (`4.1 s → 1.9 s`).
> - Inline `SQL/req` polling in the harness was blocked by `AuthMiddleware` (`401` on the
>   benchmark-only probe route); exact per-request SQL counts (`16 → 2 → 1 → 0`) are asserted by
>   [`tests/test_hot_path_sql_budget.py`](../tests/test_hot_path_sql_budget.py).
> - **Do not treat this as a multi-host enterprise capacity claim:** it uses 1 worker, in-memory
>   SQLite, disabled Redis, and an immediate loopback mock upstream. Multi-worker scaling,
>   production PostgreSQL + Redis RTT/connections, multi-provider routing overhead, and compiled
>   Granian / `llm_gateway_core` / `llm_gateway_proxy` Rust binaries still need dedicated-host runs.

### Historical baseline: hot-path SQL caching (v2.13.0, moderate host load)

Measured on **v2.13.0** (Linux `7.0.0-48-generic`, 12 CPUs, `uvicorn 0.56.0`, `--requests 200
--with-guardrails`, warmup `20`) under moderate load (`3.08–3.68`). The optimization reduced warm
`POST /v1/chat/completions` from **16 SQL queries** (9.22 ms SQL time) to **2 SQL queries**
(1 `SELECT owner` + 1 `INSERT spendrecord`, 0.80 ms SQL time):

| Suite | Route | Concurrency | p50 (ms) | p95 (ms) | p99 (ms) | RPS | Added p50 (ms) | Added p95 (ms) |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| default (`guardrails=off`) | `GET /health` | 1 | 10.7 | 12.1 | 13.0 | 94.0 | — | — |
| default (`guardrails=off`) | `GET /v1/models` | 1 | 6.7 | 13.7 | 16.0 | 115.6 | — | — |
| default (`guardrails=off`) | `POST /v1/chat/completions` (direct mock) | 1 | 2.3 | 4.0 | 5.1 | 390.8 | — | — |
| default (`guardrails=off`) | `POST /v1/chat/completions` (gateway) | 1 | 28.0 | 34.5 | 35.5 | 36.6 | 25.6 | 30.6 |
| default (`guardrails=off`) | `GET /health` | 10 | 47.8 | 87.9 | 110.3 | 187.6 | — | — |
| default (`guardrails=off`) | `GET /v1/models` | 10 | 46.3 | 126.6 | 171.5 | 180.0 | — | — |
| default (`guardrails=off`) | `POST /v1/chat/completions` (direct mock) | 10 | 46.8 | 52.4 | 54.2 | 228.2 | — | — |
| default (`guardrails=off`) | `POST /v1/chat/completions` (gateway) | 10 | 145.1 | 170.6 | 183.7 | 68.9 | 98.2 | 118.2 |
| `guardrails=on` | `GET /health` | 1 | 7.8 | 11.8 | 12.9 | 121.2 | — | — |
| `guardrails=on` | `GET /v1/models` | 1 | 6.8 | 13.0 | 14.6 | 119.4 | — | — |
| `guardrails=on` | `POST /v1/chat/completions` (direct mock) | 1 | 4.7 | 5.8 | 6.7 | 210.0 | — | — |
| `guardrails=on` | `POST /v1/chat/completions` (gateway) | 1 | 21.7 | 31.8 | 34.6 | 44.6 | 16.9 | 26.0 |
| `guardrails=on` | `GET /health` | 10 | 44.5 | 102.3 | 117.8 | 193.3 | — | — |
| `guardrails=on` | `GET /v1/models` | 10 | 57.8 | 111.5 | 126.1 | 151.9 | — | — |
| `guardrails=on` | `POST /v1/chat/completions` (direct mock) | 10 | 68.6 | 118.8 | 123.7 | 126.1 | — | — |
| `guardrails=on` | `POST /v1/chat/completions` (gateway) | 10 | 184.1 | 276.1 | 319.2 | 51.6 | 115.5 | 157.4 |

### Before vs. after hot-path SQL caching (v2.13.0)

| Pass (`POST /v1/chat/completions` gateway) | Concurrency | SQL queries | p50 (ms) | p95 (ms) | RPS | Added p50 (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| Before SQL caching (`guardrails=off`) | 1 | 16 | 49.7 | 61.7 | 20.3 | 44.6 |
| After SQL caching (`guardrails=off`) | 1 | 2 | 28.0 | 34.5 | 36.6 | 25.6 |
| Before SQL caching (`guardrails=off`) | 10 | 16 | 371.6 | 503.9 | 26.0 | 320.3 |
| After SQL caching (`guardrails=off`) | 10 | 2 | 145.1 | 170.6 | 68.9 | 98.2 |
| Before SQL caching (`guardrails=on`) | 1 | 16 | 49.9 | 62.2 | 20.5 | 45.1 |
| After SQL caching (`guardrails=on`) | 1 | 2 | 21.7 | 31.8 | 44.6 | 16.9 |
| Before SQL caching (`guardrails=on`) | 10 | 16 | 403.3 | 627.4 | 23.6 | 351.9 |
| After SQL caching (`guardrails=on`) | 10 | 2 | 184.1 | 276.1 | 51.6 | 115.5 |

> **Measurement disclosure:** Both runs ran on the same 12-core Linux host with moderate background
> load (baseline start/end load average: `4.29, 4.60, 5.83` → `5.84, 5.06, 5.87`; after-optimization
> start/end load average: `3.08, 4.88, 5.65` → `3.68, 4.70, 5.52`), substantially quieter than the
> earlier v2.12.0 capture (`15.39` on 12 cores). Even bare loopback mock calls (`2.3–4.7 ms` at c=1,
> `46.8–68.6 ms` at c=10) reflect local scheduling jitter, so absolute figures should still be
> interpreted as single-worker loopback upper bounds rather than dedicated-host production latency.
> In-memory SQLite and disabled Redis isolate Python/middleware overhead; production Postgres + Redis
> adds network RTT. Hot-path SQL caching cut `guardrails=off` added p50 by **42.6%** at c=1 and
> **69.3%** at c=10 (**2.65×** throughput: `26.0` → `68.9` RPS).

Vendor figures for other gateways use different harnesses. LiteLLM's Rust launch post reports
about 0.05 ms of overhead for a Rust forwarding harness against about 7.5 ms for its Python path
at 10 concurrent clients, and says the harness is a thin forwarding gateway, not the shipped core
([post](https://docs.litellm.ai/blog/litellm-rust-launch), vendor). Bifrost's README reports 11
microseconds of added overhead at 5,000 requests per second and does not say who ran the benchmark
or what was enabled ([README](https://github.com/maximhq/bifrost), vendor). We do not put either
number next to ours.

## Where the Gateway is strongest

The strongest area is running models on your own hardware: GPU and engine telemetry, queue-aware
routing, port-access auditing, repair of empty or malformed replies from self-hosted models, and
alerting, all in one service next to the governance plane. It also keeps most of that governance
(RBAC, budgets, audit, key encryption, policy profiles) free of licence gates. The MCP gateway adds
tool pinning, a client-facing OAuth server, upstream OAuth 2.0 (`client_credentials`, `oauth_user`,
RFC 8693 `token_exchange`), and Streamable HTTP / SSE / sandboxed stdio transports.

## Where it lags

- 11 of 117 provider presets remain `verified=False` (`103/117` verified, including `Self-hosted
  & local` `15/15` and `Enterprise & private` `6/6`) until their `/models` endpoints are confirmed
  against vendor docs; 3 more are kept but marked `deprecated` (`kluster`, `glhf`, `openpipe`). A
  provider outside the catalog works only if it speaks the OpenAI protocol.
- MCP SSE streaming (`GET /mcp`, `subscriptions/listen`) and CI conformance
  (`mcp-conformance.yml`) shipped in `v2.13.1`; `prompts/*` and `resources/*` are now aggregated on
  `/mcp` (`<slug>__<prompt>`, `gw+mcp://<slug>/...`), but only a single optional
  `@modelcontextprotocol/inspector` job drives the conformance suite.
- Prefix-aware routing infers affinity from its own routing history. llm-d reads real cache state
  at the serving layer, which is more accurate, but it needs Kubernetes.
- Turning on SSO-only mode selectively revokes pre-existing password and legacy session cookies
  (while keeping SSO sessions and break-glass password sessions active), and admins can revoke an
  individual user's sessions via `POST /admin/users/{user_id}/revoke-sessions`; revocation checks
  cached state with cross-worker invalidation (`cache_bus`) rather than a full session table
  ([SSO.md](SSO.md#sso-only-mode-and-break-glass)).
- Community has no observability history, alert center, export integrations, registration, invites
  or SSO. Those are Pro.
- No SOC 2, HIPAA or similar certificates. The audit, RBAC, encryption and capture-level features
  help with compliance work, but we hold no attestation. See [COMPLIANCE_MAPPING.md](COMPLIANCE_MAPPING.md).
- No hosted SaaS. The Gateway is self-hosted only.
- Bundled guardrail packs are pattern-based (regex + optional exemplar gate), not ML classifier
  models or third-party vendor SaaS packs.
- The code is Python and AGPL-3.0. Go and Rust routers aim for lower per-request overhead, and
  some legal teams will not accept AGPL for a service they modify.
- Warm chat requests dropped from `16 → 2` SQL queries (`v2.13.1`), then `2 → 1` (`0` SELECTs)
  and `0` sync SQL with `SPEND_ASYNC_FLUSH=true`. On an idle host a single Python/Uvicorn worker
  reaches **`202.4 RPS`** at `c=10` (`27.1 ms` added p50, ~100% of 1 CPU core) and queues cleanly
  through `c=500` (`106–141 RPS` with async spend flush; see [Latency](#latency)), though
  multi-worker, live Postgres + Redis, and compiled Rust (`granian` / `llm_gateway_core` /
  `llm_gateway_proxy`) benchmarks are still pending.

## A different category: Archestra

[Archestra](https://github.com/archestra-ai/archestra) is an AI platform that includes an LLM
gateway. Its README lists a chat front end with Slack, Teams and email, an agent runtime with
scheduled and webhook triggers and sandboxed code execution, a private MCP registry, an MCP gateway
with OAuth on-behalf-of, an A2A gateway and a RAG knowledge base. It is open core: AGPL-3.0 plus an
enterprise licence, and free for teams under 30 users. Adopting it means moving teams onto its
platform. Adopting this gateway means putting governance and routing in front of models you already
run. We removed the earlier latency comparison against Archestra because its figures could not be
re-verified.

## Which to choose

- Choose the LLM Secure Gateway when you run vLLM, Ollama or similar on your own GPUs and want
  governance, GPU-aware routing and alerting in one self-hosted service. Check that Pro covers the
  history, alerting and SSO you need, and that AGPL is acceptable.
- Choose LiteLLM when provider breadth or MCP upstream authentication and transports matter most.
  Pin versions and verify image signatures, given the October 2026 incident.
- Choose Bifrost when you want a Go gateway with an Apache-2.0 core and can live with adaptive
  load balancing, guardrails and RBAC in the Enterprise tier.
- Choose Agent Router, llm-d or GKE Inference Gateway when you run on Kubernetes and want
  engine-level prefix and load scheduling.
- Choose Kong when you already run Kong and will buy the Enterprise AI plugins.
- Portkey now sits inside Prisma AIRS, so it fits teams already buying Palo Alto Networks. Confirm
  which edition of the open-source gateway you would run.
- Do not start new work on TensorZero, and treat Helicone's future as uncertain.
