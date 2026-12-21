# LLM Secure Gateway vs. other self-hosted LLM gateways

This page compares the LLM Secure Gateway with the gateways teams most often shortlist when they
run models on their own hardware. The Gateway column describes the code at the current development
head: release 2.2.8 plus the unreleased MCP gateway, OIDC single sign-on, prefix-aware routing,
Community live observability and provider catalog work (see the `[Unreleased]` section of
[CHANGELOG.md](../CHANGELOG.md)).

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
| LLM Secure Gateway | Python (FastAPI). AGPL-3.0-or-later. Community is free; Pro and Enterprise need a Licencia key ([LICENSING.md](LICENSING.md)) | 2.2.8 released 2026-12-11 |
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
| MCP gateway | Beta. `/mcp` aggregates every active server (tools named `server__tool`); `/mcp/{slug}` proxies one. Streamable HTTP upstreams only, with no auth or a static header. Per-key and per-project allow and deny rules, tool-definition pinning (a changed tool stays hidden until an operator approves it), rate limits, audit events, agent-run steps, SSRF guard on every outbound URL. Community: 2 servers ([MCP.md](MCP.md)) | LiteLLM: Streamable HTTP, SSE and stdio (stdio off by default), upstream OAuth 2.0 including `client_credentials`, token exchange and ID-JAG, permissions by key, team and organization ([docs](https://docs.litellm.ai/docs/mcp)), semantic tool search since v1.101.0 ([release notes](https://docs.litellm.ai/release_notes/v1.101.0/v1-101-0)). Bifrost: STDIO, HTTP and SSE upstreams, OAuth, tool filtering per request or virtual key, Code Mode ([docs](https://docs.getbifrost.ai/mcp/overview)); the README's enterprise paragraph also names "MCP gateway", so confirm which parts need the Enterprise build. Kong: Enterprise only. Portkey: MCP gateway with authentication, access control and observability per its README; the edition is not stated |
| OAuth for MCP clients, tool pinning | OAuth 2.1 authorization server for clients (needs an https `MCP_PUBLIC_URL`): PKCE S256 only, client ID metadata documents (CIMD), pre-registered clients, optional dynamic registration (off), ES256 access tokens bound to one resource, rotating refresh tokens, a Connected apps page. Tokens never reach upstream servers | LiteLLM documents client-side OAuth discovery and registration; Kong has the MCP OAuth2 plugin (Enterprise). Tool-definition pinning: none found |
| SSO | OIDC (Keycloak, Entra ID, Okta, Google, Authentik, any OIDC provider): code flow with PKCE, asymmetric signatures only, group-to-role mapping, domain and tenant allowlists, SSO-only mode with break-glass admins. Pro and Enterprise. No SAML, no SCIM ([SSO.md](SSO.md)) | Bifrost lists OIDC identity federation (Okta, Entra, Keycloak, Zitadel, Google) under Enterprise. Not reviewed for the others |
| Prefix-aware routing | `ROUTING_STRATEGY=prefix_aware`: hashes the conversation prefix (or `x-llm-gateway-session-id`) and sends the next turn to the backend that served the previous one. A load guard spills to the next backend when KV use reaches 90% or the queue is long. Affinity is per tenant and shared across replicas through Redis. It learns from where it sent earlier requests and does not read what each engine has cached ([ROUTING.md](ROUTING.md)) | llm-d's router tracks which replicas hold each cached prefix and weighs load and predicted latency; GKE Inference Gateway runs it managed and adds predicted-latency routing in preview. This works at the serving layer on Kubernetes and goes deeper than a gateway can. Agent Router: InferencePool and custom pickers, prefix awareness not mentioned. Not reviewed for LiteLLM, Bifrost, Portkey and Kong |
| Load and GPU-aware routing | `least_busy`, `weighted_random`, `gpu_aware` (KV cache, queue depth, free GPU memory, latency, health) and `cost_aware`. Circuit breaker per backend, model fallback chains, aliases | GKE Inference Gateway scores servers on KV-cache use and queue depth. Bifrost's adaptive load balancing is an Enterprise feature |
| Provider breadth | 38 provider presets (OpenAI, Anthropic, Gemini, Groq, Mistral, DeepSeek, xAI, Together, Fireworks, Cerebras, OpenRouter and others), three of them with native adapters (Azure OpenAI, Amazon Bedrock Converse, Google Vertex AI). Any other OpenAI-compatible URL works as a custom server. Self-hosted engines: vLLM, Ollama, llama.cpp, SGLang, TGI, Ray Serve, NIM and more ([PROVIDERS.md](PROVIDERS.md)) | LiteLLM: "100+ LLMs" (README, vendor). Portkey: access to "over 3,000 LLMs" ([Palo Alto Networks blog](https://paloaltonetworks.com/blog/2026/05/securing-and-governing-ai-agents-at-scale-through-a-unified-ai-gateway), vendor; it counts models, so it is not comparable to our provider count) |
| GPU and node telemetry | A per-host agent (`llm-gpu-agent`) reports VRAM, utilization, temperature, power and XID errors; the gateway also scrapes engine KV-cache and queue metrics. Used by the boards, alert rules and `gpu_aware` routing. Community: live boards for 1 GPU host. History, node hosts and Kubernetes are Pro | llm-d and GKE read model-server metrics inside the endpoint picker. None found for the API gateways |
| Port-access auditing | The agent counts connections to model-serving ports (direct or through any proxy). The gateway attributes each to a key, owner and model, or flags it as a bypass of the gateway. The report is available on Community. Needs the agent on the host | None found |
| Self-hosted quirk repair | Empty replies are held, replayed once (non-streaming, fresh `cache_salt`, temperature of at least 0.6) and then served from reasoning or answered with `502 empty_upstream_reply` (surfacing `reasoning_tokens`). When a thinking model exhausts `max_tokens` inside reasoning (`finish_reason=length`), the `200` response passes straight through without wasting a replay (`X-Gateway-Empty-Retry: truncated-reasoning`). Invalid hallucinated tool-call names are rejected/flagged or auto-aliased (`X-Gateway-Tool-Guard`) on both JSON and SSE streams. Qwen3-Coder XML and Hermes `<tool_call>` text becomes real `tool_calls`. Opt-in context recovery for oversize prompts and Redis Context Manager (`compact` mode). Vision, speech-to-text and text-to-speech bridges for text-only models, plus image and audio stripping when a model rejects them. Per-client profiles (Claude Code, Codex, Copilot, Cursor and others) shape reasoning output, usage and dropped parameters | None found |
| Cache isolation | Response cache partitioned per project (or per key, or shared by choice), keyed on every field that changes the answer, read only after authentication, model permission and input guardrails. `X-Gateway-Cache-Namespace` narrows it further. Optional `VLLM_CACHE_SALT` sends vLLM a per-partition `cache_salt` so one project cannot time another's prompts ([CACHING.md](CACHING.md)) | CACHING.md lists how other gateways scope their caches. No gateway doc we read sets vLLM's `cache_salt` |
| Semantic cache, prompt validation | Exact and semantic cache (`ENABLE_SEMANTIC_CACHE`, threshold 0.85, plain chat only). Semantic prompt gate with allow and deny exemplars (`/admin/prompt-exemplars`). Not gated by licence | Kong's semantic cache and semantic prompt guard are Enterprise only. Portkey's README lists semantic caching as hosted or enterprise |
| Guardrails and PII | Input and output guardrails (regex injection detection, warn or block) on every proxy path, including incremental scanning of streamed output. Request and response PII masking. No third-party guardrail packs bundled ([GUARDRAIL_CONFORMANCE.md](GUARDRAIL_CONFORMANCE.md)) | LiteLLM has a Guardrail Garden and policy templates ([v1.81.12](https://docs.litellm.ai/release_notes/v1.81.12/v1-81-12) notes). Bifrost lists guardrails as Enterprise. Portkey's README claims 40+ pre-built guardrails (vendor) |
| Alerting | Rules on gateway, GPU and node metrics, incident deduplication, acknowledge workflow, webhook (HMAC signed), SMTP and Com0 notifications, Alert Center. Pro | No comparable built-in rule engine found |
| Agent runs | Runs and steps are stitched from `x-llm-gateway-run-id` or body signals, with step waterfalls. MCP calls appear as steps with a W3C `traceparent`. Pro | None found |
| Governance and key security | RBAC, scoped virtual keys with rotation policies and grace windows, per-project budgets with an 80% warning and `X-Budget-Status`, per-tenant policy profiles, compliance report endpoint, capture levels (`metadata`, `redacted`, `full`), audit log, backend keys Fernet-encrypted at rest. None of this is capability-gated except SSO; Community quotas still apply | Bifrost lists audit logs, RBAC and access profiles as Enterprise. Portkey's README lists governance and PII redaction as hosted or enterprise |
| Licensing tiers | AGPL-3.0-or-later code. Community: live boards, 1 project, 1 GPU host, 2 MCP servers, 2 model servers, 5 API keys. Pro: history, alerts, integrations, registration, invites, SSO and higher quotas. Enterprise: no quotas ([LICENSING.md](LICENSING.md)) | Bifrost: Apache-2.0 core plus Enterprise tier. LiteLLM: open core with a commercial licence for some features. Kong: the AI plugins above are Enterprise. Agent Router: Apache-2.0 |

## Latency

The only latency figures we have were measured on v0.19.0, with pooled keep-alive HTTP clients,
warm caches, and the gateway in Docker next to Postgres and Redis. Authentication, CSRF policy,
rate limiting, budget checks and audit were on.

| Route | p50 | p95 |
| :--- | ---: | ---: |
| `/health` (close to a bare ASGI app on uvloop) | 3.4 ms | 5.1 ms |
| `/v1/models` (cookie auth, config, rate limit) | 8.3 ms | about 10 ms |

These numbers are old. The gateway has changed a great deal since v0.19, including the proxy path,
the guardrail plane and the cache. A re-measure for this release is pending, and until it lands
you should not quote the table as current.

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
tool pinning and a client-facing OAuth server, and is still in beta.

## Where it lags

- Provider breadth is below LiteLLM. We ship 38 presets and 3 native adapters; LiteLLM claims 100+
  providers. A provider outside the catalog works only if it speaks the OpenAI protocol.
- MCP is beta. Upstreams must be Streamable HTTP: there is no stdio bridge. Upstream
  authentication is none or a static header, with no upstream OAuth, token exchange or ID-JAG yet.
  Clients get single JSON responses, so SSE streaming is not built. `resources/*` and `prompts/*`
  work only on `/mcp/<slug>`. The inspector conformance runs are not done. LiteLLM and Bifrost
  cover more transports and upstream auth today.
- Prefix-aware routing infers affinity from its own routing history. llm-d reads real cache state
  at the serving layer, which is more accurate, but it needs Kubernetes.
- SSO is OIDC only, with no SAML or SCIM. Session cookies are stateless, so turning on SSO-only
  mode does not revoke existing password sessions. They expire on their own, or you rotate
  `AUTH_SECRET` to sign everyone out ([SSO.md](SSO.md#sso-only-mode-and-break-glass)).
- Community has no observability history, alert center, export integrations, registration, invites
  or SSO. Those are Pro.
- No SOC 2, HIPAA or similar certificates. The audit, RBAC, encryption and capture-level features
  help with compliance work, but we hold no attestation.
- No hosted SaaS. The Gateway is self-hosted only.
- Guardrail packs are not bundled. The built-in guardrails are pattern-based, with the optional
  exemplar gate on top.
- The code is Python and AGPL-3.0. Go and Rust routers aim for lower per-request overhead, and
  some legal teams will not accept AGPL for a service they modify.
- We have no current latency numbers (see above).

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
