"""Conversation storage for assistant-api (assistant schema).

Every query is scoped to the owner. Rows come back as dicts; the conversation
service (application/conversations.py) applies titles, visibility and response
shapes. The rules that need the row lock (one active reply, idempotent replay,
the outbox event with the turn) are enforced here, in one transaction.
A lost or unreachable database raises Unavailable (database.connection).
"""

import json
import uuid
from typing import Any

from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from ..domain.errors import Conflict, Invalid, NotFound
from ..domain.models import ACTIVE
from .database import connection
from .etl_access import existing_batches
from .outbox import Outbox

CONVERSATION = "id, title, title_is_custom, updated_at"


class ConversationRepository:
    def __init__(self, pool: AsyncConnectionPool, outbox: Outbox, exchange: str, routing_key: str):
        self._pool = pool
        self._outbox = outbox
        self._exchange = exchange
        self._routing_key = routing_key

    async def listed(self, user: str) -> list[dict[str, Any]]:
        """Conversations with at least one message, most recent first; turns: each user turn's batch_ids."""
        async with connection(self._pool) as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT c.id, c.title, c.title_is_custom, c.updated_at, f.turns "
                "FROM assistant.conversations c "
                "CROSS JOIN LATERAL (SELECT jsonb_agg(m.batch_ids ORDER BY m.sequence) AS turns "
                "                    FROM assistant.messages m "
                "                    WHERE m.conversation_id = c.id AND m.role = 'user') f "
                "WHERE c.owner_id = %s AND f.turns IS NOT NULL ORDER BY c.updated_at DESC",
                (user,),
            )
            return await cur.fetchall()

    async def create(self, user: str, title: str, custom: bool) -> dict[str, Any]:
        async with connection(self._pool) as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "INSERT INTO assistant.conversations (id, owner_id, title, title_is_custom) VALUES (%s, %s, %s, %s) "
                f"RETURNING {CONVERSATION}", (uuid.uuid4(), user, title, custom))
            return await cur.fetchone()

    async def session(self, user: str, cid: uuid.UUID) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The conversation and all its messages, in order, each with its execution state."""
        async with connection(self._pool) as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                f"SELECT {CONVERSATION} FROM assistant.conversations WHERE id = %s AND owner_id = %s", (cid, user))
            conversation = await cur.fetchone()
            if conversation is None:
                raise NotFound("Conversation not found")
            await cur.execute(
                "SELECT m.id, m.role, m.mode, m.batch_ids, m.content, m.created_at, m.execution_id, "
                "       a.status, a.stage, a.error "
                "FROM assistant.messages m "
                "JOIN assistant.messages a ON a.execution_id = m.execution_id AND a.role = 'assistant' "
                "WHERE m.conversation_id = %s ORDER BY m.sequence", (cid,))
            return conversation, await cur.fetchall()

    async def rename(self, user: str, cid: uuid.UUID, title: str) -> dict[str, Any]:
        async with connection(self._pool) as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "UPDATE assistant.conversations SET title = %s, title_is_custom = true, updated_at = now() "
                f"WHERE id = %s AND owner_id = %s RETURNING {CONVERSATION}", (title, cid, user))
            row = await cur.fetchone()
        if row is None:
            raise NotFound("Conversation not found")
        return row

    async def delete(self, user: str, cid: uuid.UUID) -> None:
        async with connection(self._pool) as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT 1 FROM assistant.conversations WHERE id = %s AND owner_id = %s FOR UPDATE", (cid, user))
            if await cur.fetchone() is None:
                raise NotFound("Conversation not found")
            cur = await conn.execute(
                "SELECT 1 FROM assistant.messages WHERE conversation_id = %s AND role = 'assistant' "
                "AND status = ANY(%s)", (cid, list(ACTIVE)))
            if await cur.fetchone() is not None:
                raise Conflict("Stop the running reply before deleting this conversation")
            await conn.execute("DELETE FROM assistant.conversations WHERE id = %s", (cid,))

    async def owns(self, user: str, cid: uuid.UUID) -> bool:
        async with connection(self._pool) as conn:
            cur = await conn.execute(
                "SELECT 1 FROM assistant.conversations WHERE id = %s AND owner_id = %s", (cid, user))
            return await cur.fetchone() is not None

    async def existing_batches(self, batch_ids: list[str]) -> set[str]:
        async with connection(self._pool) as conn:
            return await existing_batches(conn, batch_ids)

    async def submit(self, user: str, cid: uuid.UUID, mode: str, text: str, batch_ids: list[str],
                     key: uuid.UUID, first_title: str) -> tuple[dict[str, Any], bool]:
        """(execution row, created), in one transaction under the conversation's row
        lock: ownership re-checked, an identical replay returns the original
        execution, a different body with the same key is Invalid, another active
        reply is a Conflict; otherwise the user message, the queued reply and the
        outbox event are written together. first_title names an untitled
        conversation on its first turn."""
        async with connection(self._pool) as conn:
            try:
                async with conn.transaction():
                    cur = conn.cursor(row_factory=dict_row)
                    await cur.execute(
                        "SELECT title_is_custom FROM assistant.conversations WHERE id = %s AND owner_id = %s FOR UPDATE",
                        (cid, user))
                    conversation = await cur.fetchone()
                    if conversation is None:
                        raise NotFound("Conversation not found")  # deleted meanwhile
                    await cur.execute(
                        "SELECT u.mode, u.content->>'text' AS text, u.batch_ids, a.execution_id, a.status, a.stage, a.error "
                        "FROM assistant.messages u JOIN assistant.messages a "
                        "  ON a.execution_id = u.execution_id AND a.role = 'assistant' "
                        "WHERE u.conversation_id = %s AND u.role = 'user' AND u.idempotency_key = %s", (cid, key))
                    seen = await cur.fetchone()
                    if seen is not None:
                        if (seen["mode"], seen["text"], seen["batch_ids"]) != (mode, text, batch_ids):
                            raise Invalid("This Idempotency-Key was already used for a different message")
                        return seen, False
                    await cur.execute(
                        "SELECT count(*) AS active FROM assistant.messages WHERE conversation_id = %s "
                        "AND role = 'assistant' AND status = ANY(%s)", (cid, list(ACTIVE)))
                    if (await cur.fetchone())["active"]:
                        raise Conflict("Another reply is still running in this conversation")
                    await cur.execute(
                        "SELECT coalesce(max(sequence), 0) AS last FROM assistant.messages WHERE conversation_id = %s",
                        (cid,))
                    last = (await cur.fetchone())["last"]
                    execution_id = uuid.uuid4()
                    await cur.execute(
                        "INSERT INTO assistant.messages (id, conversation_id, sequence, role, mode, batch_ids, content, "
                        "  execution_id, idempotency_key, status) VALUES "
                        "(%s, %s, %s, 'user', %s, %s, %s, %s, %s, NULL), "
                        "(%s, %s, %s, 'assistant', %s, %s, %s, %s, NULL, 'queued')",
                        (uuid.uuid4(), cid, last + 1, mode, batch_ids,
                         json.dumps({"text": text, "artifacts": []}), execution_id, key,
                         uuid.uuid4(), cid, last + 2, mode, batch_ids,
                         json.dumps({"text": "", "artifacts": []}), execution_id))
                    if last == 0 and not conversation["title_is_custom"]:
                        await cur.execute(
                            "UPDATE assistant.conversations SET title = %s WHERE id = %s", (first_title, cid))
                    await cur.execute("UPDATE assistant.conversations SET updated_at = now() WHERE id = %s", (cid,))
                    # Same transaction: the event exists if and only if the turn does.
                    await self._outbox.add(conn, exchange=self._exchange, routing_key=self._routing_key,
                                           payload={"execution_id": str(execution_id)},
                                           message_id=str(execution_id))
            except errors.UniqueViolation:
                raise Conflict("Another reply is still running in this conversation") from None
        return {"execution_id": execution_id, "status": "queued"}, True

    async def execution(self, user: str, eid: uuid.UUID) -> dict[str, Any] | None:
        async with connection(self._pool) as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT a.execution_id, a.status, a.stage, a.error FROM assistant.messages a "
                "JOIN assistant.conversations c ON c.id = a.conversation_id "
                "WHERE a.execution_id = %s AND a.role = 'assistant' AND c.owner_id = %s", (eid, user))
            return await cur.fetchone()

    async def cancel(self, user: str, eid: uuid.UUID) -> dict[str, Any] | None:
        """The cancelled execution, or None if it was not active (or not the user's)."""
        async with connection(self._pool) as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "UPDATE assistant.messages a SET status = 'cancelled', stage = NULL, updated_at = now() "
                "FROM assistant.conversations c WHERE c.id = a.conversation_id AND c.owner_id = %s "
                "AND a.execution_id = %s AND a.role = 'assistant' AND a.status = ANY(%s) "
                "RETURNING a.execution_id, a.status", (user, eid, list(ACTIVE)))
            return await cur.fetchone()
