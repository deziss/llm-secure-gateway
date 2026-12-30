# Rust Acceleration Guide

Control plane stays in Python (FastAPI, SQLModel, Alembic, RBAC, SPIFFE, UI, observability). Serving and hot CPU primitives default to **Rust** (`granian` + `llm_gateway_core`) with pure-Python fallbacks (`uvicorn` + Python). Phase 3 adds an optional standalone Axum proxy (`rust/llm_gateway_proxy/`).

**Why not Anthropic's Rattle *(Dec 2026)*:** unmaintained formal-verification research preview without HTTP/TLS/Redis/PyO3 ecosystem (not Prefix.dev's Conda tool **Rattler**). Small permissive Rust crates (`MIT`/`Apache-2.0`/`BSD-3-Clause`) stay auditable under `AGPL-3.0-or-later` with benchmark-gated fallbacks.

## Phase 0 — Baseline Benchmark

```bash
ENCRYPTION_KEY="$(docker run --rm --entrypoint python llm-secure-gateway-gateway:latest \
  -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"

docker run --rm --entrypoint python -v "$PWD:/work:ro" -w /work \
  -e PYTHONPATH=/work/src -e DATABASE_URL="sqlite+aiosqlite:///:memory:" -e REDIS_URL="" \
  -e LICENCIA_COMMUNITY_UNLIMITED="false" -e AUTH_SECRET="bench-secret-not-for-prod-1234567890" \
  -e ENCRYPTION_KEY="$ENCRYPTION_KEY" llm-secure-gateway-gateway:latest \
  scripts/benchmark_gateway.py --requests 200 --with-guardrails
```

Track `gateway_added_p50_ms` and `gateway_added_p95_ms` across concurrency levels (default `1,10`).

## Phase 1 — `granian` ASGI & Zero Sync SQL

- All 8 middlewares in `src/llm_gateway/middleware.py` are pure ASGI (no `BaseHTTPMiddleware`).
- `docker-compose.prod.yml` defaults to `GATEWAY_SERVER=${GATEWAY_SERVER:-granian}`. Set `GATEWAY_SERVER=uvicorn` to fall back (`scripts/entrypoint.sh` honors both and preserves `UVICORN_WORKERS` when `GATEWAY_WORKERS` is empty).
- `get_owner_block_endpoints()` caches `Owner.block_endpoints` on `cache_bus` (`"owner.flags"`): `1 → 0` warm `SELECT`s on `POST /v1/chat/completions`.
- `SPEND_ASYNC_FLUSH=true` (default `false`) enables bounded `AsyncSpendWriter` (`SPEND_QUEUE_MAX_SIZE`, `SPEND_FLUSH_INTERVAL_S`, `SPEND_FLUSH_BATCH_SIZE`) with graceful shutdown flush and sync overflow fallback (`1 → 0` sync SQL queries).

## Phase 2 — `llm_gateway_core` PyO3 Extension

Crate `rust/llm_gateway_core/`, imported via `llm_gateway.rust_core` (auto-falls back to Python):

| Symbol | Purpose | Parity Target |
| --- | --- | --- |
| `blake2b_parts(parts)` | 4-byte BE length-prefixed BLAKE2b-128 hex | `prefix_aware._h(*parts).hex()` |
| `rendezvous_rank(key, name, weight)` | Weighted HRW `-w / ln(u)` | `prefix_aware.rendezvous_rank` |
| `RegexSetScanner(patterns, ignore_case=False)` | Linear-time `regex::RegexSet` (`is_match`, `match_indices`; releases GIL ≥ 4 KiB) | `guardrails_service` regexes |
| `has_sse_data_line(chunk)` | Zero-alloc SSE `data:` scan | LF/CRLF/CR line-start `b"data:"` |
| `version()` | Crate version | `Cargo.toml` |

```python
from llm_gateway import rust_core
rust_core.status()  # {"available": True, "backend": "rust", "module": "llm_gateway_core", "version": "0.1.0"}
```

**Verified build & benchmarks (`v3.0.0`):**
- Runtime image (`granian 2.8.10` + `llm_gateway_core 0.1.0`): **`158 MB`** (+2 MB vs pure Python).
- 100 KB `RegexSet`: Python `7.598 ms` → Rust **`0.265 ms`** (**`28.7×` faster**); `blake2b_parts` (16 KB): **`0.1420 ms`**.
- `llm-secure-gateway-rust-proxy` image: **`16.8 MB`**.
- Live **PG 19.0 + Redis 8.12** (`c=10`): `granian w=4` **`450.3 RPS`** (`20.18 ms` p50); `rust-proxy` (`rust_proxy_enabled=true`) **`790.9 RPS`** (`11.45 ms` p50; **`498.8 RPS`** at `c=500`, `2,610/2,610` usage events in `gw:dp:usage`).

```bash
# Build abi3-py310 wheels (Rust is never installed in the prod image; add --platform linux/amd64,linux/arm64 for multi-arch)
docker buildx build -f Dockerfile.rust-core --target wheels-musllinux --output type=local,dest=./dist/wheels .
docker buildx build -f Dockerfile.rust-core --target wheels-manylinux --output type=local,dest=./dist/wheels .
pip install --no-deps ./dist/wheels/llm_gateway_core-*.whl

# Verify parity
docker run --rm --entrypoint python -v "$PWD:/work:ro" -w /work -e PYTHONPATH=/work/src \
  llm-secure-gateway-gateway:latest -m pytest tests/test_rust_core_fallback.py -v
```

