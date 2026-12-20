"""Service configuration and resource limits.

Every value can be overridden with an ASSISTANT_<NAME> environment variable,
e.g. ASSISTANT_QUERY_TIMEOUT_MS=5000. Dict values take JSON, e.g.
ASSISTANT_SQL_BUDGET='{"normal":0,"graph":2,"analyze":8}'.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field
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
    max_concurrent_executions: int = Field(4, gt=0)  # per process (bounded local worker)

    # ── Conversations ──────────────────────────────────────────
    title_max_chars: int = Field(80, gt=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
