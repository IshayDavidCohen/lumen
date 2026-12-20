# Architecture decisions

## Boundaries

```mermaid
flowchart TD
    UI[React] -->|HTTP and polling| API[ingestion-api]
    API -->|Forward assistant requests| AS[assistant-service]
    AS -->|Prompt and text response| LLM[On-prem model]
    AS -->|Read scoped data| ETL[(ETL tables)]
    AS -->|Read and write| Chat[(assistant schema)]
    Pipeline[Existing ETL] --> ETL
```

Both database boxes belong to the existing PostgreSQL instance. One new FastAPI service handles modes, model calls, execution state and chart binding. Production uses ingestion-api as the authenticated gateway. Forward the same assistant paths and trusted user identity. Local development can route those paths directly to the service with synthetic identity. Existing batch discovery stays in Lumen.

The service lives in `assistant-service/`, deployable on its own and outside the Vite build. The frontend reaches it at `VITE_ASSISTANT_BASE_URL` (default `VITE_BASE_URL`) and mocks it with `VITE_ASSISTANT_MOCK` (default `VITE_MOCK`). Locally, Batches can stay mocked while the assistant runs live.

Direct reads remove the callback to POST /query and its serialization overhead. They couple the service to ETL schemas and share database capacity with ingestion. Keep schema-specific SQL in one data access module. No changes to existing query endpoints.

## Context resolution

1. Resolve the caller from the trusted gateway. Check conversation ownership and authorize every batch. Never accept a user identity supplied by the model. Local development uses two synthetic identities, the second for authorization and isolation tests. No production authentication system is introduced here. The gateway mechanism is confirmed in M5. Batch access is one replaceable question, "which of these batches can this user read?" (`app/authz.py`). Locally it reads a synthetic access table. Production replaces only that class.
2. Resolve batch_id to run_id through batches. Use analysis_metadata by batch_id to discover analyses. It is the existing on-prem table recording which analyses ran for each batch. The pipeline definition separately describes table mappings and filtering strategy (`run_id` or `batch_id`). Keep all of this schema-specific behavior in `etl_access.py`. Verify availability before reading. Resolve names through approved mappings to actual relations and columns. The approved relations are declared once, in a catalog file: source table, filter column and whether it holds the run_id or the batch_id, exposed columns with units and descriptions, and grouping keys. The scope views, the SQL guard and the prompt all derive from it, and column types come from the database.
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

For a single-process demo, use a bounded local worker and mark orphaned active replies failed on restart. Before scaling to multiple replicas, establish durable job ownership and recovery using existing infrastructure. Do not introduce a broker solely for the demo.
