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


def configure_from_env() -> None:
    """Builds bootstrap.container for the local stack from environment variables:

      ASSISTANT_DATABASE_URL         assistant_app (conversation tables, grants, synthetic access)
      ASSISTANT_READER_DATABASE_URL  assistant_reader (generated SQL)
      ASSISTANT_MODEL                scripted (default) or openai, with ASSISTANT_MODEL_URL,
                                     ASSISTANT_MODEL_NAME, ASSISTANT_MODEL_API_KEY, ASSISTANT_MODEL_JSON_MODE
      ASSISTANT_LIMITS               JSON overrides for Limits, e.g. {"lease_s": 30, "model_timeout_s": 10}
    Creating engines opens no connection: safe before Celery forks its workers."""
    import os

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from assistant import bootstrap
    from assistant.domain import Limits
    from assistant.infrastructure.llm import OpenAICompatibleClient
    from scoped_sql.analytics import ScopedSqlAnalytics
    from scoped_sql.catalog import Catalog

    from .scripted import ScriptedModel
    from .setup import CATALOG

    def engine(name: str, **kw) -> Engine:
        url = os.environ[name].replace("postgresql://", "postgresql+psycopg://", 1)
        return create_engine(url, pool_pre_ping=True, pool_timeout=10, **kw)

    app, reader = engine("ASSISTANT_DATABASE_URL"), engine("ASSISTANT_READER_DATABASE_URL")
    limits = Limits(**json.loads(os.environ.get("ASSISTANT_LIMITS") or "{}"))
    if os.environ.get("ASSISTANT_MODEL", "scripted") == "openai":
        complete = OpenAICompatibleClient(os.environ["ASSISTANT_MODEL_URL"], os.environ["ASSISTANT_MODEL_NAME"],
                                          os.environ.get("ASSISTANT_MODEL_API_KEY") or None,
                                          json_mode=os.environ.get("ASSISTANT_MODEL_JSON_MODE") == "true").complete
    else:
        complete = ScriptedModel().complete
    batches = SyntheticBatches(app)
    bootstrap.configure(session_factory=sessionmaker(app), enqueue=enqueue_execution,
                        readable_batches=batches.readable, existing_batches=batches.existing,
                        analytics=ScopedSqlAnalytics(app, reader, Catalog.load(CATALOG)),
                        complete=complete, limits=limits)
