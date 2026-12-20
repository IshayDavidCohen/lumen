# Lumen Assistant service

FastAPI service behind Lumen's `/assistant` page: conversation history, model calls, read-only SQL limited to the selected runs, and chart binding. It deploys on its own and is not part of the Vite build.

The specification lives in [`../Lumen-Assistant-M0/lumen-assistant/`](../Lumen-Assistant-M0/lumen-assistant/AGENTS.md). The HTTP contract is [`openapi.yaml`](../Lumen-Assistant-M0/lumen-assistant/openapi.yaml), and the model contract is [`LLM_PROTOCOL.md`](../Lumen-Assistant-M0/lumen-assistant/LLM_PROTOCOL.md).

## Status: M0 (interface frozen)

| File | What it is |
|---|---|
| `app/schemas.py` | HTTP models, one per `components.schemas` entry in openapi.yaml |
| `app/protocol.py` | Model protocol v2: `execute_sql`, `query_and_plot`, `final_answer` (with optional `options`), allowed actions per mode |
| `app/config.py` | Every limit and its default, overridable with `ASSISTANT_*` environment variables |
| `app/identity.py` | Synthetic identities for local development (two users) |
| `app/main.py` | The eight routes. They validate input and resolve the caller, then answer `501` until M2 |
| `tests/` | Contract test (openapi ↔ shared fixtures ↔ Pydantic ↔ routes), protocol and config tests |

Planned for M2, not created yet: `orchestrator.py` (bounded loop, budgets, repairs, cancellation), `charts.py` (`$column` binding and Plotly subset checks), `sql_guard.py` (parse and allowlist), `etl_access.py` (the only module with ETL schema knowledge: `batches`, `analysis_metadata`, pipeline mappings), `store.py` (conversations and messages, `UNIQUE (conversation_id, idempotency_key)`), `model.py` (provider interface and scripted adapter), plus `migrations/` and `seed/`.

## Run the tests

Dependencies are locked in `uv.lock` and installed only inside the image. Run from the Lumen repository root, because the contract test reads `openapi.yaml` and `services/fixtures/assistant/`:

```sh
docker build --target dev -t lumen-assistant-service:dev assistant-service
docker run --rm -v "$PWD":/repo:ro lumen-assistant-service:dev pytest
```

Without Docker: `cd assistant-service && uv sync && uv run pytest`.

## Run the service

```sh
docker build -t lumen-assistant-service assistant-service
docker run --rm -p 8100:8100 lumen-assistant-service
```

Point the frontend at it with `VITE_ASSISTANT_BASE_URL=http://localhost:8100` and `VITE_ASSISTANT_MOCK=false`. Batches can stay mocked with `VITE_MOCK=true`. Locally, the caller is `synthetic-user-1` unless the `X-Lumen-Dev-User` header names `synthetic-user-2`.

## Offline deployment

- Python packages: build with `--build-arg PIP_INDEX_URL=… --build-arg UV_INDEX_URL=…` pointing at the internal PyPI mirror. `uv sync --frozen` installs exactly the hashes in `uv.lock`. For pip-only environments, `uv export --frozen --no-dev > requirements.txt` gives a hashed requirements file.
- Base image: `python:3.12-slim-bookworm`, mirrored internally.
- Updating dependencies: edit `pyproject.toml`, then run `uv lock` and commit the lockfile.

## Contract rules

- Change `openapi.yaml`, `services/fixtures/assistant/`, `app/schemas.py` and `services/assistant.ts` together. The contract test fails if the first three disagree.
- Optional fields (`stage`, `error`, `options`, `Create.title`) are omitted when unset. An explicit `null` is rejected.
- A message needs at least one non-whitespace character (`pattern: \S`).
- `submitMessage` requires an `Idempotency-Key` header (UUID), the convention batch notes already use. The same key and body returns the original execution. The same key with a different body is a 422.
- Errors are `{"code": "SERVER_ERROR", "message": "<readable>"}`. Clients branch on the HTTP status.
