# Lumen Assistant service

The service behind Lumen's `/assistant` page: conversation history, model calls, read-only SQL limited to the selected runs, and chart binding. It deploys on its own and is not part of the Vite build. One image runs two processes: **assistant-api** (HTTP, storage, outbox) and **assistant-worker** (RabbitMQ consumer, orchestration, SQL, charts).

The specification lives in [`../Lumen-Assistant-M0/lumen-assistant/`](../Lumen-Assistant-M0/lumen-assistant/AGENTS.md). The HTTP contract is [`openapi.yaml`](../Lumen-Assistant-M0/lumen-assistant/openapi.yaml), the model contract is [`LLM_PROTOCOL.md`](../Lumen-Assistant-M0/lumen-assistant/LLM_PROTOCOL.md), and the isolation and distribution design is in [`ARCHITECTURE.md`](../Lumen-Assistant-M0/lumen-assistant/ARCHITECTURE.md#database-isolation).

## Status: M4 (synthetic PostgreSQL, RabbitMQ, scripted model)

M4 regression results, the commands to repeat them and the remaining gaps are in [REGRESSION.md](REGRESSION.md).

| Path | What it is |
|---|---|
| `app/main.py`, `app/api/` | **assistant-api** (`python -m app.api`): the eight routes (`routes.py`), HTTP schemas, synthetic identity. Without `ASSISTANT_API_DATABASE_URL` they validate input, then answer `503` |
| `app/worker/` | **assistant-worker** (`python -m app.worker`, entry point in `__main__.py`): consumes `assistant.executions`, claims with a lease, cancellation monitor, expiry sweep, dead letters, acknowledgement by outcome |
| `app/bootstrap.py`, `app/dependencies.py` | Composition: `ApiContainer` and `WorkerContainer` build and release each process; routes get the conversation service through `Depends` |
| `app/domain/` | Shared types (`models.py`), errors, and the catalog of approved relations: the single source of truth for views, guard and prompt |
| `app/application/conversations.py` | Conversation rules: ownership, batch authorization, titles, visibility after revoked access |
| `app/application/orchestrator.py` | The bounded loop: budgets, reserved summary call, format repairs, repeat detection, coverage disclosure |
| `app/application/ports.py` | The protocols the application calls in `infra/`: executions, analytics, model, authorizer |
| `app/application/prompt.py`, `prompts/system.md` | Prompt assembly: instructions apart from data |
| `app/application/protocol.py`, `sql_guard.py`, `charts.py` | Model actions (v2.1), application-enforced SQL restrictions (pglast), `$column` and `group` binding with chart limits |
| `app/infra/conversation_repository.py` | Conversation storage: idempotency, one active reply, outbox write in the submit transaction |
| `app/infra/execution_repository.py` | Fenced execution state transitions, lease expiry, dead-letter failure, history |
| `app/infra/executor.py`, `etl_access.py` | Scoped execution (transaction-ID grants, limits, cancellation, startup isolation check) and the only module that knows `batches` and `analysis_metadata` |
| `app/infra/broker.py`, `outbox.py` | The only module that imports aio-pika; the outbox adapter, replaced by the existing production outbox in M5 |
| `app/infra/authz.py`, `model.py`, `scripted.py` | Which batches a user may read (replaceable), the OpenAI-compatible provider (unverified against the on-prem model), the deterministic scripted model |
| `app/migrate.py` | Applies `deploy/migrations` and generates the scope views from the catalog |
| `deploy/` | **Deployment SQL**: `roles.sql` (run once by a DBA), `migrations/` |
| `synthetic/` | **Local and tests only**: fake ETL tables and ownership (`etl.sql`), the synthetic catalog, the outbox stand-in (`outbox.sql`, `outbox_publisher.py`), compose init |
| `scripts/live/` | **Local only**: live checks against the running demonstration environment (API and headless browser), see [REGRESSION.md](REGRESSION.md) |
| `compose.yaml` | Local stack: synthetic PostgreSQL 17, RabbitMQ 4.3.9, migrations, assistant-api, assistant-worker, outbox publisher |

## Run locally

```sh
docker compose -f assistant-service/compose.yaml up --build
```

Add workers with `--scale assistant-worker=2`. RabbitMQ's management UI is not included; `docker compose exec rabbitmq rabbitmqctl list_queues name messages messages_unacknowledged` shows the queues.

Then start Lumen with `VITE_ASSISTANT_MOCK=false VITE_ASSISTANT_BASE_URL=http://localhost:8100`. Batches can stay mocked with `VITE_MOCK=true`. The caller is `synthetic-user-1` unless the `X-Lumen-Dev-User` header names `synthetic-user-2`. The synthetic user 1 can read batch-0419, batch-0420 and batch-0422, and user 2 can read batch-0421.

## Run the tests

Dependencies are locked in `uv.lock` and installed only inside the image. The database tests need a superuser on a **disposable** PostgreSQL. They drop and recreate the `assistant_*` and `synthetic_outbox_publisher` roles and an `assistant_test` database, so do not point them at the compose database or anything shared. With either test URL set, the run refuses to start unless `ASSISTANT_TEST_DISPOSABLE=yes` confirms the servers are disposable. The end-to-end tests also need a disposable RabbitMQ 4.3 (each test declares and deletes its own queues). Without `ASSISTANT_TEST_ADMIN_URL`, database tests skip; without `ASSISTANT_TEST_AMQP_URL` too, end-to-end tests skip.

```sh
docker build --target dev -t lumen-assistant-service:dev assistant-service
docker network create assistant-test
docker run -d --name assistant-test-db --network assistant-test -e POSTGRES_PASSWORD=postgres postgres:17-alpine
docker run -d --name assistant-test-mq --network assistant-test rabbitmq:4.3.9-alpine
docker run --rm --network assistant-test -v "$PWD":/repo:ro \
  -e ASSISTANT_TEST_ADMIN_URL=postgresql://postgres:postgres@assistant-test-db/postgres \
  -e ASSISTANT_TEST_AMQP_URL=amqp://guest:guest@assistant-test-mq/ \
  -e ASSISTANT_TEST_DISPOSABLE=yes \
  lumen-assistant-service:dev pytest
```

`test_broker_restart.py` restarts the RabbitMQ container for real and is opt-in: add `--hostname assistant-test-mq` to the broker's `docker run` (RabbitMQ keeps its data per node name), then pass `-v /var/run/docker.sock:/var/run/docker.sock --group-add "$(stat -c %g /var/run/docker.sock)" -e ASSISTANT_TEST_BROKER_CONTAINER=assistant-test-mq` to the test run. Mounting the Docker socket gives the test container control of Docker, so use it only on a development machine.

Run from the Lumen repository root: the contract test reads `openapi.yaml` and `services/fixtures/assistant/`.

| Test file | Layer |
|---|---|
| `test_isolation_db.py` | **Database-enforced** isolation, run as `assistant_reader` with no application code in the path |
| `test_sql_guard.py` | **Application-enforced** SQL restrictions, no database |
| `test_executor_db.py` | Both layers through the executor: failed cleanup on a reused connection, concurrent users, cancellation, limits, startup check |
| `test_api_db.py` | End to end over HTTP through the outbox, RabbitMQ and a worker: the demonstration, idempotency, cancellation, authorization, revocation, history provenance, empty results, one-connection pools, model failures |
| `test_distributed.py` | Distribution: API restart, bounded retries when saving the result (real outage, ambiguous commit, cancellation, expiry), worker crashes before completion and before the ack, duplicate deliveries, broker down at submission, outbox recovery, unroutable events, concurrent claims, lease expiry and fencing, cancellation while queued and during inference, several workers, database outages |
| `test_broker_restart.py` | A real RabbitMQ restart with executions running, queued in RabbitMQ and still in the outbox (opt-in) |
| `test_orchestrator.py` | The orchestrator alone, with in-memory fakes for its ports: no FastAPI, PostgreSQL or RabbitMQ |
| `test_contract.py`, `test_protocol.py`, `test_charts.py`, `test_prompt_model.py` | Contract (and routes over a fake service), protocol and execution messages, chart binding, prompt, HTTP provider |

## Deploy

1. A DBA runs `deploy/roles.sql` (three roles, two schemas) and grants read access: `etl.batches` and `etl.analysis_metadata` to `assistant_app`, and the approved source tables to `assistant_owner`. `python -m app.migrate --print-source-grants` prints the latter for your catalog. `assistant_app` also needs to append to the existing outbox table (M5).
2. Write the catalog for the real tables (see `synthetic/catalog.toml`) and set `ASSISTANT_CATALOG_PATH`. Adapt the two queries in `app/infra/etl_access.py` to the real metadata tables.
3. Run `python -m app.migrate` with `ASSISTANT_OWNER_DATABASE_URL` (runtime image, at deploy time).
4. RabbitMQ 4.3 or later with quorum queues. Either let the worker declare the topology (default), or have operations declare it and set `ASSISTANT_DECLARE_TOPOLOGY=false`; the required arguments are in `app/infra/broker.py` and ARCHITECTURE.md. RabbitMQ's `consumer_timeout` (30 min by default) must exceed `ASSISTANT_EXECUTION_DEADLINE_S` plus `ASSISTANT_RETRY_HOLD_S`.
5. Run **assistant-api** (`python -m app.api`, the image default) with `ASSISTANT_API_DATABASE_URL`. It needs no reader, broker or model credentials.
6. Run **assistant-worker** (`python -m app.worker`) with `ASSISTANT_WORKER_DATABASE_URL`, `ASSISTANT_READER_DATABASE_URL` and `ASSISTANT_RABBITMQ_URL`. The reader must connect to the primary. At startup the worker verifies isolation and refuses generated SQL if it is not enforced. The log says why. Run as many replicas as needed; each takes `ASSISTANT_MAX_CONCURRENT_EXECUTIONS` (default 4) at a time.
7. Choose the model (worker): `ASSISTANT_MODEL_PROVIDER=openai` with `ASSISTANT_MODEL_URL`, `ASSISTANT_MODEL_NAME` and optionally `ASSISTANT_MODEL_API_KEY` and `ASSISTANT_MODEL_JSON_MODE`. Replace `app/infra/authz.py`'s authorizer for production identity.
8. Point the existing outbox publisher at the assistant's events, and replace `SyntheticOutbox` in `app/infra/outbox.py` with the production adapter (M5).

Lease and retry settings (worker): `ASSISTANT_LEASE_S` (30), `ASSISTANT_LEASE_RENEW_S` (10), `ASSISTANT_CANCEL_POLL_S` (1), `ASSISTANT_SWEEP_INTERVAL_S` (10), `ASSISTANT_DELIVERY_LIMIT` (5), `ASSISTANT_RETRY_HOLD_S` (120), `ASSISTANT_RETRY_BACKOFF_INITIAL_S` (0.5), `ASSISTANT_RETRY_BACKOFF_MAX_S` (30), `ASSISTANT_PERSIST_ATTEMPTS` (5). Pools: `ASSISTANT_API_POOL_MAX`, `ASSISTANT_WORKER_POOL_MAX` (5 each); the reader pool is `ASSISTANT_MAX_CONCURRENT_EXECUTIONS`.

## Offline deployment

- Python packages: build with `--build-arg PIP_INDEX_URL=… --build-arg UV_INDEX_URL=…` pointing at the internal PyPI mirror. `uv sync --frozen` installs exactly the hashes in `uv.lock`. Every dependency ships a prebuilt wheel. For pip-only environments, `uv export --frozen --no-dev > requirements.txt` gives a hashed requirements file.
- Images: `python:3.12-slim-bookworm` and, for local work, `postgres:17-alpine` and `rabbitmq:4.3.9-alpine`, mirrored internally.
- Updating dependencies: edit `pyproject.toml`, then run `uv lock` and commit the lockfile.

## Contract rules

- Change `openapi.yaml`, `services/fixtures/assistant/`, `app/api/schemas.py` (with `app/domain/models.py` for reply content) and `services/assistant.ts` together. The contract test fails if the first three disagree.
- Optional fields (`stage`, `error`, `options`, `Create.title`) are omitted when unset. An explicit `null` is rejected.
- A message needs at least one non-whitespace character (`pattern: \S`).
- `submitMessage` requires an `Idempotency-Key` header (UUID), the convention batch notes already use. The same key and body returns the original execution. The same key with a different body is a 422.
- Errors are `{"code": "SERVER_ERROR", "message": "<readable>"}`. Clients branch on the HTTP status.
