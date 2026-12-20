"""Distributed execution (M2.5) against real PostgreSQL and RabbitMQ 4.3:
restarts, crashes, duplicate deliveries, the outbox, leases and fencing,
cancellation and database outages. See ARCHITECTURE.md, Execution distribution.
"""

import asyncio
import time

import aio_pika
import psycopg
import pytest
from pydantic import SecretStr

from app.domain.errors import Unavailable
from app.domain.models import LEASE_ERROR, UNDELIVERABLE_ERROR, Job, Outcome
from app.infra import broker as broker_module
from app.infra.broker import execution_body
from tests.conftest import AMQP_URL, needs_stack
from tests.stack import Stack, stack

pytestmark = needs_stack

GRAPH = "Plot mean latency by iteration"  # one model call (query_and_plot)


async def ready_messages(s: Stack, queue: str | None = None) -> int:
    """Messages waiting in the queue. Unacked ones count once their consumer is gone."""
    connection = await aio_pika.connect(AMQP_URL)
    async with connection:
        channel = await connection.channel()
        declared = await channel.declare_queue(queue or s.settings.rabbitmq_queue, passive=True)
        return declared.declaration_result.message_count


async def running_execution(s: Stack, content: str, **kw) -> tuple[str, str]:
    cid = await s.api.conversation()
    r = await s.api.submit(cid, content, **kw)
    assert r.status_code == 202
    eid = r.json()["execution_id"]
    await s.api.wait(eid, until={"running"})
    return cid, eid


def row(admin: psycopg.Connection, eid: str) -> tuple:
    return admin.execute(
        "SELECT status, error, worker_id, claim_token, lease_expires_at FROM assistant.messages "
        "WHERE execution_id = %s AND role = 'assistant'", (eid,)).fetchone()


def outbox(admin: psycopg.Connection) -> list[tuple]:
    return admin.execute("SELECT attempts, last_error, published_at IS NOT NULL FROM synthetic_outbox.events "
                         "ORDER BY id").fetchall()


# ── Restarts and crashes ──

async def test_api_restart_during_an_active_investigation(dsns):
    async with stack(dsns) as s:
        cid, eid = await running_execution(s, f"{GRAPH} #wait")
        await s.stop_api()  # the worker carries on
        await s.start_api()
        assert (await s.api.wait(eid))["status"] == "completed"
        assert (await s.api.last_reply(cid))["content"]["artifacts"][0]["batch_ids"] == ["batch-0419"]


async def test_worker_crash_before_completion_fails_once_the_lease_expires(dsns, admin):
    async with stack(dsns, lease_s=2, lease_renew_s=0.5, sweep_interval_s=0.5) as s:
        _, eid = await running_execution(s, "#slow")
        await s.stop_worker("w1", crash=True)  # no write, no ack: the message is redelivered
        await s.start_worker("w2")
        assert (await s.api.wait(eid)) == {"execution_id": eid, "status": "failed", "error": LEASE_ERROR}
        assert s.provider("w2").calls == []  # not re-run automatically
        await s.stop_worker("w2", crash=True)
        assert await ready_messages(s) == 0  # w2 acked the redelivery


async def test_worker_crash_after_persistence_before_ack(dsns, admin):
    async with stack(dsns) as s:
        persisted = asyncio.Event()

        async def hang(_: str, __) -> None:
            persisted.set()
            await asyncio.sleep(3600)

        s.workers["w1"][0].before_ack = hang
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        await asyncio.wait_for(persisted.wait(), 10)
        result = await s.api.last_reply(cid)
        await s.stop_worker("w1", crash=True)
        for _ in range(50):  # the broker requeues it once it notices the connection is gone
            if await ready_messages(s) == 1:
                break
            await asyncio.sleep(0.1)
        assert await ready_messages(s) == 1  # never acked
        await s.start_worker("w2")
        for _ in range(50):
            if await ready_messages(s) == 0:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)
        assert s.provider("w2").calls == []  # terminal: acked without inference
        assert (await s.api.execution(eid))["status"] == "completed"
        assert await s.api.last_reply(cid) == result
        await s.stop_worker("w2", crash=True)
        assert await ready_messages(s) == 0


