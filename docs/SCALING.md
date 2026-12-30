# Scaling the gateway (v2.2.0)

Everything here is optional: a single gateway with one Postgres database works out of the box. Compose references: `docker-compose.prod.yml` (`gateway-1`, `gateway-2`, `nginx`, optional profiles) and `docker-compose.yml` (single gateway dev).

| Goal | Add | Variables |
| :--- | :--- | :--- |
| Single node | nothing | `DATABASE_URL` |
| 2+ gateway replicas | Redis | `GATEWAY_REPLICAS`, `REDIS_URL` |
| More connections than Postgres allows | PgBouncer | `PGBOUNCER_URL`, `DB_POOL_*` |
| Offload dashboards/history | Streaming read replica | `DATABASE_READ_URL`, `DATABASE_READ_MAX_LAG_S` |
| Survive primary loss | HA multi-host URL | `DATABASE_URL` with multiple `host=` values |

## 1. Topologies

All multi-replica topologies below combine freely.

- **Single node:** `client -> gateway (1 process) -> postgres`. All limits, holds, and caches live in memory.
- **N replicas + Redis:** `client -> nginx -> gateway-1 / gateway-2 -> postgres (primary) + redis`. In `docker-compose.prod.yml`, `nginx` routes admin UI and `/assets/` to one static `frontend` container (`frontend/Dockerfile`); gateways run with `SERVE_UI=false`. Set `GATEWAY_REPLICAS=2` and `REDIS_URL=redis://redis:6379/0`. Without `REDIS_URL`, startup warns and each replica enforces limits/holds independently (revoked keys persist until 30–60s TTL). Also set per-key/project `max_concurrency` (e.g. `20–32` for fast 8B/flash, `~8` for 70B).
- **Replicas + PgBouncer (`--profile pgbouncer`):** transaction pooling (`POOL_MODE: transaction`). Set `PGBOUNCER_URL=postgresql+asyncpg://gateway:pw@pgbouncer:6432/gateway_db`. Gateway uses `NullPool`, disables asyncpg statement cache, uses unique prepared statement names, and keeps advisory/migration locks on direct `DATABASE_URL`.
- **Replicas + read replica:** lag-tolerant GETs go to replica; writes/auth/policy/live stay on primary (section 5).
- **HA primary:** multi-host `DATABASE_URL` (section 6).

## 2. What Redis Coordinates

| Area | Without Redis (per replica) | With Redis (shared) |
| :--- | :--- | :--- |
| Rate limits (`rate_limit_rpm`, `rate_limit_tpm`, `owner:<id>`) | Independent (2× with 2 replicas) | Atomic Lua sliding-window RPM (no boundary burst) |
| Concurrency caps (`max_concurrency`), spend holds | Per replica | Shared |
| Cache invalidation (keys, settings, scope rules, policies) | TTL expiry (30–60s) | Pub/sub `gw:cache:invalidate` (~1s; full clear on reconnect) |
| Leader lease (scraping, alerts, 1h/1d rollups, retention, rotation reminders) | Postgres advisory lock only | Redis `obs:leader` + Postgres advisory lock |
| Scraped targets (`obs:cluster:targets`) | Every replica scrapes; leader records history | Leader scrapes once; followers read snapshot |
| Pushed GPU/node snapshots (`obs:push_host:*`, `obs:push_node:*`) | Receiving replica only | Shared, 60s TTL (delete removes key) |
| Live stats (`obs:live:*`) & traces (`obs:traces:<instance>`) | Scope `replica` | Scope `cluster`; traces merged |
| Prompt cache | In-process | Redis |

Since 2.2.1, a follower that cannot read the leader's snapshot (no Redis, Redis down, or not yet published) scrapes on its own so pages never go empty. `nginx.conf` hashes browser sessions by CSRF cookie + client IP; API-key traffic uses `least_conn`.

