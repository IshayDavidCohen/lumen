"""Bounded in-process worker (ARCHITECTURE.md: single-process demo).

Submissions are queued in memory and run by max_concurrent_executions tasks.
Cancellation: the HTTP handler writes 'cancelled' atomically first, then calls
cancel() here, which cancels the running task; the executor interrupts the
server query and the model request is abandoned. A queued execution that was
cancelled is skipped at claim time.

On startup, replies left queued or running by a previous process are marked
failed: nothing owns them any more. This is correct for ONE replica only.
Several replicas need durable job ownership first (out of scope).
"""

import asyncio
import logging

from .orchestrator import STAGES, Orchestrator
from .store import Store

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, store: Store, orchestrator: Orchestrator, concurrency: int):
        self._store = store
        self._orchestrator = orchestrator
        self._concurrency = concurrency
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._loops: list[asyncio.Task] = []
        self._running: dict[str, asyncio.Task] = {}

    async def start(self) -> None:
        recovered = await self._store.recover_orphans()
        if recovered:
            log.warning("marked %d interrupted replies as failed", recovered)
        self._loops = [asyncio.create_task(self._loop(), name=f"assistant-worker-{i}") for i in range(self._concurrency)]

    async def stop(self) -> None:
        for task in [*self._running.values(), *self._loops]:
            task.cancel()
        await asyncio.gather(*self._running.values(), *self._loops, return_exceptions=True)

    def enqueue(self, execution_id: str) -> None:
        self._queue.put_nowait(execution_id)

    def cancel(self, execution_id: str) -> None:
        task = self._running.get(execution_id)
        if task is not None:
            task.cancel()

    async def idle(self) -> None:
        """Wait until nothing is queued or running (tests)."""
        await self._queue.join()

    async def _loop(self) -> None:
        while True:
            execution_id = await self._queue.get()
            try:
                job = await self._claim(execution_id)
                if job is None:
                    continue  # cancelled while queued
                task = asyncio.create_task(self._orchestrator.run(job), name=f"execution-{execution_id}")
                self._running[execution_id] = task
                await asyncio.wait({task})  # a cancelled execution must not cancel this loop
                if not task.cancelled() and task.exception() is not None:
                    log.error("execution %s crashed", execution_id, exc_info=task.exception())
            finally:
                self._running.pop(execution_id, None)
                self._queue.task_done()

    async def _claim(self, execution_id: str):
        try:
            job = await self._store.claim(execution_id)
        except Exception:
            log.exception("could not claim execution %s", execution_id)
            return None
        if job is not None:
            await self._store.set_stage(execution_id, STAGES[job.mode])
        return job