async def test_duplicate_deliveries_run_once(dsns, admin):
    async with stack(dsns) as s:
        await s.start_worker("w2")
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        publisher = s.broker()
        for _ in range(3):  # duplicates, e.g. a publisher retry after a lost confirmation
            await publisher.publish(s.settings.rabbitmq_exchange, s.settings.rabbitmq_queue,
                                    execution_body(eid), eid)
        await publisher.close()
        assert (await s.api.wait(eid))["status"] == "completed"
        await asyncio.sleep(0.5)
        assert s.calls() == 1
        for name in ("w1", "w2"):
            await s.stop_worker(name, crash=True)
        assert await ready_messages(s) == 0


async def test_concurrent_workers_claim_the_same_execution_once(dsns):
    async with stack(dsns, worker=False, publisher=False) as s:
        workers = [await s.start_worker(f"w{i}") for i in range(4)]
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        outcomes = await asyncio.gather(*(w._store.claim(eid, w.worker_id) for w in workers for _ in range(3)))
        assert sum(isinstance(o, Job) for o in outcomes) == 1
        assert {o for o in outcomes if not isinstance(o, Job)} == {"running"}


async def test_a_duplicate_claim_needs_no_second_connection(dsns):
    async with stack(dsns, worker=False, publisher=False, worker_pool_max=1, pool_timeout_s=2) as s:
        worker = await s.start_worker()
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        assert isinstance(await worker._store.claim(eid, "first"), Job)
        assert await worker._store.claim(eid, "second") == "running"  # no pool timeout


async def test_multiple_workers_process_independent_conversations(dsns, admin):
    async with stack(dsns, worker=False) as s:
        for name in ("w1", "w2"):
            await s.start_worker(name, max_concurrent_executions=1, worker_prefetch=1)
        started = time.monotonic()
        submitted = []
        for _ in range(4):
            cid = await s.api.conversation()
            submitted.append((await s.api.submit(cid, f"{GRAPH} #wait")).json()["execution_id"])
        for eid in submitted:
            assert (await s.api.wait(eid, timeout=20))["status"] == "completed"
        assert time.monotonic() - started < 4 * 1.5  # in parallel, not one after another
        assert {row(admin, eid)[2] for eid in submitted} == {"w1", "w2"}


# ── Outbox ──

async def test_broker_unavailable_during_submission(dsns, admin):
    async with stack(dsns, publisher=False) as s:
        await s.start_publisher("amqp://guest:guest@broker.invalid/")
        cid = await s.api.conversation()
        r = await s.api.submit(cid, GRAPH)
        assert r.status_code == 202 and r.json()["status"] == "queued"  # committed regardless
        await asyncio.sleep(1)
        assert (await s.api.execution(r.json()["execution_id"]))["status"] == "queued"
        [(attempts, error, published)] = outbox(admin)
        assert attempts >= 1 and error.startswith("broker unavailable") and not published
        await s.stop_publisher()
        await s.start_publisher()  # the broker is back
        assert (await s.api.wait(r.json()["execution_id"]))["status"] == "completed"
        assert outbox(admin)[0][2]


async def test_outbox_publication_recovery_after_publisher_downtime(dsns, admin):
    async with stack(dsns, publisher=False) as s:
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        # A publisher that sent the event but died before marking it published:
        publisher = s.broker()
        await publisher.publish(s.settings.rabbitmq_exchange, s.settings.rabbitmq_queue, execution_body(eid), eid)
        await publisher.close()
        assert (await s.api.wait(eid))["status"] == "completed"
        assert outbox(admin) == [(0, None, False)]
        await s.start_publisher()  # restarts and sends it again
        for _ in range(50):
            if outbox(admin)[0][2]:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.5)
        assert outbox(admin)[0][2] and s.calls() == 1  # the duplicate ran nothing
        await s.stop_worker("w1", crash=True)
        assert await ready_messages(s) == 0


