# LLM Secure Gateway vs. the LLM Gateway Market

How the LLM Secure Gateway compares with the gateways teams shortlist most
(Respan, Bifrost, LiteLLM, Agent Router, Vercel AI Gateway, Cloudflare AI
Gateway, OpenRouter, Portkey, TrueFoundry, Kong AI Gateway). Figures for other
vendors are from the vendors' own published pages as of Nov 2026 and change
often — verify against their pricing pages before deciding.

## At a glance

| Gateway | Best for | Token price | Fee or plan cost | Volume discounts | Self-host | Built in beyond routing |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **LLM Secure Gateway** | **Self-hosted teams needing governance + GPU-aware routing on their own hardware** | **Your provider rates (zero markup)** | **Free OSS (AGPL-3.0)** | **Your provider contracts** | **Yes, first-class (Docker/K8s, air-gap friendly)** | **Alerting, agent-run tracing, GPU/node telemetry, budgets, RBAC, audit, policy profiles** |
| Respan | Lower token costs, traced | Up to 55% off list | 0% fee; plans from $0 | Grow with annual commitment | Gateway yes; platform on Enterprise | Tracing, evals, guardrails |
| Bifrost | Fast self-hosted Go gateway | Your provider rates | Free OSS; Enterprise custom | Your provider contracts | Yes (Apache 2.0) | Semantic caching, budgets |
| LiteLLM | Self-hosted Python proxy | Your provider rates | Free OSS; Enterprise custom | Your provider contracts | Yes | Spend tracking, budgets |
| Agent Router | Envoy and Kubernetes teams | Your provider rates | Free OSS; vendors sell hosted | Your provider contracts | Yes (Apache 2.0) | MCP gateway, token limits |
| Vercel AI Gateway | Hosted, no token markup | Provider list price | No markup; paid add-ons | Custom, on committed spend | No | Budgets, ZDR routing |
| Cloudflare AI Gateway | Teams already on Cloudflare | Provider list price | Core free; 5% on credits | None published | No | Caching, rate limiting |
| OpenRouter | Large hosted catalog | Provider list price | 5.5% fee (8% Business) | Fee only (Enterprise) | No | Provider fallback |
| Portkey | Prisma AIRS customers | Your provider rates | Free; Pro $49/mo | On gateway usage, not tokens | OSS gateway; VPC Enterprise | Guardrails, governance |
| TrueFoundry | Private deployment with serving | Pass-through | Free; Pro $25/user/mo | None published | VPC, air-gapped (Enterprise) | Model serving, MCP |
| Kong AI Gateway | Existing Kong users | Your provider rates | $25/mo + $100 per LLM | On control planes, not tokens | Hybrid or managed | API management plugins |

## Speed (where vendors publish)

We previously reproduced a vendor-benchmark table here (Respan 56k rps, Bifrost
18k, Portkey 4k, LiteLLM 268 rps / 4.34 ms). We removed it, for two honest
reasons: those numbers come from routing-plane-only harnesses published by the
vendors themselves (no auth, policy or audit plane), and the LiteLLM figure in
particular is stale — LiteLLM now ships a Rust core (`litellm/rust`) and
rebrands as "fastest, litest AI Gateway". Quoting either side's numbers against
the other is not defensible.

What we publish instead is the axis that matters for agentic traffic on slow
backends: **added latency on real gateway paths with the full governance plane
enabled** (auth, CSRF policy, rate limiting, budget checks, audit), measured
v0.19.0 (pooled keep-alive HTTP clients, warm caches, gateway in Docker
alongside Postgres + Redis):

| Route | p50 | p95 |
| :--- | ---: | ---: |
| `/health` (near bare ASGI+uvloop) | 3.4 ms | 5.1 ms |
| `/v1/models` (cookie auth + config + rate limit) | 8.3 ms | ~10 ms |

Notes for an honest reading:

- Go-native routers (Respan, Bifrost) win raw fan-out; the Gateway design targets
  the **sub-10 ms p95 added-to-TTFT** bar, which is what actually matters for
  multi-step agentic workflows over slower LLM backends (50–2000 ms+ per call).
