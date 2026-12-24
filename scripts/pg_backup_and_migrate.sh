#!/bin/sh
# Unified PostgreSQL backup, PG19 pre-flight, and one-shot PG18 -> PG19 migration
# script for LLM Secure Gateway (v3.0.0-alpha refresh).
#
# Designed to run inside `postgres:19-alpine` so pg_dump / pg_restore use the
# PostgreSQL 19 binaries (avoiding PG19's forced standard_conforming_strings=on
# load failures from older pg_dump output) and never pass `-t` (pseudo-TTY).
#
# Subcommands:
#   dump              One-shot PG18 dump -> /backups/pg18_pre_v19.dump (+ SHA-256,
#                     manifest JSON, pre-flight checks, sentinel marker)
#   restore <file>    Restore a custom-format (.dump) archive into target DB
#   migrate-18-to-19  One-shot PG18 -> PG19 migration with double run-once guard,
#                     fresh live dump (fallback to Push 1 dump), exact row-count
#                     verification, and ANALYZE
#   verify            Verify backup archive integrity and SHA-256 checksum
#   status            Print backup/migration sentinel and manifest status
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
DUMP_FILE="${BACKUP_DIR}/pg18_pre_v19.dump"
DUMP_SHA_FILE="${BACKUP_DIR}/pg18_pre_v19.dump.sha256"
GLOBALS_FILE="${BACKUP_DIR}/pg18_globals.sql"
MANIFEST_FILE="${BACKUP_DIR}/pg18_manifest.json"
DUMP_SENTINEL="${BACKUP_DIR}/.pg18_dumped_for_v19"
MIGRATE_SENTINEL="${BACKUP_DIR}/.pg18_to_19_migrated"

SRC_HOST="${SRC_HOST:-postgres}"
SRC_PORT="${SRC_PORT:-5432}"
DST_HOST="${DST_HOST:-postgres}"
DST_PORT="${DST_PORT:-5432}"
PG_USER="${POSTGRES_USER:-gateway}"
PG_DB="${POSTGRES_DB:-gateway_db}"
PG_PASSWORD="${POSTGRES_PASSWORD:-}"
FORCE_PG_DUMP="${FORCE_PG_DUMP:-false}"
FORCE_PG_MIGRATE="${FORCE_PG_MIGRATE:-false}"

log() {
  printf '[pg-migrate] %s\n' "$*" >&2
}

die() {
  log "ERROR: $*"
  exit 1
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "Required command '$1' not found in PATH"
}

psql_exec() {
  host="$1"
  port="$2"
  shift 2
  PGPASSWORD="$PG_PASSWORD" psql -v ON_ERROR_STOP=1 -At -h "$host" -p "$port" -U "$PG_USER" -d "$PG_DB" "$@"
}

row_counts() {
  host="$1"
  port="$2"
  psql_exec "$host" "$port" -c "
    SELECT tablename || '=' || (xpath('/row/cnt/text()',
      query_to_xml(format('SELECT count(*) AS cnt FROM %I.%I', schemaname, tablename), false, true, '')
    ))[1]::text
    FROM pg_tables
    WHERE schemaname = 'public'
    ORDER BY tablename;
  "
}

preflight_pg19() {
  host="$1"
  port="$2"
  log "Running PostgreSQL 19 pre-flight checks on ${host}:${port}/${PG_DB}..."

  encoding="$(psql_exec "$host" "$port" -c "SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = current_database();")"
  if [ "$encoding" = "MULE_INTERNAL" ]; then
    die "Database encoding is MULE_INTERNAL (removed in PostgreSQL 19). Convert before upgrading."
  fi
  log "  encoding: ${encoding} (OK)"

  bad_names="$(psql_exec "$host" "$port" -c "
    SELECT count(*) FROM (
      SELECT datname AS n FROM pg_database WHERE datname ~ E'[\\r\\n]'
      UNION ALL
      SELECT rolname AS n FROM pg_roles WHERE rolname ~ E'[\\r\\n]'
      UNION ALL
      SELECT spcname AS n FROM pg_tablespace WHERE spcname ~ E'[\\r\\n]'
    ) t;
  ")"
  if [ "${bad_names:-0}" != "0" ]; then
    die "Found ${bad_names} database/role/tablespace name(s) containing CR/LF (disallowed in PostgreSQL 19)."
  fi
  log "  object names (no CR/LF): OK"

  bad_gist="$(psql_exec "$host" "$port" -c "
    SELECT count(*)
    FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_am a ON a.oid = c.relam
    JOIN pg_opclass oc ON oc.oid = ANY(i.indclass)
    WHERE a.amname = 'gist'
      AND oc.opcname IN ('gist_inet_ops', 'gist_cidr_ops');
  ")"
  if [ "${bad_gist:-0}" != "0" ]; then
    die "Found ${bad_gist} deprecated btree_gist inet/cidr index(es) (blocked by PostgreSQL 19). Rebuild with native inet_ops."
  fi
  log "  btree_gist inet/cidr indexes: OK"

  md5_roles="$(psql_exec "$host" "$port" -c "
    SELECT count(*) FROM pg_authid WHERE rolpassword LIKE 'md5%';
  " 2>/dev/null || echo "unknown")"
  if [ "$md5_roles" != "0" ] && [ "$md5_roles" != "unknown" ]; then
    log "  WARNING: ${md5_roles} role(s) still use MD5 password verifiers; PG19 logs warnings on login (rotate to scram-sha-256)."
  else
    log "  md5 password check: ${md5_roles}"
  fi
}