async def test_unroutable_publication_stays_pending_until_a_queue_is_bound(dsns, admin):
    async with stack(dsns, worker=False) as s:
        connection = await aio_pika.connect(AMQP_URL)
        async with connection:  # the exchange exists, nothing is bound to it yet
            channel = await connection.channel()
            await channel.declare_exchange(s.settings.rabbitmq_exchange, aio_pika.ExchangeType.DIRECT, durable=True)
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        await asyncio.sleep(1)
        [(attempts, error, published)] = outbox(admin)
        assert attempts >= 1 and error.startswith("unroutable") and not published
        assert (await s.api.execution(eid))["status"] == "queued"
        await s.start_worker()  # declares and binds the queue
        assert (await s.api.wait(eid))["status"] == "completed"
        assert outbox(admin)[0][2]


async def test_a_missing_exchange_is_retried(dsns, admin):
    async with stack(dsns, worker=False) as s:
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        await asyncio.sleep(1)
        [(attempts, error, published)] = outbox(admin)
        assert attempts >= 1 and not published, error
        await s.start_worker()
        assert (await s.api.wait(eid))["status"] == "completed"


# ── Leases and fencing ──

async def test_lease_expiry_before_the_sweep_fences_the_stale_worker(dsns, admin):
    async with stack(dsns, worker=False, publisher=False, lease_s=1, sweep_interval_s=3600) as s:
        worker = await s.start_worker()
        store = worker._store
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        job = await store.claim(eid, "stale")
        assert isinstance(job, Job) and await store.owns(job)
        await asyncio.sleep(1.2)  # expired; the sweep has not run
        before = row(admin, eid)
        assert before[0] == "running"
        assert not await store.renew(job)  # renewal after expiry never resurrects it
        assert not await store.owns(job)
        assert not await store.set_stage(job, "Reading data")
        assert not await store.complete(job, {"text": "late", "artifacts": []}, {})
        assert not await store.fail(job, "late")
        assert row(admin, eid) == before  # nothing changed, lease not extended
        assert await store.claim(eid, "other") == "expired"  # a redelivery fails it right away
        assert row(admin, eid)[:2] == ("failed", LEASE_ERROR)
        assert not await store.complete(job, {"text": "late", "artifacts": []}, {})


async def test_sweep_fails_expired_executions_without_new_messages(dsns, admin):
    async with stack(dsns, worker=False, publisher=False, lease_s=1, sweep_interval_s=0.3) as s:
        worker = await s.start_worker()
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        assert isinstance(await worker._store.claim(eid, "crashed"), Job)  # claimed, then nothing
        assert (await s.api.wait(eid, timeout=5))["error"] == LEASE_ERROR


async def test_a_worker_that_cannot_renew_in_time_stops_and_writes_nothing(dsns, admin):
    # Renewal slower than the lease: the lease lapses mid-run, as after a long pause.
    async with stack(dsns, worker=False, lease_s=1, lease_renew_s=5, sweep_interval_s=3600) as s:
        await s.start_worker()
        cid, eid = await running_execution(s, f"{GRAPH} #wait")
        assert (await s.api.wait(eid)) == {"execution_id": eid, "status": "failed", "error": LEASE_ERROR}
        await asyncio.sleep(1)
        assert s.provider().active == 0
        assert (await s.api.last_reply(cid))["content"]["artifacts"] == []


# ── Cancellation ──

async def test_cancel_while_queued_is_acked_without_processing(dsns):
    async with stack(dsns, worker=False) as s:
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        assert (await s.api.cancel(eid))["status"] == "cancelled"
        assert (await s.api.cancel(eid))["status"] == "cancelled"  # idempotent
        await asyncio.sleep(0.5)
        await s.start_worker()
        for _ in range(50):
            if await ready_messages(s) == 0:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)
        assert s.provider().calls == []
        assert (await s.api.execution(eid))["status"] == "cancelled"
        await s.stop_worker(crash=True)
        assert await ready_messages(s) == 0


