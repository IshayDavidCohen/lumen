"""Types shared by the layers: the execution being run, its outcome, earlier
turns, the resolved batch scope, query results, and the reply content as
stored and served (the HTTP schemas in api/schemas.py reuse it)."""

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, model_serializer, model_validator

from .catalog import Relation

ACTIVE = ("queued", "running")  # execution statuses that still hold the conversation

# Shown on the reply. Neither is retried automatically: an investigation may be expensive.
LEASE_ERROR = "The assistant stopped while preparing this reply. Retry to run it again."
UNDELIVERABLE_ERROR = "The assistant could not start this reply. Retry to run it again."


class Outcome(Enum):
    """How a claimed execution ended, for the worker's acknowledgement."""

    SAVED = "saved"  # this claim's terminal state committed
    LOST = "lost"  # cancelled, expired or swept: the state is someone else's
    UNSAVED = "unsaved"  # the result could not be saved; the sweep will fail it


@dataclass(frozen=True)
class Job:
    execution_id: str
    claim_token: uuid.UUID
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


# ── Scope ──

Availability = Literal["available", "empty", "pending", "failed", "missing"]
QUERYABLE: frozenset[str] = frozenset({"available", "empty"})


@dataclass(frozen=True)
class BatchContext:
    batch_id: str
    run_id: str
    analyses: dict[str, Availability]


@dataclass(frozen=True)
class RelationInfo:
    relation: Relation
    types: dict[str, str]  # view column -> SQL type, batch_id first


@dataclass(frozen=True)
class Scope:
    batches: tuple[BatchContext, ...]
    relations: dict[str, RelationInfo] = field(default_factory=dict)

    @property
    def batch_ids(self) -> list[str]:
        return [b.batch_id for b in self.batches]

    def queryable(self, relation: str) -> list[BatchContext]:
        return [b for b in self.batches if b.analyses.get(relation) in QUERYABLE]

    def grant_rows(self, relations: Sequence[str]) -> list[tuple[str, str, str]]:
        """(relation, batch_id, filter_value) for every selected batch that has the analysis."""
        rows = []
        for name in sorted(set(relations)):
            info = self.relations.get(name)
            if info is None:
                continue
            for batch in self.queryable(name):
                value = batch.run_id if info.relation.filter.by == "run_id" else batch.batch_id
                rows.append((name, batch.batch_id, value))
        return rows

    def coverage_gaps(self, relations: Sequence[str] | None = None) -> list[str]:
        """One sentence per relation not available for every selected batch (decision 5).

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
    types: list[str]
    rows: list[list[Any]]
    truncated: bool
    batch_ids: list[str] = field(default_factory=list)
    note: str = ""  # service-written transformation note, e.g. "avg(latency_ms) per iteration from analysis_a."

    @property
    def empty(self) -> bool:
        """No row matched. rows is also [] when truncated before the first row (it
        alone exceeded query_max_bytes): that is not evidence of an empty result."""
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
