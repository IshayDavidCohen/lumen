"""SYNTHETIC: local development and tests only. Stand-ins for the three
functions a host application supplies to the Assistant (INTEGRATION.md):

  enqueue_execution(session, execution_id)   the transactional outbox
  SyntheticBatches.readable(user, batch_ids) batch authorization
  SyntheticBatches.existing(batch_ids)       batch existence

Production supplies its own; nothing here is deployed.
"""

import json
from collections.abc import Iterable

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

PROCESS_TASK = "assistant.process_execution"


def enqueue_execution(session: Session, execution_id: str) -> None:
    """Adds the task call to synthetic_outbox.events in the caller's transaction.
    dev/outbox_publisher.py sends it with Celery, task_id = execution_id."""
    session.execute(text(
        "INSERT INTO synthetic_outbox.events (task_id, task, args) VALUES (:id, :task, CAST(:args AS jsonb))"),
        {"id": execution_id, "task": PROCESS_TASK, "args": json.dumps([execution_id])})


class SyntheticBatches:
    """Reads synthetic_auth.batch_access and etl.batches (dev/etl.sql)."""

    def __init__(self, engine: Engine):
        self._engine = engine

    def readable(self, user: str, batch_ids: Iterable[str]) -> set[str]:
        ids = sorted(set(batch_ids))
        if not ids:
            return set()
        with self._engine.connect() as conn:
            return set(conn.execute(text(
                "SELECT batch_id FROM synthetic_auth.batch_access WHERE user_id = :user AND batch_id = ANY(:ids)"),
                {"user": user, "ids": ids}).scalars())

    def existing(self, batch_ids: list[str]) -> set[str]:
        with self._engine.connect() as conn:
            return set(conn.execute(text("SELECT batch_id FROM etl.batches WHERE batch_id = ANY(:ids)"),
                                    {"ids": list(batch_ids)}).scalars())
