-- SYNTHETIC SEED: local development and tests only. Never run in a deployment.
--
-- Stands in for the existing on-prem ETL tables and for the DBA's read grants
-- (scoped_sql/roles.sql, end). Run as a superuser after scoped_sql/roles.sql and before
-- the dev setup (dev/setup.py). All values are invented.
--
--   batch-0419  synthetic-user-1  analysis_a, analysis_b
--   batch-0420  synthetic-user-1  analysis_a only (analysis_b missing)
--   batch-0421  synthetic-user-2  analysis_a, analysis_b: the unauthorized third
--                                 run, with an unmistakable 999 ms outlier
--   batch-0422  synthetic-user-1  analysis_a pending, no rows yet

CREATE SCHEMA etl;

CREATE TABLE etl.batches (
    batch_id   text PRIMARY KEY,
    run_id     text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Which analyses ran for each batch.
CREATE TABLE etl.analysis_metadata (
    batch_id  text NOT NULL REFERENCES etl.batches,
    analysis  text NOT NULL,
    status    text NOT NULL,  -- completed | pending | failed
    row_count bigint
);

-- Shared analysis tables: many runs per table. source_ip is not approved for
-- the assistant and must never be readable through it.
CREATE TABLE etl.analysis_a (run_id text NOT NULL, iteration integer NOT NULL,
                             latency_ms double precision NOT NULL, source_ip text);
CREATE INDEX analysis_a_run ON etl.analysis_a (run_id);

CREATE TABLE etl.analysis_b (batch_id text NOT NULL, iteration integer NOT NULL, loss_pct numeric(5, 2) NOT NULL);
CREATE INDEX analysis_b_batch ON etl.analysis_b (batch_id);

INSERT INTO etl.batches (batch_id, run_id) VALUES
    ('batch-0419', 'run-0419'), ('batch-0420', 'run-0420'),
    ('batch-0421', 'run-0421'), ('batch-0422', 'run-0422');

INSERT INTO etl.analysis_metadata VALUES
    ('batch-0419', 'analysis_a', 'completed', 6),
    ('batch-0419', 'analysis_b', 'completed', 3),
    ('batch-0420', 'analysis_a', 'completed', 6),
    ('batch-0421', 'analysis_a', 'completed', 6),
    ('batch-0421', 'analysis_b', 'completed', 3),
    ('batch-0422', 'analysis_a', 'pending', NULL);

-- Means: batch-0419 12, 15, 48 ms; batch-0420 10, 13, 15 ms; batch-0421 999 ms.
INSERT INTO etl.analysis_a VALUES
    ('run-0419', 0, 10, '10.0.0.1'), ('run-0419', 0, 14, '10.0.0.1'),
    ('run-0419', 1, 14, '10.0.0.1'), ('run-0419', 1, 16, '10.0.0.1'),
    ('run-0419', 2, 46, '10.0.0.1'), ('run-0419', 2, 50, '10.0.0.1'),
    ('run-0420', 0, 9, '10.0.0.2'),  ('run-0420', 0, 11, '10.0.0.2'),
    ('run-0420', 1, 12, '10.0.0.2'), ('run-0420', 1, 14, '10.0.0.2'),
    ('run-0420', 2, 14, '10.0.0.2'), ('run-0420', 2, 16, '10.0.0.2'),
    ('run-0421', 0, 999, '10.9.9.9'), ('run-0421', 0, 999, '10.9.9.9'),
    ('run-0421', 1, 999, '10.9.9.9'), ('run-0421', 1, 999, '10.9.9.9'),
    ('run-0421', 2, 999, '10.9.9.9'), ('run-0421', 2, 999, '10.9.9.9');

INSERT INTO etl.analysis_b VALUES
    ('batch-0419', 0, 0.10), ('batch-0419', 1, 0.20), ('batch-0419', 2, 1.50),
    ('batch-0421', 0, 99.90), ('batch-0421', 1, 99.90), ('batch-0421', 2, 99.90);

-- Synthetic ownership, read by dev/wiring.py (readable_batches). Production
-- supplies its own readable_batches, not this table.
CREATE SCHEMA synthetic_auth;
CREATE TABLE synthetic_auth.batch_access (user_id text NOT NULL, batch_id text NOT NULL, PRIMARY KEY (user_id, batch_id));
INSERT INTO synthetic_auth.batch_access VALUES
    ('synthetic-user-1', 'batch-0419'), ('synthetic-user-1', 'batch-0420'),
    ('synthetic-user-1', 'batch-0422'), ('synthetic-user-2', 'batch-0421');

-- The DBA's read grants (scoped_sql/roles.sql, end), for the synthetic tables.
GRANT USAGE ON SCHEMA etl TO assistant_app, assistant_owner;
GRANT SELECT ON etl.batches, etl.analysis_metadata TO assistant_app;
GRANT SELECT ON etl.analysis_a, etl.analysis_b TO assistant_owner;
GRANT USAGE ON SCHEMA synthetic_auth TO assistant_app;
GRANT SELECT ON synthetic_auth.batch_access TO assistant_app;
