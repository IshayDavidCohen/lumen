# Integrating the Assistant into an existing backend

The Assistant is a Python package, `assistant/`, for a host backend that already has FastAPI, a synchronous SQLAlchemy `Session`, Celery workers with Celery Beat, and a transactional outbox. It adds no service of its own. The host supplies six functions or objects and calls `bootstrap.configure` once per process. The HTTP contract (`openapi.yaml`), the frontend and the model protocol (`LLM_PROTOCOL.md`) are unchanged.

## Where the feature logic is

| File | What it contains |
|---|---|
| `assistant/application/investigate.py` | **The investigation loop**: prompt, model call, parse, policy, action, observation; budgets, format repairs, repeat detection, the reserved summary call, coverage disclosure, the deadline. Imports no database, broker or HTTP client |
| `assistant/application/prompt.py`, `system.md` | Prompt construction: instructions kept apart from data |
| `assistant/application/protocol.py` | The model protocol (v2.1): `execute_sql`, `query_and_plot`, `final_answer` |
| `assistant/application/sql_guard.py` | Application-enforced SQL restrictions (pglast): one read-only `SELECT`, approved relations only, an allowlist of functions |
| `assistant/application/charts.py` | Chart binding: `$column` and `group` references to Plotly figures, with point and size limits |
| `assistant/application/analytics.py` | **The analytical interface** (`load_context`, `run`) and the safety contract every implementation must meet |
| `assistant/application/conversations.py` | Conversation rules: ownership first (404), batch authorization (403), titles, hiding turns after access is revoked |
| `assistant/application/process_execution.py` | The task body: claim, re-check access, load the scope and readable history, investigate with lease-renewing checkpoints, fenced save with retries |
| `assistant/domain.py` | Types, `Limits` (budgets, timeouts, lease; validates that the lease outlasts the longest step plus the save retries), errors |
| `assistant/infrastructure/repository.py` | Plain SQL on a SQLAlchemy `Session`: conversations, idempotent submission with the outbox call, fenced worker writes, `expire_stale` recovery |
| `assistant/infrastructure/llm.py` | OpenAI-compatible chat completions on a synchronous `httpx.Client` |
| `assistant/presentation/routes.py`, `schemas.py` | The eight operations as a FastAPI `APIRouter`, with synchronous handlers |
| `assistant/presentation/tasks.py` | Two Celery tasks: `assistant.process_execution` and `assistant.expire_stale` |
| `assistant/bootstrap.py` | `configure(...)`: builds the container that routes and tasks use |
| `assistant/schema.sql` | Reference DDL for the two Assistant tables, for the host's migration tool |

SQLAlchemy is imported only in `infrastructure/repository.py`, Celery only in `presentation/tasks.py`, FastAPI only in `presentation/`, and httpx only in `infrastructure/llm.py`. `tests/test_investigate.py` checks that the loop and both use cases import none of them.

Everything outside `assistant/` is either the reference analytics or local tooling:

- `scoped_sql/`: the protected SQL path as a reference `Analytics`. It has the TOML catalog, `roles.sql`, generated views, transaction-keyed grants and the read-only reader role. Use it as it is, or as the specification for your own backend's implementation.
- `dev/`: **synthetic, never deployed**. It holds the standalone API, the Celery app, the outbox stand-in and publisher, the scripted model, the seed data and the local setup.
- `tests/`, `scripts/live/`, `compose.yaml`, `Dockerfile`: local development and regression only.

## What the host supplies

```python
from assistant import bootstrap
from assistant.domain import Limits
from assistant.infrastructure.llm import OpenAICompatibleClient

bootstrap.configure(
    session_factory=SessionLocal,
    enqueue=enqueue_execution,
    readable_batches=readable_batches,
    existing_batches=existing_batches,
    analytics=analytics,
    complete=OpenAICompatibleClient(MODEL_URL, MODEL_NAME, API_KEY).complete,
    limits=Limits(),
)
```

