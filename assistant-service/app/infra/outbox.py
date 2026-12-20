"""Transactional outbox adapter (ARCHITECTURE.md, Execution distribution).

The submit transaction calls Outbox.add on its own connection, so the user
message, the queued reply and the event commit or roll back together. A
separate publisher (not this service) sends committed events to RabbitMQ.

Production uses the existing outbox. Its schema and API are confirmed in M5;
replace SyntheticOutbox then. Nothing else depends on how events are stored.
"""

import json
from typing import Any, Protocol

from psycopg import AsyncConnection

from ..config import Settings


class Outbox(Protocol):
    async def add(self, conn: AsyncConnection, *, exchange: str, routing_key: str,
                  payload: dict[str, Any], message_id: str) -> None:
        """Record one event inside the caller's open transaction."""


class SyntheticOutbox:
    """Local stand-in: synthetic_outbox.events (synthetic/outbox.sql), published by
    synthetic/outbox_publisher.py. Not part of the deployment migrations."""

    async def add(self, conn: AsyncConnection, *, exchange: str, routing_key: str,
                  payload: dict[str, Any], message_id: str) -> None:
        await conn.execute(
            "INSERT INTO synthetic_outbox.events (message_id, exchange, routing_key, payload) "
            "VALUES (%s, %s, %s, %s)", (message_id, exchange, routing_key, json.dumps(payload)))


def make_outbox(settings: Settings) -> Outbox:
    if settings.outbox == "synthetic":
        return SyntheticOutbox()
    raise ValueError(f"Unknown outbox: {settings.outbox}")