- v0.19.0 removed the two biggest Python-side overheads: the whole middleware
  stack is pure ASGI (no `BaseHTTPMiddleware` body buffering, streaming forwarded
  frame-by-frame), the loop is uvloop, and Redis rate limiting / prompt caching
  are fully async (`redis.asyncio`). LiteLLM-class proxy overhead (multi-ms per
  request in Python) is the number being beaten, not the Go routers' rps records.

## Where the Gateway is ahead

| Capability | LLM Secure Gateway | Typical market position |
| :--- | :--- | :--- |
| **Alert & incident engine** | Declarative rules on any gateway/GPU/node metric, incident dedupe, ack workflow, webhook (HMAC) + email, UI Alert Center | Missing (TrueFoundry), Prometheus-out only (Kong), external APM (most) |
| **Agent-run correlation** | Automatic run/step stitching from headers or body signals, step waterfalls, SDK (`x-llm-gateway-run-id`) | Rare; most need OTel plumbing you write yourself |
| **GPU / node intelligence** | KV-cache, queue depth, VRAM, temperature, XID errors via node agents; queue-aware routing chooses the *least-busy GPU* | **Gateway-plane GPU awareness without adopting a Kubernetes inference stack.** Dedicated stacks (llm-d, NVIDIA Dynamo, AIBrix, vLLM production-stack/semantic-router) do prefix- and load-aware routing at the serving layer with Envoy/CRDs; typical API gateways in this list are model-plane only. If you run llm-d, the Gateway fronts it as one more backend. |
| **Port-access auditing** | The per-host agent counts every connection to model-serving ports (direct or via nginx/any proxy) and the gateway attributes each hit to a key/owner/model or flags it as gateway bypass | No gateway in this list sees traffic that never goes through it; this closes that blind spot on hosts running our agent |
| **Governance plane** | RBAC, structured denial codes, per-tenant policy profiles (`/admin/policy-profiles`), compliance report endpoint, retention tiers + capture levels (`metadata`/`redacted`/`full`), tamper trail audit | Portkey/Prisma closest; TrueFoundry Enterprise-only |
| **Zero markup, true OSS** | AGPL-3.0, all features in the binary, no seat pricing | Most "OSS" gateways hold guardrails/SSO behind enterprise tiers |
| **Air-gap friendliness** | Single container + Postgres + Redis; license check-in fail-open; no cloud control plane | TrueFoundry air-gap is Enterprise; hosted options (Vercel, CF, OpenRouter) N/A |
| **Cost attribution** | Per-key/project monthly budgets with soft 80% warnings, `X-Budget-Status`, per-model pricing catalog, spend rollups | LiteLLM closest; others partial |
| **Resilience** | Circuit breaker per backend+URL (single half-open probe), multi-URL fallback, model-level fallback chains + aliases, configurable via env | Fallback common; breaker + half-open control less so |
| **Key security** | Backend API keys Fernet-encrypted at rest (`enc:v1:`), masked in APIs, one-call upgrade endpoint | Mostly plaintext-at-rest in OSS tier |

## Where the Gateway lags (honestly)

