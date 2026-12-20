-- Lumen Assistant: roles and schemas. Deployment SQL, run once by a DBA.
--
--   psql -v ON_ERROR_STOP=1 \
--        -v owner_password=... -v app_password=... -v reader_password=... \
--        -f deploy/roles.sql
--
-- Creates three roles and two schemas. It changes no existing table, no
-- PUBLIC privilege and no server setting.
--
--   assistant_owner   Migrations only (python -m app.migrate). Owns the
--                     assistant and assistant_scope schemas and the views.
--   assistant_app     The service: conversation storage, grants, context lookup.
--   assistant_reader  Generated SQL. Can read the assistant_scope views only.
--
-- Afterwards, grant the read access listed at the end of this file.

CREATE ROLE assistant_owner LOGIN PASSWORD :'owner_password';
CREATE ROLE assistant_app LOGIN PASSWORD :'app_password';
CREATE ROLE assistant_reader LOGIN PASSWORD :'reader_password';

-- Generated SQL runs read-only, sees only the scope views by name, and cannot
-- hold a transaction open. The service sets tighter per-query limits.
ALTER ROLE assistant_reader SET default_transaction_read_only = on;
ALTER ROLE assistant_reader SET search_path = assistant_scope;
ALTER ROLE assistant_reader SET statement_timeout = '60s';
ALTER ROLE assistant_reader SET idle_in_transaction_session_timeout = '60s';

CREATE SCHEMA assistant AUTHORIZATION assistant_owner;
CREATE SCHEMA assistant_scope AUTHORIZATION assistant_owner;

-- ── Read access on existing ETL tables (adapt the names) ─────────────────
-- Context resolution, in application code (app/etl_access.py):
--   GRANT USAGE ON SCHEMA etl TO assistant_app;
--   GRANT SELECT ON etl.batches, etl.analysis_metadata TO assistant_app;
--
-- The views read the approved source tables as their owner. Print the exact
-- statements for your catalog with:
--   python -m app.migrate --print-source-grants
--
-- Never grant ETL tables to assistant_reader, or to PUBLIC: the service checks
-- at startup that the reader cannot read them directly and disables generated
-- SQL if it can.
