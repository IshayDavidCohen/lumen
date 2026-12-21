"""The local stack for end-to-end tests:

  dev API (FastAPI TestClient) -> assistant -> synthetic outbox -> delivery
  -> process_execution -> scripted model -> SQL guard -> scoped_sql -> PostgreSQL

local() delivers outbox events in this process, by calling the task body
directly (as Celery's eager mode would): deterministic, no broker.
test_celery_stack.py runs the same path through real Celery and RabbitMQ.
Every API response body is validated against openapi.yaml.
"""

import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx
import psycopg
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from assistant import bootstrap
from assistant.domain import Limits
from dev.app import create_app
from dev.scripted import ScriptedModel
from dev.setup import CATALOG
from dev.wiring import SyntheticBatches, enqueue_execution
from scoped_sql.analytics import ScopedSqlAnalytics
from scoped_sql.catalog import Catalog
from tests.conftest import Dsns, engine
from tests.test_contract import validator

TERMINAL = {"completed", "failed", "cancelled"}
USER1, USER2 = "synthetic-user-1", "synthetic-user-2"


class RecordingModel:
    """The scripted model, recording every prompt it was sent (no inference may repeat)."""

    def __init__(self) -> None:
        self.model = ScriptedModel()
        self.prompts: list[str] = []

    def complete(self, messages, timeout_s):
        self.prompts.append(json.dumps(messages))
        return self.model.complete(messages, timeout_s)


class Api:
    def __init__(self, client, deliver: Callable[[], None] | None = None):
        self.client = client  # TestClient, or httpx.Client against a running API
        self.deliver = deliver or (lambda: None)

    def call(self, method: str, path: str, schema: str | None, user: str = USER1, **kw) -> httpx.Response:
        headers = {"X-Lumen-Dev-User": user, **kw.pop("headers", {})}
        response = self.client.request(method, path, headers=headers, **kw)
        if response.status_code >= 400:
            assert not list(validator("Error").iter_errors(response.json())), response.text
        elif schema:
            errors = list(validator(schema).iter_errors(response.json()))
            assert not errors, [e.message for e in errors]
        return response

    def conversation(self, user=USER1) -> str:
        r = self.call("POST", "/assistant/conversations", "Conversation", user, json={})
        assert r.status_code == 201
        return r.json()["id"]

    def submit(self, cid, content, mode="graph", batches=("batch-0419",), user=USER1, key=None) -> httpx.Response:
        return self.call("POST", f"/assistant/conversations/{cid}/messages", "Execution", user,
                         json={"mode": mode, "content": content, "batch_ids": list(batches)},
                         headers={"Idempotency-Key": key or str(uuid.uuid4())})

    def execution(self, execution_id, user=USER1) -> dict:
        return self.call("GET", f"/assistant/executions/{execution_id}", "Execution", user).json()

    def wait(self, execution_id, user=USER1, timeout=15.0, until=TERMINAL) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            found = self.execution(execution_id, user)
            if found["status"] in until:
                return found
            assert time.monotonic() < deadline, found
            time.sleep(0.05)

    def ask(self, cid, content, mode="graph", batches=("batch-0419",), user=USER1, timeout=15.0) -> dict:
        r = self.submit(cid, content, mode, batches, user)
        assert r.status_code == 202, r.text
        self.deliver()
        return self.wait(r.json()["execution_id"], user, timeout)

    def cancel(self, execution_id, user=USER1) -> dict:
        return self.call("POST", f"/assistant/executions/{execution_id}/cancel", "Execution", user).json()

    def session(self, cid, user=USER1) -> dict:
        r = self.call("GET", f"/assistant/conversations/{cid}", "Session", user)
        assert r.status_code == 200
        return r.json()

    def last_reply(self, cid, user=USER1) -> dict:
        return self.session(cid, user)["messages"][-1]


class Local(Api):
    def __init__(self, client: TestClient, dsns: Dsns, model: RecordingModel):
        super().__init__(client, self.deliver_all)
        self.dsns = dsns
        self.model = model
        self.background: list[threading.Thread] = []

    def pending(self) -> list[str]:
        """Takes every unpublished outbox event, as the publisher would."""
        with psycopg.connect(self.dsns.admin, autocommit=True) as conn:
            rows = conn.execute("UPDATE synthetic_outbox.events SET published_at = clock_timestamp() "
                                "WHERE published_at IS NULL RETURNING args").fetchall()
        return [args[0] for (args,) in rows]

    def deliver_all(self) -> None:
        for execution_id in self.pending():
            bootstrap.container.process_execution.execute(execution_id)

    def deliver_in_background(self) -> None:
        thread = threading.Thread(target=self.deliver_all, daemon=True)
        thread.start()
        self.background.append(thread)

    def join(self, timeout: float = 30) -> None:
        for thread in self.background:
            thread.join(timeout)
            assert not thread.is_alive(), "execution still running"


@contextmanager
def local(dsns: Dsns, *, app_url: str | None = None, engine_kw: dict | None = None, query_max_rows: int = 10_000,
          query_max_bytes: int = 1_048_576, **limits) -> Iterator[Local]:
    """The dev API with bootstrap configured on the test database. Keyword
    arguments other than the analytics limits and engine options are Limits."""
    app, reader = engine(app_url or dsns.app, **(engine_kw or {})), engine(dsns.reader)
    model = RecordingModel()
    batches = SyntheticBatches(app)
    previous = bootstrap.container
    bootstrap.configure(session_factory=sessionmaker(app), enqueue=enqueue_execution,
                        readable_batches=batches.readable, existing_batches=batches.existing,
                        analytics=ScopedSqlAnalytics(app, reader, Catalog.load(CATALOG), max_rows=query_max_rows,
                                                     max_bytes=query_max_bytes),
                        complete=model.complete, limits=Limits(**limits))
    api = Local(TestClient(create_app()), dsns, model)
    try:
        yield api
        api.join()
    finally:
        bootstrap.container = previous
        app.dispose()
        reader.dispose()
