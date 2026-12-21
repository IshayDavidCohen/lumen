# Lumen Assistant: local development and test images. Build context: this directory.
#   local stack: docker build -t lumen-assistant-service .        (compose.yaml)
#   tests:       docker build --target dev -t lumen-assistant-service:dev .
# A deployment does not use this image: the host application installs the
# dependencies in pyproject.toml and imports assistant/ (and, if used, scoped_sql/).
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
COPY assistant ./assistant
COPY scoped_sql ./scoped_sql
COPY dev ./dev
RUN useradd --system --uid 10001 assistant
USER assistant
EXPOSE 8100
# One image, four local processes (compose.yaml): the API, the Celery worker,
# Celery Beat and the synthetic outbox publisher.
CMD ["uvicorn", "dev.app:app", "--host", "0.0.0.0", "--port", "8100"]
