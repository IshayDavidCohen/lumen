"""Composition root: each process's object graph, built from Settings and
released in reverse. A startup that fails part-way releases what it opened.

The API container holds only what assistant-api uses: its own pool, the
authorizer and the outbox adapter. No reader pool, broker or model.
"""

from dataclasses import dataclass

from .application.conversations import ConversationService
from .application.orchestrator import Orchestrator
from .application.ports import ModelProvider
from .config import Settings
from .domain.catalog import load_catalog
from .infra.authz import make_authorizer
from .infra.broker import Broker
from .infra.conversation_repository import ConversationRepository
from .infra.database import Database, open_api_database, open_worker_database
from .infra.execution_repository import ExecutionRepository
from .infra.executor import Executor
from .infra.model import make_provider
from .infra.outbox import make_outbox
from .worker import Worker


@dataclass
class ApiContainer:
    db: Database
    conversations: ConversationService

    @classmethod
    async def open(cls, settings: Settings) -> "ApiContainer":
        db = await open_api_database(settings)
        try:
            repository = ConversationRepository(db.app, make_outbox(settings), settings.rabbitmq_exchange,
                                                settings.rabbitmq_queue)
            service = ConversationService(repository, make_authorizer(settings, db.app), settings.title_max_chars)
        except BaseException:
            await db.close()
            raise
        return cls(db=db, conversations=service)

    async def close(self) -> None:
        await self.db.close()


@dataclass
class WorkerContainer:
    db: Database
    provider: ModelProvider
    worker: Worker

    @classmethod
    async def open(cls, settings: Settings, *, worker_id: str | None = None,
                   provider: ModelProvider | None = None) -> "WorkerContainer":
        db = await open_worker_database(settings)
        worker = None
        try:
            catalog = load_catalog(str(settings.catalog_path))
            authorizer = make_authorizer(settings, db.app)
            executions = ExecutionRepository(db.app, settings.lease_s)
            executor = Executor(db, settings)
            await executor.verify_isolation(catalog)  # refuses generated SQL if isolation is not enforced
            provider = provider or make_provider(settings)
            orchestrator = Orchestrator(executions, executor, provider, authorizer, catalog, settings)
            worker = Worker(executions, orchestrator, Broker.from_settings(settings), settings, worker_id)
            await worker.start()
        except BaseException:
            if worker is not None:
                await worker.kill()
            await _close(provider)
            await db.close()
            raise
        return cls(db=db, provider=provider, worker=worker)

    async def close(self, *, crash: bool = False) -> None:
        """Graceful by default; crash (tests) drops the broker connection without writes or acks."""
        await (self.worker.kill() if crash else self.worker.stop())
        await _close(self.provider)
        await self.db.close()


async def _close(provider: ModelProvider | None) -> None:
    close = getattr(provider, "close", None)  # the HTTP provider holds a client; the scripted one nothing
    if close is not None:
        await close()
