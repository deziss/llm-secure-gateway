# Scaling the gateway (v2.2.0)

This guide covers running more than one gateway process, adding Redis, PgBouncer, a streaming read replica, and a highly available primary. Everything here is optional: a single gateway with one Postgres database works with no extra variables.

The short version:

| You want | Add | Variables |
| :--- | :--- | :--- |
| One gateway, one database | nothing | `DATABASE_URL` |
| Two or more gateway replicas | Redis | `GATEWAY_REPLICAS`, `REDIS_URL` |
| More DB connections than Postgres allows | PgBouncer | `PGBOUNCER_URL`, `DB_POOL_*` |
| Dashboards and history off the primary | streaming read replica | `DATABASE_READ_URL`, `DATABASE_READ_MAX_LAG_S` |
| Survive a primary loss | HA primary (multi-host URL) | `DATABASE_URL` with several `host=` values |

Compose files referred to below: `docker-compose.prod.yml` (the multi-replica stack, with `gateway-1`, `gateway-2`, `nginx` and optional profiles) and `docker-compose.yml` (development, single gateway).

---

## 1. Topologies

### 1.1 Single node

```
client -> gateway (1 process) -> postgres
```

Default. `GATEWAY_REPLICAS=1`, no `REDIS_URL`. Rate limits, concurrency caps, spend holds and caches live in process memory, which is exact for one process.

### 1.2 N gateway replicas + Redis

```
client -> nginx -> gateway-1 --\
                -> gateway-2 ----> postgres (primary)
                      |   \
                      +-----> redis
```

In `docker-compose.prod.yml` nginx also sends the admin UI pages and `/assets/` to the `frontend` container (the React build on nginx, `frontend/Dockerfile`); every other path goes to the gateways, which run with `SERVE_UI=false`. The UI is static, so one frontend container is enough for any number of gateways.

Each replica is a full gateway. Replicas share Postgres and Redis. Set:

```
GATEWAY_REPLICAS=2
REDIS_URL=redis://redis:6379/0
```

Without `REDIS_URL` the gateway still starts with `GATEWAY_REPLICAS=2` but logs a startup warning (`GATEWAY_REPLICAS=2 but REDIS_URL is not set ...`). In that mode each replica enforces the full rate limit on its own, a key revoked on one replica keeps working on the others until its cache TTL (30 to 60 s) runs out, and spend holds are per replica. Postgres still elects a single leader for background work.

With `REDIS_URL` set, `GATEWAY_REPLICAS=2` shares rate limits (atomic Lua sliding-window RPM), concurrency caps (`max_concurrency`), spend holds, cache invalidation and leader leases. Also set per-key or per-project `max_concurrency` (for example `20–32` on fast 8B/flash models, `~8` on 70B models) so one caller cannot saturate every decode slot on the upstream engines.

### 1.3 Replicas + PgBouncer

```
gateway-N -> pgbouncer (transaction pooling) -> postgres
```

Use when the total number of gateway connections would exceed what Postgres can hold. Set `PGBOUNCER_URL` (for example `postgresql+asyncpg://gateway:pw@pgbouncer:6432/gateway_db`). The gateway then:

* uses `NullPool` (PgBouncer owns the pooling), turns off asyncpg's statement cache and gives every prepared statement a unique name, which avoids `prepared statement already exists` errors;
* keeps session-level work on a direct `DATABASE_URL` connection: the leader's advisory lock and the migration lock never go through PgBouncer.

Compose: `--profile pgbouncer`. The bundled PgBouncer uses `POOL_MODE: transaction`.

### 1.4 Replicas + read replica

```
gateway-N -> primary   (writes, auth, policy, keys, everything consistent)
          -> replica   (dashboards, history, lists: lag-tolerant GETs)
```

A streaming replica takes the read-heavy, lag-tolerant endpoints off the primary. See section 5.

### 1.5 HA primary with failover

`DATABASE_URL` may list several hosts:

```
DATABASE_URL=postgresql+asyncpg://gateway:PW@/gateway_db?host=pg-a:5432&host=pg-b:5432
```

With more than one host, the driver connects only to a host that accepts writes (`target_session_attrs=read-write`). After a failover, the old primary becomes read-only; a `read-only transaction` error is treated as a dropped connection, so the pool reconnects to the new primary. Details and limits are in section 6.

Topologies 1.2 to 1.5 combine freely.

---

## 2. What Redis is needed for

Set `REDIS_URL` as soon as you run two or more replicas. Redis is used for:

