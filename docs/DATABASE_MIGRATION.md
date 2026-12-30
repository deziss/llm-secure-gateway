# Database Migration Guide

Schema migrations use **Alembic** (`scripts/migrate.py`, currently `001_baseline_v051` → `035_throttle_policy`) on **PostgreSQL 18** (`postgres:18-alpine`). For **`v3.0.0-alpha`**, the **PostgreSQL 18 → 19** (`postgres:19-alpine`) upgrade is a **two-push, run-once** rollout keeping `postgres18_data` intact for instant rollback.

Legacy scripts (`dump_db.sh`, `import_db.sh`, `upgrade_pg_15_to_17.sh`, `upgrade_pg_15_to_18.sh`) are replaced by [`scripts/pg_backup_and_migrate.sh`](../scripts/pg_backup_and_migrate.sh).

## Two-Push Rollout (PG18 → PG19)

### Push 1 (`v3.0.0-alpha.1`) — Pre-Migration Dump

`postgres` stays on `postgres:18-alpine` (`postgres18_data`). One-shot `pg-prebackup` (`postgres:19-alpine` binaries, no `-t` TTY):

1. Runs PG19 pre-flight checks (encoding, CR/LF names, `btree_gist` `inet`/`cidr` indexes, MD5 passwords).
2. Writes `/backups/pg18_pre_v19.dump` (`pg_dump -Fc -Z 6 --no-owner --no-acl`), `/backups/pg18_globals.sql`, `/backups/pg18_pre_v19.dump.sha256`, and `/backups/pg18_manifest.json` (`source_pg_version`, `alembic_version`, per-table row counts).
3. Verifies with `pg_restore --list` and `sha256sum -c`, then writes `/backups/.pg18_dumped_for_v19`.

```bash
docker compose -f docker-compose.prod.yml run --rm pg-prebackup /bin/sh /scripts/pg_backup_and_migrate.sh status
FORCE_PG_DUMP=true docker compose -f docker-compose.prod.yml run --rm pg-prebackup   # force fresh dump
```

Set `PG_BACKUP_DIR=/var/backups/llm-gateway` in `.env` to bind-mount backups instead of using the `pg_backups` volume.

### Push 2 (`v3.0.0-alpha.2`) — Side-by-Side & Cutover

Runs `postgres-18` (`postgres18_data`) alongside `postgres` (`postgres:19-alpine`, `postgres19_data`). One-shot `pg-migrate-18-to-19`:

1. Checks `/backups/.pg18_to_19_migrated` and refuses overwrite if PG19 already has core tables (`model_server`, `apikey`, `owner`, `user`).
2. Takes a fresh dump from `postgres-18` (falls back to `pg18_pre_v19.dump` if stopped).
3. Restores via `pg_restore --single-transaction --exit-on-error`.
4. Verifies exact per-table row counts against PG18 (aborts on mismatch).
5. Runs `ANALYZE;` and writes `/backups/.pg18_to_19_migrated`.

```bash
# Cutover (avoids dual-mount of postgres18_data)
docker compose -f docker-compose.prod.yml stop gateway-1 gateway-2 postgres
docker compose -f docker-compose.prod.yml up -d
```

**Rollback:** stop `gateway-1`/`gateway-2`, point `DATABASE_URL` in `.env` at `postgres-18:5432`, restart gateways.

### Push 3 (`v3.0.0` GA) — Cleanup

After soaking, remove `postgres-18` and `pg-migrate-18-to-19` from `docker-compose.prod.yml` and archive `pg_backups` off-host.

## Manual PG18 → PG19 Migration

> Always run `pg_dump` / `pg_restore` from `postgres:19-alpine` (never `docker exec -t`) to match forced `standard_conforming_strings = on` and avoid CRLF corruption.

