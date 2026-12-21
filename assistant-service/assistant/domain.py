"""The Assistant's types and rules, shared by every layer. No I/O.

  Limits        budgets, timeouts and the lease, checked for consistency
  Job, Turn     the execution being run and earlier turns of its conversation
  Scope         the selected batches, their analyses and the relations the model may query
  Result        one query result and the bounded preview the model sees
  Content       the reply as stored and served (openapi.yaml Content, Chart, Figure)
  errors        their messages are safe to show to the user (or, for SqlFailed, the model)
"""

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, model_serializer, model_validator

Mode = Literal["normal", "graph", "analyze"]
ACTIVE = ("queued", "running")  # execution statuses that still hold the conversation
BATCH_COLUMN = "batch_id"  # every relation exposes it

# Shown on the reply. Neither is retried automatically: an investigation may be expensive.
LEASE_ERROR = "The assistant stopped while preparing this reply. Retry to run it again."
UNDELIVERABLE_ERROR = "The assistant could not start this reply. Retry to run it again."


# ── Limits ──

@dataclass(frozen=True)
class Limits:
    """Budgets and timeouts. Construct with keyword overrides from your configuration.

    The lease: a running execution renews it at every checkpoint (before each
    model call and each query). It must outlast the longest step after a
    checkpoint (a model call or a query) plus the final save with all its
    retries, or a healthy run loses its lease and its result. Checked here, so
    a bad combination fails at startup.
    """

    sql_budget: dict[str, int] = field(default_factory=lambda: {"normal": 0, "graph": 2, "analyze": 8})
    model_call_budget: dict[str, int] = field(default_factory=lambda: {"normal": 2, "graph": 4, "analyze": 12})
    max_format_repairs: int = 2
    execution_deadline_s: float = 120
    model_timeout_s: float = 60  # per model call, capped by the time left
    query_timeout_s: float = 10  # per query, capped by the time left; the analytics must enforce it
    prompt_history_turns: int = 6
    preview_max_rows: int = 50  # result preview sent back to the model
    preview_max_bytes: int = 8_192
    chart_max_points: int = 5_000  # per figure, across traces
    chart_max_bytes: int = 524_288  # stored per figure
    title_max_chars: int = 80
    lease_s: float = 120
    queued_timeout_s: float = 600  # queued longer than this: never started (Beat fails it)
    persist_attempts: int = 5  # the final save, after a transient database error
    persist_backoff_initial_s: float = 0.5
    persist_backoff_max_s: float = 4
    db_attempt_s: float = 5  # assumed upper bound of one database write attempt (session timeouts)

    def __post_init__(self) -> None:
        longest_step = max(self.model_timeout_s, self.query_timeout_s)
        if self.lease_s <= longest_step + self.persist_window_s:
            raise ValueError(
                f"lease_s ({self.lease_s}) must exceed the longest step ({longest_step} s) plus the "
                f"persistence window ({self.persist_window_s} s)")

    def backoff(self, attempt: int) -> float:
        return min(self.persist_backoff_max_s, self.persist_backoff_initial_s * 2 ** min(attempt, 30))

    @property
    def persist_window_s(self) -> float:
        """Worst case for the final save: every attempt and every pause between them."""
        pauses = sum(self.backoff(i) for i in range(self.persist_attempts - 1))
        return self.persist_attempts * self.db_attempt_s + pauses


# ── The execution and its conversation ──

@dataclass(frozen=True)
class Job:
    execution_id: str
    claim_token: uuid.UUID  # fences every write of this claim
    conversation_id: str
    owner_id: str
    sequence: int  # the assistant row's
    mode: str
    batch_ids: list[str]
    request: str


@dataclass
class Turn:
    """One earlier, visible turn of the conversation."""

    mode: str
    batch_ids: list[str]
    request: str
    status: str
    reply: str
    charts: list[dict[str, Any]] = field(default_factory=list)  # trace entries: sql, figure, batch_ids, note


# ── Scope: what the model may query ──

Availability = Literal["available", "empty", "pending", "failed", "missing"]
QUERYABLE: frozenset[str] = frozenset({"available", "empty"})


@dataclass(frozen=True)
class Column:
    type: str  # SQL type as the database names it, e.g. "integer", "double precision"
    unit: str | None = None
    description: str = ""


@dataclass(frozen=True)
class Relation:
    """One analysis the model may query by name. Columns in order, batch_id first."""

    name: str
    columns: dict[str, Column]
    description: str = ""
    grouping: tuple[str, ...] = ()


@dataclass(frozen=True)
class Batch:
    batch_id: str
    analyses: dict[str, Availability]  # relation name -> availability for this batch