| Feature | Without Redis (per replica) | With Redis (shared) |
| :--- | :--- | :--- |
| Rate limits (`rate_limit_rpm`, `rate_limit_tpm`), including a project's shared counters (`owner:<id>`) | each replica counts on its own (2× RPM with 2 replicas) | shared counters via atomic Lua sliding-window RPM (no 2× minute-boundary burst) |
| Concurrency caps (`max_concurrency`), spend holds | each replica | shared |
| Cache invalidation (API keys, settings, scope rules, policy profiles) | caches expire by TTL (30 to 60 s) | pub/sub channel `gw:cache:invalidate`, applied within a second or so |
| Observability leader lease (scraping, alerts, 1 h/1 d rollups, retention, rotation reminders) | Postgres advisory lock only | Redis lease `obs:leader`, which the holder must also hold on Postgres |
| Scraped servers, GPU hosts, nodes (`obs:cluster:targets`) | every replica scrapes for its own pages; only the leader records GPU/node history | the leader scrapes once, followers read its snapshot |
| Pushed GPU/node snapshots (`obs:push_host:*`, `obs:push_node:*`) | visible only on the replica that received the push | shared, 60 s TTL |
| Live stats merge (`obs:live:*`) | scope `replica` | scope `cluster` |
| Prompt cache | in process | Redis |

The leader lease works without Redis too: on Postgres the advisory lock alone still allows only one leader. Redis adds the shared state above. Since 2.2.1 a follower that cannot read the leader's snapshot (no Redis, Redis down, or the leader has not published yet) scrapes on its own, so its Infrastructure and Models pages are never empty; before 2.2.1 those pages flipped between full and empty as the load balancer alternated replicas. With Redis, followers serve the leader's snapshot to routing, history and gauges as well.

The bundled `nginx.conf` keeps each browser session on one replica (consistent hash on the CSRF cookie and client address); API-key traffic is balanced with `least_conn`. Per-replica in-memory views (live request stats without Redis, the Port Access URL ledger) therefore stay consistent while you look at them. With Redis, the Traces page merges every replica's recent traces (`obs:traces:<instance>`).

---

## 3. Environment variables

Gateway variables for scaling. Defaults are the values the code uses when the variable is unset.

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `GATEWAY_REPLICAS` | `1` in the code; `2` in `docker-compose.prod.yml` | Number of gateway processes sharing this database. Above 1 without `REDIS_URL` logs a warning. With above 1 the Licencia seat is kept on shutdown (see section 8). |
| `REDIS_URL` | empty | Enables cross-replica rate limits, spend holds, cache invalidation, shared push state and the Redis leader lease. |
| `DATABASE_URL` | compose default | Primary. May list several hosts for HA (`?host=a:5432&host=b:5432`). |
| `DATABASE_TARGET_SESSION_ATTRS` | `read-write` for multi-host URLs, otherwise unset | Sets the libpq `target_session_attrs` for the primary `DATABASE_URL` when the URL does not set it. It never applies to `DATABASE_READ_URL` (a multi-host read URL defaults to `prefer-standby`). Set it to override the default, for example `any`. |
| `DATABASE_READ_URL` | empty | Streaming replica for lag-tolerant reads. Empty = all reads on the primary. |
| `DATABASE_READ_MAX_LAG_S` | `30` | Reads move back to the primary when the replica replays more than this many seconds behind. An idle primary does not count as lag. |
| `PGBOUNCER_URL` | empty | Route through PgBouncer in transaction mode (section 1.3). |
| `DB_POOL_SIZE` | `10` | Connections kept per engine per replica (1 to 500). |
| `DB_MAX_OVERFLOW` | `20` | Extra connections under burst, per engine per replica (0 to 1000). |
| `DB_POOL_TIMEOUT` | `5` | Seconds to wait for a pooled connection before failing (1 to 300). |
| `DB_POOL_RECYCLE` | `1800` | Seconds before a pooled connection is recycled (30 to 86400). |
| `DB_CREATE_ALL` | `false` | `true` forces `create_all` at startup even on a migrated database. Normally leave it off (section 7). |
| `REPLICATION_PASSWORD` | `replicator` | Password of the `replicator` role. Compose passes it to the primary and the replica. **Change it.** |
| `LICENCIA_HARDWARE_ID` | unset | Pin the license seat identity. Recommended for every multi-replica deployment (section 8). |

Compose-only variables used by `docker-compose.prod.yml`: `POSTGRES_PASSWORD`, `REDIS_URL`, `DATABASE_URL`, `DATABASE_READ_URL`, `DB_POOL_*`, `GATEWAY_REPLICAS`, `REPLICATION_PASSWORD`. `docker-compose.yml` passes `DATABASE_READ_URL`, `DB_POOL_SIZE` and `DB_MAX_OVERFLOW` through.

