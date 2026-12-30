#!/bin/sh
# Primary-side setup for the optional streaming read replica
# (docker-compose.prod.yml, profile "replica").
#
# Runs once, when the postgres container initialises an EMPTY data volume
# (files in /docker-entrypoint-initdb.d are skipped on an existing volume).
# For an existing database, run the same two steps by hand; see
# docs/SCALING.md "Read replica".
set -eu

# No password, no role: never create a REPLICATION login with a known default.
# No `exit` here: the postgres entrypoint may source this file.
if [ -z "${REPLICATION_PASSWORD:-}" ]; then
  echo "replication: REPLICATION_PASSWORD not set; skipping the replicator role"
else
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -v pw="$REPLICATION_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD %L', :'pw')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'replicator') \gexec
SQL

  grep -q '^host replication replicator' "$PGDATA/pg_hba.conf" \
    || echo "host replication replicator all scram-sha-256" >> "$PGDATA/pg_hba.conf"
fi