| Gap | Detail | Status |
| :--- | :--- | :--- |
| Token cost discounts | Respan resells up to 55% off list; the Gateway passes through your own contracts (which is often *cheaper* at scale, but requires those contracts) | By design |
| MCP gateway | Agent Router / TrueFoundry ship MCP registries with OAuth; the Gateway has agent-run correlation but no MCP server registry | Not started |
| Evals / guardrail marketplace | Respan ships evals; NeMo/presidio-style guardrail packs are ecosystem territory | Guardrail hooks exist, packs not bundled |
| Hosted SaaS option | The Gateway is self-host only — no zero-ops tier | By design |
| Managed compliance certifications | SOC 2 / HIPAA attestations are organizational; the Gateway is compliance-*ready* (audit, RBAC, encryption, capture tiers) but holds no certificates | Roadmap |
| Raw routing fan-out | Go routers publish higher rps on router-only benchmarks; the Gateway optimizes added-TTFT p95 instead | By design |
| Guardrails depth | **Input + output guardrails ship today**: regex injection detection (override/role-hijack/extraction/jailbreak categories), sensitivity low/medium/high, warn/block, enforced on both proxy planes (`ENABLE_GUARDRAILS`). Since v0.20.0 output phases are wired end-to-end: non-stream bodies and **live SSE streams are scanned incrementally** (`GUARDRAIL_OUTPUT_ENABLED` / `GUARDRAIL_OUTPUT_ACTION`), with response-side PII masking on the same path (`GUARDRAIL_OUTPUT_PII_MASKING`). No third-party guardrail packs (NeMo/presidio) bundled | Shipped |
| Key rotation automation | Since v0.20.0: per-key rotation policies (`rotate_interval_days` / `rotation_grace_days`), background rotation-due sweep with once-per-day webhook reminders, and `POST /admin/keys/{prefix}/rotate` — replacement key inherits scopes/quotas, old key survives a grace window (zero-downtime overlap) | Shipped |

## Feature scorecard vs. the usual shortlist

| Capability | Gateway | LiteLLM | Portkey | TrueFoundry | Kong AI GW | Bifrost |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Open source gateway | ✅ AGPL, everything in the binary | MIT core with `enterprise/` carve-out | Partial | ❌ | Hybrid | ✅ Apache 2.0 core; EE covers adaptive LB, clustering, guardrails, MCP gateway |
| Sub-10 ms p95 overhead (published/measured) | ✅ measured | ⚠️ now Rust-core; vendor-published, not neutral | ⚠️ unverified | ⚠️ vendor +3–7 ms | ⚠️ | ⚠️ vendor |
| Per-key/model/project cost attribution | ✅ | ✅ | ✅ | ✅ | ⚠️ plugins | ⚠️ budgets |
| Budget soft-warnings before block | ✅ | ⚠️ | ⚠️ | ⚠️ | ❌ | ❌ |
| Native alerting/incidents | ✅ | ❌ | ⚠️ Pro | ❌ (Prom export) | ⚠️ monitoring stack | ❌ |
| GPU/node telemetry + aware routing | ✅ | ❌ | ❌ | ⚠️ serving metrics | ❌ | ❌ |
| Agent-run tracing built in | ✅ | ⚠️ | ⚠️ OTel | ⚠️ OTel | ❌ | ❌ |
| Per-tenant policy profiles | ✅ | ⚠️ metadata/budget | ⚠️ config | ⚠️ workspace RBAC | ⚠️ scopes | ❌ |
| Compliance report endpoint | ✅ | ❌ | ⚠️ | ❌ | ❌ | ❌ |
| Capture-level tiers (metadata/redacted/full) | ✅ | ⚠️ log toggles | ⚠️ | ⚠️ | ❌ | ❌ |
| Backend key encryption at rest | ✅ | ⚠️ vault deps | ⚠️ | ✅ | ✅ secrets mgmt | ❌ |
| Model-level fallback chains | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Semantic caching | ✅ exact + cosine-similarity intent match (`ENABLE_SEMANTIC_CACHE`, `SEMANTIC_CACHE_THRESHOLD`, default 0.85), partitioned per project, checked after model permission | ⚠️ | ✅ Pro | ⚠️ | ⚠️ plugins | ✅ |
| Semantic prompt validation | ✅ v0.20.0: denylist/allowlist/both exemplar gate on the same embedding (`/admin/prompt-exemplars`, dry-run scorer, flag/block) | ❌ | ⚠️ config-only | ⚠️ | ⚠️ | ❌ |
| Bidirectional PII masking | ✅ v0.20.0: request redaction + response masking incl. incremental stream scrubbing (carry window catches chunk-split PII), categories + hot-swappable pattern packs | ⚠️ request-side | ⚠️ Pro | ⚠️ | ⚠️ plugins | ❌ |
| MCP support | ❌ | ✅ | ⚠️ | ✅ | ⚠️ | ❌ |
| Air-gap capable | ✅ | ✅ | ⚠️ VPC ent. | ✅ Enterprise | ⚠️ | ✅ |
| Zero markup on tokens | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |

