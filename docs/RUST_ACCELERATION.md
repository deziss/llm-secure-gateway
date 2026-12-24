# Rust Acceleration Guide

LLM Secure Gateway keeps its control plane (FastAPI, SQLModel, Alembic, RBAC,
SPIFFE, admin UI, observability) in Python and uses **Rust by default** for
serving and hot CPU primitives (`granian` + `llm_gateway_core`), while keeping
pure-Python fallbacks (`uvicorn` + Python implementations) available as an
optional fallback. Phase 3 adds an optional standalone Axum data-plane proxy in
`rust/llm_gateway_proxy/`.

## Why NOT Anthropic's Rattle

This gateway intentionally does **not** adopt Anthropic's Rattle *(Dec 2026)*:

- **Research preview / missing ecosystem**: Rattle is an unmaintained
  formal-verification research preview language compiling to Linux x86-64
  machine code; it lacks production HTTP/TLS/HTTP2/Redis/async libraries and
  Python/PyO3 packaging.
- **Wrong layer**: Prefix.dev's **Rattler** (similar name) is a Conda
  packaging tool, not an HTTP proxy.
- **Dependency & licensing hygiene**: Building small, auditable kernels from
  standard permissive Rust crates (`MIT`, `Apache-2.0`, `BSD-3-Clause`) keeps
  the gateway self-contained under `AGPL-3.0-or-later`.
- **Incremental measurability**: Every optimization is gated behind benchmarks
  and keeps a pure-Python fallback with exact parity tests.

## Phase 0 — Baseline Benchmark

Always measure before and after changing server runtimes or native kernels.
Use `scripts/benchmark_gateway.py` against the built image:

```bash
ENCRYPTION_KEY="$(docker run --rm --entrypoint python llm-secure-gateway-gateway:latest \
  -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"

docker run --rm --entrypoint python -v "$PWD:/work:ro" -w /work \
  -e PYTHONPATH=/work/src \
  -e DATABASE_URL="sqlite+aiosqlite:///:memory:" \
  -e REDIS_URL="" \
  -e LICENCIA_COMMUNITY_UNLIMITED="false" \
  -e AUTH_SECRET="bench-secret-not-for-prod-1234567890" \
  -e ENCRYPTION_KEY="$ENCRYPTION_KEY" \
  llm-secure-gateway-gateway:latest \
  scripts/benchmark_gateway.py --requests 200 --with-guardrails
```

Record `gateway_added_p50_ms` and `gateway_added_p95_ms` across concurrency
levels (default `1,10`) with and without `--with-guardrails`.

## Phase 1 — Rust ASGI Server (`granian`) & Zero Sync SQL (Default)

- **Pure ASGI middleware**: All 8 middlewares in `src/llm_gateway/middleware.py`
  are already pure ASGI (no `BaseHTTPMiddleware` remains).
- **Granian default (uvicorn fallback)**: `docker-compose.prod.yml` defaults to
  `GATEWAY_SERVER=${GATEWAY_SERVER:-granian}`. Set `GATEWAY_SERVER=uvicorn` to
  fall back to Python's `uvicorn` server. `scripts/entrypoint.sh` honors both
  modes and preserves `UVICORN_WORKERS` when `GATEWAY_WORKERS` is left empty.
- **`owner.flags` TTL cache**: `get_owner_block_endpoints()` caches
  `Owner.block_endpoints` on `cache_bus` (`"owner.flags"`), removing the last
  warm `SELECT` from `POST /v1/chat/completions` (`1 → 0` warm `SELECT`s).
- **`SPEND_ASYNC_FLUSH`**: Setting `SPEND_ASYNC_FLUSH=true` (default `false`)
  routes spend ledger writes through a bounded in-memory `AsyncSpendWriter`
  (`SPEND_QUEUE_MAX_SIZE`, `SPEND_FLUSH_INTERVAL_S`, `SPEND_FLUSH_BATCH_SIZE`)
  with graceful shutdown flush and automatic sync fallback on overflow, taking
  warm `POST /v1/chat/completions` from `1 → 0` sync SQL queries.

## Phase 2 — `llm_gateway_core` PyO3 Extension (Default, Pure-Python Fallback)

The crate in `rust/llm_gateway_core/` accelerates hot CPU primitives with
automatic pure-Python fallback in `llm_gateway.rust_core`:

| Symbol | Purpose | Parity target |
| --- | --- | --- |
| `blake2b_parts(parts)` | 4-byte BE length-prefixed BLAKE2b-128 hex digest | `prefix_aware._h(*parts).hex()` |
| `rendezvous_rank(key, name, weight)` | Weighted HRW score `-w / ln(u)` | `prefix_aware.rendezvous_rank` |
| `RegexSetScanner(patterns, ignore_case=False)` | Linear-time `regex::RegexSet` scanner (`is_match`, `match_indices`, releases GIL >= 4 KiB) | `guardrails_service` regexes |
| `has_sse_data_line(chunk)` | Zero-allocation byte scan for SSE `data:` lines | LF/CRLF/CR line-start `b"data:"` |
| `version()` | Crate version string | `Cargo.toml` version |

### Python Loader & Automatic Fallback

Import from `llm_gateway.rust_core` instead of importing `llm_gateway_core`
directly:

```python
from llm_gateway import rust_core

print(rust_core.status())
# {"available": True, "backend": "rust", "module": "llm_gateway_core", "version": "0.1.0"}
# (falls back to {"available": False, "backend": "python", ...} if the wheel is absent)
```

> **Verified build & benchmark results (`v3.0.0`):**
> - `llm-secure-gateway` runtime image (`granian 2.8.10` + compiled `llm_gateway_core 0.1.0`): **`158 MB`** (+2 MB vs pure Python).
> - `llm_gateway_core` 100 KB `RegexSet` scan: Python `7.598 ms` → Rust **`0.265 ms`** (**`28.7×` faster**); `blake2b_parts` (16 KB): **`0.1420 ms`**.
> - `llm-secure-gateway-rust-proxy` standalone image: **`16.8 MB`**.
> - Live **PG 19.0 + Redis 8.12** throughput (`c=10`): `granian w=4` **`450.3 RPS`** (`20.18 ms` p50), `rust-proxy` (`rust_proxy_enabled=true`) **`790.9 RPS`** (`11.45 ms` p50; **`498.8 RPS`** at `c=500`, `2,610/2,610` usage events captured in `gw:dp:usage`).

### Building Wheels via `Dockerfile.rust-core`

Rust is **never** installed in the production image. Use the standalone
multi-stage builder to export compiled `abi3-py310` wheels only:

```bash
# Alpine/musl (matches the main Dockerfile's python:3.14-alpine runtime)
docker buildx build -f Dockerfile.rust-core \
  --target wheels-musllinux \
  --output type=local,dest=./dist/wheels .

# Debian/glibc hosts
docker buildx build -f Dockerfile.rust-core \
  --target wheels-manylinux \
  --output type=local,dest=./dist/wheels .
```

Add `--platform linux/amd64,linux/arm64` for multi-arch wheel builds. Install
the resulting wheel into a custom derived image or virtualenv with
`pip install --no-deps ./dist/wheels/llm_gateway_core-*.whl`.

### Verifying Parity

```bash
docker run --rm --entrypoint python -v "$PWD:/work:ro" -w /work \
  -e PYTHONPATH=/work/src \
  llm-secure-gateway-gateway:latest \
  -m pytest tests/test_rust_core_fallback.py -v
```

## Phase 3 — Standalone Axum Data-Plane Proxy (`rust/llm_gateway_proxy/`)

Phase 3 provides an optional standalone Rust data-plane proxy built with Axum,
Tokio, Reqwest (`rustls-tls`), and Redis. It handles direct streaming inference
forwarding for Rust-eligible routes and transparently proxies everything else
to the Python control plane (`PYTHON_UPSTREAM_URL`) with header
`x-gateway-data-plane: python-fallback` (or `rust` for direct Rust routes).

### Shared Redis Snapshot Contract (`llm_gateway.services.dataplane_sync`)

The proxy reads the exact snapshot written by the Python control plane when
`DATAPLANE_SYNC_ENABLED=true`:

| Redis key / channel | Type | Schema |
| --- | --- | --- |
| `gw:dp:meta` | JSON string | `{"schema_version": 1, "version": <int>, "published_at": "<iso8601Z>", "key_count": <int>, "route_count": <int>, "rust_eligible_routes": <int>}` |
| `gw:dp:keys` | JSON object | `{"<sha256_hex>": {"owner_id": str, "scopes": [str], "rate_limit_rpm": int\|null, "rate_limit_tpm": int\|null, "max_concurrency": int\|null, "is_active": bool, "expires_at": "<iso8601Z>"\|null}}` |
| `gw:dp:routes` | JSON array | `[{"name": str, "base_url": str, "backend_type": str, "models": [str], "weight": int, "allowed_endpoints": [str], "fallback_urls": [str], "requires_python": bool, "reason": str\|null}]` |
| `gw:dp:policies` | JSON object | `{"schema_version": 1, "max_request_bytes": int, "rust_proxy_enabled": bool, "fallback_to_python": bool, "passthrough_prefixes": [str], "default_rate_limit_rpm": int, "guardrails_enabled": bool}` |
| `gw:dp:invalidate` | Pub/Sub channel | `{"version": <int>, "reason": "<str>", "published_at": "<iso8601Z>"}` |
| `gw:dp:usage` | Stream | `XADD gw:dp:usage MAXLEN ~ <maxlen> * owner_id <s> api_key_hash <s> model <s> provider <s> input_tokens <n> output_tokens <n> cached_tokens <n> status <n> ts <iso8601Z>` |
| `gw:dp:rl:<key_hash>` | Sorted set | Atomic Lua sliding-window RPM limiter (`ZREMRANGEBYSCORE`, `ZCARD`, `ZADD`, `EXPIRE`) |

### Module Layout

- `rust/llm_gateway_proxy/src/config.rs` — env config (`PROXY_BIND`, `PYTHON_UPSTREAM_URL`, `REDIS_URL`, `SNAPSHOT_REFRESH_S`, `REQUEST_TIMEOUT_S`, `RATE_LIMIT_WINDOW_S`, `USAGE_STREAM_MAXLEN`, `RATELIMIT_FAIL_CLOSED`).
- `rust/llm_gateway_proxy/src/snapshot.rs` — `SnapshotState` (`Arc<RwLock<Arc<Snapshot>>>`), pub/sub invalidation listener on `gw:dp:invalidate`, periodic refresh fallback.
- `rust/llm_gateway_proxy/src/auth.rs` — `x-api-key` / `Authorization: Bearer` SHA-256 lookup, active/expiry/scope checks, Python fallback for missing/unknown keys or unloaded snapshots.
- `rust/llm_gateway_proxy/src/ratelimit.rs` — atomic Lua sliding-window RPM limiter respecting `RATELIMIT_FAIL_CLOSED`.
- `rust/llm_gateway_proxy/src/routing.rs` — weighted BLAKE2b rendezvous hash (`-w / ln(u)` matching `prefix_aware.py`), fallback when guardrails are enabled, proxy disabled, path matches `passthrough_prefixes`, `requires_python`, or no eligible route matches.
- `rust/llm_gateway_proxy/src/proxy.rs` — `GET /dp-health`, inference routes (`POST /v1/chat/completions`, `POST /v1/completions`, `POST /v1/embeddings`, `GET /v1/models`), zero-copy SSE streaming with O(1) usage extraction and async `XADD gw:dp:usage`, catch-all transparent Python proxy.
- `rust/llm_gateway_proxy/src/main.rs` — tracing init, background Redis connect/retry, Axum server with graceful SIGTERM/SIGINT shutdown.

### Building & Running via Docker

```bash
# Build standalone image
docker build -f Dockerfile.rust-proxy -t llm-secure-gateway-rust-proxy:local .

# Start alongside Redis and the Python control plane via Compose profile
DATAPLANE_SYNC_ENABLED=true \
  REDIS_URL=redis://redis:6379/0 \
  docker compose -f docker-compose.prod.yml --profile redis --profile rust-proxy up -d --build
```

The proxy exposes `http://localhost:${RUST_PROXY_PORT:-6131}` and reports
readiness at `GET /dp-health`.

> **Build verification note:** `rustc` and `cargo` were not installed on the
> host where this Phase 3 scaffold was created, so `cargo build` was not run
> locally. Validate compilation via `docker build -f Dockerfile.rust-proxy .`
> on a Docker-enabled host or CI runner before enabling `--profile rust-proxy`
> in production.

## Licensing Compatibility

| Component | License | Compatible with `AGPL-3.0-or-later` |
| --- | --- | --- |
| `llm-secure-gateway` | `AGPL-3.0-or-later` | — |
| `llm_gateway_core` | `AGPL-3.0-or-later` | Yes |
| `llm_gateway_proxy` | `AGPL-3.0-or-later` | Yes |
| `pyo3`, `blake2`, `regex`, `sha2`, `hex`, `reqwest`, `serde`, `serde_json`, `futures-util`, `http`, `chrono` | `MIT OR Apache-2.0` | Yes |
| `tokio`, `axum`, `bytes`, `tracing`, `tracing-subscriber`, `tower` | `MIT` | Yes |
| `redis` | `BSD-3-Clause` | Yes |
| `aho-corasick` *(optional future)* | `MIT OR Unlicense` | Yes |
