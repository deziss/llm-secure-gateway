#!/bin/sh
# Streaming read replica for the gateway (docker-compose.prod.yml, profile
# "replica"). On an empty volume it clones the primary with pg_basebackup
# (-R writes standby.signal + primary_conninfo), then runs a hot standby.
set -eu

: "${PRIMARY_HOST:=postgres}"
: "${PRIMARY_PORT:=5432}"
: "${REPLICATION_PASSWORD:?set REPLICATION_PASSWORD to the replicator role password}"
PGDATA="${PGDATA:-/var/lib/postgresql/19/docker}"

mkdir -p "$PGDATA"
chown -R postgres:postgres /var/lib/postgresql
chmod 0700 "$PGDATA"

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  echo "replica: cloning ${PRIMARY_HOST}:${PRIMARY_PORT} ..."
  until gosu postgres env PGPASSWORD="$REPLICATION_PASSWORD" pg_basebackup \
      -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U replicator \
      -D "$PGDATA" -R -X stream --checkpoint=fast; do
    echo "replica: primary not ready for replication yet; retrying in 3s"
    rm -rf "${PGDATA:?}"/*
    sleep 3
  done
fi

exec gosu postgres postgres -D "$PGDATA" \
  -c hot_standby=on -c hot_standby_feedback=on -c max_standby_streaming_delay=30s
