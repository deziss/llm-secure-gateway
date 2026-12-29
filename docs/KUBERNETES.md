# Kubernetes Deployment Guide

This guide covers deploying **LLM Secure Gateway** on Kubernetes using the Helm chart at `deployments/helm/deziss-llm-gateway/` (with companion guidance for external data services, migrations, scaling, SSE ingress, and the optional GPU agent).

> **Note:** Check `deployments/helm/deziss-llm-gateway/values.yaml` in your release tag for exact chart value names before overriding defaults.

## Quick Start (Install & Upgrade)

Create a namespace and store secrets in a Kubernetes `Secret` (never commit plaintext secrets into `values.yaml`):

```bash
kubectl create namespace llm-gateway

kubectl -n llm-gateway create secret generic llm-gateway-secrets \
  --from-literal=DATABASE_URL='postgresql+asyncpg://gateway:<pass>@postgres.example.internal:5432/llm_gateway' \
  --from-literal=REDIS_URL='redis://redis.example.internal:6379/0' \
  --from-literal=ENCRYPTION_KEY='<fernet-key>' \
  --from-literal=AUTH_SECRET='<random-secret>' \
  --from-literal=DEFAULT_ADMIN_EMAIL='admin@example.com' \
  --from-literal=DEFAULT_ADMIN_PASSWORD='<strong-password>'
```

Install or upgrade using the local chart path:

```bash
helm upgrade --install llm-gateway deployments/helm/deziss-llm-gateway \
  --namespace llm-gateway \
  --create-namespace \
  -f values-prod.yaml
```

Verify rollout and health:

```bash
kubectl -n llm-gateway rollout status deployment/llm-gateway
kubectl -n llm-gateway get pods,svc,ingress,hpa,pdb
```

To roll back a failed release:

```bash
helm -n llm-gateway history llm-gateway
helm -n llm-gateway rollback llm-gateway <REVISION>
```

## External PostgreSQL & Redis

For production clusters, run PostgreSQL and Redis outside the gateway Deployment (managed RDS/Cloud SQL/ElastiCache, CloudNativePG, or dedicated StatefulSets):

- **PostgreSQL (`DATABASE_URL`)**: Required (`postgresql+asyncpg://...`). Size connection pools so `maxReplicas × (DB_POOL_SIZE + DB_MAX_OVERFLOW)` stays below PostgreSQL `max_connections`, or put **PgBouncer** (`PGBOUNCER_URL`) in front. Optionally supply `DATABASE_READ_URL` for a streaming read replica feeding dashboards and history queries. See [SCALING.md](SCALING.md).
- **Redis (`REDIS_URL`)**: Strongly recommended and **required when running more than 1 gateway replica**. Shares rate-limit counters, response cache, URL ledger (`gw:url_ledger`), direct port-access traces (`gw:port_access:traces`), pushed GPU/node snapshots (`obs:push_host:*`, `obs:push_node:*`), and leader election (`obs:leader`).
- **Context Redis (`CONTEXT_REDIS_URL`)**: Optional dedicated Redis instance for Context 2.0 session blobs/compaction state.

## Pre-Upgrade Database Migration Job

Run Alembic migrations via a Helm `pre-install,pre-upgrade` hook `Job` before new gateway pods roll out:

- Executes `alembic upgrade head` (or `python scripts/migrate.py`) with the same `DATABASE_URL` and secrets as the gateway.
- Keeps `backoffLimit` low and `restartPolicy: Never` so failed migrations block the rollout cleanly instead of restarting gateway pods in a loop.
- Avoid letting multiple gateway replicas race automatic schema migrations at boot; serialize migrations in the hook Job before Deployment rollout.
- Confirm the hook Job completes:
  ```bash
  kubectl -n llm-gateway logs job/llm-gateway-migrate
  ```

## Health Probes

