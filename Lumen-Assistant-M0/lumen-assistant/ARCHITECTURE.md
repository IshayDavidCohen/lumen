# Architecture decisions

## Boundaries

```mermaid
flowchart TD
    UI[React] -->|HTTP and polling| API[ingestion-api]
    API -->|Forward assistant requests| AA[assistant-api]
    AA -->|Messages, state, outbox event: one transaction| Chat[(assistant schema + outbox)]
    Chat -->|Existing outbox publisher| MQ[[RabbitMQ assistant.executions]]
    MQ -->|execution_id| AW[assistant-worker]
    AW -->|Claim, lease, results| Chat
    AW -->|Prompt and text response| LLM[On-prem model]
    AW -->|Read scoped data| ETL[(ETL tables)]
    Pipeline[Existing ETL] --> ETL
```

Both database boxes belong to the existing PostgreSQL instance. One new Python project and image runs two processes: assistant-api (HTTP, persistence, submission, cancellation, the outbox write) and assistant-worker (consumption, claiming and leases, orchestration, SQL, charts, results). Only the worker holds reader and model credentials. Production uses ingestion-api as the authenticated gateway. Forward the same assistant paths and trusted user identity. Local development can route those paths directly to the service with synthetic identity. Existing batch discovery stays in Lumen.

The service lives in `assistant-service/`, deployable on its own and outside the Vite build. The frontend reaches it at `VITE_ASSISTANT_BASE_URL` (default `VITE_BASE_URL`) and mocks it with `VITE_ASSISTANT_MOCK` (default `VITE_MOCK`). Locally, Batches can stay mocked while the assistant runs live.

Direct reads remove the callback to POST /query and its serialization overhead. They couple the service to ETL schemas and share database capacity with ingestion. Keep schema-specific SQL in one data access module. No changes to existing query endpoints.

## Context resolution

1. Resolve the caller from the trusted gateway. Check conversation ownership and authorize every batch. Never accept a user identity supplied by the model. Local development uses two synthetic identities, the second for authorization and isolation tests. No production authentication system is introduced here. The gateway mechanism is confirmed in M5. Batch access is one replaceable question, "which of these batches can this user read?" (`app/infra/authz.py`). Locally it reads a synthetic access table. Production replaces only that class.
2. Resolve batch_id to run_id through batches. Use analysis_metadata by batch_id to discover analyses. It is the existing on-prem table recording which analyses ran for each batch. The pipeline definition separately describes table mappings and filtering strategy (`run_id` or `batch_id`). Keep all of this schema-specific behavior in `app/infra/etl_access.py`. Verify availability before reading. Resolve names through approved mappings to actual relations and columns. The approved relations are declared once, in a catalog file: source table, filter column and whether it holds the run_id or the batch_id, exposed columns with units and descriptions, and grouping keys. The scope views, the SQL guard and the prompt all derive from it, and column types come from the database.
3. Preserve the mapping of batch, run and analysis. If only one batch has analysis_a, a comparison cannot assume both do. Distinguish pending, missing and empty. Fail clearly on ambiguous mappings.
4. Supply only relevant schemas, units and grouping keys. Apply scope to every query independently. Shared analysis tables contain many runs. Never rely on the model remembering a WHERE clause.

## Database isolation

Use separate pools and credentials for assistant persistence and analytical reads. The model can only request work through the analytical executor. Keep metadata lookup controlled by application code. The database restricts generated SQL to the authorized selected runs with transaction-scoped grants:

1. The reader role (`assistant_reader`) can read only `security_barrier` views in `assistant_scope`, one per catalog relation. It has no access to ETL tables or to the grants table.
2. Before each query the service reads the reader transaction's ID (`pg_current_xact_id()`), and the app role inserts one grant per selected batch and relation for that ID.
3. Each view joins its source table to the grants of the current transaction ID and exposes `batch_id`, never `run_id`.

The scope is immutable to submitted SQL: the reader cannot write grants, and settings play no part. Transaction IDs are 64-bit and never reused, so a grant left behind by a failed cleanup cannot apply to a later transaction, even on the same pooled connection. Leftover grants are purged once older than every running transaction.

Compatibility requirements. Tested on PostgreSQL 17.12 only, including the standby behavior:

- PostgreSQL 13 or later, which introduced `xid8` and `pg_current_xact_id`. Earlier versions are not supported. Only 17 was tested.
- The reader connects to the primary. A hot standby cannot assign transaction IDs and refuses the query.
- READ COMMITTED reader transactions. REPEATABLE READ fails closed with no rows.
- No ETL table privileges for the reader or PUBLIC.
- The DBA creates three roles and two schemas (`deploy/roles.sql`) and grants the view owner SELECT on the approved source tables. No existing table, PUBLIC privilege or server setting changes.
- PgBouncer in transaction mode should work, because each query is one transaction on one server connection. Not tested.

The service checks these at startup and refuses generated SQL if any fails. If isolation is unavailable, disable generated SQL outside the synthetic environment.