write_manifest() {
  host="$1"
  port="$2"
  sha="$3"
  pg_ver="$(psql_exec "$host" "$port" -c "SHOW server_version;")"
  alembic_rev="$(psql_exec "$host" "$port" -c "SELECT version_num FROM alembic_version LIMIT 1;" 2>/dev/null || echo "")"
  db_bytes="$(psql_exec "$host" "$port" -c "SELECT pg_database_size(current_database());")"
  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  counts_json="$(row_counts "$host" "$port" | awk -F= '
    NF==2 {
      if (n++) printf ", ";
      printf "\"%s\": %s", $1, $2
    }'
  )"
  cat > "${MANIFEST_FILE}.tmp" <<EOF
{
  "created_at": "${ts}",
  "source": "${host}:${port}/${PG_DB}",
  "source_pg_version": "${pg_ver}",
  "alembic_version": "${alembic_rev}",
  "database_size_bytes": ${db_bytes:-0},
  "dump_file": "${DUMP_FILE}",
  "sha256": "${sha}",
  "table_row_counts": {${counts_json}}
}
EOF
  mv "${MANIFEST_FILE}.tmp" "$MANIFEST_FILE"
}

verify_archive() {
  file="${1:-$DUMP_FILE}"
  [ -s "$file" ] || die "Backup file missing or empty: $file"
  require_cmd pg_restore
  pg_restore --list "$file" >/dev/null || die "Archive failed pg_restore --list verification: $file"
  if [ "$file" = "$DUMP_FILE" ] && [ -s "$DUMP_SHA_FILE" ]; then
    require_cmd sha256sum
    (cd "$BACKUP_DIR" && sha256sum -c "$(basename "$DUMP_SHA_FILE")") || die "SHA-256 checksum mismatch for $file"
  fi
  log "Verified archive: $file"
}

cmd_dump() {
  mkdir -p "$BACKUP_DIR"
  if [ -f "$DUMP_SENTINEL" ] && [ "$FORCE_PG_DUMP" != "true" ]; then
    log "Already dumped for PG19 (${DUMP_SENTINEL} exists) — skipping."
    exit 0
  fi

  require_cmd pg_dump
  require_cmd pg_dumpall
  require_cmd pg_restore
  require_cmd psql
  require_cmd sha256sum

  preflight_pg19 "$SRC_HOST" "$SRC_PORT"

  log "Dumping ${SRC_HOST}:${SRC_PORT}/${PG_DB} (custom binary format, no TTY)..."
  PGPASSWORD="$PG_PASSWORD" pg_dump \
    -Fc -Z 6 --no-owner --no-acl \
    -h "$SRC_HOST" -p "$SRC_PORT" -U "$PG_USER" -d "$PG_DB" \
    -f "${DUMP_FILE}.tmp"
  mv "${DUMP_FILE}.tmp" "$DUMP_FILE"

  # Globals (best-effort: non-superuser roles may skip passwords).
  PGPASSWORD="$PG_PASSWORD" pg_dumpall \
    --globals-only --no-role-passwords \
    -h "$SRC_HOST" -p "$SRC_PORT" -U "$PG_USER" \
    -f "${GLOBALS_FILE}.tmp" 2>/dev/null \
    && mv "${GLOBALS_FILE}.tmp" "$GLOBALS_FILE" \
    || rm -f "${GLOBALS_FILE}.tmp"

  (cd "$BACKUP_DIR" && sha256sum "$(basename "$DUMP_FILE")" > "$(basename "$DUMP_SHA_FILE")")
  verify_archive "$DUMP_FILE"
  sha="$(awk '{print $1}' "$DUMP_SHA_FILE")"
  write_manifest "$SRC_HOST" "$SRC_PORT" "$sha"

  date -u +%Y-%m-%dT%H:%M:%SZ > "$DUMP_SENTINEL"
  log "Dump complete: ${DUMP_FILE} (sha256=${sha})"
}