Wire Kubernetes probes to the dedicated gateway health endpoints (see [API_REFERENCE.md](API_REFERENCE.md#health-probes)):

| Probe | Endpoint | Purpose |
|---|---|---|
| `startupProbe` | `GET /health/startup` | Verifies initial application startup and bootstrap completed before liveness/readiness take over |
| `livenessProbe` | `GET /health/live` | Lightweight process check — fails only if the event loop / process itself is unhealthy (avoids restart storms during DB blips) |
| `readinessProbe` | `GET /health/ready` | Checks required dependencies (e.g. database connectivity) so unready pods are pulled from Service endpoints |

Keep `GET /health` for backward-compatible monitoring checks.

## High Availability: HPA, PDB & NetworkPolicy

- **HorizontalPodAutoscaler (HPA)**: Scale on CPU/memory (or custom Prometheus metrics such as `llm_gateway_requests_total` / in-flight requests). Ensure `REDIS_URL` is set whenever `maxReplicas > 1`. Set `terminationGracePeriodSeconds` long enough (e.g. 60–120 s) to drain active streaming SSE responses.
- **PodDisruptionBudget (PDB)**: Set `minAvailable: 1` (or `maxUnavailable: 1` with `replicas >= 2`) so node drains and cluster upgrades do not drop all gateway replicas simultaneously.
- **NetworkPolicy**:
  - **Ingress**: Allow traffic to the gateway port (`8000` inside container) only from your Ingress/Gateway controller, admin VPN/subnet, Prometheus scraper (for `/metrics`), and GPU agents (for `POST /api/v1/agents/ingest`).
  - **Egress**: Allow DNS (UDP/TCP 53), PostgreSQL (5432), Redis (6379), configured upstream LLM backends/cloud APIs (HTTPS 443 or internal vLLM/Ollama ports), OTLP collectors, and the Kubernetes API server if in-cluster workload discovery (`api_url: in-cluster`) is enabled.

## Ingress & Gateway API (SSE & Body Size Settings)

LLM streaming (`/v1/chat/completions`, `/v1/messages`, `/admin/observability/stream`, `/admin/metrics/stream`) relies on long-lived Server-Sent Events (SSE). Disable response buffering and raise timeouts so tokens arrive immediately and streams are not killed mid-generation.

### NGINX Ingress Controller

```yaml
metadata:
  annotations:
    nginx.ingress.kubernetes.io/proxy-buffering: "off"
    nginx.ingress.kubernetes.io/proxy-request-buffering: "off"
    nginx.ingress.kubernetes.io/proxy-read-timeout: "600"
    nginx.ingress.kubernetes.io/proxy-send-timeout: "600"
    nginx.ingress.kubernetes.io/proxy-body-size: "32m" # >= MAX_REQUEST_HARD_BYTES
    nginx.ingress.kubernetes.io/configuration-snippet: |
      proxy_set_header Connection "";
      proxy_http_version 1.1;
```

### Kubernetes Gateway API (`HTTPRoute`)

Configure the matching controller backend policy to:
- Set request/stream timeouts to at least `600s` (or longer for reasoning models and empty-reply recovery).
- Disable response buffering for streaming paths (`/v1/*`, `/api/*`, `/admin/observability/stream`, `/admin/metrics/stream`).
- Align max request body size with `MAX_REQUEST_HARD_BYTES` (default `32 MiB`). See [REQUEST_SIZE_LIMITS.md](REQUEST_SIZE_LIMITS.md).
- Forward `X-Forwarded-For` / `X-Real-IP` so **Edge connectivity** and **Port Access** see real client IPs.

## Optional GPU Agent DaemonSet

Deploy `llm-gpu-agent` as a DaemonSet on GPU-labeled nodes when you need per-process VRAM attribution, container discovery, or port-access auditing (see [OBSERVABILITY.md](OBSERVABILITY.md#gpu-agent)):

- Schedule only on GPU nodes (`nodeSelector` + tolerations for GPU taints, e.g. `nvidia.com/gpu`).
- Set `hostPID: true` so the agent can attribute GPU PIDs to serving engines/models.
- Mount GPU devices/runtime (NVIDIA runtime/Toolkit, or `/dev/kfd` and `/dev/dri` for AMD).
- Prefer **push mode** in Kubernetes (`GPU_AGENT_PUSH_URL=http://llm-gateway.<ns>.svc:8000/api/v1/agents/ingest` with a per-host `GPU_AGENT_PUSH_TOKEN` minted in **System › Data sources**) so the gateway does not need direct network access to every node's port `9835`.
- For port-access auditing, set `GPU_AGENT_WATCH_PORTS` (e.g. `8000,11434`) and `GPU_AGENT_TRUSTED_IPS` (gateway pod/egress CIDRs or ingress proxies).
- Keep the read-only Docker socket mount disabled unless specifically required on trusted Docker-runtime nodes.

## Troubleshooting

- **Pods fail readiness while process is alive**: Check `GET /health/ready` and verify `DATABASE_URL` / Secret keys. Ensure the pre-upgrade migration Job succeeded.
- **SSE responses stall or arrive all at once**: Confirm `proxy-buffering: "off"` (or controller equivalent) is applied and timeouts are `>= 600s`.
- **Rate limits or live stats split across pods**: Confirm `REDIS_URL` is configured on every replica and check `scope: "cluster"` on Observe pages.
- **413 HTML errors on large prompts**: Raise Ingress `proxy-body-size` to match or exceed `MAX_REQUEST_HARD_BYTES`.