async def test_cancel_during_inference_abandons_the_request(dsns):
    async with stack(dsns) as s:
        cid, eid = await running_execution(s, "#slow")
        await asyncio.sleep(0.3)
        assert s.provider().active == 1
        assert (await s.api.cancel(eid))["status"] == "cancelled"
        for _ in range(20):
            if s.provider().active == 0:
                break
            await asyncio.sleep(0.1)
        assert s.provider().active == 0
        assert (await s.api.execution(eid))["status"] == "cancelled"


# ── Database unavailability (worker) ──

@pytest.fixture
def outage(dsns, admin):
    """A worker login that can be cut off: inherits assistant_app's grants."""
    admin.execute("DROP ROLE IF EXISTS assistant_worker_test")
    admin.execute("CREATE ROLE assistant_worker_test LOGIN PASSWORD 'worker-test' IN ROLE assistant_app")
    url = psycopg.conninfo.make_conninfo(dsns.app, user="assistant_worker_test", password="worker-test")

    class Outage:
        settings = {"worker_database_url": SecretStr(url)}

        def begin(self) -> None:
            admin.execute("ALTER ROLE assistant_worker_test NOLOGIN")
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                          "WHERE usename = 'assistant_worker_test'")

        def end(self) -> None:
            admin.execute("ALTER ROLE assistant_worker_test LOGIN")

    yield Outage()
    admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'assistant_worker_test'")
    admin.execute("DROP ROLE IF EXISTS assistant_worker_test")


FAST_RETRY = {"pool_timeout_s": 0.3, "retry_backoff_initial_s": 0.1, "retry_backoff_max_s": 0.4}


async def test_short_database_outage_before_the_claim_is_ridden_out(dsns, outage):
    async with stack(dsns, worker=False, publisher=False, retry_hold_s=5, **FAST_RETRY) as s:
        await s.start_worker(**outage.settings)
        outage.begin()
        await s.start_publisher()
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        await asyncio.sleep(1.5)
        assert (await s.api.execution(eid))["status"] == "queued"
        outage.end()
        assert (await s.api.wait(eid))["status"] == "completed"


async def test_prolonged_database_outage_is_bounded_then_dead_lettered(dsns, outage, monkeypatch):
    requeues = []
    original = broker_module.Delivery.retry

    async def counting_retry(self):
        requeues.append(time.monotonic())
        await original(self)

    monkeypatch.setattr(broker_module.Delivery, "retry", counting_retry)
    async with stack(dsns, worker=False, publisher=False, retry_hold_s=0.5, delivery_limit=2, **FAST_RETRY) as s:
        await s.start_worker(**outage.settings)
        outage.begin()
        await s.start_publisher()
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        for _ in range(100):  # limit 2: three failed deliveries, then dead-lettered
            if len(requeues) >= 3:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1.5)
        assert len(requeues) == 3, requeues  # bounded: no hot requeue loop
        assert all(b - a >= 0.5 for a, b in zip(requeues, requeues[1:]))  # held and backed off each time
        assert await ready_messages(s) == 0
        assert (await s.api.execution(eid))["status"] == "queued"  # the dead letter waits for the database
        outage.end()
        assert (await s.api.wait(eid)) == {"execution_id": eid, "status": "failed", "error": UNDELIVERABLE_ERROR}
        await s.stop_worker(crash=True)
        assert await ready_messages(s, s.settings.rabbitmq_queue + ".dead") == 0  # acked after the transition


