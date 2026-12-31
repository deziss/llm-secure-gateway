# LLM Secure Gateway

[![Version](https://img.shields.io/badge/version-3.7.2-blue.svg)](pyproject.toml)
[![Python](https://img.shields.io/badge/python-3.14+-3776AB.svg?logo=python&logoColor=white)](Dockerfile)
[![License](https://img.shields.io/badge/license-AGPL--3.0-green.svg)](LICENSE)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.168.3+-009688.svg?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![Docker](https://img.shields.io/badge/docker-ready-2496ED.svg?logo=docker&logoColor=white)](docker-compose.yml)
[![Tests](https://img.shields.io/badge/tests-3013%20passing-brightgreen.svg)](tests/)
[![CI](https://github.com/deziss/llm-secure-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/deziss/llm-secure-gateway/actions/workflows/ci.yml)
[![Docker Publish](https://github.com/deziss/llm-secure-gateway/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/deziss/llm-secure-gateway/actions/workflows/docker-publish.yml)

<p align="center">
  <img src="assets/dashboard.png" alt="LLM Secure Gateway dashboard" width="720" />
</p>

Self-hosted, multi-tenant AI reverse proxy and governance layer for local and cloud LLMs. Speaks **OpenAI**, **Anthropic** (`/v1/messages`), and **Ollama** wire protocols, with virtual API keys, RBAC, failover, PII/guardrails, and OpenTelemetry/Prometheus observability. Works offline/air-gapped (all UI assets vendored, CSP `'self'`).

Supports Ollama, vLLM, llama.cpp, Ray Serve, SGLang, TGI, Triton/TensorRT-LLM, LMDeploy, NVIDIA NIM, KServe, Xinference, LocalAI, OpenAI, Anthropic, Google Gemini, Groq, and OpenAI-compatible endpoints.

## Key Capabilities

- **Routing & resilience**: `"auto"` cost/latency/quality optimizer, prefix-aware / least-busy / GPU-aware routing, cross-provider failover, per-model quarantining, and circuit breakers.
- **Security & governance**: Virtual API keys (model/route/CIDR/expiry/rotation scopes), project & key RPM/TPM/concurrency limits (Redis or in-memory), Fernet-encrypted credentials, SPIFFE/mTLS support, input/output guardrails, streaming PII masking, semantic prompt validation, and SecOps incident timelines.
- **Context & agents**: Redis context compaction (`compact`/`hybrid`, APC-safe), 90s empty-reply recovery, media bridges for text-only models, per-agent profiles, and end-to-end agent execution waterfalls.
- **Observability**: Real-time & historical rollups (1s–24h), PDF reports, Prometheus `/metrics`, OTLP export presets, GPU/host/Docker/Kubernetes deployment tracking, fleet control center, Conman orchestration (`/conman`), and direct port-access tracing.

## Key Concepts

| Term | Meaning |
| :--- | :--- |
| **User** | Admin-panel account (`Admin`, `Manager`, `Developer`, `Viewer`). |
| **Project** | API consumer owning keys, budget, permissions, and shared rate limits (formerly "Owner"; `/admin/owners` still aliased). |
| **API key** | `sk-gateway-…` token scoped to a project. |
| **Model server** | Upstream target (formerly "backend"; `/admin/backends` still aliased). Routed via `/provider/{type}` or `/direct/{server}`. |

## Quick Start

Requires Docker Engine 24+ and Docker Compose v2+. Prebuilt GHCR images: see [deploy/README.md](deploy/README.md).

```bash
git clone https://github.com/deziss/llm-secure-gateway.git
cd llm-secure-gateway
cp .env.example .env
# Set ENCRYPTION_KEY, AUTH_SECRET, DEFAULT_ADMIN_EMAIL, DEFAULT_ADMIN_PASSWORD

docker compose up -d
```

For production (with GPU agent, Redis, and context Redis):

```bash
# Also set POSTGRES_PASSWORD in .env; the production file has no default passwords.
docker compose -f docker-compose.prod.yml --profile gpu --profile redis --profile context-redis up -d --build
```

Run `docker compose -f docker-compose.prod.yml run --rm migrate` before upgrading releases with new migrations.

### Service Access Points

| Service | URL |
| :--- | :--- |
| **Admin UI** | `http://localhost:6130/` |
| **Sign in** | `http://localhost:6130/login` |
| **API (direct)** | `http://localhost:6131` |
| **API Docs** | `http://localhost:6130/docs` |
| **Metrics** | `http://localhost:6130/metrics` |

## Client Usage

First-party Python (`llm-gateway-sdk`) and TypeScript (`@deziss/gateway`) SDKs: [docs/SDK.md](docs/SDK.md).

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:6130/v1", api_key="gw-live-your-key")
resp = client.chat.completions.create(
    model="llama-3.3-70b-instruct",
    messages=[{"role": "user", "content": "Hello"}],
)
print(resp.choices[0].message.content)
```

```bash
curl -X POST http://localhost:6130/v1/chat/completions \
  -H "Authorization: Bearer gw-live-your-key" \
  -H "Content-Type: application/json" \
  -d '{"model": "mistral-7b-instruct", "messages": [{"role": "user", "content": "Hello"}]}'
```

## Core Configuration

| Variable | Required | Default | Purpose |
| :--- | :---: | :--- | :--- |
| `DATABASE_URL` | Yes | `postgresql+asyncpg://...` | PostgreSQL connection string |
| `ENCRYPTION_KEY` | Yes | — | Fernet key for secrets at rest (`GATEWAY_SECRET_KEY` overrides) |
| `AUTH_SECRET` | Yes | — | JWT session signing secret |
| `DEFAULT_ADMIN_EMAIL` / `DEFAULT_ADMIN_PASSWORD` | Yes | — | Initial admin account. Used only to create it; later changes need `python scripts/reset_admin_password.py` |
| `REDIS_URL` | No | — | Distributed rate limits, cache, invalidation, leader lease (required for >1 replica) |
| `ROUTING_STRATEGY` | No | — | `prefix_aware`, `gpu_aware`, `least_busy`, `cost_aware`, `weighted_random` |
| `ENABLE_TELEMETRY` | No | `false` | Opt-in OTLP/telemetry export ([TELEMETRY_GUIDE.md](TELEMETRY_GUIDE.md)) |
| `ENABLE_GUARDRAILS` / `ENABLE_PII_MASKING` | No | `false` | Input/output guardrails and PII masking (live-editable in Settings) |
| `MAX_REQUEST_BYTES` / `MAX_REQUEST_HARD_BYTES` | No | `8 MiB` / `32 MiB` | Request body limits ([docs/REQUEST_SIZE_LIMITS.md](docs/REQUEST_SIZE_LIMITS.md)) |
| `ALLOW_INSECURE_HTTP` | No | `false` | Dev-LAN HTTP-only cookie opt-in (never use in production) |

Full env/settings lists live in `.env.example`, [docs/SCALING.md](docs/SCALING.md), [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md), and [docs/API_REFERENCE.md](docs/API_REFERENCE.md).

## Documentation

| Doc | Topic |
| :--- | :--- |
| [USER_GUIDE.md](USER_GUIDE.md) | Setup, quotas, failover, troubleshooting |
| [docs/API_REFERENCE.md](docs/API_REFERENCE.md) | REST endpoints and reports |
| [docs/SDK.md](docs/SDK.md) | Python & TypeScript SDKs |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Architecture & security model |
| [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md) | Metrics, GPU agent, deployments, port access |
| [docs/SCALING.md](docs/SCALING.md) | Replicas, Redis, PgBouncer, read replica, HA |
| [docs/KUBERNETES.md](docs/KUBERNETES.md) | Helm & Kubernetes deployment |
| [docs/WINDOWS.md](docs/WINDOWS.md) | Windows Server / 11 deployment |
| [docs/VLLM_API_SUPPORT.md](docs/VLLM_API_SUPPORT.md) | vLLM endpoints & troubleshooting |
| [docs/ROUTING.md](docs/ROUTING.md) | Routing & prefix-cache affinity |
| [docs/PROVIDERS.md](docs/PROVIDERS.md) | Provider catalog & adapters |
| [docs/MCP.md](docs/MCP.md) | MCP gateway (beta) |
| [docs/SSO.md](docs/SSO.md) | OIDC single sign-on |
| [docs/LICENSING.md](docs/LICENSING.md) | Licencia feature gating |
| [docs/REQUEST_SIZE_LIMITS.md](docs/REQUEST_SIZE_LIMITS.md) | Body limits & context recovery |
| [docs/GUARDRAIL_CONFORMANCE.md](docs/GUARDRAIL_CONFORMANCE.md) | Guardrail coverage & conformance |
| [docs/SPEND_BASIS.md](docs/SPEND_BASIS.md) | Spend reservations & estimation |
| [docs/SUPPLY_CHAIN.md](docs/SUPPLY_CHAIN.md) | SLSA provenance & SBOM |
| [docs/COMPLIANCE_MAPPING.md](docs/COMPLIANCE_MAPPING.md) | Compliance control mapping |
| [docs/GATEWAY_COMPARISON.md](docs/GATEWAY_COMPARISON.md) | Comparison vs other gateways |
| [TELEMETRY_GUIDE.md](TELEMETRY_GUIDE.md) | OTLP, Prometheus & tracing |
| [UPGRADE.md](UPGRADE.md) · [CHANGELOG.md](CHANGELOG.md) | Upgrades & release notes |
| [CONTRIBUTING.md](CONTRIBUTING.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) · [.github/SECURITY.md](.github/SECURITY.md) | Contributing & security |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and [.github/SECURITY.md](.github/SECURITY.md). Issues: [bug report](https://github.com/deziss/llm-secure-gateway/issues/new?template=bug_report.yml) · [feature request](https://github.com/deziss/llm-secure-gateway/issues/new?template=feature_request.yml).

## License

Dual-licensed: **Community (`AGPL-3.0-or-later`)** ([LICENSE](LICENSE)) and **Commercial (Pro / Enterprise)** ([COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md), [NOTICE](NOTICE)). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and [CLA.md](CLA.md).
