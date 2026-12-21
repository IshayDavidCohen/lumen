"""The Celery tasks. Import this module where your Celery app discovers tasks,
and schedule expire_stale with Celery Beat (dev/worker.py shows both).

process_execution(execution_id): one execution, published by your outbox.
  acks_late + reject_on_worker_lost: the message is acknowledged after the task
  returns, and redelivered if the worker process dies first. So a crash before
  the claim is redelivered and runs; a crash after the claim is redelivered and
  skipped (the execution is already running: never re-run), and recovery fails
  it once its lease expires. Every outcome after the claim is written to
  PostgreSQL by the task itself; it raises only when the claim could not reach
  the database, and Celery retries that.
  The broker's delivery acknowledgement timeout (RabbitMQ consumer_timeout,
  default 30 min) must exceed Limits.execution_deadline_s plus the save window.

expire_stale(): periodic recovery, every minute or so. Fails running
  executions whose lease expired (a dead or stuck worker) and queued ones that
  no worker started within Limits.queued_timeout_s (an event lost before any
  claim). Safe to run concurrently and repeatedly.
"""

import logging

from celery import shared_task

from .. import bootstrap
from ..domain import Unavailable

log = logging.getLogger(__name__)

PROCESS_EXECUTION = "assistant.process_execution"
EXPIRE_STALE = "assistant.expire_stale"


def _container() -> bootstrap.Container:
    if bootstrap.container is None:
        raise RuntimeError("assistant.bootstrap.configure() was not called in this worker process")
    return bootstrap.container


@shared_task(name=PROCESS_EXECUTION, acks_late=True, reject_on_worker_lost=True,
             autoretry_for=(Unavailable,), retry_backoff=True, retry_backoff_max=30, max_retries=8)
def process_execution(execution_id: str) -> str:
    return _container().process_execution.execute(execution_id)


@shared_task(name=EXPIRE_STALE, ignore_result=True)
def expire_stale() -> None:
    c = _container()
    expired, undeliverable = c.repository.expire_stale(c.limits.queued_timeout_s)
    if expired or undeliverable:
        log.warning("recovery: %d executions with an expired lease, %d never started; failed",
                    expired, undeliverable)
