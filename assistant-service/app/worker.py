"""assistant-worker: consumes execution events and runs them.

    python -m app.worker

One message per execution: {"execution_id": "<uuid>"}. PostgreSQL is the source
of truth; the message only says which execution to look at.

For each delivery (ARCHITECTURE.md, Execution distribution):
  malformed                        -> dead-lettered
  queued                           -> claimed (token + lease), run, acked after the
                                      terminal write commits
  finished, cancelled, deleted     -> acked, nothing runs (duplicates, a crash
                                      between the result and the ack)
  running under a live lease       -> acked: a duplicate. The lease and the sweep
                                      guarantee it ends, so the message is not needed
  running with an expired lease    -> failed now, acked
  database unavailable             -> retried in place with backoff for up to
                                      retry_hold_s, then requeued after a backoff
                                      (counts toward the delivery limit)

While an execution runs, a monitor checks every cancel_poll_s that it is still
owned and renews the lease every lease_renew_s. If it was cancelled, failed by
the sweep, or the lease could not be renewed within lease_s, the monitor
cancels the run: active SQL is interrupted on the server and a pending model
request is abandoned. Every write is fenced (store.py), so nothing late lands.

A sweep fails running executions whose lease expired (a crashed worker), on
every worker, every sweep_interval_s, with or without new messages. Expired
executions are never re-run automatically: the user retries.

Dead-lettered events: a queued execution fails (the user can retry); the
dead letter is acked only after that transition commits or proves unnecessary.
"""

import asyncio
import logging
import os
import signal
import socket
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

from .application.orchestrator import Orchestrator
from .config import Settings, backoff, get_settings
from .domain.catalog import load_catalog
from .domain.models import LEASE_ERROR, Job, Outcome
from .infra.authz import make_authorizer
from .infra.broker import Broker, Delivery, parse_execution
from .infra.database import Database, open_worker_database
from .infra.executor import Executor
from .infra.model import ModelProvider, make_provider
from .infra.store import UNAVAILABLE, Store

log = logging.getLogger(__name__)

T = TypeVar("T")