| Argument | Signature | Contract |
|---|---|---|
| `session_factory` | `() -> sqlalchemy.orm.Session` | Your `sessionmaker`, on a role with `SELECT, INSERT, UPDATE, DELETE` on `assistant.conversations` and `assistant.messages`. Each repository call opens and closes its own session and transaction. No session is held during inference. |
| `enqueue` | `(session, execution_id: str) -> None` | Add one event to your transactional outbox **using the session it is given**. It runs inside the submit transaction, so the event exists if and only if the turn does. Your publisher must deliver it as the Celery task `assistant.process_execution` with `args=[execution_id]`. A good `task_id` is the execution ID. `dev/wiring.py` shows a synthetic version. |
| `readable_batches` | `(user_id: str, batch_ids: Iterable[str]) -> set[str]` | Which of these batches the user may read now. It is called on every submission, every history read and at the start of every execution, so revoked access takes effect at once. It is not called under a row lock. |
| `existing_batches` | `(batch_ids: list[str]) -> set[str]` | Which batch IDs exist at all. It distinguishes 404 "Unknown batch" from 403 for the denied IDs. |
| `analytics` | an object with `load_context(batch_ids) -> Scope` and `run(query, scope, timeout_s) -> Rows` | See [The analytical implementation](#the-analytical-implementation). |
| `complete` | `(messages: list[dict], timeout_s: float) -> str` | One model response, raising `ProviderError` with a message safe to show the user. `OpenAICompatibleClient.complete` fits vLLM, TGI and similar servers. Any function with this signature works. |
| `limits` | `Limits(...)` | Budgets and timeouts. Construction fails if `lease_s` does not exceed the longest step plus every save retry. |

Then four lines of wiring:

```python
# HTTP (the API process, at startup, after configure)
from assistant.presentation import routes
app.include_router(routes.router)
app.dependency_overrides[routes.current_user] = your_current_user   # a dependency returning the user ID (str)

# Celery: include the tasks and schedule recovery
import assistant.presentation.tasks  # noqa: F401  (in the module your Celery app loads)
celery_app.conf.beat_schedule["assistant-expire-stale"] = {"task": "assistant.expire_stale", "schedule": 30.0,
                                                          "options": {"expires": 30.0}}
# and call bootstrap.configure(...) in each worker process (for example on worker_process_init)
```

Domain errors are raised as `HTTPException` (404, 403, 409, 422, and 503 while the database is unavailable), so your existing exception handler formats them. Lumen's frontend expects `{"code": "SERVER_ERROR", "message": "..."}`; see `dev/app.py`. The placeholder `routes.current_user` answers 401 until you override it.

Celery settings the design relies on:

- The task sets `acks_late=True` and `reject_on_worker_lost=True`. A crash **before the claim** is redelivered and runs. A crash **after the claim** is redelivered and skipped, because the claim refuses a running execution. Recovery then fails it once its lease expires, so inference is never repeated.
- With early acknowledgement instead, a crash before the claim would lose the message. Recovery would then fail the queued execution after `Limits.queued_timeout_s` (default 600 s), and the user would retry. The task does not rely on that path, but recovery covers it.
- `worker_prefetch_multiplier=1` is recommended, so a long execution does not hold other messages.
- RabbitMQ's `consumer_timeout` (30 min by default) must exceed `execution_deadline_s` plus the save window (`Limits.persist_window_s`).

## The analytical implementation

`assistant/application/analytics.py` states the contract. In short:

- **`load_context(batch_ids) -> Scope`** returns the selected batches in order and the relations the model may query. For each batch it gives every approved analysis's availability (`available`, `empty`, `pending`, `failed`, `missing`). Each relation has a name, a description, columns (`batch_id` first, then the SQL type, unit and description) and grouping keys. It never exposes physical table names, run IDs or data the user may not read. It raises `ScopeError` if metadata is ambiguous.
- **`run(query, scope, timeout_s) -> Rows`** executes `query.text`, which the SQL guard has already accepted. The **database** must restrict it to the rows of `scope.queryable(relation)` for each relation, read-only and with nothing else visible. It stops after `timeout_s` and at its row and byte limits, and marks the result `truncated`. It names column types as PostgreSQL does. It raises `SqlFailed` with a message safe to show the model.

**Never execute `query.text` on an unrestricted session.** The guard is defence in depth, not the boundary.

To keep the reference, construct `scoped_sql.analytics.ScopedSqlAnalytics(app_engine, reader_engine, Catalog.load(path))` and deploy it:

1. A DBA runs `scoped_sql/roles.sql`, which creates the `assistant_owner`, `assistant_app` and `assistant_reader` roles and the `assistant_scope` schema. The DBA also grants the ETL read access listed at the end of that file. `python -m scoped_sql.views --print-source-grants` prints the grants the views need.
2. Write the catalog for the real tables (see `dev/catalog.toml`). Run `python -m scoped_sql.views` as `assistant_owner` at deploy time; it creates the grants table and the views.
3. Adapt the two ETL metadata queries marked in `scoped_sql/analytics.py`: `etl.batches` (batch → run) and `etl.analysis_metadata` (status and row count per analysis).
4. Point `reader_engine` at the **primary**, as `assistant_reader`. Before the first query, `verify_isolation()` checks the database. Generated SQL stays disabled, and the log says why, until it passes.

## Execution lifecycle (for operations)

`queued` → (claim: new claim token, lease) → `running` → `completed` | `failed` | `cancelled`.

- Every worker write is fenced. It needs the claim token, status `running` and an unexpired lease by the PostgreSQL clock. Cancellation and expiry therefore always win over a late write.
- The lease is renewed at checkpoints before every model call and every query. There is no heartbeat thread. Stop takes effect at the next checkpoint: a model call or query in flight runs to its own timeout, and its result is discarded. The UI shows "cancelled" immediately.
- `assistant.expire_stale`, scheduled by Beat and executed by any worker, fails running executions whose lease expired. With the defaults, a dead worker's reply fails within about 120 s plus the Beat interval. It also fails queued executions no worker started within `queued_timeout_s`.

## Verify on site before enabling

- **Scope enforcement on the real data.** Run `tests/test_isolation_db.py` and `tests/test_scoped_sql_db.py`, or their equivalents for your implementation, against a copy of the real schema. Keep generated SQL disabled against real data until they pass.
- **ETL metadata mapping.** Check that the two queries in `scoped_sql/analytics.py` match the real batch → run mapping and the completion flags.
- **Outbox to Celery.** Check that your publisher delivers `assistant.process_execution(execution_id)` at least once. Duplicates are harmless.
- **Identity.** Check that `current_user`, `readable_batches` and `existing_batches` agree with the platform's batch permissions.
- **Model.** `OpenAICompatibleClient` has only been tested against a mock transport. Measure JSON validity, SQL accuracy and latency, then tune `system.md` and `Limits`, keeping `lease_s` valid.
- **Broker timeouts.** Check that RabbitMQ's `consumer_timeout` exceeds the execution deadline plus the save window, and that Beat runs exactly one scheduler.