```bash
# 1. Stop writers, dump from PG18, verify checksum & readability
docker compose -f docker-compose.prod.yml stop gateway-1 gateway-2
docker run --rm --network llm_secure_gateway_prod_default_net \
  -v "$PWD/pg18_backup:/backups" -e PGPASSWORD="${POSTGRES_PASSWORD}" \
  postgres:19-alpine pg_dump -Fc -Z 6 --no-owner --no-acl \
    -h llm-gateway-postgres -p 5432 -U gateway -d gateway_db -f /backups/pg18_manual.dump
sha256sum pg18_backup/pg18_manual.dump > pg18_backup/pg18_manual.dump.sha256
docker run --rm -v "$PWD/pg18_backup:/backups:ro" postgres:19-alpine \
  pg_restore --list /backups/pg18_manual.dump > /dev/null

# 2. Record PG18 row counts
docker exec llm-gateway-postgres psql -At -U gateway -d gateway_db -c "
  SELECT tablename || '=' || (xpath('/row/cnt/text()',
    query_to_xml(format('SELECT count(*) AS cnt FROM %I.%I', schemaname, tablename), false, true, '')
  ))[1]::text FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename;
" > pg18_backup/counts_pg18.txt

# 3. Start PG19 on fresh volume (mount /var/lib/postgresql -> PGDATA=/var/lib/postgresql/19/docker)
docker compose -f docker-compose.prod.yml stop postgres
docker compose -f docker-compose.prod.yml up -d postgres-18 postgres

# 4. Restore, ANALYZE, verify zero diff
docker run --rm --network llm_secure_gateway_prod_default_net \
  -v "$PWD/pg18_backup:/backups:ro" -e PGPASSWORD="${POSTGRES_PASSWORD}" \
  postgres:19-alpine pg_restore --single-transaction --exit-on-error --no-owner --no-acl \
    -h postgres -p 5432 -U gateway -d gateway_db /backups/pg18_manual.dump
docker exec llm-gateway-postgres psql -U gateway -d gateway_db -c "ANALYZE;"
docker exec llm-gateway-postgres psql -At -U gateway -d gateway_db -c "
  SELECT tablename || '=' || (xpath('/row/cnt/text()',
    query_to_xml(format('SELECT count(*) AS cnt FROM %I.%I', schemaname, tablename), false, true, '')
  ))[1]::text FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename;
" > pg18_backup/counts_pg19.txt
diff -u pg18_backup/counts_pg18.txt pg18_backup/counts_pg19.txt

# 5. Alembic check & start gateways (with --profile replica, start postgres-replica after postgres is healthy;
#    deploy/postgres/replica-entrypoint.sh clones via pg_basebackup into postgres19_replica_data)
docker compose -f docker-compose.prod.yml run --rm migrate
docker compose -f docker-compose.prod.yml up -d gateway-1 gateway-2 frontend
```

**Rollback:** stop `gateway-1`/`gateway-2`, set `DATABASE_URL` in `.env` to `postgres-18:5432`, restart gateways.

## Manual Verify & Restore

```bash
docker compose -f docker-compose.prod.yml run --rm pg-prebackup \
  /bin/sh /scripts/pg_backup_and_migrate.sh verify
docker compose -f docker-compose.prod.yml run --rm \
  -e DST_HOST=postgres -e DST_PORT=5432 pg-prebackup \
  /bin/sh /scripts/pg_backup_and_migrate.sh restore /backups/pg18_pre_v19.dump
```

## PG19 Compatibility Notes

| Change | Impact / Action |
| :--- | :--- |
| `standard_conforming_strings` always `on` | Dump with PG19 `pg_dump` (automatic in `pg-prebackup`) |
| `radius` auth removed; `io_workers` replaced | Use `io_min_workers` / `io_max_workers` in custom configs |
| `MULE_INTERNAL` encoding / CR-LF names / `btree_gist` `gist_inet_ops` / `gist_cidr_ops` | Blocked by pre-flight checks |
| MD5 passwords | Warn on every login — use `scram-sha-256` (image default) |
| `jit` defaults to `off` | Benchmark heavy rollups before re-enabling |
| `REPACK CONCURRENTLY` | Native online bloat cleanup for `spendrecord`, `auditlog`, telemetry rollups |

## Alembic Commands

```bash
python scripts/migrate.py            # upgrade to head
python scripts/migrate.py --status   # show current revision
python scripts/migrate.py --stamp    # stamp head (after manual create_all)
```

In `v3.0.0-alpha.2`, once `/backups/pg18_manifest.json` confirms `alembic_version == 035_throttle_policy`, `001`–`035` will be squashed into `001_baseline_v300.py` with a stamp bridge in `scripts/migrate.py`.
