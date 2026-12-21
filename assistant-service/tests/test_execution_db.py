"""Storage and execution against real PostgreSQL, without HTTP, broker or Celery:
the use cases called directly, an in-memory model, and the reference analytics.

Covers submission atomicity with the outbox, claim fencing (duplicate and
concurrent deliveries), cancellation and lease expiry against late writes,
periodic recovery, save retries, revoked access and history filtering.
"""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from assistant.application.conversations import ConversationService
from assistant.application.process_execution import UNEXPECTED, ProcessExecution
from assistant.domain import LEASE_ERROR, UNDELIVERABLE_ERROR, Conflict, Invalid, Limits, Unavailable
from assistant.infrastructure.repository import Repository
from dev.wiring import PROCESS_TASK, SyntheticBatches, enqueue_execution
from tests.conftest import needs_db
from tests.fakes import Model

pytestmark = needs_db

USER = "synthetic-user-1"
SQL = "SELECT batch_id, iteration, avg(latency_ms) AS mean_ms FROM analysis_a GROUP BY 1, 2 ORDER BY 1, 2"
FIGURE = {"data": [{"type": "bar", "x": "$iteration", "y": "$mean_ms", "group": "$batch_id"}]}
GRAPH = {"action": "query_and_plot", "sql": SQL, "figure": FIGURE}
FINAL = {"action": "final_answer", "content": "Done."}
SHORT = dict(model_timeout_s=0.2, query_timeout_s=0.2, persist_attempts=2, db_attempt_s=0.2,
             persist_backoff_initial_s=0.05, persist_backoff_max_s=0.05, lease_s=1)


class Env:
    def __init__(self, app_engine, analytics, enqueue=enqueue_execution, **limits):
        self.limits = Limits(**limits)
        self.repo = Repository(sessionmaker(app_engine), enqueue, self.limits.lease_s)
        self.batches = SyntheticBatches(app_engine)
        self.service = ConversationService(self.repo, self.batches.readable, self.batches.existing,
                                           self.limits.title_max_chars)
        self.analytics = analytics

    def submit(self, text="Plot mean latency by iteration", mode="graph", batches=("batch-0419",), cid=None):
        cid = cid or self.service.create_conversation(USER, None)["id"]
        execution, created = self.service.submit(USER, cid, mode, text, list(batches), uuid.uuid4())
        assert created
        return cid, execution["execution_id"]

    def process(self, model, eid, **kw):
        worker = ProcessExecution(self.repo, kw.get("analytics", self.analytics), model, self.batches.readable,
                                  self.limits)
        return worker.execute(eid)

    def state(self, eid):
        return self.service.get_execution(USER, eid)

    def reply(self, cid):
        return self.service.get_session(USER, cid)["messages"][-1]["content"]


@pytest.fixture
def env(app_engine, analytics):
    return Env(app_engine, analytics)


def events(admin):
    return admin.execute("SELECT task_id, task, args FROM synthetic_outbox.events ORDER BY id").fetchall()


# ── Submission ──

def test_submit_writes_the_turn_and_its_event_then_the_worker_completes_it(env, admin):
    cid, eid = env.submit()
    assert events(admin) == [(eid, PROCESS_TASK, [eid])]
    assert env.state(eid) == {"execution_id": eid, "status": "queued"}
    assert env.process(Model(GRAPH), eid) == "completed"
    chart, = env.reply(cid)["artifacts"]
    assert chart["figure"]["data"][0]["y"] == [12.0, 15.0, 48.0]
    assert env.service.get_session(USER, cid)["conversation"]["title"] == "Plot mean latency by iteration"


def test_an_outbox_failure_rolls_back_the_submission(app_engine, analytics, admin):
    def broken(session, execution_id):
        raise RuntimeError("outbox unavailable")

    env = Env(app_engine, analytics, enqueue=broken)
    cid = env.service.create_conversation(USER, None)["id"]
    with pytest.raises(RuntimeError):
        env.service.submit(USER, cid, "graph", "Plot it", ["batch-0419"], uuid.uuid4())
    assert admin.execute("SELECT count(*) FROM assistant.messages").fetchone() == (0,)
    assert env.service.get_session(USER, cid)["conversation"]["title"] == "New conversation"
    assert events(admin) == []


def test_idempotent_replay_a_reused_key_and_one_active_reply(env):
    cid = env.service.create_conversation(USER, None)["id"]
    key = uuid.uuid4()
    first, created = env.service.submit(USER, cid, "graph", "Plot it", ["batch-0419"], key)
    again, created_again = env.service.submit(USER, cid, "graph", "Plot it", ["batch-0419"], key)
    assert created and not created_again and again == first
    with pytest.raises(Invalid, match="already used"):
        env.service.submit(USER, cid, "graph", "Something else", ["batch-0419"], key)
    with pytest.raises(Conflict, match="still running"):
        env.service.submit(USER, cid, "graph", "Another", ["batch-0419"], uuid.uuid4())


