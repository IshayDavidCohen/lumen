"""SYNTHETIC: local stand-in for the existing production outbox publisher.

    python -m synthetic.outbox_publisher

Production already runs its own publisher; this one exists so the local stack
and the tests behave the same way. It is not copied into the runtime image.

Each pass locks a batch of unpublished events (FOR UPDATE SKIP LOCKED, so
several publishers can run), publishes each as a persistent, mandatory message
and waits for the publisher confirmation. An event is marked published only
after the broker confirms it was routed to a queue. If the broker is down, the
message is nacked, or it is returned as unroutable (no queue bound yet),
the event stays pending with capped exponential backoff and is retried.
Delivery is at least once: the worker handles duplicates.

Environment: ASSISTANT_OUTBOX_DATABASE_URL (synthetic_outbox_publisher),
ASSISTANT_RABBITMQ_URL.
"""

import asyncio
import json
import logging
import os
import signal

from psycopg import AsyncConnection, OperationalError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from app.config import backoff
from app.infra.broker import Broker, PublishFailed

log = logging.getLogger(__name__)


class OutboxPublisher:
    def __init__(self, pool: AsyncConnectionPool, broker: Broker, *, batch: int = 50, poll_s: float = 0.2,
                 backoff_initial_s: float = 0.5, backoff_max_s: float = 30):
        self._pool = pool
        self._broker = broker
        self._batch = batch
        self._poll_s = poll_s
        self._backoff_initial_s = backoff_initial_s
        self._backoff_max_s = backoff_max_s

    async def publish_pending(self) -> int:
        """One pass. Returns how many events were published."""
        published = 0
        async with self._pool.connection() as conn, conn.transaction():
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT id, message_id, exchange, routing_key, payload, attempts FROM synthetic_outbox.events "
                "WHERE published_at IS NULL AND next_attempt_at <= clock_timestamp() "
                "ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED", (self._batch,))
            for event in await cur.fetchall():
                try:
                    await self._broker.publish(event["exchange"], event["routing_key"],
                                               json.dumps(event["payload"]).encode(), event["message_id"])
                except PublishFailed as exc:
                    await self._retry_later(conn, event, str(exc))
                else:
                    await conn.execute("UPDATE synthetic_outbox.events SET published_at = clock_timestamp(), "
                                       "last_error = NULL WHERE id = %s", (event["id"],))
                    published += 1
        return published

    async def _retry_later(self, conn: AsyncConnection, event: dict, error: str) -> None:
        delay = backoff(event["attempts"], self._backoff_initial_s, self._backoff_max_s)
        log.warning("event %s not published (%s); retrying in %.1f s", event["message_id"], error, delay)
        await conn.execute(
            "UPDATE synthetic_outbox.events SET attempts = attempts + 1, last_error = %s, "
            "next_attempt_at = clock_timestamp() + make_interval(secs => %s) WHERE id = %s",
            (error, delay, event["id"]))

    async def run(self) -> None:
        failures = 0
        while True:
            try:
                published = await self.publish_pending()
                failures = 0
            except (OperationalError, PoolTimeout) as exc:
                failures += 1
                delay = backoff(failures, self._backoff_initial_s, self._backoff_max_s)
                log.warning("outbox database unavailable (%s); retrying in %.1f s", type(exc).__name__, delay)
                await asyncio.sleep(delay)
                continue
            if not published:
                await asyncio.sleep(self._poll_s)


async def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    pool = AsyncConnectionPool(os.environ["ASSISTANT_OUTBOX_DATABASE_URL"], min_size=1, max_size=2, open=False)
    await pool.open(wait=True, timeout=30)
    broker = Broker(os.environ["ASSISTANT_RABBITMQ_URL"], "", "", 1)  # publishes to each event's exchange
    task = asyncio.create_task(OutboxPublisher(pool, broker).run())
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    await stop.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await broker.close()
    await pool.close()


if __name__ == "__main__":
    asyncio.run(_main())
