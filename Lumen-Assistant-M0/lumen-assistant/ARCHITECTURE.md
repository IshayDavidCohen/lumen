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

Direct reads remove the callback to POST /query and its serialization overhead. They couple the service to ETL schemas and share database capacity with ingestion. Keep schema-specific SQL in one data access module. No changes to existing query endpoints.

## Context resolution

1. Resolve the caller from the trusted gateway. Check conversation ownership and authorize every batch. Never accept a user identity supplied by the model.
2. Resolve batch_id to run_id through batches. Use analysis_metadata by batch_id to discover analyses. Verify availability before reading. Resolve names through approved mappings to actual relations and columns.
3. Preserve the mapping of batch, run and analysis. If only one batch has analysis_a, a comparison cannot assume both do. Distinguish pending, missing and empty. Fail clearly on ambiguous mappings.
4. Supply only relevant schemas, units and grouping keys. Apply scope to every query independently. Shared analysis tables contain many runs. Never rely on the model remembering a WHERE clause.

## Database isolation

Use separate pools and credentials for assistant persistence and analytical reads. The model can only request work through the analytical executor. Keep metadata lookup controlled by application code. Require database-enforced access restricted to authorized selected runs, for example via approved scoped views with no direct base-table access, or validated row policies with a non-owner role. The scope must be immutable to submitted SQL. If isolation is unavailable, disable generated SQL outside the synthetic environment.

Accept one parsed read-only query over approved relations and functions. Reject writes including modifying CTEs, session changes and unapproved references. Enforce time, row, byte and concurrency limits before materializing unbounded results. Release the connection before each model call. Review representative run_id query plans before adding indexes. Verify permission changes on history reads and exclude inaccessible outputs from future prompts.

## Persistence and execution

Proposed minimal implementation uses two assistant-owned tables.

| Table | Fields |
|---|---|
| conversations | id, owner_id, title, created_at, updated_at |
| messages | id, conversation_id, sequence, role, mode, batch_ids, content JSONB, execution_id, status, stage, error, created_at, updated_at |

Persist a user message and pending assistant message atomically. Both carry the same execution_id and immutable selection. The assistant row holds lifecycle state. Enforce one active reply per conversation and stable message ordering. Store bounded rendered figures alongside text. Keep intermediate results local to the execution and discard them on termination. Follow-ups use stored chart metadata and fresh authorized queries. Past charts remain snapshots.

Return HTTP 202 after acceptance. Poll by execution_id, distinct from ETL run_id. On completion refetch the conversation. Cancellation prevents further steps and late writes, with best-effort interruption of active I/O. Guard terminal transitions atomically.

For a single-process demo, use a bounded local worker and mark orphaned active replies failed on restart. Before scaling to multiple replicas, establish durable job ownership and recovery using existing infrastructure. Do not introduce a broker solely for the demo.
