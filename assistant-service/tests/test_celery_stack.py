"""The full local path with real processes: dev API -> synthetic outbox ->
outbox publisher -> RabbitMQ -> Celery worker (prefork) -> PostgreSQL, plus
Celery Beat for recovery. Covers what only real delivery can show: a worker
killed before or after the claim, and a duplicate message.

Needs ASSISTANT_TEST_ADMIN_URL and ASSISTANT_TEST_AMQP_URL (disposable).
"""

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict

from assistant.domain import LEASE_ERROR
from tests.conftest import ADMIN_URL, AMQP_URL, PASSWORDS, SERVICE, TEST_DB, needs_stack
from tests.stack import local

pytestmark = needs_stack

# Short enough to watch recovery, long enough for every step (Limits checks it).
LIMITS = ('{"lease_s": 4, "model_timeout_s": 2, "query_timeout_s": 2, "persist_attempts": 2, "db_attempt_s": 0.5, '
          '"persist_backoff_initial_s": 0.1, "persist_backoff_max_s": 0.1}')


def url(user: str, password: str) -> str:
    host = conninfo_to_dict(ADMIN_URL).get("host", "localhost")
    return f"postgresql://{user}:{password}@{host}/{TEST_DB}"


class Process:
    def __init__(self, name: str, *args: str, **env: str):
        self.log = Path(tempfile.mkstemp(prefix=f"{name}-", suffix=".log")[1])
        self.proc = subprocess.Popen(
            args, cwd=SERVICE, stdout=self.log.open("w"), stderr=subprocess.STDOUT, start_new_session=True,
            env={**os.environ, "ASSISTANT_BROKER_URL": AMQP_URL, "ASSISTANT_LIMITS": LIMITS,
                 "ASSISTANT_DATABASE_URL": url("assistant_app", PASSWORDS["app_password"]),
                 "ASSISTANT_READER_DATABASE_URL": url("assistant_reader", PASSWORDS["reader_password"]),
                 "ASSISTANT_OUTBOX_DATABASE_URL": url("synthetic_outbox_publisher", "publisher-test"), **env})

    def output(self) -> str:
        return self.log.read_text(errors="replace")

    def wait_for(self, text: str, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while text not in self.output():
            assert self.proc.poll() is None, self.output()
            assert time.monotonic() < deadline, f"{text!r} not seen:\n{self.output()}"
            time.sleep(0.1)

    def kill(self) -> None:
        """SIGKILL the whole process group: the parent and every prefork child."""
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait(10)


def worker(name: str, app: str = "dev.worker", **env: str) -> Process:
    p = Process(name, sys.executable, "-m", "celery", "-A", app, "worker", "--concurrency", "2", "--loglevel",
                "INFO", "-n", f"{name}@%h", "--without-gossip", "--without-mingle", **env)
    p.wait_for("ready.")
    return p


@pytest.fixture
def processes():
    started: list[Process] = []
    purge = Process("purge", sys.executable, "-m", "celery", "-A", "dev.worker", "purge", "-f")
    purge.proc.wait(30)
    yield started
    for p in started:
        p.kill()


@pytest.fixture
def api(dsns, processes):
    processes.append(Process("publisher", sys.executable, "-m", "dev.outbox_publisher"))
    with local(dsns) as a:
        yield a


def test_a_message_runs_through_the_outbox_rabbitmq_and_a_celery_worker(api, processes):
    processes.append(worker("w1"))
    cid = api.conversation()
    eid = api.submit(cid, "Plot mean latency by iteration").json()["execution_id"]
    assert api.wait(eid, timeout=30)["status"] == "completed"
    assert api.last_reply(cid)["content"]["artifacts"][0]["figure"]["data"][0]["y"] == [12.0, 15.0, 48.0]


def test_a_worker_killed_before_the_claim_is_redelivered_and_the_execution_runs(api, processes):
    slow = worker("w1", "tests.slow_claim_worker", TEST_CLAIM_DELAY_S="30")
    processes.append(slow)
    cid = api.conversation()
    eid = api.submit(cid, "Plot mean latency by iteration").json()["execution_id"]
    slow.wait_for(f"Task assistant.process_execution[{eid}] received")
    slow.kill()  # received, not claimed, not acknowledged
    assert api.execution(eid)["status"] == "queued"
    processes.append(worker("w2"))  # the broker redelivers the unacknowledged message
    assert api.wait(eid, timeout=30)["status"] == "completed"


def test_a_worker_killed_after_the_claim_never_reruns_and_recovery_fails_it(api, processes):
    first = worker("w1")
    processes.append(first)
    cid = api.conversation()
    eid = api.submit(cid, "Plot latency #wait").json()["execution_id"]  # the model pauses 1.5 s
    api.wait(eid, until={"running"})
    first.kill()  # claimed, mid-inference, not acknowledged
    second = worker("w2")
    processes.append(second)
    second.wait_for(f"{eid}: not queued, nothing to run")  # redelivered: skipped, never re-run
    assert api.execution(eid)["status"] == "running"
    processes.append(Process("beat", sys.executable, "-m", "celery", "-A", "dev.worker", "beat", "--schedule",
                             tempfile.mktemp(), ASSISTANT_RECOVERY_INTERVAL_S="1"))
    assert api.wait(eid, timeout=30) == {"execution_id": eid, "status": "failed", "error": LEASE_ERROR}
    assert api.last_reply(cid)["content"] == {"text": "", "artifacts": []}


def test_a_duplicate_message_after_completion_changes_nothing(api, processes, admin):
    w = worker("w1")
    processes.append(w)
    cid = api.conversation()
    eid = api.submit(cid, "Plot mean latency by iteration").json()["execution_id"]
    assert api.wait(eid, timeout=30)["status"] == "completed"
    before = api.last_reply(cid)
    admin.execute("INSERT INTO synthetic_outbox.events (task_id, task, args) "
                  "VALUES (%s || '-again', 'assistant.process_execution', jsonb_build_array(%s::text))", (eid, eid))
    w.wait_for(f"{eid}: not queued, nothing to run")
    assert api.last_reply(cid) == before
