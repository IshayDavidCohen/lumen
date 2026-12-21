# Lumen Assistant

The feature behind Lumen's `/assistant` page: conversation history, model calls, read-only SQL limited to the selected runs, and chart binding. It is a Python package, `assistant/`, that an existing synchronous FastAPI, SQLAlchemy and Celery backend includes. It runs no service of its own. **[INTEGRATION.md](INTEGRATION.md)** lists the files that hold the feature logic and the functions the host backend supplies.

The specification lives in [`../Lumen-Assistant-M0/lumen-assistant/`](../Lumen-Assistant-M0/lumen-assistant/AGENTS.md). The HTTP contract is [`openapi.yaml`](../Lumen-Assistant-M0/lumen-assistant/openapi.yaml) and the model contract is [`LLM_PROTOCOL.md`](../Lumen-Assistant-M0/lumen-assistant/LLM_PROTOCOL.md).

## Status: M4.5 (synthetic PostgreSQL, RabbitMQ and Celery, scripted model)

Regression results, the commands to repeat them and the remaining gaps are in [REGRESSION.md](REGRESSION.md).

| Path | What it is |
|---|---|
| `assistant/` | **The feature.** The investigation loop, prompt, protocol, SQL guard, charts and the analytical interface (`application/`); storage and the model client (`infrastructure/`); the router and Celery tasks (`presentation/`); `bootstrap.configure`; `schema.sql` |
| `scoped_sql/` | **Reference analytics**: the protected SQL path. TOML catalog, `roles.sql`, generated views (`views.py`), transaction-keyed grants, a read-only reader role and the isolation check |
| `dev/` | **Local and tests only, never deployed**: the standalone API (`app.py`), Celery app and Beat schedule (`worker.py`), synthetic outbox and batch access (`wiring.py`, `outbox.sql`, `outbox_publisher.py`), scripted model (`scripted.py`), seed (`etl.sql`), catalog, database setup (`setup.py`) |
| `scripts/live/` | **Local only**: live checks against the running demonstration environment (API and headless browser), see [REGRESSION.md](REGRESSION.md) |
| `compose.yaml`, `Dockerfile` | Local stack: synthetic PostgreSQL 17, RabbitMQ, setup, API, Celery worker, Celery Beat, outbox publisher |

## Run locally

```sh
docker compose -p lumen-assistant -f assistant-service/compose.yaml up -d --build
```

Add workers with `--scale worker=2`. To shorten the lease or other limits, set `ASSISTANT_LIMITS` to JSON, for example `ASSISTANT_LIMITS='{"lease_s": 30, "model_timeout_s": 10}'`. `Limits` refuses a lease that is too short.

Then start Lumen with `VITE_ASSISTANT_MOCK=false VITE_ASSISTANT_BASE_URL=http://localhost:8100`. Batches can stay mocked with `VITE_MOCK=true`. The caller is `synthetic-user-1` unless the `X-Lumen-Dev-User` header names `synthetic-user-2`. Synthetic user 1 can read batch-0419, batch-0420 and batch-0422; user 2 can read batch-0421.

## Run the tests

Dependencies are locked in `uv.lock` and installed only inside the image. The database tests need a superuser on a **disposable** PostgreSQL: they drop and recreate the `assistant_*` and `synthetic_outbox_publisher` roles and an `assistant_test` database. Do not point them at the compose database or anything shared. The Celery tests also need a disposable RabbitMQ, which they purge. With either test URL set, the run refuses to start unless `ASSISTANT_TEST_DISPOSABLE=yes` confirms the servers are disposable. Without `ASSISTANT_TEST_ADMIN_URL`, database tests skip; without `ASSISTANT_TEST_AMQP_URL` as well, the Celery tests skip.

```sh
docker build --target dev -t lumen-assistant-service:dev assistant-service
docker network create assistant-test
docker run -d --name assistant-test-db --network assistant-test -e POSTGRES_PASSWORD=postgres postgres:17-alpine
docker run -d --name assistant-test-mq --network assistant-test \
  -e RABBITMQ_DEFAULT_USER=test -e RABBITMQ_DEFAULT_PASS=test rabbitmq:4.3.9-alpine
docker run --rm --network assistant-test -v "$PWD":/repo:ro \
  -e ASSISTANT_TEST_ADMIN_URL=postgresql://postgres:postgres@assistant-test-db/postgres \
  -e ASSISTANT_TEST_AMQP_URL=amqp://test:test@assistant-test-mq// \
  -e ASSISTANT_TEST_DISPOSABLE=yes \
  lumen-assistant-service:dev pytest
```

Run from the Lumen repository root: the contract test reads `openapi.yaml` and `services/fixtures/assistant/`.

| Test file | Layer |
|---|---|
| `test_investigate.py` | **The loop alone**, with an in-memory model and analytics (`fakes.py`): Normal, Graph, a follow-up, multi-step Analyze, malformed output, exhausted budgets, checkpoints, the deadline; the core imports no infrastructure |
| `test_isolation_db.py` | **Database-enforced** isolation, run as `assistant_reader` with no application code in the path |
| `test_sql_guard.py` | **Application-enforced** SQL restrictions, no database |
| `test_scoped_sql_db.py` | The reference analytics: context without physical names, selected batches only, failed cleanup on a reused connection, concurrent users, limits, timeouts, the isolation check |
| `test_execution_db.py` | Storage and execution without HTTP or broker: outbox atomicity, idempotency, duplicate and concurrent claims, cancellation and lease expiry against late writes, recovery, save retries, revoked access, history filtering |
| `test_api_db.py` | End to end over HTTP with in-process delivery: the demonstration, contract behaviour, cancellation, authorization, revocation, empty and truncated results, model failures, 503, a one-connection pool |
| `test_celery_stack.py` | Real processes: outbox publisher, RabbitMQ, Celery prefork workers and Beat. A worker killed before the claim (redelivered, runs) and after it (never re-run, recovery fails it), and a duplicate message |
| `test_contract.py`, `test_protocol.py`, `test_charts.py`, `test_prompt_model.py` | Contract (and routes over a fake service), protocol, chart binding, prompt, HTTP model client |

## Offline deployment

- Python packages: build with `--build-arg PIP_INDEX_URL=… --build-arg UV_INDEX_URL=…` pointing at the internal PyPI mirror. `uv sync --frozen` installs exactly the hashes in `uv.lock`. Every dependency ships a prebuilt wheel. For pip-only environments, `uv export --frozen --no-dev > requirements.txt` gives a hashed requirements file.
- Images (local work only): `python:3.12-slim-bookworm`, `postgres:17-alpine` and `rabbitmq:4.3.9-alpine`, mirrored internally.
- Updating dependencies: edit `pyproject.toml`, then run `uv lock` and commit the lockfile.

## Contract rules

- Change `openapi.yaml`, `services/fixtures/assistant/`, `assistant/presentation/schemas.py` (with `assistant/domain.py` for reply content) and `services/assistant.ts` together. The contract test fails if the first three disagree.
- Optional fields (`stage`, `error`, `options`, `Create.title`) are omitted when unset. An explicit `null` is rejected.
- A message needs at least one non-whitespace character (`pattern: \S`).
- `submitMessage` requires an `Idempotency-Key` header (UUID), the convention batch notes already use. The same key and body returns the original execution. The same key with a different body is a 422.
- Errors are `{"code": "SERVER_ERROR", "message": "<readable>"}`. Clients branch on the HTTP status.