Accept one parsed read-only query over approved relations and functions. Reject writes including modifying CTEs, session changes and unapproved references. Enforce time, row, byte and concurrency limits before materializing unbounded results. Release the connection before each model call. Review representative run_id query plans before adding indexes. Verify permission changes on history reads and exclude inaccessible outputs from future prompts. A turn whose batches the user can no longer read is hidden entirely, user message included, and a title derived from it is masked as "Untitled conversation". When every turn is hidden, the conversation stays in history as "Restricted conversation", even if the user renamed it, so it can still be deleted without exposing its contents.

## Persistence and execution

Proposed minimal implementation uses two assistant-owned tables.

| Table | Fields |
|---|---|
| conversations | id, owner_id, title, title_is_custom, created_at, updated_at |
| messages | id, conversation_id, sequence, role, mode, batch_ids, content JSONB, trace JSONB, execution_id, idempotency_key, status, stage, error, created_at, updated_at |

Submissions carry an `Idempotency-Key` header (UUID v4), the convention already used for batch notes. The user message stores it, with UNIQUE (conversation_id, idempotency_key). An identical retry returns the original execution. Reusing a key with a different mode, content or selection is rejected with 422.

A conversation without a custom title takes its title from the first user message (first line, whitespace collapsed, at most 80 characters) without a model call. Conversations without messages are not listed in history.

Persist a user message and pending assistant message atomically. Both carry the same execution_id and immutable selection. The assistant row holds lifecycle state. Enforce one active reply per conversation and stable message ordering. Store bounded rendered figures alongside text. The internal `trace` column (never returned over HTTP) keeps the SQL and figure specification behind each chart, so follow-ups can query again. Keep intermediate results local to the execution and discard them on termination. Follow-ups use stored chart metadata and fresh authorized queries. Past charts remain snapshots.

Return HTTP 202 after acceptance. Poll by execution_id, distinct from ETL run_id. On completion refetch the conversation. Cancellation prevents further steps and late writes, with best-effort interruption of active I/O. Guard terminal transitions atomically.

## Execution distribution

PostgreSQL is the source of truth; RabbitMQ only says which execution to look at. The assistant row in `messages` is the execution record (no job table). Migration 003 adds `worker_id`, `claim_token` (fencing token, new on every claim) and `lease_expires_at`.

**Submission.** One transaction inserts the user message, the queued assistant row and an outbox event `{"execution_id": "<uuid>"}` (message id = execution id). The API answers 202 after it commits and never touches the broker. An Idempotency-Key replay writes no new event. The outbox is behind an adapter (`app/infra/outbox.py`): production uses the existing outbox and publisher, assumed to live in the same PostgreSQL database (confirmed in M5). Locally, `synthetic/outbox.sql` and `synthetic/outbox_publisher.py` stand in for them, outside the deployment migrations. The publisher publishes persistent, mandatory messages with confirmations and marks an event published only once confirmed and routed. A broker outage, a nack or a return (unroutable) leaves it pending with capped backoff. Delivery is at least once.

**State machine.** Terminal states are final.

```
queued  --claim (worker: token, lease)-->  running  --fenced write-->  completed | failed
queued  --cancel (API)-->  cancelled               running  --cancel (API)-->  cancelled
queued  --dead-lettered-->  failed                 running  --lease expired (sweep)-->  failed
```

Every worker write and lease renewal requires `status = 'running'`, the claim token and `lease_expires_at > clock_timestamp()` (the PostgreSQL clock). An expired worker never regains ownership, even before the sweep runs; a late result after cancellation or expiry changes nothing.

**Consumption.** Quorum queue `assistant.executions`, manual acknowledgements, prefetch and concurrency 4 per worker (configurable), any number of replicas. Per delivery: malformed (anything but a JSON object whose `execution_id` is a UUID string) is dead-lettered once, and a malformed dead letter is discarded; queued is claimed, run and acked after the terminal write commits; terminal, cancelled or deleted is acked without running (covers duplicates and a crash between the result and the ack); running under a live lease is acked as a duplicate, because the lease and the sweep guarantee it ends; running with an expired lease is failed and acked. Two workers can never run the same execution: the claim is one guarded UPDATE.

**Leases.** 30 s lease, renewed every 10 s; a monitor checks ownership every second. If the execution was cancelled, swept or its lease could not be renewed within the lease period, the monitor cancels the run: active SQL is cancelled on the server and the pending model request abandoned. The orchestrator also checks ownership before each model call and each query.

**Recovery.** Every worker runs a sweep (every 10 s) that fails running executions whose lease expired, with "The assistant stopped while preparing this reply. Retry to run it again." It works without new messages and concurrently on several replicas. Expired investigations are never re-run automatically; the user retries. Queued executions survive API, worker and broker restarts. Recovery resumes when at least one worker runs; GET endpoints stay read-only.

