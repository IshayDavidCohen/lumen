# Lumen Assistant service

FastAPI service behind Lumen's `/assistant` page: conversation history, model calls, read-only SQL limited to the selected runs, and chart binding. It deploys on its own and is not part of the Vite build.

The specification lives in [`../Lumen-Assistant-M0/lumen-assistant/`](../Lumen-Assistant-M0/lumen-assistant/AGENTS.md). The HTTP contract is [`openapi.yaml`](../Lumen-Assistant-M0/lumen-assistant/openapi.yaml), the model contract is [`LLM_PROTOCOL.md`](../Lumen-Assistant-M0/lumen-assistant/LLM_PROTOCOL.md), and the isolation design is in [`ARCHITECTURE.md`](../Lumen-Assistant-M0/lumen-assistant/ARCHITECTURE.md#database-isolation).

## Status: M2 (synthetic PostgreSQL, scripted model)

| Path | What it is |
|---|---|
| `app/main.py` | The eight routes. Without database settings they validate input, then answer `503` |
| `app/store.py` | Conversations and messages, idempotency, one active reply, guarded state transitions, revoked-access filtering |
| `app/worker.py` | Bounded in-process worker, cancellation, restart recovery (single replica) |
| `app/orchestrator.py` | The bounded loop: budgets, reserved summary call, format repairs, repeat detection, coverage disclosure |
| `app/prompt.py`, `app/prompts/system.md` | Prompt assembly: instructions apart from data |
| `app/model.py` | Provider interface and the OpenAI-compatible HTTP provider (unverified against the on-prem model) |
| `app/scripted.py` | Deterministic stand-in for the model: the demonstration plus fault injection for tests |
| `app/catalog.py` | Approved relations: the single source of truth for views, guard and prompt |
| `app/etl_access.py` | The only module that knows `batches` and `analysis_metadata` |
| `app/authz.py` | Which batches a user may read. Replaceable; only the synthetic authorizer exists |
| `app/sql_guard.py` | Application-enforced SQL restrictions (pglast) |
| `app/executor.py` | Scoped execution: transaction-ID grants, limits, cancellation, startup isolation check |
| `app/charts.py` | `$column` and `group` binding, Plotly subset, chart limits |
| `app/migrate.py` | Applies `deploy/migrations` and generates the scope views from the catalog |
| `deploy/` | **Deployment SQL**: `roles.sql` (run once by a DBA), `migrations/` |
| `synthetic/` | **Local and tests only**: fake ETL tables and ownership (`etl.sql`), the synthetic catalog, compose init |
| `compose.yaml` | Local stack: synthetic PostgreSQL 17, migrations, the service |

## Run locally

```sh
docker compose -f assistant-service/compose.yaml up --build
```

Then start Lumen with `VITE_ASSISTANT_MOCK=false VITE_ASSISTANT_BASE_URL=http://localhost:8100`. Batches can stay mocked with `VITE_MOCK=true`. The caller is `synthetic-user-1` unless the `X-Lumen-Dev-User` header names `synthetic-user-2`. The synthetic user 1 can read batch-0419, batch-0420 and batch-0422, and user 2 can read batch-0421.

## Run the tests

Dependencies are locked in `uv.lock` and installed only inside the image. The database tests need a superuser on a **disposable** PostgreSQL. They drop and recreate the `assistant_*` roles and an `assistant_test` database, so do not point them at the compose database or anything shared. Without `ASSISTANT_TEST_ADMIN_URL`, they skip.

```sh
docker build --target dev -t lumen-assistant-service:dev assistant-service
docker network create assistant-test
docker run -d --name assistant-test-db --network assistant-test -e POSTGRES_PASSWORD=postgres postgres:17-alpine
docker run --rm --network assistant-test -v "$PWD":/repo:ro \
  -e ASSISTANT_TEST_ADMIN_URL=postgresql://postgres:postgres@assistant-test-db/postgres \
  lumen-assistant-service:dev pytest
```

Run from the Lumen repository root: the contract test reads `openapi.yaml` and `services/fixtures/assistant/`.

| Test file | Layer |
|---|---|
| `test_isolation_db.py` | **Database-enforced** isolation, run as `assistant_reader` with no application code in the path |
| `test_sql_guard.py` | **Application-enforced** SQL restrictions, no database |
| `test_executor_db.py` | Both layers through the executor: failed cleanup on a reused connection, concurrent users, cancellation, limits, startup check |
| `test_api_db.py` | End to end over HTTP: the demonstration, idempotency, cancellation, restart, authorization, revocation, model failures |
| `test_contract.py`, `test_protocol.py`, `test_charts.py`, `test_prompt_model.py` | Contract, protocol, chart binding, prompt, HTTP provider |

## Deploy

1. A DBA runs `deploy/roles.sql` (three roles, two schemas) and grants read access: `etl.batches` and `etl.analysis_metadata` to `assistant_app`, and the approved source tables to `assistant_owner`. `python -m app.migrate --print-source-grants` prints the latter for your catalog.
2. Write the catalog for the real tables (see `synthetic/catalog.toml`) and set `ASSISTANT_CATALOG_PATH`. Adapt the two queries in `app/etl_access.py` to the real metadata tables.
3. Run `python -m app.migrate` with `ASSISTANT_OWNER_DATABASE_URL` (runtime image, at deploy time).
4. Run the service with `ASSISTANT_APP_DATABASE_URL` and `ASSISTANT_READER_DATABASE_URL`. The reader must connect to the primary. At startup the service verifies isolation and refuses generated SQL if it is not enforced. The log says why.
5. Choose the model: `ASSISTANT_MODEL_PROVIDER=openai` with `ASSISTANT_MODEL_URL`, `ASSISTANT_MODEL_NAME` and optionally `ASSISTANT_MODEL_API_KEY` and `ASSISTANT_MODEL_JSON_MODE`. Replace `app/authz.py`'s authorizer for production identity.

Single replica only: on startup, replies left running are marked failed.

## Offline deployment

- Python packages: build with `--build-arg PIP_INDEX_URL=… --build-arg UV_INDEX_URL=…` pointing at the internal PyPI mirror. `uv sync --frozen` installs exactly the hashes in `uv.lock`. Every dependency ships a prebuilt wheel. For pip-only environments, `uv export --frozen --no-dev > requirements.txt` gives a hashed requirements file.
- Images: `python:3.12-slim-bookworm` and, for local work, `postgres:17-alpine`, mirrored internally.
- Updating dependencies: edit `pyproject.toml`, then run `uv lock` and commit the lockfile.

## Contract rules

- Change `openapi.yaml`, `services/fixtures/assistant/`, `app/schemas.py` and `services/assistant.ts` together. The contract test fails if the first three disagree.
- Optional fields (`stage`, `error`, `options`, `Create.title`) are omitted when unset. An explicit `null` is rejected.
- A message needs at least one non-whitespace character (`pattern: \S`).
- `submitMessage` requires an `Idempotency-Key` header (UUID), the convention batch notes already use. The same key and body returns the original execution. The same key with a different body is a 422.
- Errors are `{"code": "SERVER_ERROR", "message": "<readable>"}`. Clients branch on the HTTP status.
