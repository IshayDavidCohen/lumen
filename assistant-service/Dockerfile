# Lumen Assistant service. Build context: this directory.
#   runtime: docker build -t lumen-assistant-service .
#   dev/test: docker build --target dev -t lumen-assistant-service:dev .
# Offline (on-prem): point PIP_INDEX_URL / UV_INDEX_URL at the internal PyPI mirror.
FROM python:3.12-slim-bookworm AS base

ARG UV_VERSION=0.14.0
ARG PIP_INDEX_URL
ARG UV_INDEX_URL
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PATH="/opt/venv/bin:$PATH"

RUN pip install --no-cache-dir "uv==${UV_VERSION}"
WORKDIR /srv/assistant
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache

FROM base AS dev
RUN uv sync --frozen --no-cache
# Tests read the contract and fixtures from the Lumen repository, mounted at /repo.
WORKDIR /repo/assistant-service
CMD ["pytest"]

FROM base AS runtime
COPY app ./app
# Migrations and the default (synthetic) catalog. A deployment mounts its own
# catalog and sets ASSISTANT_CATALOG_PATH. The synthetic seed SQL and the
# synthetic outbox publisher are not copied.
COPY deploy ./deploy
COPY synthetic/catalog.toml ./synthetic/catalog.toml
RUN useradd --system --uid 10001 assistant
USER assistant
EXPOSE 8100
# One image, two processes:
#   assistant-api     python -m app.api     (default)
#   assistant-worker  python -m app.worker
CMD ["python", "-m", "app.api"]