@dataclass(frozen=True)
class Scope:
    batches: tuple[Batch, ...]
    relations: dict[str, Relation] = field(default_factory=dict)

    @property
    def batch_ids(self) -> list[str]:
        return [b.batch_id for b in self.batches]

    def queryable(self, relation: str) -> list[Batch]:
        return [b for b in self.batches if b.analyses.get(relation) in QUERYABLE]

    def coverage_gaps(self, relations: Sequence[str] | None = None) -> list[str]:
        """One sentence per relation not available for every selected batch.

        relations limits the check to those names (e.g. the relations a chart's query read).
        """
        notes = []
        for name in self.relations:
            if relations is not None and name not in relations:
                continue
            by_state: dict[str, list[str]] = {}
            for batch in self.batches:
                state = batch.analyses.get(name, "missing")
                if state != "available":
                    by_state.setdefault(state, []).append(batch.batch_id)
            for state, ids in by_state.items():
                notes.append(f"{name} is {state} for {', '.join(ids)}.")
        return notes


# ── Query results ──

NUMERIC_TYPES = frozenset({"int2", "int4", "int8", "float4", "float8", "numeric", "oid"})


@dataclass
class Result:
    result_id: str
    sql: str
    relations: frozenset[str]
    columns: list[str]
    types: list[str]  # PostgreSQL type names (int4, float8, numeric, text, ...)
    rows: list[list[Any]]
    truncated: bool
    batch_ids: list[str] = field(default_factory=list)
    note: str = ""  # service-written transformation note, e.g. "avg(latency_ms) per iteration from analysis_a."

    @property
    def empty(self) -> bool:
        """No row matched. rows is also [] when truncated before the first row (it
        alone exceeded the size limit): that is not evidence of an empty result."""
        return not self.rows and not self.truncated

    def is_numeric(self, column: str) -> bool:
        return self.types[self.columns.index(column)] in NUMERIC_TYPES

    def column(self, name: str) -> list[Any]:
        index = self.columns.index(name)
        return [row[index] for row in self.rows]

    def preview(self, max_rows: int, max_bytes: int) -> dict[str, Any]:
        """The compact observation the model sees (LLM_PROTOCOL.md)."""
        rows, size = [], 0
        for row in self.rows[:max_rows]:
            size += len(json.dumps(row))
            if size > max_bytes:
                break
            rows.append(row)
        observation: dict[str, Any] = {
            "result_id": self.result_id,
            "columns": self.columns,
            "rows": rows,
            "row_count": None if self.truncated else len(self.rows),
            "truncated": self.truncated,
        }
        if self.truncated and not self.rows:
            observation["preview"] = "nothing shown: the first row alone exceeds the result size limit"
        elif len(rows) < len(self.rows):
            observation["preview"] = f"first {len(rows)} of {'at least ' if self.truncated else ''}{len(self.rows)} rows"
        return observation


# ── Reply content (openapi.yaml Content, Chart, Figure) ──

NonEmpty = Annotated[str, StringConstraints(min_length=1)]


def _not_null(value: Any) -> Any:
    # Runs only on supplied values (defaults are not validated), so an omitted
    # field stays None while an explicit null is rejected, as in openapi.yaml.
    if value is None:
        raise ValueError("null is not allowed; omit the field instead")
    return value


NotNull = BeforeValidator(_not_null)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OmitNone(Strict):
    """Optional fields are omitted when unset; an explicit null is rejected (NotNull)."""

    @model_serializer(mode="wrap")
    def _omit_none(self, handler):  # no return annotation: keeps the model's own JSON schema
        return {key: value for key, value in handler(self).items() if value is not None}


def unique_batch_ids(ids: list[str]) -> list[str]:
    if len(set(ids)) != len(ids):
        raise ValueError("batch_ids must be unique")
    return ids


class Figure(Strict):
    """Plotly subset validated by the service, x and y resolved to arrays."""

    data: Annotated[list[dict[str, Any]], Field(min_length=1)]
    layout: dict[str, Any]


class Chart(Strict):
    type: Literal["plotly"]
    figure: Figure
    batch_ids: list[NonEmpty]
    note: str

    @model_validator(mode="after")
    def _check_batches(self) -> "Chart":
        unique_batch_ids(self.batch_ids)
        return self


class Content(OmitNone):
    text: str
    artifacts: list[Chart]
    options: Annotated[list[str] | None, NotNull] = None


# ── Errors ──

class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


class Conflict(Exception):
    pass


class Invalid(Exception):
    pass


class Failed(Exception):
    """Ends the execution as failed. The message is shown to the user."""


class Stopped(Exception):
    """The execution is no longer this claim's: cancelled, or its lease expired. Nothing more is written."""


class SqlFailed(Exception):
    """The database refused or aborted the query. The message is shown to the model."""


class ScopeError(Exception):
    """The ETL metadata cannot be mapped unambiguously. The message is safe to show."""


class ProviderError(Exception):
    """The model could not be reached or answered with an error. The message is safe to show."""


class Unavailable(Exception):
    """The database is down or unreachable, or the connection broke (possibly
    mid-commit, so the outcome of the last write is unknown). Transient."""
