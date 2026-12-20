"""What the application calls in infrastructure: one protocol per dependency
that is replaced (production authorizer and model) or faked in tests, with only
the methods the application uses. Implementations live in infra/."""

from collections.abc import Iterable, Sequence
from typing import Any, Protocol

from ..domain.catalog import Catalog
from ..domain.models import Job, Result, Scope, Turn
from .sql_guard import CheckedSql

PromptMessage = dict[str, str]  # {"role": "system" | "user" | "assistant", "content": str}


class BatchAuthorizer(Protocol):
    async def readable(self, user: str, batch_ids: Iterable[str]) -> set[str]:
        """The subset of batch_ids the user may read."""


class ModelProvider(Protocol):
    async def complete(self, messages: list[PromptMessage], *, timeout: float) -> str:
        """One text response. ProviderError if the model cannot answer."""


class Analytics(Protocol):
    async def load_scope(self, catalog: Catalog, batch_ids: Sequence[str]) -> Scope:
        """The selected batches with their runs and analysis availability. ScopeError if ambiguous."""

    async def run(self, checked: CheckedSql, scope: Scope, result_id: str) -> Result:
        """One guarded query, restricted to the scope by the database. SqlFailed if refused."""


class Executions(Protocol):
    """Fenced execution state: every write lands only while the claim owns a live
    lease. Unavailable when the database cannot be reached."""

    async def owns(self, job: Job) -> bool: ...

    async def set_stage(self, job: Job, stage: str) -> bool: ...

    async def complete(self, job: Job, content: dict[str, Any], trace: dict[str, Any]) -> bool: ...

    async def fail(self, job: Job, error: str) -> bool: ...

    async def written(self, job: Job, status: str) -> bool: ...

    async def history(self, job: Job, limit: int) -> list[Turn]:
        """Up to limit earlier turns, oldest first, unfiltered."""
