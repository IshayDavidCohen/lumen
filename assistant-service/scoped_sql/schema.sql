-- Database-enforced scope for generated SQL (reference implementation).
-- Applied by python -m scoped_sql.views as assistant_owner; safe to re-run.
--
-- Before each generated query, the service inserts one grant per selected
-- batch and relation, keyed by the reader transaction's ID
-- (pg_current_xact_id(), 64-bit, never reused). The views in this schema
-- (generated from the catalog by views.py) join these grants, so a reader
-- transaction sees only rows granted to that same transaction. The reader role
-- cannot read or write this table, so submitted SQL cannot widen its scope.
-- A grant left behind by a failed cleanup matches no later transaction and is
-- purged once older than every running transaction.

CREATE TABLE IF NOT EXISTS assistant_scope.grants (
    xid          xid8 NOT NULL,
    relation     text NOT NULL,
    batch_id     text NOT NULL,
    filter_value text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (xid, relation, batch_id)
);

GRANT USAGE ON SCHEMA assistant_scope TO assistant_app, assistant_reader;
GRANT SELECT, INSERT, DELETE ON assistant_scope.grants TO assistant_app;