async def test_database_outage_while_running_stops_the_worker_and_the_sweep_recovers(dsns, outage):
    async with stack(dsns, worker=False, lease_s=1.5, lease_renew_s=0.3, sweep_interval_s=0.3, **FAST_RETRY) as s:
        await s.start_worker(**outage.settings)
        cid, eid = await running_execution(s, "#slow")
        outage.begin()
        await asyncio.sleep(2.5)  # past the lease: the worker stops by itself
        assert s.provider().active == 0
        assert (await s.api.execution(eid))["status"] == "running"  # nobody could write yet
        outage.end()
        assert (await s.api.wait(eid)) == {"execution_id": eid, "status": "failed", "error": LEASE_ERROR}


# ── Saving the result (bounded retries, no repeated inference) ──

def wrap_complete(s: Stack, wrapper):
    store = s.workers["w1"][0]._store
    real = store.complete
    calls = []

    async def complete(job, content, trace):
        calls.append(time.monotonic())
        return await wrapper(len(calls), real, job, content, trace)

    store.complete = complete  # the orchestrator shares this store
    return calls


async def test_a_real_database_outage_while_saving_the_result_is_retried(dsns, outage):
    # A retry window (about 4 s) comfortably longer than the 1 s outage plus the pool's reconnect.
    async with stack(dsns, worker=False, lease_s=10, persist_attempts=10,
                     **{**FAST_RETRY, "retry_backoff_max_s": 0.5}) as s:
        await s.start_worker(**outage.settings)

        async def first_during_outage(n, real, *args):
            if n == 1:
                outage.begin()
                asyncio.get_running_loop().call_later(1.0, outage.end)
            return await real(*args)

        calls = wrap_complete(s, first_during_outage)
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        assert (await s.api.wait(eid))["status"] == "completed"
        assert len(calls) >= 2 and s.calls() == 1  # retried; inference not repeated
        assert (await s.api.last_reply(cid))["content"]["artifacts"][0]["batch_ids"] == ["batch-0419"]


async def test_an_ambiguous_commit_is_resolved_idempotently(dsns, admin):
    # A slow monitor, so the retry itself meets the committed row (otherwise the
    # monitor sees the execution is no longer running and stops the run first).
    async with stack(dsns, cancel_poll_s=30) as s:
        async def committed_then_connection_lost(n, real, *args):
            result = await real(*args)
            if n == 1:
                assert result
                raise Unavailable("server closed the connection unexpectedly")
            return result

        calls = wrap_complete(s, committed_then_connection_lost)
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        assert (await s.api.wait(eid))["status"] == "completed"  # committed by the first attempt
        for _ in range(30):
            if len(calls) == 2:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)
        assert len(calls) == 2 and s.calls() == 1  # the retry found its own committed write
        assert row(admin, eid)[:2] == ("completed", None)


async def test_cancellation_during_save_retries_wins(dsns):
    async with stack(dsns, retry_backoff_initial_s=0.5) as s:
        async def cancelled_meanwhile(n, real, job, content, trace):
            if n == 1:
                await s.api.cancel(job.execution_id)
                raise Unavailable("connection lost")
            return await real(job, content, trace)

        wrap_complete(s, cancelled_meanwhile)
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        await asyncio.sleep(1.5)
        assert (await s.api.execution(eid))["status"] == "cancelled"
        assert (await s.api.last_reply(cid))["content"] == {"text": "", "artifacts": []}


async def test_an_expired_lease_during_save_retries_writes_nothing(dsns):
    async with stack(dsns, worker=False, lease_s=1, lease_renew_s=5, sweep_interval_s=3600,
                     retry_backoff_initial_s=0.4, retry_backoff_max_s=0.4) as s:
        await s.start_worker()

        async def fails_until_expired(n, real, *args):
            if n <= 3:
                raise Unavailable("connection lost")
            return await real(*args)

        wrap_complete(s, fails_until_expired)
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        assert (await s.api.wait(eid)) == {"execution_id": eid, "status": "failed", "error": LEASE_ERROR}
        await asyncio.sleep(1)
        assert (await s.api.last_reply(cid))["content"]["artifacts"] == []


