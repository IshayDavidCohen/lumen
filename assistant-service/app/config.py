"""Service configuration and resource limits.

Every value can be overridden with an ASSISTANT_<NAME> environment variable,
e.g. ASSISTANT_QUERY_TIMEOUT_MS=5000. Dict values take JSON, e.g.
ASSISTANT_SQL_BUDGET='{"normal":0,"graph":2,"analyze":8}'.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Mode = Literal["normal", "graph", "analyze"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ASSISTANT_", frozen=True)

    # ── Identity (local development only) ──────────────────────
    # Production identity comes from the trusted gateway (confirmed in M5).
    # Locally, the caller is taken from this header and must be one of the
    # synthetic users; without the header it is the first one. The second user
    # exists for authorization and isolation tests.
    synthetic_users: tuple[str, ...] = ("synthetic-user-1", "synthetic-user-2")
    synthetic_user_header: str = "X-Lumen-Dev-User"

    # Who may read which batch (app/infra/authz.py). Only the synthetic authorizer
    # exists; production replaces it (M5).
    authorizer: Literal["synthetic"] = "synthetic"

    # ── Database ───────────────────────────────────────────────
    # Each process has its own credentials and pool (deploy/roles.sql). No
    # defaults: credentials come from the environment.
    # assistant-api: conversation storage and the outbox. Without it the API
    # starts and answers 503.
    api_database_url: SecretStr | None = None  # assistant_app, or a role with the same grants
    api_pool_max: int = Field(5, gt=0)
    # assistant-worker: execution state, grants, context lookup.
    worker_database_url: SecretStr | None = None  # assistant_app, or a role with the same grants
    worker_pool_max: int = Field(5, gt=0)
    reader_database_url: SecretStr | None = None  # assistant_reader, worker only; the primary, not a standby
    owner_database_url: SecretStr | None = None  # assistant_owner, python -m app.migrate only
    pool_timeout_s: float = Field(10, gt=0)  # waiting for a connection
    # Approved relations: the single source of truth for generated SQL (app/domain/catalog.py).
    catalog_path: Path = Path(__file__).resolve().parent.parent / "synthetic" / "catalog.toml"

    # ── Model ──────────────────────────────────────────────────
    # scripted: deterministic local stand-in. openai: an OpenAI-compatible
    # /chat/completions server (e.g. vLLM). Not verified against the on-prem model.
    model_provider: Literal["scripted", "openai"] = "scripted"
    model_url: str | None = None  # e.g. http://model.internal:8000/v1
    model_name: str | None = None
    model_api_key: SecretStr | None = None
    model_timeout_s: float = Field(60, gt=0)  # per call, capped by the remaining deadline
    model_json_mode: bool = False  # send response_format json_object if the server supports it
    prompt_history_turns: int = Field(6, ge=0)

    # ── HTTP ───────────────────────────────────────────────────
    # Lumen's Vite dev server; the browser calls the service directly in local development.
    cors_origins: tuple[str, ...] = ("http://localhost:5173",)

    # ── Generated SQL, per query ───────────────────────────────
    query_timeout_ms: int = Field(10_000, gt=0)
    query_max_rows: int = Field(10_000, gt=0)
    query_max_bytes: int = Field(1_048_576, gt=0)  # 1 MiB

    # ── Result preview sent back to the model ──────────────────
    preview_max_rows: int = Field(50, gt=0)
    preview_max_bytes: int = Field(8_192, gt=0)  # 8 KiB

    # ── Charts ─────────────────────────────────────────────────
    chart_max_points: int = Field(5_000, gt=0)  # per figure, across traces
    chart_max_bytes: int = Field(524_288, gt=0)  # 512 KiB stored per figure

    # ── Execution ──────────────────────────────────────────────
    execution_deadline_s: int = Field(120, gt=0)
    sql_budget: dict[Mode, int] = {"normal": 0, "graph": 2, "analyze": 8}
    model_call_budget: dict[Mode, int] = {"normal": 2, "graph": 4, "analyze": 12}
    max_format_repairs: int = Field(2, ge=0)
    max_concurrent_executions: int = Field(4, gt=0)  # per worker process; also sizes the reader pool

    # ── RabbitMQ (worker; the synthetic outbox publisher) ──────
    # Exchange (direct) -> queue, routing key = queue name. Dead letters go to
    # <queue>.dlx -> <queue>.dead. Quorum queues, RabbitMQ 4.3+ (ARCHITECTURE.md).
    rabbitmq_url: SecretStr | None = None
    rabbitmq_exchange: str = "assistant"
    rabbitmq_queue: str = "assistant.executions"
    declare_topology: bool = True  # False when operations manage the queues
    worker_prefetch: int = Field(4, gt=0)
    delivery_limit: int = Field(5, gt=0)  # failed deliveries (reject, crash) before dead-lettering

    # ── Leases and recovery (worker) ───────────────────────────
    worker_id: str | None = None  # default: hostname-pid
    lease_s: float = Field(30, gt=0)
    lease_renew_s: float = Field(10, gt=0)
    cancel_poll_s: float = Field(1, gt=0)
    sweep_interval_s: float = Field(10, gt=0)  # fails running executions whose lease expired
    # Database unavailable while starting an execution: retry in place with
    # backoff for up to retry_hold_s, then requeue (counts toward delivery_limit).
    retry_backoff_initial_s: float = Field(0.5, gt=0)
    retry_backoff_max_s: float = Field(30, gt=0)
    retry_hold_s: float = Field(120, ge=0)
    # The terminal write after a transient database error: retried in memory,
    # never re-running inference, while the lease is valid (and the monitor
    # stops the run if the lease cannot be renewed).
    persist_attempts: int = Field(5, gt=0)

    # ── Outbox (API) ───────────────────────────────────────────
    # The submit transaction writes the execution event through this adapter
    # (app/infra/outbox.py). synthetic: the local stand-in; production uses the
    # existing outbox (M5).
    outbox: Literal["synthetic"] = "synthetic"

    # ── Conversations ──────────────────────────────────────────
    title_max_chars: int = Field(80, gt=0)


def backoff(attempt: int, initial_s: float, max_s: float) -> float:
    """Capped exponential backoff. The exponent is bounded first, so a long
    outage cannot overflow the float."""
    return min(max_s, initial_s * 2 ** min(attempt, 30))


@lru_cache
def get_settings() -> Settings:
    return Settings()
