"""The distributed stack in one event loop, for end-to-end tests:

  assistant-api (ASGI, httpx) -> synthetic outbox -> outbox publisher
  -> real RabbitMQ -> assistant-worker(s) -> PostgreSQL

Each Stack uses its own exchange and queues, deleted at the end. Every API
response body is validated against openapi.yaml.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager

import httpx
from psycopg_pool import AsyncConnectionPool

from app.bootstrap import ApiContainer, WorkerContainer
from app.config import Settings
from app.infra.broker import Broker
from app.infra.scripted import ScriptedProvider
from app.main import create_app
from app.worker import Worker
from synthetic.outbox_publisher import OutboxPublisher
from tests.conftest import AMQP_URL, Dsns, make_settings
from tests.test_contract import validator

TERMINAL = {"completed", "failed", "cancelled"}
USER1, USER2 = "synthetic-user-1", "synthetic-user-2"


class CountingProvider(ScriptedProvider):
    """The scripted model, counting calls (no inference may repeat) and calls in flight."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.active = 0

    async def complete(self, messages, *, timeout):
        self.calls.append(messages[-1]["content"])
        self.active += 1
        try:
            return await super().complete(messages, timeout=timeout)
        finally:
            self.active -= 1


class Api:
    def __init__(self, client: httpx.AsyncClient, stack: "Stack"):
        self.client = client
        self.stack = stack

    async def call(self, method: str, path: str, schema: str | None, user: str = USER1, **kw) -> httpx.Response:
        headers = {"X-Lumen-Dev-User": user, **kw.pop("headers", {})}
        response = await self.client.request(method, path, headers=headers, **kw)
        if response.status_code >= 400:
            assert not list(validator("Error").iter_errors(response.json())), response.text
        elif schema:
            errors = list(validator(schema).iter_errors(response.json()))
            assert not errors, [e.message for e in errors]
        return response

    async def conversation(self, user=USER1) -> str:
        r = await self.call("POST", "/assistant/conversations", "Conversation", user, json={})
        assert r.status_code == 201
        return r.json()["id"]

    async def submit(self, cid, content, mode="graph", batches=("batch-0419",), user=USER1, key=None) -> httpx.Response:
        return await self.call("POST", f"/assistant/conversations/{cid}/messages", "Execution", user,
                               json={"mode": mode, "content": content, "batch_ids": list(batches)},
                               headers={"Idempotency-Key": key or str(uuid.uuid4())})

    async def execution(self, execution_id, user=USER1) -> dict:
        return (await self.call("GET", f"/assistant/executions/{execution_id}", "Execution", user)).json()

    async def wait(self, execution_id, user=USER1, timeout=15.0, until=TERMINAL) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            found = await self.execution(execution_id, user)
            if found["status"] in until:
                return found
            assert asyncio.get_running_loop().time() < deadline, found
            await asyncio.sleep(0.05)

    async def ask(self, cid, content, mode="graph", batches=("batch-0419",), user=USER1) -> dict:
        r = await self.submit(cid, content, mode, batches, user)
        assert r.status_code == 202, r.text
        return await self.wait(r.json()["execution_id"], user)

    async def cancel(self, execution_id, user=USER1) -> dict:
        return (await self.call("POST", f"/assistant/executions/{execution_id}/cancel", "Execution", user)).json()

    async def session(self, cid, user=USER1) -> dict:
        r = await self.call("GET", f"/assistant/conversations/{cid}", "Session", user)
        assert r.status_code == 200
        return r.json()

    async def last_reply(self, cid, user=USER1) -> dict:
        return (await self.session(cid, user))["messages"][-1]


class Stack:
    def __init__(self, dsns: Dsns, **overrides):
        tag = uuid.uuid4().hex[:8]
        self.dsns = dsns
        values = {"rabbitmq_exchange": f"test.{tag}", "rabbitmq_queue": f"test.{tag}.executions",
                  "cancel_poll_s": 0.2, **overrides}
        self.settings = make_settings(dsns, **values)
        self.api: Api | None = None
        self._api_parts = None
        self.workers: dict[str, tuple[Worker, WorkerContainer, CountingProvider]] = {}
        self._publisher: tuple[asyncio.Task, AsyncConnectionPool, Broker] | None = None

    def broker(self, url: str | None = None) -> Broker:
        s = self.settings
        return Broker(url or AMQP_URL, s.rabbitmq_exchange, s.rabbitmq_queue, s.delivery_limit)

    def calls(self) -> int:
        return sum(len(p.calls) for _, _, p in self.workers.values())

    # assistant-api
    async def start_api(self, settings: Settings | None = None) -> Api:
        settings = settings or self.settings
        app = create_app(settings)
        container = await ApiContainer.open(settings)
        app.state.container = container  # ASGITransport does not run the lifespan
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self._api_parts = (client, container)
        self.api = Api(client, self)
        return self.api

    async def stop_api(self) -> None:
        client, container = self._api_parts
        await client.aclose()
        await container.close()
        self._api_parts = self.api = None

    # assistant-worker
    async def start_worker(self, name: str = "w1", **overrides) -> Worker:
        settings = self.settings.model_copy(update=overrides) if overrides else self.settings
        provider = CountingProvider()
        container = await WorkerContainer.open(settings, worker_id=name, provider=provider)
        self.workers[name] = (container.worker, container, provider)
        return container.worker

    async def stop_worker(self, name: str = "w1", *, crash: bool = False) -> None:
        await self.workers[name][1].close(crash=crash)

    def provider(self, name: str = "w1") -> CountingProvider:
        return self.workers[name][2]

    # synthetic outbox publisher
    async def start_publisher(self, url: str | None = None) -> None:
        pool = AsyncConnectionPool(self.dsns.publisher, min_size=1, max_size=2, open=False)
        await pool.open(wait=True)
        broker = Broker(url or AMQP_URL, "", "", 1)
        publisher = OutboxPublisher(pool, broker, poll_s=0.05, backoff_initial_s=0.1, backoff_max_s=0.5)
        self._publisher = (asyncio.create_task(publisher.run()), pool, broker)

    async def stop_publisher(self) -> None:
        task, pool, broker = self._publisher
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await broker.close()
        await pool.close()
        self._publisher = None

    async def close(self) -> None:
        if self.api is not None:
            await self.stop_api()
        if self._publisher is not None:
            await self.stop_publisher()
        for _, container, _ in list(self.workers.values()):
            if not container.db.app.closed:
                await container.close(crash=True)
        broker = self.broker()
        try:
            await broker.delete_topology()
        finally:
            await broker.close()


@asynccontextmanager
async def stack(dsns: Dsns, *, worker: bool = True, publisher: bool = True, **overrides):
    s = Stack(dsns, **overrides)
    try:
        await s.start_api()
        if worker:
            await s.start_worker()
        if publisher:
            await s.start_publisher()
        yield s
    finally:
        await s.close()
