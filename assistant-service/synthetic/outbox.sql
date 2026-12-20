-- SYNTHETIC: local stand-in for the existing production transactional outbox.
-- Not a deployment migration. Production keeps its own outbox table and
-- publisher; app/outbox.py is the only code that writes here (replaced in M5).
--
-- Applied once with psql after deploy/roles.sql (needs assistant_app):
--   psql -v publisher_password=... -f synthetic/outbox.sql

CREATE SCHEMA synthetic_outbox;

CREATE TABLE synthetic_outbox.events (
    id              bigserial PRIMARY KEY,
    message_id      text NOT NULL UNIQUE,
    exchange        text NOT NULL,
    routing_key     text NOT NULL,
    payload         jsonb NOT NULL,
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

-- The stand-in publisher (synthetic/outbox_publisher.py).
CREATE ROLE synthetic_outbox_publisher LOGIN PASSWORD :'publisher_password';
GRANT USAGE ON SCHEMA synthetic_outbox TO synthetic_outbox_publisher;
GRANT SELECT, UPDATE ON synthetic_outbox.events TO synthetic_outbox_publisher;