def test_identical_concurrent_submissions_make_one_execution_and_one_event(env, admin):
    cid = env.service.create_conversation(USER, None)["id"]
    key = uuid.uuid4()
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda _: env.service.submit(USER, cid, "graph", "Plot", ["batch-0419"], key),
                                range(6)))
    assert len({r[0]["execution_id"] for r in results}) == 1 and sum(r[1] for r in results) == 1
    assert len(events(admin)) == 1


# ── Claims: duplicates never repeat a run ──

def test_a_duplicate_delivery_cannot_repeat_a_completed_run(env):
    cid, eid = env.submit()
    model = Model(GRAPH)
    assert env.process(model, eid) == "completed"
    assert env.process(model, eid) == "skipped"
    assert len(model.seen) == 1


def test_concurrent_deliveries_claim_once(env):
    cid, eid = env.submit()

    def slow(messages, timeout_s):
        time.sleep(0.3)
        return Model(GRAPH)(messages, timeout_s)

    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(lambda _: env.process(slow, eid), range(4)))
    assert sorted(outcomes) == ["completed", "skipped", "skipped", "skipped"]


def test_cancel_while_queued_never_runs(env):
    cid, eid = env.submit()
    env.service.cancel(USER, eid)
    model = Model(GRAPH)
    assert env.process(model, eid) == "skipped" and model.seen == []
    assert env.state(eid)["status"] == "cancelled"


# ── Cancellation and leases win over late writes ──

def test_cancellation_during_inference_wins_over_the_late_reply(env):
    cid, eid = env.submit()

    def cancelled_meanwhile(messages, timeout_s):
        env.service.cancel(USER, eid)  # the user presses Stop while the model is thinking
        return Model(GRAPH)(messages, timeout_s)

    assert env.process(cancelled_meanwhile, eid) == "stopped"
    assert env.state(eid) == {"execution_id": eid, "status": "cancelled"}
    assert env.reply(cid) == {"text": "", "artifacts": []}


def test_cancellation_during_a_query_stops_at_the_next_checkpoint(env, analytics):
    cid, eid = env.submit("Compare", mode="analyze")
    model = Model({"action": "execute_sql", "sql": SQL}, FINAL)
    real_run = analytics.run

    def run_then_cancel(*args):
        env.service.cancel(USER, eid)
        return real_run(*args)

    analytics.run = run_then_cancel
    assert env.process(model, eid) == "stopped"
    assert len(model.seen) == 1  # the second model call never happened
    assert env.state(eid)["status"] == "cancelled"


def test_an_expired_lease_fences_the_stale_worker_and_recovery_fails_it(app_engine, analytics):
    env = Env(app_engine, analytics, **SHORT)
    cid, eid = env.submit()

    def hangs_past_the_lease(messages, timeout_s):
        time.sleep(1.3)  # a stuck call outlives its own timeout and the 1 s lease
        return Model(GRAPH)(messages, timeout_s)

    assert env.process(hangs_past_the_lease, eid) == "stopped"  # the save was fenced out
    assert env.state(eid)["status"] == "running"
    assert env.repo.expire_stale(env.limits.queued_timeout_s) == (1, 0)
    assert env.state(eid) == {"execution_id": eid, "status": "failed", "error": LEASE_ERROR}
    assert env.reply(cid) == {"text": "", "artifacts": []}
    assert env.repo.expire_stale(env.limits.queued_timeout_s) == (0, 0)  # idempotent


def test_recovery_fails_an_execution_no_worker_started(env, admin):
    cid, eid = env.submit()
    assert env.repo.expire_stale(env.limits.queued_timeout_s) == (0, 0)  # young: left alone
    admin.execute("UPDATE assistant.messages SET created_at = now() - interval '11 minutes' "
                  "WHERE execution_id = %s", (eid,))
    assert env.repo.expire_stale(env.limits.queued_timeout_s) == (0, 1)
    assert env.state(eid) == {"execution_id": eid, "status": "failed", "error": UNDELIVERABLE_ERROR}
    model = Model(GRAPH)
    assert env.process(model, eid) == "skipped" and model.seen == []  # a late delivery runs nothing


