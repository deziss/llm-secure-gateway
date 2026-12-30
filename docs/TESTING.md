# Testing Guide

## Quick start

```bash
# Docker (recommended)
docker build -t llm-gateway-test .
docker run --rm \
  -e ENCRYPTION_KEY=dGVzdC1rZXktMTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTI= \
  -e AUTH_SECRET=test-auth-secret \
  -e DATABASE_URL="sqlite+aiosqlite:///:memory:" \
  -e DEFAULT_ADMIN_EMAIL=admin@example.com \
  -e DEFAULT_ADMIN_PASSWORD=testpassword \
  llm-gateway-test \
  python -m pytest tests/ -v --tb=short \
    --ignore=tests/scripts/ --ignore=tests/test_provider_integration.py --ignore=tests/test_phoenix.py

# Compose shortcut
docker build -t llm-gateway-test . && docker compose -f docker-compose.test.yml run --rm test

# Local (Python 3.10+)
pip install -e ".[all,test]"
pytest tests/ -v --tb=short \
  --ignore=tests/scripts/ --ignore=tests/test_provider_integration.py --ignore=tests/test_phoenix.py
```

## Unit test suites (no DB / Docker needed)

| File | Covers |
|---|---|
| `test_audit.py` | `TestAuditLogger`: identity resolution, metadata defaults, singleton |
| `test_models.py` | `TestModels`, `TestAuthModels`: SQLModel creation, enums, defaults, `APIKeyCreate` |
| `test_policy.py` | `TestPolicyEngine`: scopes (`chat`/`read_only`/`admin`), SPIFFE pass-through, singleton |
| `test_proxy_helpers.py` | `get_owner_id_from_request`, `apply_rate_limit`, `check_owner_permissions` (wildcards, 403s, backend endpoint whitelist) |
| `test_rate_limit.py` | `TestRateLimiter`: allow/block, `rpm=0`, replenishment, per-user buckets, stale cleanup |
| `test_project_rate_limits.py` | Key → project → default resolution, shared counters, slot refund/release on refusal & streams |
| `test_rate_limit_admin_api.py` | PATCH project/key limits (RBAC 403, null clear, cache bust), `DEFAULT_RATE_LIMIT_*` validation |
| `test_owner_rate_limit_migration.py` | Migration 031 up/down/up on SQLite preserving data |
| `test_services.py` | `ConfigService` mocks, `AuthService` SHA-256 hash, `OwnerService` Fernet roundtrip |
| `test_tracking.py` | `IPTrackingMiddleware`: recent/stale (>5m) IP tracking, cleanup |
| `test_fleet_control.py` | GPU/VRAM headroom, server/TTFT merges, concurrent agent estimates, K8s/quarantine/CB, recommendations, Community RBAC |
| `test_model_optimizer.py` | Token estimation, presets, `LiveStats` latency, context/tool/vision/budget exclusions, `cache_bus` + overrides, `/admin/optimizer/*`, `X-Gateway-Optimizer` |
| `test_agent_timeline.py` | `normalize_span_kind`, `model_switch` milestones, `POST /v1/agents/steps`, dedup/child linking, Pro-gated timeline |
| `test_secops_correlation.py` | OWASP/GOV/INFRA classification, window correlation, immediate high/critical open, tenant isolation, cooldown/escalation, `/admin/secops/*` |
| `test_conman_integration.py` | Inert mode, SSRF/metadata check, `X-API-Key`/`X-Master-Key` redaction, fleet/stacks/K8s/Swarm, RBAC/CSRF/audit, remediation |
| `test_port_access_direct_filter.py` | Filters self/egress/noise; marks external callers `direct: true` in `tracking.get_active_ips()` |
| `test_failure_injection.py` | 10 resilience scenarios: Redis-down rate-limit & `url_ledger`, CB open/recover, 429/500 quarantine, KV≥90% spillover, stream cancel slot release, DB-fail `AsyncSpendWriter` requeue, offline license grace, tenant isolation |

## Integration, load, SDK & frontend suites

**Integration / smoke** (requires `docker compose up -d`): `scripts/full_flow.py`, `scripts/key_creation.py`, `scripts/register_manual.py`, `test_provider_integration.py`, `test_phoenix.py`, `scripts/verify_gateway.py`, `scripts/verify_email.py`.

```bash
python tests/scripts/verify_gateway.py basic   # or: v3 | all
./tests/perf.sh 50                             # default 20 iterations
./tests/stress_test.sh 120 20                  # default 60s, 10 concurrent
```

**Python SDK (`sdk/python`)** — `tests/test_gateway_client.py` (clients, `agent_run`/`handoff`/`child`, `report_step`, SSE, retries, typed errors):
```bash
pip install -e "./sdk/python[http]" pytest && pytest sdk/python/tests/ -v
```

**TypeScript SDK (`sdk/typescript`)** — `tests/client.test.ts` (universal `Gateway`, `withAgentRun`/`currentRun`, `reportStep`, SSE, retries):
```bash
cd sdk/typescript && npm run typecheck && npm test
```

**Frontend (Vitest + Testing Library + jsdom)**:
```bash
cd frontend && pnpm test
pnpm vitest run tests/fleet-control-secops.test.tsx
```

| File (`frontend/tests/`) | Covers |
|---|---|
| `fleet-control-secops.test.tsx` | `FleetControlTab` (no embedded Conman) & `SecOpsPanel` |
| `port-direct-access-traces.test.tsx` | `PortAccessTab` traces, unexplained filter, unattributed GPU load, `totals.direct_traces` |
| `conman-panels.test.tsx` | `ConmanDataSourcePanel`, `ConmanConfigDialog`, `ContainerLogsDialog`, `ScopeDetailModal` |

## Configuration & fixtures

Dummy env vars set in [conftest.py](../tests/conftest.py) before imports: `ENCRYPTION_KEY` (valid Fernet key), `AUTH_SECRET`, `DATABASE_URL=sqlite+aiosqlite:///:memory:`, `DEFAULT_ADMIN_EMAIL`, `DEFAULT_ADMIN_PASSWORD`. Fresh Fernet key:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Fixtures in `conftest.py`: `event_loop` (session), `mock_session` (`AsyncMock`), `sample_backend_data`, `sample_owner_data`, `sample_api_key_data`, `mock_request` (`MagicMock`).

`pyproject.toml` sets `testpaths = ["tests"]` and `asyncio_mode = "auto"` (no `@pytest.mark.asyncio` needed).

## CI snippet (GitHub Actions)

```yaml
- name: Run unit tests
  run: |
    docker build -t llm-gateway-test .
    docker run --rm \
      -e ENCRYPTION_KEY=${{ secrets.TEST_ENCRYPTION_KEY }} -e AUTH_SECRET=test-secret \
      -e DATABASE_URL="sqlite+aiosqlite:///:memory:" \
      -e DEFAULT_ADMIN_EMAIL=admin@example.com -e DEFAULT_ADMIN_PASSWORD=testpassword \
      llm-gateway-test python -m pytest tests/ -v --tb=short \
        --ignore=tests/scripts/ --ignore=tests/test_provider_integration.py --ignore=tests/test_phoenix.py
```
