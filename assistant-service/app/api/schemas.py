"""HTTP models. They mirror openapi.yaml (components.schemas) one to one.
Content, Chart and Figure live in domain/models.py and are re-exported here.

The model protocol in application/protocol.py is a separate, internal contract: nothing
here exposes raw model actions.
"""

from typing import Annotated, Literal

from pydantic import AwareDatetime, StringConstraints, model_validator

# Reply content is shared with the application (validated before a reply is stored).
from ..domain.models import Chart, Content, Figure, NonEmpty, NotNull, OmitNone, Strict, unique_batch_ids

Mode = Literal["normal", "graph", "analyze"]
ExecutionStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
MAX_MESSAGE_CHARS = 4000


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
        unique_batch_ids(self.batch_ids)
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
        unique_batch_ids(self.batch_ids)
        return self


class Session(Strict):
    conversation: Conversation
    messages: list[Message]


class Error(Strict):
    code: NonEmpty
    message: NonEmpty


__all__ = ["Chart", "Content", "Conversation", "Create", "Error", "Execution", "Figure", "Message", "Rename",
           "Session", "Submit"]