## Phase 3 — Standalone Axum Proxy (`rust/llm_gateway_proxy/`)

Direct streaming for Rust-eligible routes; transparent proxy to `PYTHON_UPSTREAM_URL` otherwise (`x-gateway-data-plane: rust` or `python-fallback`). Reads snapshots written by `llm_gateway.services.dataplane_sync` when `DATAPLANE_SYNC_ENABLED=true`.

| Redis Key / Channel | Type | Schema |
| --- | --- | --- |
| `gw:dp:meta` | JSON string | `{"schema_version": 1, "version": int, "published_at": iso8601Z, "key_count": int, "route_count": int, "rust_eligible_routes": int}` |
| `gw:dp:keys` | JSON object | `{"<sha256_hex>": {"owner_id": str, "scopes": [str], "rate_limit_rpm": int\|null, "rate_limit_tpm": int\|null, "max_concurrency": int\|null, "is_active": bool, "expires_at": iso8601Z\|null}}` |
| `gw:dp:routes` | JSON array | `[{"name": str, "base_url": str, "backend_type": str, "models": [str], "weight": int, "allowed_endpoints": [str], "fallback_urls": [str], "requires_python": bool, "reason": str\|null}]` |
| `gw:dp:policies` | JSON object | `{"schema_version": 1, "max_request_bytes": int, "rust_proxy_enabled": bool, "fallback_to_python": bool, "passthrough_prefixes": [str], "default_rate_limit_rpm": int, "guardrails_enabled": bool}` |
| `gw:dp:invalidate` | Pub/Sub | `{"version": int, "reason": str, "published_at": iso8601Z}` |
| `gw:dp:usage` | Stream | `XADD gw:dp:usage MAXLEN ~ <maxlen> * owner_id api_key_hash model provider input_tokens output_tokens cached_tokens status ts` |
| `gw:dp:rl:<key_hash>` | Sorted set | Atomic Lua sliding-window RPM (`ZREMRANGEBYSCORE`, `ZCARD`, `ZADD`, `EXPIRE`) |

**Modules (`rust/llm_gateway_proxy/src/`):**
- `config.rs`: `PROXY_BIND`, `PYTHON_UPSTREAM_URL`, `REDIS_URL`, `SNAPSHOT_REFRESH_S`, `REQUEST_TIMEOUT_S`, `RATE_LIMIT_WINDOW_S`, `USAGE_STREAM_MAXLEN`, `RATELIMIT_FAIL_CLOSED`.
- `snapshot.rs`: `SnapshotState` (`Arc<RwLock<Arc<Snapshot>>>`), `gw:dp:invalidate` listener, periodic refresh.
- `auth.rs`: `x-api-key` / `Authorization: Bearer` SHA-256 lookup, active/expiry/scope checks, Python fallback.
- `ratelimit.rs`: atomic Lua sliding-window RPM respecting `RATELIMIT_FAIL_CLOSED`.
- `routing.rs`: weighted BLAKE2b rendezvous hash (`-w / ln(u)` matching `prefix_aware.py`); falls back when guardrails on, proxy disabled, `passthrough_prefixes`, `requires_python`, or no match.
- `proxy.rs`: `GET /dp-health`, `POST /v1/chat/completions`, `POST /v1/completions`, `POST /v1/embeddings`, `GET /v1/models`, zero-copy SSE with O(1) usage extraction & `XADD gw:dp:usage`, catch-all Python proxy.
- `main.rs`: tracing, Redis retry, Axum graceful shutdown.

```bash
docker build -f Dockerfile.rust-proxy -t llm-secure-gateway-rust-proxy:local .
DATAPLANE_SYNC_ENABLED=true REDIS_URL=redis://redis:6379/0 \
  docker compose -f docker-compose.prod.yml --profile redis --profile rust-proxy up -d --build
```

Exposes `http://localhost:${RUST_PROXY_PORT:-6131}`; readiness at `GET /dp-health`. *(Note: `rustc`/`cargo` were unavailable during Phase 3 scaffolding; validate with `docker build -f Dockerfile.rust-proxy .` before production use.)*

## Licensing Compatibility

| Component | License | `AGPL-3.0-or-later` Compatible |
| --- | --- | --- |
| `llm-secure-gateway`, `llm_gateway_core`, `llm_gateway_proxy` | `AGPL-3.0-or-later` | Yes |
| `pyo3`, `blake2`, `regex`, `sha2`, `hex`, `reqwest`, `serde`, `serde_json`, `futures-util`, `http`, `chrono` | `MIT OR Apache-2.0` | Yes |
| `tokio`, `axum`, `bytes`, `tracing`, `tracing-subscriber`, `tower` | `MIT` | Yes |
| `redis` | `BSD-3-Clause` | Yes |
| `aho-corasick` *(optional)* | `MIT OR Unlicense` | Yes |
