"""HTTP models. They mirror openapi.yaml (components.schemas) one to one.

The model protocol in protocol.py is a separate, internal contract: nothing
here exposes raw model actions.
"""

from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_serializer,
    model_validator,
)

NonEmpty = Annotated[str, StringConstraints(min_length=1)]
Mode = Literal["normal", "graph", "analyze"]
ExecutionStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
MAX_MESSAGE_CHARS = 4000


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


def _unique(ids: list[str]) -> list[str]:
    if len(set(ids)) != len(ids):
        raise ValueError("batch_ids must be unique")
    return ids


# ── Requests ──────────────────────────────────────────────────


class Create(OmitNone):
    title: Annotated[NonEmpty | None, NotNull] = None


class Rename(Strict):
    title: NonEmpty


class Submit(Strict):
    mode: Mode
    # pattern: at least one non-whitespace character (same regex as openapi.yaml)
    content: Annotated[str, StringConstraints(min_length=1, max_length=MAX_MESSAGE_CHARS, pattern=r"\S")]
    batch_ids: list[NonEmpty]

    @model_validator(mode="after")
    def _check_selection(self) -> "Submit":
        _unique(self.batch_ids)
        if self.mode in ("graph", "analyze") and not self.batch_ids:
            raise ValueError("graph and analyze modes need at least one batch")
        return self


# ── Responses ─────────────────────────────────────────────────


class Conversation(Strict):
    id: NonEmpty
    title: str
    updated_at: AwareDatetime


class Execution(OmitNone):
    execution_id: NonEmpty
    status: ExecutionStatus
    stage: Annotated[str | None, NotNull] = None
    error: Annotated[str | None, NotNull] = None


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
        _unique(self.batch_ids)
        return self


class Content(OmitNone):
    text: str
    artifacts: list[Chart]
    options: Annotated[list[str] | None, NotNull] = None


class Message(Strict):
    id: NonEmpty
    role: Literal["user", "assistant"]
    mode: Mode
    batch_ids: list[NonEmpty]
    content: Content
    created_at: AwareDatetime
    execution: Execution

    @model_validator(mode="after")
    def _check_batches(self) -> "Message":
        _unique(self.batch_ids)
        return self


class Session(Strict):
    conversation: Conversation
    messages: list[Message]


class Error(Strict):
    code: NonEmpty
    message: NonEmpty
