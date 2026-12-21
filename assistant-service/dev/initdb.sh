#!/bin/sh
# SYNTHETIC: local development only (compose.yaml). Runs once, when the
# PostgreSQL container initializes an empty data directory:
#   scoped_sql/roles.sql (reference roles, with local passwords)
#   -> the assistant schema -> dev/etl.sql (seed) -> dev/outbox.sql (outbox stand-in)
# The tables and views follow in the migrate service (python -m dev.setup).
set -eu
psql -v ON_ERROR_STOP=1 -d "$POSTGRES_DB" \
  -v owner_password="$ASSISTANT_DEV_PASSWORD" \
  -v app_password="$ASSISTANT_DEV_PASSWORD" \
  -v reader_password="$ASSISTANT_DEV_PASSWORD" \
  -f /seed/roles.sql
psql -v ON_ERROR_STOP=1 -d "$POSTGRES_DB" -c "CREATE SCHEMA assistant AUTHORIZATION assistant_owner"
psql -v ON_ERROR_STOP=1 -d "$POSTGRES_DB" -f /seed/etl.sql
psql -v ON_ERROR_STOP=1 -d "$POSTGRES_DB" \
  -v publisher_password="$ASSISTANT_DEV_PASSWORD" \
  -f /seed/outbox.sql