## 3. Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `GATEWAY_REPLICAS` | `1` (code) / `2` (`docker-compose.prod.yml`) | Replica count. `>1` without `REDIS_URL` warns; `>1` keeps Licencia seat on shutdown. |
| `REDIS_URL` | empty | Enables shared limits, holds, invalidation, push state, and `obs:leader`. |
| `DATABASE_URL` | compose default | Primary DB (supports multi-host `?host=a:5432&host=b:5432`). |
| `DATABASE_TARGET_SESSION_ATTRS` | `read-write` (multi-host) / unset | Overrides libpq `target_session_attrs` for primary only (read replica defaults to `prefer-standby`). |
| `DATABASE_READ_URL` | empty | Streaming read replica URL. |
| `DATABASE_READ_MAX_LAG_S` | `30` | Max replay lag (s) before falling back to primary. Idle primary = 0 lag. |
| `PGBOUNCER_URL` | empty | Transaction-pooled PgBouncer URL. |
| `DB_POOL_SIZE` | `10` | Connections per engine per replica (`1–500`). |
| `DB_MAX_OVERFLOW` | `20` | Burst connections per engine per replica (`0–1000`). |
| `DB_POOL_TIMEOUT` | `5` | Wait seconds before pool timeout (`1–300`). |
| `DB_POOL_RECYCLE` | `1800` | Recycle seconds (`30–86400`). |
| `DB_CREATE_ALL` | `false` | Force `create_all` at startup (leave `false` on migrated DBs). |
| `REPLICATION_PASSWORD` | empty | Replication role password. Required for `--profile replica`; the role is not created without it. |
| `LICENCIA_HARDWARE_ID` | unset | Pin license seat ID (recommended for multi-replica). |

