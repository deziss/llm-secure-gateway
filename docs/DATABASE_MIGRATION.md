# LLM Secure Gateway — Database Migration Guide

## Overview

The gateway uses **Alembic** for schema migrations (`scripts/migrate.py`,
currently `001_baseline_v051` → `035_throttle_policy`) and **PostgreSQL 18**
(`postgres:18-alpine`) in production.

For **`v3.0.0-alpha`**, the upgrade to **PostgreSQL 19** (`postgres:19-alpine`)
is designed as a **two-push, run-once** rollout so production data is never
risked and `postgres18_data` remains intact for instant rollback.

> All legacy root scripts (`dump_db.sh`, `import_db.sh`,
> `upgrade_pg_15_to_17.sh`, `upgrade_pg_15_to_18.sh`) have been replaced by a
> single unified helper: [`scripts/pg_backup_and_migrate.sh`](../scripts/pg_backup_and_migrate.sh).

---

## PostgreSQL 18 → 19 Two-Push Rollout

### Push 1 (`v3.0.0-alpha.1`) — Pre-Migration Dump (PG18 stays primary)

Deploying Push 1 keeps `postgres` on `postgres:18-alpine` (`postgres18_data`)
and runs the one-shot `pg-prebackup` container (`postgres:19-alpine` binaries,
no `-t` pseudo-TTY):

1. Runs PostgreSQL 19 pre-flight checks against PG18 (encoding, CR/LF object
   names, deprecated `btree_gist` `inet`/`cidr` indexes, MD5 password warnings).
2. Creates a custom binary archive `/backups/pg18_pre_v19.dump` (`pg_dump -Fc -Z 6 --no-owner --no-acl`).
3. Saves `/backups/pg18_globals.sql`, `/backups/pg18_pre_v19.dump.sha256`, and
   `/backups/pg18_manifest.json` (including `source_pg_version`,
   `alembic_version`, and per-table row counts).
4. Verifies readability with `pg_restore --list` and `sha256sum -c`.
5. Writes `/backups/.pg18_dumped_for_v19` so subsequent restarts skip dumping.

```bash
# Check status of the one-shot backup
docker compose -f docker-compose.prod.yml run --rm pg-prebackup /bin/sh /scripts/pg_backup_and_migrate.sh status

# Force a fresh dump if needed
FORCE_PG_DUMP=true docker compose -f docker-compose.prod.yml run --rm pg-prebackup
```

To bind-mount backups directly to a host path instead of the named `pg_backups`
volume, set `PG_BACKUP_DIR=/var/backups/llm-gateway` in `.env`.

### Push 2 (`v3.0.0-alpha.2`) — Side-by-Side PG18 + PG19 & Cutover

On the next push, `docker-compose.prod.yml` runs `postgres-18`
(`postgres18_data`) **alongside** `postgres` (`postgres:19-alpine`,
`postgres19_data`), with a one-shot `pg-migrate-18-to-19` container that:

1. Checks **two run-once guards**: `/backups/.pg18_to_19_migrated` sentinel AND
   refuses to overwrite if PG19 already contains core tables (`model_server`,
   `apikey`, `owner`, `user`).
2. Takes a **fresh** dump from live `postgres-18` (falling back to Push 1's
   verified `pg18_pre_v19.dump` if PG18 is stopped).
3. Restores inside a single transaction (`pg_restore --single-transaction --exit-on-error`).
4. Compares exact **per-table row counts** between PG18 and PG19 and aborts
   before gateways start if anything mismatches.
5. Runs `ANALYZE;` and writes `/backups/.pg18_to_19_migrated`.

**Recommended cutover command on Push 2** (prevents dual-mount of
`postgres18_data` and guarantees zero writes dropped during cutover):

```bash
docker compose -f docker-compose.prod.yml stop gateway-1 gateway-2 postgres
docker compose -f docker-compose.prod.yml up -d
```

**Instant rollback:** stop `gateway-1`/`gateway-2`, point `DATABASE_URL` in
`.env` at `postgres-18:5432` (`postgres18_data` is untouched), and restart the
gateways.

### Push 3 (`v3.0.0` GA) — Cleanup

After soaking cleanly on PG19, remove `postgres-18` and `pg-migrate-18-to-19`
from `docker-compose.prod.yml` and archive `pg_backups` off-host.

---

## Manual Backup & Restore

```bash
# Verify archive integrity and SHA-256
docker compose -f docker-compose.prod.yml run --rm pg-prebackup \
  /bin/sh /scripts/pg_backup_and_migrate.sh verify

# Restore into a target PostgreSQL instance
docker compose -f docker-compose.prod.yml run --rm \
  -e DST_HOST=postgres -e DST_PORT=5432 pg-prebackup \
  /bin/sh /scripts/pg_backup_and_migrate.sh restore /backups/pg18_pre_v19.dump
```

---

## PostgreSQL 19 Compatibility Notes

- **`standard_conforming_strings` is always `on`**: always create dumps with
  PostgreSQL 19's `pg_dump` (handled automatically by `pg-prebackup`).
- **`radius` auth removed** and **`io_workers` replaced** by `io_min_workers` /
  `io_max_workers` in custom configs.
- **`MULE_INTERNAL` encoding** and **CR/LF in DB/role/tablespace names** are
  blocked by pre-flight checks.
- **Deprecated `btree_gist` `gist_inet_ops` / `gist_cidr_ops` indexes** are
  blocked by pre-flight checks.
- **MD5 passwords** trigger warnings on every login in PG19 — use
  `scram-sha-256` (default in `postgres:18-alpine` / `postgres:19-alpine`).
- **`jit` defaults to `off`** in PG19; benchmark heavy rollup queries before
  re-enabling.
- **Bloat maintenance:** PG19 introduces native `REPACK CONCURRENTLY` for
  online cleanup of large tables (`spendrecord`, `auditlog`, telemetry rollups).

---

## Alembic Schema Migrations

```bash
# Auto-detect state and upgrade to head
python scripts/migrate.py

# Show current migration state
python scripts/migrate.py --status

# Stamp head (after manual create_all)
python scripts/migrate.py --stamp
```

In `v3.0.0-alpha.2`, once production `alembic_version` is confirmed at
`035_throttle_policy` (recorded inside `/backups/pg18_manifest.json` by Push 1),
the `001`–`035` chain will be squashed into a single `001_baseline_v300.py`
migration with a safe stamp bridge in `scripts/migrate.py`.