---

## 4. Pool sizing

Each gateway process holds up to `DB_POOL_SIZE + DB_MAX_OVERFLOW` connections to the primary. Every replica does this. The rule:

```
replicas x (DB_POOL_SIZE + DB_MAX_OVERFLOW) < Postgres max_connections - headroom
```

Headroom covers `migrate`, `psql` sessions, the leader's pinned advisory-lock connection, backups and monitoring. Keep at least 10.

**Worked example.** Two replicas, defaults, Postgres `max_connections=100` (the Postgres default):

* per replica: 10 + 20 = 30
* two replicas: 2 x 30 = 60
* headroom: 100 - 60 = 40 (more than enough)

Scaling to four replicas at defaults: 4 x 30 = 120, which is over 100. Either lower the pool (`DB_POOL_SIZE=5 DB_MAX_OVERFLOW=10` gives 4 x 15 = 60), raise `max_connections`, or put PgBouncer in front and size its server pool (`DEFAULT_POOL_SIZE` in compose, 20 in the bundled service) against Postgres.

Notes:

* With PgBouncer, the gateway connections go to PgBouncer, so the rule applies to PgBouncer's server pool instead.
* With a read replica, each replica also has a pool for the replica server (same size). That is a second server with its own `max_connections`, so size the replica the same way.
* The leader holds one connection for its advisory lock for as long as it leads. Without PgBouncer that connection comes from the main pool; with `PGBOUNCER_URL` set it comes from a dedicated direct pool (`pool_size=1, max_overflow=1`) that bypasses PgBouncer.

---

## 5. Read replica

### 5.1 What goes to the replica

Only lag-tolerant `GET` reads use the replica:

* dashboard: `/admin/dashboard/*` (overview, spend, top models, summary and the other dashboard cards);
* spend: `/admin/spend/summary`, `/admin/spend/by-model`;
* audit: the audit list, event types and the compliance report;
* reports: `GET /admin/reports/data`;
* observability history: `GET /admin/observability/history` and `/gpu-history`.

Everything else stays on the primary, including auth, API key and owner lookups, policy, every write, and any request that must see a write the same user just made. The live stream (`/admin/observability/live`, `/stream`) also stays on the primary.

### 5.2 Fallback

Before a read, the gateway checks the replica at most every 5 seconds: it must answer a query within 2 s and replay no more than `DATABASE_READ_MAX_LAG_S` (default 30) behind. Otherwise the read goes to the primary. Lag is measured from `pg_last_xact_replay_timestamp()`; when the replica has replayed everything it has received, lag is 0, so an idle primary is not counted as lag.

Log lines to watch:

* `Read replica configured at ...` at startup (the URL is logged without credentials);
* `read replica N s behind (max M s); reading from primary`;
* `read replica unavailable (...); reading from primary`.

The warnings are logged on the transition from healthy to unhealthy only.

### 5.3 Setup on a new database (compose)

```bash
# .env
REPLICATION_PASSWORD=<long random password>
DATABASE_READ_URL=postgresql+asyncpg://gateway:<POSTGRES_PASSWORD>@postgres-replica:5432/gateway_db
DATABASE_READ_MAX_LAG_S=30

docker compose -f docker-compose.prod.yml --profile redis --profile replica up -d
```

On an empty `postgres18_data` volume, `deploy/postgres/10-replication.sh` runs once and creates the `replicator` role and the `host replication replicator all scram-sha-256` line in `pg_hba.conf`. The primary runs with `wal_keep_size=512MB`, so a replica that restarts or falls behind briefly can catch up. The `postgres-replica` service (`deploy/postgres/replica-entrypoint.sh`) clones the primary with `pg_basebackup -R` on its first start and then runs as a hot standby (`hot_standby=on`, `hot_standby_feedback=on`).

### 5.4 Existing primary volume

The init script does not run on a volume that already exists. Do these steps by hand once:

```bash
# 1. Create the replication role (use the same password as REPLICATION_PASSWORD)
docker compose -f docker-compose.prod.yml exec postgres \
  psql -U gateway -d gateway_db \
  -c "CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '<REPLICATION_PASSWORD>';"

# 2. Allow replication connections from the compose network
docker compose -f docker-compose.prod.yml exec postgres \
  sh -c "echo 'host replication replicator all scram-sha-256' >> \"\$PGDATA/pg_hba.conf\""

# 3. Reload the configuration
docker compose -f docker-compose.prod.yml exec postgres \
  psql -U gateway -d gateway_db -c "SELECT pg_reload_conf();"

# 4. Recreate the primary so the wal_keep_size=512MB command flag applies
docker compose -f docker-compose.prod.yml up -d postgres

# 5. Start the replica
docker compose -f docker-compose.prod.yml --profile replica up -d postgres-replica
```

