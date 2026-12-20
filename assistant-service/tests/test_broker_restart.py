"""An actual RabbitMQ restart while workers are connected, with executions
running, queued in RabbitMQ and still in the outbox.

Opt-in: restarts the broker container through the Docker Engine API, so it
needs a disposable broker container (ASSISTANT_TEST_BROKER_CONTAINER) and the
Docker socket mounted at /var/run/docker.sock. See README, "Run the tests".
"""

import asyncio
import os

import httpx
import pytest

from tests.conftest import needs_stack
from tests.stack import stack
from tests.test_distributed import GRAPH, outbox, ready_messages

CONTAINER = os.environ.get("ASSISTANT_TEST_BROKER_CONTAINER")
SOCKET = "/var/run/docker.sock"

pytestmark = [needs_stack, pytest.mark.skipif(not (CONTAINER and os.path.exists(SOCKET)),
                                              reason="ASSISTANT_TEST_BROKER_CONTAINER or Docker socket not available")]


async def restart_broker() -> None:
    transport = httpx.AsyncHTTPTransport(uds=SOCKET)
    async with httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=120) as docker:
        r = await docker.post(f"/containers/{CONTAINER}/restart", params={"t": 10})
        assert r.status_code == 204, r.text


async def consumers(s) -> int:
    import aio_pika

    from tests.conftest import AMQP_URL

    connection = await aio_pika.connect(AMQP_URL)
    async with connection:
        channel = await connection.channel()
        return (await channel.declare_queue(s.settings.rabbitmq_queue, passive=True)).declaration_result.consumer_count


async def test_rabbitmq_restart_with_running_queued_and_unpublished_executions(dsns, admin):
    async with stack(dsns, worker=False) as s:
        for name in ("w1", "w2"):
            await s.start_worker(name, max_concurrent_executions=2, worker_prefetch=2)
        api = s.api

        async def submit(content: str) -> str:
            cid = await api.conversation()
            r = await api.submit(cid, content)
            assert r.status_code == 202
            return r.json()["execution_id"]

        running = [await submit(f"{GRAPH} #hold") for _ in range(4)]  # fills both workers (20 s each)
        for eid in running:
            await api.wait(eid, until={"running"})
        queued = [await submit(GRAPH) for _ in range(3)]
        for _ in range(50):
            if await ready_messages(s) == 3:
                break
            await asyncio.sleep(0.1)
        assert await ready_messages(s) == 3  # waiting in RabbitMQ

        restart = asyncio.create_task(restart_broker())
        await asyncio.sleep(1)  # the broker is stopping
        unpublished = [await submit(GRAPH) for _ in range(2)]  # 202 while the broker is down
        await restart

        everything = running + queued + unpublished
        for eid in everything:
            assert (await api.wait(eid, timeout=90))["status"] == "completed", eid
        assert s.calls() == len(everything)  # every investigation ran exactly once
        assert all(published for _, _, published in outbox(admin))
        assert await consumers(s) == 2  # both workers consume again
        for _ in range(50):  # the requeued copies of the running ones are acked as duplicates
            if await ready_messages(s) == 0:
                break
            await asyncio.sleep(0.2)
        stranded = admin.execute("SELECT count(*) FROM assistant.messages WHERE role = 'assistant' "
                                 "AND status IN ('queued', 'running')").fetchone()
        assert stranded == (0,)
        for name in ("w1", "w2"):
            await s.stop_worker(name, crash=True)
        assert await ready_messages(s) == 0
        assert await ready_messages(s, s.settings.rabbitmq_queue + ".dead") == 0