## Archestra (archestra-ai/archestra) — different category, worth the fine print

Archestra is not a gateway; it is an **enterprise AI platform** (TypeScript,
~4.5k stars, AGPL core + open-core enterprise license, $13.5M funded, CNCF
member) that *includes* an LLM gateway as one of ~12 products: internal Chat UI
with Slack/Teams/email front-ends, a developer portal (one token for Claude
Code/Codex/Cursor), MCP gateway with OAuth on-behalf-of, private MCP registry +
K8s orchestrator, A2A gateway, a hosted **agent runtime** (scheduled/webhook
triggers, sub-agents, sandboxed code execution), RAG knowledge base, mini-app
builder, deterministic guardrails ("Lethal Trifecta" data-leak prevention), SSO/
RBAC, per-environment egress + cost policies.

Key numbers (their published pages, Nov 2026): 1 worker ≈ 279–287 rps vs
LiteLLM's 86–87 (same hardware); **median added latency 169 ms / p95 258 ms at
50 concurrent requests** because it awaits database log writes in the request
path (their disclosed methodology) — their README's "31 ms at p95" is a
different, lighter scenario. Free for ≤30 users on the enterprise license;
RBAC/SSO/retention/encryption-at-rest/guardrails are **Enterprise tier**, not
the AGPL core.

| Dimension | Gateway | Archestra |
| :--- | :--- | :--- |
| Scope | Gateway only — inference data plane | Whole AI platform: chat, agents, MCP, RAG, guardrails + gateway |
| Agent story | **Observes** agent traffic (run/step correlation, waterfalls) — agents run on your infra | **Runs** agents for you (K8s runtime, sandboxed execution, triggers) |
| MCP | Not started | Registry + gateway + OAuth OBO + K8s orchestrator (their core strength) |
| GPU/node awareness | ✅ KV-cache/queue/VRAM/XID telemetry, queue-aware routing | ❌ model-plane only |
| Native alerting/incidents | ✅ rule engine + ack + notification | ⚠️ OTel/Prometheus export (alert in your stack) |
| Added latency | ~**10 ms p95** governance plane on (low concurrency) | 169–258 ms median/p95 **at 50 concurrency** (awaits DB log writes) |
| RBAC/SSO | Local RBAC + API keys + JWT sessions (SSO not built in) | SSO/SAML/OIDC, team sync, resource ACLs — **Enterprise tier** |
| Guardrails | Input + output guardrails ship (injection regex warn/block; incremental streaming output scan + response PII masking since v0.20.0); packs not bundled | Deterministic policy-as-code engine — **Enterprise tier** |
| Encryption at rest, retention, audit | ✅ in the free AGPL binary | Enterprise tier |
| Deployment | One container + Postgres + Redis; air-gap friendly | Docker/Helm/K8s multi-service; mounts docker.sock for sandboxes |
| License economics | AGPL-3.0, every feature in the binary | Open core; 30-user free enterprise; quote beyond |

**Rule of thumb:** adopting Archestra means migrating your teams onto *their*
platform (chat, portal, MCP, agents — the gateway is the entry point). Adopting
the Gateway means putting a governance + routing + GPU-aware gate in front of models
you already run, with nothing to migrate your workflows into.

## Bottom line

- **Pick LLM Secure Gateway** when you self-host LLMs (vLLM/Ollama on your own GPUs), need the
  governance plane (audit, budgets, per-tenant policy, compliance exports) and
  infrastructure awareness (KV-cache/queue/GPU routing + alerting) in one AGPL
  binary with measured sub-10 ms p95 overhead — and you don't want seat pricing or
  a cloud control plane.
- **Pick Respan/OpenRouter** when you want discounted hosted tokens rather than
  your own provider contracts.
- **Pick LiteLLM/Bifrost** for the widest OSS Python/Go defaults when you don't
  need governance/alerting/GPU features and will bolt on the rest yourself.
- **Pick TrueFoundry/Kong** when you're already buying that platform (model
  serving with GPUs, or Kong API management estate) and want the gateway bundled.
