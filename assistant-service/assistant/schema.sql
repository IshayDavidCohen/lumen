-- The Assistant's own tables, in schema "assistant". Reference DDL for your
-- migration tool; grant your service role SELECT, INSERT, UPDATE, DELETE on both.

CREATE TABLE assistant.conversations (
    id              uuid PRIMARY KEY,
    owner_id        text NOT NULL,
    title           text NOT NULL DEFAULT '',
    title_is_custom boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX conversations_owner_updated ON assistant.conversations (owner_id, updated_at DESC);

-- One row per message. Both messages of a turn share execution_id and the
-- immutable selection; the assistant row is the execution record.
--
-- A worker owns a running execution while its lease is live:
--   claim_token       fencing token, new on every claim; every worker write
--                     requires it, status 'running' and an unexpired lease
--   lease_expires_at  PostgreSQL clock; renewed at every checkpoint
-- An expired lease is never renewed: the periodic recovery fails the execution.
CREATE TABLE assistant.messages (
    id               uuid PRIMARY KEY,
    conversation_id  uuid NOT NULL REFERENCES assistant.conversations (id) ON DELETE CASCADE,
    sequence         integer NOT NULL,
    role             text NOT NULL CHECK (role IN ('user', 'assistant')),
    mode             text NOT NULL CHECK (mode IN ('normal', 'graph', 'analyze')),
    batch_ids        text[] NOT NULL,
    content          jsonb NOT NULL,
    -- Internal, never returned over HTTP: the SQL and figure spec behind each
    -- chart, so follow-ups can query again instead of reusing stored arrays.
    trace            jsonb,
    execution_id     uuid NOT NULL,
    idempotency_key  uuid,
    status           text CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    stage            text,
    error            text,
    worker_id        text,  -- who claimed it (diagnostics)
    claim_token      uuid,
    lease_expires_at timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (conversation_id, sequence),
    UNIQUE (execution_id, role),
    CHECK ((role = 'user') = (idempotency_key IS NOT NULL)),
    CHECK ((role = 'assistant') = (status IS NOT NULL)),
    CONSTRAINT messages_running_has_lease
        CHECK (status IS DISTINCT FROM 'running' OR (claim_token IS NOT NULL AND lease_expires_at IS NOT NULL))
);

CREATE UNIQUE INDEX messages_idempotency ON assistant.messages (conversation_id, idempotency_key)
    WHERE role = 'user';

-- The database itself allows one active reply per conversation.
CREATE UNIQUE INDEX messages_one_active ON assistant.messages (conversation_id)
    WHERE role = 'assistant' AND status IN ('queued', 'running');

-- Recovery (Celery Beat): expired leases and executions that never started.
CREATE INDEX messages_active ON assistant.messages (status, lease_expires_at, created_at)
    WHERE status IN ('queued', 'running');