cmd_restore() {
  file="${1:-$DUMP_FILE}"
  [ -n "$file" ] || die "Usage: $0 restore <backup.dump>"
  verify_archive "$file"
  require_cmd pg_restore
  require_cmd psql

  log "Restoring ${file} into ${DST_HOST}:${DST_PORT}/${PG_DB}..."
  PGPASSWORD="$PG_PASSWORD" pg_restore \
    --single-transaction --exit-on-error --no-owner --no-acl \
    -h "$DST_HOST" -p "$DST_PORT" -U "$PG_USER" -d "$PG_DB" \
    "$file"
  psql_exec "$DST_HOST" "$DST_PORT" -c "ANALYZE;" >/dev/null
  log "Restore and ANALYZE complete."
}

cmd_migrate_18_to_19() {
  mkdir -p "$BACKUP_DIR"

  # Guard 1: persistent sentinel file.
  if [ -f "$MIGRATE_SENTINEL" ] && [ "$FORCE_PG_MIGRATE" != "true" ]; then
    log "PG18 -> PG19 migration already completed (${MIGRATE_SENTINEL} exists) — skipping."
    exit 0
  fi

  require_cmd pg_restore
  require_cmd psql

  # Guard 2: refuse to overwrite a non-empty PG19 database.
  existing_tables="$(psql_exec "$DST_HOST" "$DST_PORT" -c "
    SELECT count(*) FROM pg_tables
    WHERE schemaname = 'public' AND tablename IN ('model_server', 'apikey', 'owner', 'user');
  ")"
  if [ "${existing_tables:-0}" != "0" ] && [ "$FORCE_PG_MIGRATE" != "true" ]; then
    die "Target PG19 database already has ${existing_tables} core table(s) without sentinel ${MIGRATE_SENTINEL}. Refusing to overwrite."
  fi

  use_dump="$DUMP_FILE"
  src_online=false
  if PGPASSWORD="$PG_PASSWORD" pg_isready -h "$SRC_HOST" -p "$SRC_PORT" -U "$PG_USER" -d "$PG_DB" >/dev/null 2>&1; then
    src_online=true
    log "Source PG18 (${SRC_HOST}:${SRC_PORT}) is online — taking a fresh pre-cutover dump..."
    FORCE_PG_DUMP=true cmd_dump
  else
    log "Source PG18 (${SRC_HOST}:${SRC_PORT}) is offline — falling back to Push 1 dump ${DUMP_FILE}."
    verify_archive "$use_dump"
  fi

  cmd_restore "$use_dump"

  if [ "$src_online" = "true" ]; then
    log "Verifying exact per-table row counts between PG18 and PG19..."
    src_counts="$(row_counts "$SRC_HOST" "$SRC_PORT")"
    dst_counts="$(row_counts "$DST_HOST" "$DST_PORT")"
    if [ "$src_counts" != "$dst_counts" ]; then
      log "SOURCE counts:\n${src_counts}"
      log "TARGET counts:\n${dst_counts}"
      die "Row count mismatch between PG18 and PG19! Aborting before gateway cutover."
    fi
    log "Row-count verification PASSED (exact match across all public tables)."
  fi

  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  sha="$(awk '{print $1}' "$DUMP_SHA_FILE" 2>/dev/null || echo "unknown")"
  cat > "$MIGRATE_SENTINEL" <<EOF
migrated_at=${ts}
source_online=${src_online}
dump_sha256=${sha}
EOF
  log "PG18 -> PG19 migration complete and marked in ${MIGRATE_SENTINEL}."
}

cmd_status() {
  echo "backup_dir=${BACKUP_DIR}"
  if [ -f "$DUMP_SENTINEL" ]; then
    echo "dump_sentinel=present ($(cat "$DUMP_SENTINEL"))"
  else
    echo "dump_sentinel=absent"
  fi
  if [ -f "$MIGRATE_SENTINEL" ]; then
    echo "migrate_sentinel=present"
    cat "$MIGRATE_SENTINEL"
  else
    echo "migrate_sentinel=absent"
  fi
  if [ -f "$MANIFEST_FILE" ]; then
    echo "--- manifest ---"
    cat "$MANIFEST_FILE"
  fi
}

subcmd="${1:-}"
case "$subcmd" in
  dump) cmd_dump ;;
  restore) shift; cmd_restore "$@" ;;
  migrate-18-to-19) cmd_migrate_18_to_19 ;;
  verify) shift; verify_archive "$@" ;;
  status) cmd_status ;;
  *)
    die "Usage: $0 {dump|restore <file>|migrate-18-to-19|verify [file]|status}"
    ;;
esac