def test_every_checkpoint_renews_the_lease(app_engine, analytics, admin):
    env = Env(app_engine, analytics, **SHORT)
    cid, eid = env.submit("Compare", mode="analyze")
    steps = [{"action": "execute_sql", "sql": SQL}, {"action": "execute_sql", "sql": SQL + " LIMIT 5"}, FINAL]

    def thoughtful(messages, timeout_s):
        time.sleep(0.4)  # 4 x 0.4 s > the 1 s lease, but each step is far shorter
        return Model(steps.pop(0))(messages, timeout_s)

    assert env.process(thoughtful, eid) == "completed"


# ── The final save ──

def wrap_complete(env, behaviour):
    real, calls = env.repo.complete, []

    def wrapped(*args):
        calls.append(1)
        return behaviour(len(calls), real, *args)

    env.repo.complete = wrapped
    return calls


def test_a_transient_outage_while_saving_is_retried_without_repeating_inference(env):
    cid, eid = env.submit()

    def fails_once(n, real, *args):
        if n == 1:
            raise Unavailable("connection lost")
        return real(*args)

    calls = wrap_complete(env, fails_once)
    model = Model(GRAPH)
    assert env.process(model, eid) == "completed"
    assert len(calls) == 2 and len(model.seen) == 1


def test_an_ambiguous_commit_is_resolved_as_written(env):
    cid, eid = env.submit()

    def committed_then_lost(n, real, *args):
        result = real(*args)
        if n == 1:
            raise Unavailable("server closed the connection unexpectedly")
        return result

    calls = wrap_complete(env, committed_then_lost)
    assert env.process(Model(GRAPH), eid) == "completed"
    assert len(calls) == 2 and env.state(eid)["status"] == "completed"


def test_cancellation_during_save_retries_wins(env):
    cid, eid = env.submit()

    def cancelled_meanwhile(n, real, *args):
        if n == 1:
            env.service.cancel(USER, eid)
            raise Unavailable("connection lost")
        return real(*args)

    wrap_complete(env, cancelled_meanwhile)
    assert env.process(Model(GRAPH), eid) == "stopped"
    assert env.state(eid)["status"] == "cancelled" and env.reply(cid) == {"text": "", "artifacts": []}


def test_save_retries_are_bounded_then_recovery_fails_it(app_engine, analytics):
    env = Env(app_engine, analytics, **SHORT)
    cid, eid = env.submit()
    calls = wrap_complete(env, lambda n, real, *args: (_ for _ in ()).throw(Unavailable("connection lost")))
    assert env.process(Model(GRAPH), eid) == "unsaved"
    assert len(calls) == env.limits.persist_attempts
    time.sleep(1.1)
    assert env.repo.expire_stale(env.limits.queued_timeout_s) == (1, 0)
    assert env.state(eid)["error"] == LEASE_ERROR


# ── Failures, access and history ──

def test_an_unexpected_error_fails_the_execution_at_once(env, analytics):
    cid, eid = env.submit()

    def broken(batch_ids):
        raise RuntimeError("bug")

    analytics.load_context = broken
    assert env.process(Model(GRAPH), eid) == "failed"
    assert env.state(eid) == {"execution_id": eid, "status": "failed", "error": UNEXPECTED}


def test_access_revoked_before_the_run_fails_it(env, admin):
    cid, eid = env.submit()
    admin.execute("DELETE FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = 'batch-0419'", (USER,))
    model = Model(GRAPH)
    assert env.process(model, eid) == "failed" and model.seen == []
    assert admin.execute("SELECT error FROM assistant.messages WHERE execution_id = %s AND role = 'assistant'",
                         (eid,)).fetchone() == ("You no longer have access to batch-0419.",)


def test_the_model_never_sees_turns_the_user_can_no_longer_read(env, admin):
    cid, first = env.submit("Plot batch 0419 latency")
    env.process(Model(GRAPH), first)
    _, second = env.submit("What about 0420?", batches=("batch-0420",), cid=cid)
    env.process(Model(GRAPH), second)
    _, third = env.submit("And now?", batches=("batch-0420",), cid=cid)
    admin.execute("DELETE FROM synthetic_auth.batch_access WHERE user_id = %s AND batch_id = 'batch-0419'", (USER,))
    model = Model(GRAPH)
    assert env.process(model, third) == "completed"
    prompt = "\n".join(m["content"] for m in model.seen[0])
    assert "What about 0420?" in prompt and "Plot batch 0419 latency" not in prompt


def test_an_unreachable_database_is_unavailable(analytics):
    dead = create_engine("postgresql+psycopg://x:y@127.0.0.1:1/none", connect_args={"connect_timeout": 1})
    env = Env(dead, analytics)
    with pytest.raises(Unavailable):
        env.service.list_conversations(USER)
    with pytest.raises(Unavailable):
        env.repo.expire_stale(600)