**Retries.** If the database is unavailable when a delivery arrives, the worker retries in place with capped exponential backoff for up to `retry_hold_s` (120 s), holding the message, then requeues it after a further backoff. Requeues use `basic.reject`, which counts toward `x-delivery-limit` (5); a crashed consumer counts too. RabbitMQ 4.3 no longer counts `basic.nack` requeues toward the limit (verified on 4.3.9), so nack is not used on the work queue. After the limit the message is dead-lettered with the at-least-once strategy (`x-dead-letter-strategy: at-least-once`, `x-overflow: reject-publish`) to `assistant.executions.dead`, which has no delivery limit. The worker's dead-letter consumer fails a still-queued execution ("The assistant could not start this reply.") and acks only after that commits or proves unnecessary; until the database answers it retries with backoff and holds the dead letter. A database outage longer than about `delivery_limit × retry_hold_s` therefore fails the affected queued executions; shorter ones are ridden out.

**Saving the result.** The terminal write is retried in memory on transient database errors (up to `persist_attempts`, 5, with capped backoff); the computed response is kept and no inference repeats. Each attempt is fenced, so it lands only while the claim still owns a live lease, and cancellation or expiry still win. If the monitor cannot renew the lease meanwhile, it stops the run and the sweep fails the execution. A write whose commit outcome is unknown (connection lost during commit) is resolved idempotently: when a retry is fenced out, the worker checks whether the row already holds its own terminal state under its claim token. The sweep clears the token, so its failure is never mistaken for the worker's write. Each run ends with an explicit outcome that decides the acknowledgement: SAVED (this claim's terminal state committed) and LOST (cancelled, expired or swept: the state belongs to the API or the sweep) are acked. UNSAVED (save retries exhausted) is also acked, the one documented exception to acking after the terminal commit: a redelivery could only ack again, and inference is never repeated to recover a write, so the sweep fails it. An unexpected error anywhere in the run, including before the first stage update, is saved as a failure immediately.

**Broker restarts.** Messages are persistent in durable quorum queues, so queued executions survive. Clients reconnect (aio-pika robust connections, then the worker consumes again with backoff if a consumer ends). The broker requeues the messages of running executions; once redelivered, they are running or finished and are acked without running again. Acks on the closed channel fail harmlessly. The publisher keeps events pending, with a bounded confirmation timeout, until the broker is back. Tested by restarting RabbitMQ 4.3.9 with executions running, queued in RabbitMQ and still in the outbox.

**Cancellation.** The API's guarded UPDATE is the only authority and is idempotent. A cancelled queued message is acked without processing. No Redis and no control queue.

**Compatibility requirements.**

- RabbitMQ 4.3 or later with quorum queues (tested 4.3.9). Earlier 4.x also counts nack requeues, which changes nothing here because the work queue only rejects. 3.x is not supported: the arguments above need quorum queues with at-least-once dead-lettering (3.10+) and were not tested there.
- `consumer_timeout` longer than the execution deadline plus `retry_hold_s` (the default 30 min suffices).
- Topology declared by the worker (`declare_topology`, default true) or by operations with the same arguments: direct exchange `assistant`, quorum queue `assistant.executions` bound with routing key `assistant.executions`, `x-delivery-limit`, `x-dead-letter-exchange assistant.executions.dlx`, `x-dead-letter-routing-key assistant.executions`, at-least-once dead-lettering with `x-overflow reject-publish`; direct exchange `assistant.executions.dlx` to quorum queue `assistant.executions.dead` with `x-delivery-limit -1`.
- The production outbox in the same database as the assistant schema, writable by `assistant_app` inside the submit transaction, publishing persistent messages with confirmations (M5).
- Each process has its own database credentials and pool size (`ASSISTANT_API_DATABASE_URL`, `ASSISTANT_WORKER_DATABASE_URL`, `ASSISTANT_READER_DATABASE_URL`). Both application URLs may use `assistant_app`.

## Code layout

One service, four layers, no layer per feature:

- `app/domain/`: shared types, errors and the catalog. No I/O.
- `app/application/`: the conversation rules (`conversations.py`) and the orchestrator, with the prompt, the model protocol, the SQL guard and chart binding. It calls infrastructure only through `ports.py`, so the orchestrator runs in tests with in-memory fakes. Protocols exist only for what is replaced (authorizer, model) or faked (executions, analytics); the single conversation repository has none.
- `app/infra/`: PostgreSQL (two repositories, the executor, ETL metadata), RabbitMQ, the outbox adapter, the authorizer and the model providers. Driver errors that mean "database unavailable" reach the application as `domain.errors.Unavailable`.
- `app/api/`: routes, HTTP schemas and the synthetic identity.

`app/bootstrap.py` assembles each process: `ApiContainer` (the API pool, the authorizer and the outbox adapter; no reader, broker or model) and `WorkerContainer`. Both release what they opened if startup fails. `app/dependencies.py` provides the conversation service to routes through `Depends`. Without a database, the service fails on first use, so validation (422) and identity (401) are still answered before 503.

