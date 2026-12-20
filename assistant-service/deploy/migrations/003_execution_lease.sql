-- Distributed execution (M2.5). Applied as assistant_owner.
--
-- The assistant row in assistant.messages is the execution record; no job
-- table. A worker owns a running execution while its lease is live:
--   worker_id         who claimed it (diagnostics)
--   claim_token       fencing token, new on every claim; every worker write
--                     requires it, status 'running' and an unexpired lease
--   lease_expires_at  PostgreSQL clock; renewed while the worker is alive
-- An expired lease is never renewed: the periodic sweep fails the execution.

-- Before M2.5 a single process owned active replies and nothing published an
-- event for them. Nothing will run them now: fail them so the user can retry.
UPDATE assistant.messages
   SET status = 'failed', stage = NULL, updated_at = now(),
       error = 'The assistant was upgraded while preparing this reply. Retry to run it again.'
 WHERE role = 'assistant' AND status IN ('queued', 'running');

ALTER TABLE assistant.messages
    ADD COLUMN worker_id        text,
    ADD COLUMN claim_token      uuid,
    ADD COLUMN lease_expires_at timestamptz,
    ADD CONSTRAINT messages_running_has_lease
        CHECK (status IS DISTINCT FROM 'running' OR (claim_token IS NOT NULL AND lease_expires_at IS NOT NULL));

-- The expiry sweep.
CREATE INDEX messages_running_lease ON assistant.messages (lease_expires_at) WHERE status = 'running';