class Worker:
    def __init__(self, store: Store, orchestrator: Orchestrator, broker: Broker, settings: Settings,
                 worker_id: str | None = None):
        self._store = store
        self._orchestrator = orchestrator
        self._broker = broker
        self._settings = settings
        self.worker_id = worker_id or settings.worker_id or f"{socket.gethostname()}-{os.getpid()}"
        self._slots = asyncio.Semaphore(settings.max_concurrent_executions)
        self._loops: list[asyncio.Task] = []
        self._handlers: set[asyncio.Task] = set()
        self._running: dict[str, Job] = {}
        # Tests: awaited with the outcome after an execution ends, before its ack.
        self.before_ack: Callable[[str, Outcome], Awaitable[None]] | None = None

    # ── Lifecycle ──

    async def start(self) -> None:
        if self._settings.declare_topology:
            await self._broker.declare()
        self._loops = [
            asyncio.create_task(self._consume(), name=f"{self.worker_id}-consume"),
            asyncio.create_task(self._consume_dead(), name=f"{self.worker_id}-dead"),
            asyncio.create_task(self._sweep(), name=f"{self.worker_id}-sweep"),
        ]

    async def stop(self) -> None:
        """Graceful: stop consuming, stop running executions and fail them now
        (the user retries) instead of waiting for their leases to expire. Their
        messages are not acked; redelivered, they are terminal and acked."""
        running = list(self._running.values())
        await self._cancel_all()
        for job in running:
            try:
                await self._store.fail(job, LEASE_ERROR)
            except Exception:
                log.warning("could not fail %s on shutdown; the sweep will", job.execution_id)
        await self._broker.close()

    async def kill(self) -> None:
        """Tests: a crash. No writes, no acks; the broker connection just drops."""
        await self._cancel_all()
        await self._broker.close()

    async def _cancel_all(self) -> None:
        tasks = [*self._loops, *self._handlers]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ── Consuming ──

    async def _consume(self) -> None:
        async def dispatch(delivery: Delivery) -> None:
            await self._slots.acquire()
            task = asyncio.create_task(self._handle(delivery))
            self._handlers.add(task)
            task.add_done_callback(self._handlers.discard)
            task.add_done_callback(lambda _: self._slots.release())

        await self._consuming(self._broker.queue, self._settings.worker_prefetch, dispatch)

    async def _consuming(self, queue: str, prefetch: int, on_delivery: Callable[[Delivery], Awaitable[None]]) -> None:
        """Consume until cancelled. If the broker goes away (restart, network),
        consume again with backoff; unacked messages were requeued by the broker."""
        attempt = 0
        while True:
            try:
                async for delivery in self._broker.consume(queue, prefetch):
                    attempt = 0
                    await on_delivery(delivery)
                log.warning("consumer for %s ended; consuming again", queue)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("consumer for %s failed (%s); consuming again", queue, type(exc).__name__)
            await asyncio.sleep(self._backoff(attempt))
            attempt += 1

    async def _handle(self, delivery: Delivery) -> None:
        try:
            execution_id = parse_execution(delivery.body)
        except ValueError:
            log.error("malformed message, dead-lettering")
            await self._settle(delivery.drop)
            return
        try:
            outcome = await self._retrying(lambda: self._store.claim(execution_id, self.worker_id),
                                           self._settings.retry_hold_s)
        except Exception:
            log.exception("could not start %s; requeueing", execution_id)
            await asyncio.sleep(self._backoff(delivery.delivery_count))  # no hot requeue loop
            await self._settle(delivery.retry)
            return
        if not isinstance(outcome, Job):
            # Nothing to run: finished, cancelled, deleted, a duplicate of a live
            # claim, or just failed for an expired lease. The message is spent.
            log.info("%s: %s, acknowledging without running", execution_id, outcome)
            await self._settle(delivery.ack)
            return
        log.info("claimed %s", execution_id)
        result = await self._execute(outcome)
        match result:
            case Outcome.SAVED | Outcome.LOST:
                pass  # committed, or the state now belongs to the API or the sweep
            case Outcome.UNSAVED:
                # The one exception to "ack after the terminal commit": a redelivery
                # could only ack again (the execution is running under a lease), and
                # inference is never repeated to recover a write. The sweep fails it.
                log.warning("%s: result not saved; acknowledging, the sweep will fail it", execution_id)
        if self.before_ack is not None:
            await self.before_ack(execution_id, result)
        await self._settle(delivery.ack)

    async def _execute(self, job: Job) -> Outcome:
        self._running[job.execution_id] = job
        run = asyncio.create_task(self._orchestrator.run(job), name=f"execution-{job.execution_id}")
        monitor = asyncio.create_task(self._monitor(job, run), name=f"monitor-{job.execution_id}")
        try:
            await asyncio.wait({run})
        except asyncio.CancelledError:
            run.cancel()  # shutdown or crash: no ack
            raise
        finally:
            monitor.cancel()
            await asyncio.gather(run, monitor, return_exceptions=True)
            self._running.pop(job.execution_id, None)
        if run.cancelled():
            return Outcome.LOST  # the monitor stopped it: cancelled, swept or lease lost
        if run.exception() is not None:
            log.error("execution %s crashed", job.execution_id, exc_info=run.exception())
            return Outcome.UNSAVED
        return run.result()

    async def _monitor(self, job: Job, run: asyncio.Task) -> None:
        """Cancellation and lease renewal while the execution runs."""
        s = self._settings
        confirmed = time.monotonic()  # the lease ran from at most here
        next_renewal = confirmed + s.lease_renew_s
        while True:
            await asyncio.sleep(s.cancel_poll_s)
            started = time.monotonic()
            try:
                if started >= next_renewal:
                    owned = await self._store.renew(job)
                    if owned:
                        confirmed, next_renewal = started, started + s.lease_renew_s
                else:
                    owned = await self._store.owns(job)
                if not owned:
                    log.info("execution %s cancelled or no longer owned", job.execution_id)
                    # If the lease ran out: failed now. Before cancelling the run,
                    # whose end cancels this monitor.
                    await self._store.expire_leases(job.execution_id)
                    run.cancel()
                    return
            except Exception as exc:
                log.warning("lease check for %s failed: %s", job.execution_id, type(exc).__name__)
            if time.monotonic() - confirmed >= s.lease_s:
                log.warning("lease for %s could not be renewed; stopping", job.execution_id)
                run.cancel()  # the sweep fails it once the database is back
                return

    async def _consume_dead(self) -> None:
        await self._consuming(self._broker.dead_queue, 1, self._handle_dead)

    async def _handle_dead(self, delivery: Delivery) -> None:
        try:
            execution_id = parse_execution(delivery.body)
        except ValueError:
            log.error("malformed dead letter, discarding")
            await self._settle(delivery.ack)
            return
        # Never give up: ack only after the transition commits or proves unnecessary.
        result = await self._retrying(lambda: self._store.fail_undeliverable(execution_id), None)
        log.warning("dead-lettered execution %s: %s", execution_id, result)
        await self._settle(delivery.ack)

    async def _sweep(self) -> None:
        while True:
            try:
                expired = await self._store.expire_leases()
                if expired:
                    log.warning("failed %d executions whose lease expired", expired)
            except Exception as exc:
                log.warning("lease sweep failed: %s", type(exc).__name__)
            await asyncio.sleep(self._settings.sweep_interval_s)

    # ── Helpers ──

    def _backoff(self, attempt: int) -> float:
        return backoff(attempt, self._settings.retry_backoff_initial_s, self._settings.retry_backoff_max_s)

    async def _retrying(self, op: Callable[[], Awaitable[T]], hold_s: float | None) -> T:
        """op, retried with capped exponential backoff while the database is
        unavailable, for up to hold_s seconds (None: until it succeeds)."""
        started, attempt = time.monotonic(), 0
        while True:
            try:
                return await op()
            except UNAVAILABLE as exc:
                delay = self._backoff(attempt)
                if hold_s is not None and time.monotonic() - started + delay > hold_s:
                    raise
                log.warning("database unavailable (%s); retrying in %.1f s", type(exc).__name__, delay)
                await asyncio.sleep(delay)
                attempt += 1

    @staticmethod
    async def _settle(action: Callable[[], Awaitable[None]]) -> None:
        try:
            await action()
        except Exception as exc:
            # Channel gone: the broker redelivers, and the next delivery settles it.
            log.warning("could not settle message: %s", type(exc).__name__)


# ── Process ──

async def start_worker(settings: Settings, worker_id: str | None = None,
                       provider: ModelProvider | None = None) -> tuple[Worker, Database, ModelProvider]:
    db = await open_worker_database(settings)
    catalog = load_catalog(str(settings.catalog_path))
    authorizer = make_authorizer(settings, db.app)
    store = Store(db.app, authorizer, settings)
    executor = Executor(db, settings)
    await executor.verify_isolation(catalog)
    provider = provider or make_provider(settings)
    orchestrator = Orchestrator(store, db, executor, provider, authorizer, catalog, settings)
    worker = Worker(store, orchestrator, Broker.from_settings(settings), settings, worker_id)
    await worker.start()
    return worker, db, provider


async def stop_worker(worker: Worker, db: Database, provider: ModelProvider, *, crash: bool = False) -> None:
    await (worker.kill() if crash else worker.stop())
    close = getattr(provider, "close", None)
    if close is not None:
        await close()
    await db.close()


async def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    worker, db, provider = await start_worker(get_settings())
    log.info("worker %s consuming", worker.worker_id)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await stop_worker(worker, db, provider)


if __name__ == "__main__":
    asyncio.run(_main())