Compose-only pass-through in `docker-compose.prod.yml`: `POSTGRES_PASSWORD`, `REDIS_URL`, `DATABASE_URL`, `DATABASE_READ_URL`, `DB_POOL_*`, `GATEWAY_REPLICAS`, `REPLICATION_PASSWORD`. `docker-compose.yml` passes `DATABASE_READ_URL`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`.

## 4. Pool Sizing

```text
replicas x (DB_POOL_SIZE + DB_MAX_OVERFLOW) < Postgres max_connections - headroom
```

Keep headroom ≥ 10 (`migrate`, `psql`, advisory lock, backups, monitoring):
- **2 replicas, defaults, `max_connections=100`:** `2 × (10 + 20) = 60` → headroom `40`.
- **4 replicas, defaults:** `4 × 30 = 120` (overflow). Lower to `DB_POOL_SIZE=5 DB_MAX_OVERFLOW=10` (`4 × 15 = 60`), raise `max_connections`, or use PgBouncer (`DEFAULT_POOL_SIZE=20`).
- Read replica has its own separate pool of the same size.
- Leader holds 1 advisory-lock connection continuously (from dedicated `pool_size=1, max_overflow=1` direct pool when `PGBOUNCER_URL` is set).

## 5. Read Replica

**Routed to replica (lag-tolerant GETs only):** `/admin/dashboard/*`, `/admin/spend/summary`, `/admin/spend/by-model`, audit list/event types/compliance report, `GET /admin/reports/data`, `GET /admin/observability/history`, `/gpu-history`. Everything else (auth, keys, policy, writes, `/admin/observability/live`, `/stream`) stays on primary.

**Health fallback:** checked at most every 5s (2s timeout, lag from `pg_last_xact_replay_timestamp()` ≤ `DATABASE_READ_MAX_LAG_S`, idle primary = 0). Logs transitions only (`Read replica configured at ...`, `read replica N s behind (max M s); reading from primary`, `read replica unavailable (...); reading from primary`).

**New database (compose):**

```bash
# .env
REPLICATION_PASSWORD=<long random password>
DATABASE_READ_URL=postgresql+asyncpg://gateway:<POSTGRES_PASSWORD>@postgres-replica:5432/gateway_db
DATABASE_READ_MAX_LAG_S=30

docker compose -f docker-compose.prod.yml --profile redis --profile replica up -d
```

On empty `postgres18_data`, `deploy/postgres/10-replication.sh` creates `replicator` and `pg_hba.conf` entry (`host replication replicator all scram-sha-256`). Primary uses `wal_keep_size=512MB`; `postgres-replica` (`deploy/postgres/replica-entrypoint.sh`) clones via `pg_basebackup -R` with `hot_standby=on`, `hot_standby_feedback=on`.

**Existing primary volume (run once):**

```bash
docker compose -f docker-compose.prod.yml exec postgres \
  psql -U gateway -d gateway_db \
  -c "CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '<REPLICATION_PASSWORD>';"
docker compose -f docker-compose.prod.yml exec postgres \
  sh -c "echo 'host replication replicator all scram-sha-256' >> \"\$PGDATA/pg_hba.conf\""
docker compose -f docker-compose.prod.yml exec postgres \
  psql -U gateway -d gateway_db -c "SELECT pg_reload_conf();"
docker compose -f docker-compose.prod.yml up -d postgres   # applies wal_keep_size=512MB
docker compose -f docker-compose.prod.yml --profile replica up -d postgres-replica
```

`PGDATA` is `/var/lib/postgresql/18/docker` on `postgres:18-alpine`. Then set `DATABASE_READ_URL` and restart `gateway-1`, `gateway-2`.

## 6. HA Primary & Failover

```text
DATABASE_URL=postgresql+asyncpg://gateway:PW@/gateway_db?host=pg-a:5432&host=pg-b:5432
```

- Multi-host adds `target_session_attrs=read-write` (unless explicitly set or overridden by `DATABASE_TARGET_SESSION_ATTRS`). Replica URL uses `prefer-standby`.
- SQLSTATE `25006` (`read-only transaction`) is treated as a disconnect; `pool_pre_ping` reconnects to the new writable host.
- **Limits:** failed writes are not auto-retried; promotion/fencing requires external HA tooling (e.g. Patroni); migrations run against whichever primary is writable.

## 7. Migrations, Rolling Deploys & Licensing

- `scripts/migrate.py` (alembic) acquires advisory lock `llm_gateway_migrate` so concurrent runs serialize safely.
- `init_db` skips `create_all` on migrated Postgres DBs (`alembic_version` present); fresh DBs run `create_all` once under `llm_gateway_create_all`. `DB_CREATE_ALL=true` overrides.
- **Rolling deploy:**

```bash
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml run --rm migrate
docker compose -f docker-compose.prod.yml up -d --no-deps --wait --wait-timeout 180 gateway-1
docker compose -f docker-compose.prod.yml up -d --no-deps --wait --wait-timeout 180 gateway-2
```

Upgrade `llm-gpu-agent` to 2.2.0 on every host (see `UPGRADE.md` section 9).

- **Licensing:** replicas share one hardware ID (one seat). With `GATEWAY_REPLICAS > 1`, shutdown does not release the seat (release via Settings › License). Pin `LICENCIA_HARDWARE_ID` in `.env` (see `docs/LICENSING.md`).

## 8. Cross-Replica Coordination Notes

- **Leader during Redis outage:** replicas fall back to the Postgres advisory lock immediately (no gap); without Postgres too, a replica waits `2 × TTL` before assuming solo mode. Key rotation claims reminders atomically.
- **GPU/node 1-minute aggregates:** every replica flushes received pushes; upserts merge weighted averages.
- **SSE live views:** each replica watches shared Redis state and emits `<epoch>.<rev>` event IDs.

## 9. Verification Checklist

```bash
# 1. Replica is standby (expect t)
docker compose -f docker-compose.prod.yml exec postgres-replica \
  psql -U gateway -d gateway_db -c "select pg_is_in_recovery()"

# 2. Replication streaming & low lag
docker compose -f docker-compose.prod.yml exec postgres \
  psql -U gateway -d gateway_db -c "select client_addr, state, sync_state, replay_lag from pg_stat_replication"

# 3. Single leader (Redis lease + 1 Postgres advisory lock)
docker compose -f docker-compose.prod.yml exec redis redis-cli GET obs:leader
docker compose -f docker-compose.prod.yml exec postgres \
  psql -U gateway -d gateway_db -c "select pid, granted from pg_locks where locktype = 'advisory' and granted"

# 4. Cache bus subscribers == replica count
docker compose -f docker-compose.prod.yml exec redis redis-cli PUBSUB NUMSUB gw:cache:invalidate

# 5. Shared pushed state
docker compose -f docker-compose.prod.yml exec redis redis-cli --scan --pattern 'obs:push_*'

# 6. Replica serving dashboard reads
docker compose -f docker-compose.prod.yml exec postgres-replica \
  psql -U gateway -d gateway_db -c "select count(*) from pg_stat_activity where datname = 'gateway_db' and backend_type = 'client backend'"

# 7. Startup logs (expect no REDIS_URL warning)
docker compose -f docker-compose.prod.yml logs gateway-1 | grep -i -E "GATEWAY_REPLICAS|cache bus|schema managed|read replica"
```

Also revoke a test key on one replica and confirm it fails through the other within seconds.

## 10. Known Limitations (v2.2.0)

- Project quota check is not atomic (concurrent creates can overshoot by 1).
- Ingest rate limiter and sequence dedupe are per-replica (in memory).
- TTFT histogram can lose an update when two replicas flush the same minute (sums/counts stay exact).
- A flush taking `>5` min can double-count in 1-minute rollups.
- A stopped push host stays `ok` on the last-receiving replica until the 60s Redis TTL expires.
- Writes are not retried on failover; no built-in Postgres failover.
- Replica reads are lag-tolerant, not read-your-writes (up to `DATABASE_READ_MAX_LAG_S`).
- Migration `023` (2.1.0) builds indexes non-concurrently (locks large `alert_incidents` tables).
