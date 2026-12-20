#!/bin/sh
# SYNTHETIC: local development only (compose.yaml). Runs once, when the
# PostgreSQL container initializes an empty data directory:
#   deploy/roles.sql (deployment SQL, with local passwords)
#   -> synthetic/etl.sql (seed) -> synthetic/outbox.sql (outbox stand-in)
set -eu
psql -v ON_ERROR_STOP=1 -d "$POSTGRES_DB" \
  -v owner_password="$ASSISTANT_DEV_PASSWORD" \
  -v app_password="$ASSISTANT_DEV_PASSWORD" \
  -v reader_password="$ASSISTANT_DEV_PASSWORD" \
  -f /seed/roles.sql
psql -v ON_ERROR_STOP=1 -d "$POSTGRES_DB" -f /seed/etl.sql
psql -v ON_ERROR_STOP=1 -d "$POSTGRES_DB" \
  -v publisher_password="$ASSISTANT_DEV_PASSWORD" \
  -f /seed/outbox.sql
