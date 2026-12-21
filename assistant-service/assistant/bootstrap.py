"""Wires the Assistant from the functions the host application supplies.

    from assistant import bootstrap
    bootstrap.configure(
        session_factory=SessionLocal,                # SQLAlchemy sessionmaker for the assistant tables
        enqueue=enqueue_execution,                   # (session, execution_id): add to your outbox
        readable_batches=readable_batches,           # (user, batch_ids) -> set of readable IDs
        existing_batches=existing_batches,           # (batch_ids) -> set of IDs that exist
        analytics=ScopedSqlAnalytics(...),           # load_context + run (application/analytics.py)
        complete=OpenAICompatibleClient(...).complete,  # (messages, timeout_s) -> str
        limits=Limits(),
    )

Call it once per process: in the API at startup, and in each Celery worker
process (worker_process_init) before tasks run. Routes and tasks read
bootstrap.container.
"""

from dataclasses import dataclass

from .application.analytics import Analytics
from .application.conversations import ConversationService, ExistingBatches, ReadableBatches
from .application.investigate import Complete
from .application.process_execution import ProcessExecution
from .domain import Limits
from .infrastructure.repository import Enqueue, Repository


@dataclass(frozen=True)
class Container:
    conversations: ConversationService
    process_execution: ProcessExecution
    repository: Repository
    limits: Limits


container: Container | None = None


def configure(*, session_factory, enqueue: Enqueue, readable_batches: ReadableBatches,
              existing_batches: ExistingBatches, analytics: Analytics, complete: Complete,
              limits: Limits | None = None) -> Container:
    global container
    limits = limits or Limits()
    repository = Repository(session_factory, enqueue, limits.lease_s)
    container = Container(
        conversations=ConversationService(repository, readable_batches, existing_batches, limits.title_max_chars),
        process_execution=ProcessExecution(repository, analytics, complete, readable_batches, limits),
        repository=repository,
        limits=limits,
    )
    return container
