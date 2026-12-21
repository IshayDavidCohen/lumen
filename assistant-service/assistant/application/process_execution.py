"""Runs one execution to a terminal state: the body of the Celery task.

    ProcessExecution(...).execute(execution_id)

  1. claim: queued -> running with a new claim token and lease. Anything else
     (finished, cancelled, deleted, or already claimed by another delivery)
     returns without running: duplicate deliveries never repeat a run.
  2. re-check batch access, load the scope (analytics.load_context) and the
     turns the user can still read.
  3. investigate. Before every model call and query, a checkpoint renews the
     lease; once the execution was cancelled or its lease expired, the renewal
     fails and the run stops (Stopped) without writing anything.
  4. save the reply, or the failure, with a fenced write retried with backoff
     while the database is unavailable. Inference is never repeated.

No database session is held between steps, so none is held during inference.
Limits validates that the lease outlasts the longest step (a model call or a
query) plus every save retry, so a healthy worker never loses its lease
between checkpoints. A worker that dies or hangs stops renewing; periodic
recovery (Repository.expire_stale) then fails the execution.
"""

import logging
import os
import socket
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..domain import Failed, Job, Limits, ProviderError, ScopeError, Stopped, Turn, Unavailable
from .analytics import Analytics
from .conversations import ReadableBatches
from .investigate import Complete, investigate

if TYPE_CHECKING:  # the only implementation; not replaced, so no protocol
    from ..infrastructure.repository import Repository

log = logging.getLogger(__name__)

STAGES = {"normal": "Writing answer", "graph": "Building chart", "analyze": "Querying data"}
UNEXPECTED = "Something went wrong while preparing the reply."


class ProcessExecution:
    def __init__(self, repository: "Repository", analytics: Analytics, complete: Complete,
                 readable_batches: ReadableBatches, limits: Limits, worker_id: str | None = None):
        self._repo = repository
        self._analytics = analytics
        self._complete = complete
        self._readable = readable_batches
        self._limits = limits
        self._worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"

    def execute(self, execution_id: str) -> str:
        """Returns what happened: skipped, completed, failed, stopped or unsaved (for logs and tests)."""
        job = self._repo.claim(execution_id, self._worker_id, STAGES)
        if job is None:
            log.info("%s: not queued, nothing to run", execution_id)
            return "skipped"
        log.info("claimed %s", execution_id)
        try:
            readable = self._readable(job.owner_id, job.batch_ids)
            revoked = [b for b in job.batch_ids if b not in readable]
            if revoked:
                raise Failed(f"You no longer have access to {', '.join(revoked)}.")
            scope = self._analytics.load_context(job.batch_ids)
            reply = investigate(job.request, job.mode, self._history(job), scope, complete=self._complete,
                                analytics=self._analytics, limits=self._limits,
                                checkpoint=lambda: self._checkpoint(job))
        except Stopped:
            log.info("%s: cancelled or no longer owned, stopping", execution_id)
            return "stopped"
        except (Failed, ProviderError, ScopeError) as exc:
            error = str(exc)
        except Exception:
            log.exception("execution %s failed", execution_id)
            error = UNEXPECTED
        else:
            return self._save(job, "completed", lambda: self._repo.complete(job, reply.content, reply.trace))
        return self._save(job, "failed", lambda: self._repo.fail(job, error))

    def _checkpoint(self, job: Job) -> None:
        if not self._repo.renew(job):
            raise Stopped

    def _history(self, job: Job) -> list[Turn]:
        """The latest prompt_history_turns earlier turns the user can still read."""
        limit = self._limits.prompt_history_turns
        turns = self._repo.history(job, limit * 2)
        readable = self._readable(job.owner_id, {b for t in turns for b in t.batch_ids})
        return [t for t in turns if set(t.batch_ids) <= readable][-limit:]

    def _save(self, job: Job, status: str, write: Callable[[], bool]) -> str:
        """The terminal write, fenced: it lands only while this claim still owns a
        live lease, so cancellation and expiry win. A write whose commit outcome
        is unknown is resolved with written()."""
        limits = self._limits
        for attempt in range(limits.persist_attempts):
            try:
                if write() or self._repo.written(job, status):
                    return status
                log.info("%s: cancelled or expired before saving; nothing written", job.execution_id)
                return "stopped"
            except Unavailable as exc:
                if attempt + 1 == limits.persist_attempts:
                    log.error("%s: result not saved after %d attempts (%s); recovery will fail it",
                              job.execution_id, limits.persist_attempts, type(exc).__name__)
                    break
                delay = limits.backoff(attempt)
                log.warning("%s: saving failed (%s); retrying in %.1f s", job.execution_id, type(exc).__name__, delay)
                time.sleep(delay)
        return "unsaved"
