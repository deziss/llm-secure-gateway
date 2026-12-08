# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **Platform / infra admins** run the gateway: register model servers, rotate keys, set routing and
  aliases, watch alerts, track models deployed on Docker and Kubernetes.
- **ML / LLM engineers** test and compare models in the playgrounds and read engine metrics
  (KV cache, queue depth, token rates) to tune serving.
- **Team / project owners** manage their own project's virtual keys, quotas and spend.
- **Security / compliance reviewers** read the audit log, policies and access rules.

Roles come from the gateway's RBAC; one admin UI serves all four, showing what each role may do.

## Product Purpose

LLM Secure Gateway is a self-hosted, multi-tenant reverse proxy and governance layer for local and cloud
LLMs. Apps hold scoped virtual keys instead of provider keys; the gateway handles routing and failover,
PII scrubbing, per-tenant spend and quotas, audit, and full observability of every self-hosted engine.
Success for the admin UI: an operator spots an unhealthy model, fixes routing or keys, and checks spend
in minutes, without leaving the console.

## Positioning

One console that both governs traffic (keys, RBAC, budgets, PII, audit) and monitors the serving fleet
itself (vLLM, Ray Serve, SGLang, TGI, Triton, LMDeploy, NIM, llama.cpp, Ollama… plus GPU, Docker and
Kubernetes workloads), running fully offline on air-gapped hosts.

## Operating Context

- Runs on-prem or air-gapped: no CDN, no outbound browser requests, CSP `'self'`.
- Live data: SSE stream for observability; dashboard cards refresh on their own cadence.
- Long sessions on large screens; quick checks on a phone must still work.

## Capabilities and Constraints

Fastest jobs, in priority order:
1. Spot unhealthy models (health, latency, KV cache, alerts).
2. Manage servers and keys (backends, virtual keys, routing, aliases).
3. Track spend (per project, user, model; budgets).
4. Test models (chat, embedding, compare playgrounds).

Constraints: FastAPI backend serves the built UI (no Node server in production); cookie session + CSRF
double-submit; license capabilities gate some features (UI shows locked state, never hides silently).

## Brand Commitments

Name: "LLM Secure Gateway". AGPL-3.0, public repo deziss/llm-secure-gateway. Visual identity is being
replaced in the frontend revamp (new look approved 2026-12-08); existing UI is reference only.

## Evidence on Hand

Screenshots `assets/dashboard.png`, `assets/dashboard-mobile.png` (demo data). No customer logos,
testimonials or benchmarks exist; never fabricate them.

## Product Principles

1. Health first: problems surface before anything else on every screen that shows models.
2. Dense, not cramped: operators scan many rows; every number has units and a timestamp.
3. Nothing leaves the host: every asset local, every view works offline.
4. Safe by default: destructive actions confirm; secrets shown once, then masked.
5. One way to do each thing: same table, dialog and form patterns everywhere.

## Accessibility & Inclusion

WCAG 2.2 AA: keyboard reachable, visible focus, status never shown by colour alone, reduced motion honoured.
