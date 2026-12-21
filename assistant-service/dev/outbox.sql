-- SYNTHETIC: local stand-in for the existing production transactional outbox.
-- Not a deployment migration. Production keeps its own outbox table and
-- publisher; dev/wiring.py (enqueue_execution) is the only code that writes here.
--
-- Each event is one Celery task call. dev/outbox_publisher.py sends it with
-- Celery (send_task, task_id = the event's task_id) and marks it published.
--
-- Applied once with psql after scoped_sql/roles.sql (needs assistant_app):
--   psql -v publisher_password=... -f dev/outbox.sql

CREATE SCHEMA synthetic_outbox;

CREATE TABLE synthetic_outbox.events (
    id              bigserial PRIMARY KEY,
    task_id         text NOT NULL UNIQUE,
    task            text NOT NULL,
    args            jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    attempts        integer NOT NULL DEFAULT 0,
    last_error      text,
    published_at    timestamptz
);
CREATE INDEX events_pending ON synthetic_outbox.events (next_attempt_at) WHERE published_at IS NULL;

-- The submit transaction (assistant_app) only appends.
GRANT USAGE ON SCHEMA synthetic_outbox TO assistant_app;
GRANT INSERT ON synthetic_outbox.events TO assistant_app;
GRANT USAGE ON SEQUENCE synthetic_outbox.events_id_seq TO assistant_app;

-- The stand-in publisher (dev/outbox_publisher.py).
CREATE ROLE synthetic_outbox_publisher LOGIN PASSWORD :'publisher_password';
GRANT USAGE ON SCHEMA synthetic_outbox TO synthetic_outbox_publisher;
GRANT SELECT, UPDATE ON synthetic_outbox.events TO synthetic_outbox_publisher;
