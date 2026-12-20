"""RabbitMQ access. The only module that imports aio-pika.

Topology (declared when declare_topology is true; otherwise operations own it):

  exchange <rabbitmq_exchange> (direct, durable)
    -> queue <rabbitmq_queue> (quorum, durable), routing key = queue name
       x-delivery-limit: failed deliveries before dead-lettering
       x-dead-letter-strategy at-least-once (needs x-overflow reject-publish):
       a dead letter leaves the queue only after the dead-letter queue confirms it
  exchange <queue>.dlx (direct, durable)
    -> queue <queue>.dead (quorum, durable, no delivery limit)

Delivery limits on RabbitMQ 4.3 (verified on 4.3.9): basic.reject with requeue
and a consumer that disappears with the message unacked count toward
x-delivery-limit; basic.nack with requeue does not. Delivery.retry() therefore
uses basic.reject. Delivery.release() (basic.nack) is used only on the
dead-letter queue, which has no limit.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import aio_pika
from aio_pika.abc import AbstractIncomingMessage, AbstractRobustChannel, AbstractRobustConnection
from aio_pika.exceptions import AMQPError, DeliveryError

from ..config import Settings


class PublishFailed(Exception):
    """Not confirmed by the broker: unreachable, channel closed, or nacked."""


class Unroutable(PublishFailed):
    """Returned by the broker (mandatory): no queue is bound for the routing key."""


def execution_body(execution_id: str) -> bytes:
    return json.dumps({"execution_id": execution_id}).encode()


def parse_execution(body: bytes) -> str:
    """The execution id from a message body: a JSON object whose execution_id is
    a UUID string. ValueError for anything else."""
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise ValueError("malformed execution message: not JSON") from exc
    value = payload.get("execution_id") if isinstance(payload, dict) else None
    if not isinstance(value, str):
        raise ValueError("malformed execution message: execution_id must be a string")
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise ValueError("malformed execution message: execution_id is not a UUID") from exc


@dataclass
class Delivery:
    body: bytes
    delivery_count: int  # failed deliveries so far (x-delivery-count), 0 on the first
    _message: AbstractIncomingMessage

    async def ack(self) -> None:
        await self._message.ack()

    async def retry(self) -> None:
        """Requeue; counts toward the delivery limit, then dead-letters."""
        await self._message.reject(requeue=True)

    async def drop(self) -> None:
        """Dead-letter now (malformed message)."""
        await self._message.reject(requeue=False)

    async def release(self) -> None:
        """Requeue without counting (dead-letter queue only)."""
        await self._message.nack(requeue=True)


class Broker:
    def __init__(self, url: str, exchange: str, queue: str, delivery_limit: int, confirm_timeout_s: float = 10):
        self.url = url
        self.exchange = exchange
        self.queue = queue
        self.dead_exchange = f"{queue}.dlx"
        self.dead_queue = f"{queue}.dead"
        self.delivery_limit = delivery_limit
        self.confirm_timeout_s = confirm_timeout_s
        self._connection: AbstractRobustConnection | None = None
        self._publisher: AbstractRobustChannel | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "Broker":
        if not settings.rabbitmq_url:
            raise RuntimeError("ASSISTANT_RABBITMQ_URL is required")
        return cls(settings.rabbitmq_url.get_secret_value(), settings.rabbitmq_exchange,
                   settings.rabbitmq_queue, settings.delivery_limit)

    async def connect(self) -> None:
        if self._connection is None or self._connection.is_closed:
            self._connection = await aio_pika.connect_robust(self.url)

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
        self._connection = self._publisher = None

    async def declare(self) -> None:
        await self.connect()
        async with self._connection.channel() as channel:
            exchange = await channel.declare_exchange(self.exchange, aio_pika.ExchangeType.DIRECT, durable=True)
            dead_exchange = await channel.declare_exchange(self.dead_exchange, aio_pika.ExchangeType.DIRECT,
                                                           durable=True)
            dead = await channel.declare_queue(self.dead_queue, durable=True, arguments={
                "x-queue-type": "quorum", "x-delivery-limit": -1})
            await dead.bind(dead_exchange, routing_key=self.queue)
            queue = await channel.declare_queue(self.queue, durable=True, arguments={
                "x-queue-type": "quorum",
                "x-delivery-limit": self.delivery_limit,
                "x-dead-letter-exchange": self.dead_exchange,
                "x-dead-letter-routing-key": self.queue,
                "x-dead-letter-strategy": "at-least-once",
                "x-overflow": "reject-publish",
            })
            await queue.bind(exchange, routing_key=self.queue)

    async def delete_topology(self) -> None:
        """Tests only."""
        await self.connect()
        async with self._connection.channel() as channel:
            for queue in (self.queue, self.dead_queue):
                await channel.queue_delete(queue)
            for exchange in (self.exchange, self.dead_exchange):
                await channel.exchange_delete(exchange)

    async def consume(self, queue: str, prefetch: int) -> AsyncIterator[Delivery]:
        """Deliveries from queue with manual acknowledgement, until the connection closes."""
        await self.connect()
        channel = await self._connection.channel()
        await channel.set_qos(prefetch_count=prefetch)
        source = await channel.get_queue(queue, ensure=True)
        async with source.iterator() as messages:
            async for message in messages:
                count = message.headers.get("x-delivery-count") or 0
                yield Delivery(body=message.body, delivery_count=int(count), _message=message)

    async def publish(self, exchange: str, routing_key: str, body: bytes, message_id: str) -> None:
        """Persistent, mandatory, confirmed. Returns only after the broker confirms
        it was routed to a queue; raises Unroutable or PublishFailed otherwise."""
        try:
            await self.connect()
            if self._publisher is None or self._publisher.is_closed:
                self._publisher = await self._connection.channel(publisher_confirms=True, on_return_raises=True)
            target = await self._publisher.get_exchange(exchange, ensure=False)
            message = aio_pika.Message(body, delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                                       content_type="application/json", message_id=message_id)
            # A confirmation that never comes (broker restarting) is a failure, not a hang.
            await target.publish(message, routing_key=routing_key, mandatory=True, timeout=self.confirm_timeout_s)
        except DeliveryError as exc:
            frame = getattr(exc, "frame", None)
            if frame is not None and getattr(frame, "reply_code", None) == 312:
                raise Unroutable(f"unroutable: {exchange} -> {routing_key}") from exc
            raise PublishFailed(f"not confirmed: {exc}") from exc
        except (AMQPError, ConnectionError, OSError, RuntimeError, asyncio.TimeoutError) as exc:
            self._publisher = None
            raise PublishFailed(f"broker unavailable: {type(exc).__name__}") from exc