`PGDATA` is `/var/lib/postgresql/18/docker` in the `postgres:18-alpine` image; the `sh -c` in step 2 expands it inside the container. If you changed the volume layout, use your actual data directory. `wal_keep_size` is a command-line flag, so step 4 is needed even though the rest of the setup is a runtime change.

Then set `DATABASE_READ_URL` in `.env` and restart the gateways (`up -d --no-deps gateway-1`, then `gateway-2`).

The replica setup was smoke-tested against `postgres:18-alpine`: clone, streaming replication, and writes on the replica rejected as read-only.

---

## 6. HA primary and failover

Multi-host URL:

```
DATABASE_URL=postgresql+asyncpg://gateway:PW@/gateway_db?host=pg-a:5432&host=pg-b:5432
```

Behaviour:

* With more than one host the gateway adds `target_session_attrs=read-write` (unless the URL already sets it or `DATABASE_TARGET_SESSION_ATTRS` overrides it), so each new connection goes to the host that accepts writes.
* An error with SQLSTATE `25006` (`read-only transaction`), which an old primary returns after a failover, is treated as a disconnect. The pool drops the connection and, with `pool_pre_ping`, reconnects to whichever host is writable.
* The replica URL (`DATABASE_READ_URL`) is not changed by this; it uses `prefer-standby`.

Limits:

* A write that fails during a failover is **not retried automatically**. The request fails and the caller must retry. Only the connection is repaired.
* Failover itself (promotion, fencing, the new primary's replication) is not done by the gateway. Use your database HA tooling (Patroni, a managed service, and so on).
* Migrations always run against the primary named in `DATABASE_URL` at the time they run.

---

## 7. Startup, migrations and rolling deploys

* **Migrations** (`scripts/migrate.py`, alembic) take a Postgres advisory lock (`llm_gateway_migrate`). Several replicas or pods can run `migrate` at the same time: the first one upgrades, the others wait and then find the schema at head.
* **`init_db`** no longer runs `create_all` on a migrated Postgres database (one with `alembic_version`), so N replicas starting together do not race on DDL. A database that was never migrated gets `create_all` once, under an advisory lock (`llm_gateway_create_all`). `DB_CREATE_ALL=true` forces the old always-create behaviour.
* **Rolling deploy** with compose (as in the `docker-compose.prod.yml` header):

  ```bash
  docker compose -f docker-compose.prod.yml pull
  docker compose -f docker-compose.prod.yml run --rm migrate
  docker compose -f docker-compose.prod.yml up -d --no-deps --wait --wait-timeout 180 gateway-1
  docker compose -f docker-compose.prod.yml up -d --no-deps --wait --wait-timeout 180 gateway-2
  ```

  Run `migrate` first. A gateway newer than the schema returns HTTP 500 on dashboard endpoints. nginx only sends traffic to instances whose `/health` passes.
* **GPU agents**: upgrade `llm-gpu-agent` to 2.2.0 on every host (section 9 of UPGRADE.md explains why).

---

## 8. Licensing with several replicas

* All replicas share one hardware ID, so they use one license seat. A replica that loses the first-boot race to persist the ID adopts the stored value.
* With `GATEWAY_REPLICAS > 1`, a stopping replica **does not** release the seat. Otherwise a rolling restart would deactivate the seat for everyone. To release it, use Settings › License.
* The production compose file defaults `GATEWAY_REPLICAS` to 2, so this applies to the default stack.
* Set `LICENCIA_HARDWARE_ID` explicitly in `.env` for multi-replica deployments. The fingerprint is otherwise derived from the database value, which is shared, but pinning it keeps the seat stable if the database is rebuilt. See `docs/LICENSING.md`.

---

## 9. Behaviour across replicas

| Area | How replicas coordinate |
| :--- | :--- |
| Leader (scraping, alerts, 1 h/1 d rollups, retention, key rotation reminders) | Redis lease `obs:leader`; the holder must also hold the Postgres advisory lock. Retention and the rotation reminder sweep run only on the leader. Key rotation claims each reminder atomically, so two replicas do not notify twice. |
| Leader during a Redis outage | A replica that cannot reach Redis takes the Postgres lock immediately. The current leader keeps it, so there is still one leader and no gap. Without Postgres, a replica stands down for 2 x TTL and then assumes it is the only process. |
| GPU and node 1-minute aggregates | Every replica flushes the pushes it received. Upserts merge weighted averages, so concurrent writers are correct. |
| Pushed GPU/node snapshots | Stored in Redis (`obs:push_host:<name>`, `obs:push_node:<name>`, 60 s TTL). Every replica overlays the freshest copy. Deleting a host removes its key. |
| Live views (SSE) | Each replica watches the shared Redis state and advances its own stream when it changes. Event ids are `<epoch>.<rev>` (section 10). |
| Cache invalidation | Publish on `gw:cache:invalidate` after a local change; each replica applies messages from other origins. After a Redis reconnect every local cache is cleared, because messages sent during the gap are lost. |

---

## 10. Verification checklist

Run these after a change. Container names are from `docker-compose.prod.yml`.

1. **Replica is a standby (not a primary):**

   ```bash
   docker compose -f docker-compose.prod.yml exec postgres-replica \
     psql -U gateway -d gateway_db -c "select pg_is_in_recovery()"
   ```

   Expect `t`. Writes on it must fail with `cannot execute ... in a read-only transaction`.

2. **Replication is streaming and lag is small** (run on the primary):

   ```bash
   docker compose -f docker-compose.prod.yml exec postgres \
     psql -U gateway -d gateway_db -c "select client_addr, state, sync_state, replay_lag from pg_stat_replication"
   ```

   Expect one row with `state = streaming`. `replay_lag` should be a few milliseconds when idle.

3. **Leader is elected once.** With Redis, the lease holds one instance token:

   ```bash
   docker compose -f docker-compose.prod.yml exec redis redis-cli GET obs:leader
   ```

   On Postgres the leader also holds the advisory lock keyed by `hashtext('obs:leader')`. Count the granted advisory locks; there should be exactly one holder for the lease across all replicas:

   ```bash
   docker compose -f docker-compose.prod.yml exec postgres \
     psql -U gateway -d gateway_db -c "select pid, granted from pg_locks where locktype = 'advisory' and granted"
   ```

   (The lock is held on a session the leader keeps open, so the `pid` is that gateway's backend.)

4. **Cache bus has a subscriber per replica:**

   ```bash
   docker compose -f docker-compose.prod.yml exec redis redis-cli PUBSUB NUMSUB gw:cache:invalidate
   ```

   Expect the replica count (for example `2`). `0` means the bus is not connected; look for `cache bus: enabled on channel` in the gateway logs.

5. **Pushed state is shared:** `redis-cli --scan --pattern 'obs:push_*'` lists the pushed hosts and nodes, and the Deployments and GPU pages show the same data whichever replica the browser reaches.

6. **Replica is used for reads:** there is no status endpoint for the read path. Check that the replica is not logging fallback warnings (`read replica ... reading from primary`), and that `pg_stat_activity` on the replica shows gateway sessions while you open the dashboard:

   ```bash
   docker compose -f docker-compose.prod.yml exec postgres-replica \
     psql -U gateway -d gateway_db -c "select count(*) from pg_stat_activity where datname = 'gateway_db' and backend_type = 'client backend'"
   ```

7. **Startup warnings:** `docker compose logs gateway-1 | grep -i -E "GATEWAY_REPLICAS|cache bus|schema managed|read replica"` should show no `REDIS_URL is not set` warning if you use Redis.

8. **Revocation propagates:** revoke a test key through one replica and confirm a request with it fails through the other within a few seconds (through nginx the requests are spread across replicas).

---

## 11. Known limitations

These are open at 2.2.0.

* **Project quota check is not atomic.** Two concurrent creates on the same project can both pass a quota that allows only one more.
* **Ingest rate limiter and sequence dedupe are per replica (in memory).** A client's pushes that land on different replicas are each limited separately, and a retried batch can be accepted by a replica that did not see the first copy.
* **TTFT histogram can lose an update** when two replicas flush the same minute. Sums and counts stay exact.
* **A flush that takes more than 5 minutes can double count** in the 1-minute rollups.
* **A pushed host that stops pushing stays `ok`** on the replica that last received it, until the 60 s Redis TTL expires and that replica's copy is dropped.
* **Writes are not retried after a failover** (section 6).
* **Replica reads are lag-tolerant, not read-your-writes.** A dashboard can lag the primary by up to `DATABASE_READ_MAX_LAG_S`.
* **Migration 023 (2.1.0)** deleted duplicate firing incidents and builds its indexes non-concurrently. It has already shipped; large `alert_incidents` tables will hold a lock while it runs.
* **No automatic failover of Postgres** is provided by the gateway or the bundled compose files (section 6).