async def test_save_retries_are_bounded_then_the_sweep_fails_it(dsns):
    async with stack(dsns, lease_s=1.5, lease_renew_s=0.3, sweep_interval_s=0.3, persist_attempts=3,
                     retry_backoff_initial_s=0.1, retry_backoff_max_s=0.1) as s:
        async def always_fails(n, real, *args):
            raise Unavailable("connection lost")

        calls = wrap_complete(s, always_fails)
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        assert (await s.api.wait(eid)) == {"execution_id": eid, "status": "failed", "error": LEASE_ERROR}
        assert len(calls) == 3 and s.calls() == 1



# ── Malformed deliveries and explicit outcomes ──

async def test_malformed_messages_are_dead_lettered_once_and_discarded(dsns, monkeypatch):
    from tests.test_protocol import MALFORMED

    drops = []
    original = broker_module.Delivery.drop

    async def counting_drop(self):
        drops.append(self.body)
        await original(self)

    monkeypatch.setattr(broker_module.Delivery, "drop", counting_drop)
    async with stack(dsns) as s:
        publisher = s.broker()
        for i, body in enumerate(MALFORMED):
            await publisher.publish(s.settings.rabbitmq_exchange, s.settings.rabbitmq_queue, body, f"bad-{i}")
        await publisher.close()
        cid = await s.api.conversation()
        assert (await s.api.ask(cid, GRAPH))["status"] == "completed"  # the next valid delivery runs
        await asyncio.sleep(0.5)
        assert sorted(drops) == sorted(MALFORMED)  # each dead-lettered exactly once
        await s.stop_worker(crash=True)
        assert await ready_messages(s) == 0
        assert await ready_messages(s, s.settings.rabbitmq_queue + ".dead") == 0  # discarded


def record_outcomes(s: Stack, name: str = "w1") -> list:
    outcomes = []

    async def record(_: str, outcome) -> None:
        outcomes.append(outcome)

    s.workers[name][0].before_ack = record
    return outcomes


async def test_outcomes_saved_and_lost(dsns):
    async with stack(dsns) as s:
        outcomes = record_outcomes(s)
        cid = await s.api.conversation()
        await s.api.ask(cid, GRAPH)
        _, eid = await running_execution(s, "#slow")
        await s.api.cancel(eid)
        for _ in range(30):
            if len(outcomes) == 2:
                break
            await asyncio.sleep(0.1)
        assert outcomes == [Outcome.SAVED, Outcome.LOST]


async def test_an_exception_before_the_stage_update_fails_the_execution_at_once(dsns):
    async with stack(dsns, sweep_interval_s=3600) as s:
        outcomes = record_outcomes(s)
        store = s.workers["w1"][0]._store

        async def broken(job, stage):
            raise RuntimeError("bug")

        store.set_stage = broken
        cid = await s.api.conversation()
        result = await s.api.ask(cid, GRAPH)
        assert result == {"execution_id": result["execution_id"], "status": "failed",
                          "error": "Something went wrong while preparing the reply."}  # no sweep needed
        assert s.calls() == 0 and outcomes == [Outcome.SAVED]


async def test_exhausted_save_retries_are_unsaved_and_left_to_the_sweep(dsns):
    async with stack(dsns, lease_s=1.5, lease_renew_s=0.3, sweep_interval_s=0.3, persist_attempts=2,
                     retry_backoff_initial_s=0.1, retry_backoff_max_s=0.1) as s:
        outcomes = record_outcomes(s)

        async def always_fails(n, real, *args):
            raise Unavailable("connection lost")

        wrap_complete(s, always_fails)
        cid = await s.api.conversation()
        eid = (await s.api.submit(cid, GRAPH)).json()["execution_id"]
        assert (await s.api.wait(eid))["error"] == LEASE_ERROR
        assert outcomes == [Outcome.UNSAVED] and s.calls() == 1  # acked; inference not repeated
