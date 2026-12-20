"""Conversation storage (assistant schema) and execution state transitions.

Every read checks ownership; another user's conversation or execution is a
404. Batch access is re-checked on every history read: a turn whose batches
the user can no longer read is hidden entirely, user message included
(decision 7). A derived title is masked when its first turn is hidden, and a
conversation with every turn hidden is listed as "Restricted conversation" so
the user can still delete it.

State transitions are single guarded UPDATEs, so a late write after
cancellation or a second terminal write changes nothing.
"""

import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .authz import BatchAuthorizer
from .config import Settings
from .etl_access import existing_batches
from .prompt import Turn
from .schemas import Submit

NEW_TITLE = "New conversation"
HIDDEN_TITLE = "Untitled conversation"
RESTRICTED_TITLE = "Restricted conversation"
ACTIVE = ("queued", "running")
RESTART_ERROR = "Interrupted by a service restart. Retry to run it again."


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


class Conflict(Exception):
    pass


class Invalid(Exception):
    pass


@dataclass(frozen=True)
class Job:
    execution_id: str
    conversation_id: str
    owner_id: str
    sequence: int  # the assistant row's
    mode: str
    batch_ids: list[str]
    request: str


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise NotFound("Not found") from None


def title_from(text: str, limit: int) -> str:
    """First line, whitespace collapsed, at most `limit` characters (same rule as the M1 mock)."""
    first = text.strip().split("\n")[0]
    return re.sub(r"\s+", " ", first)[:limit]


def _execution(row: dict[str, Any]) -> dict[str, Any]:
    out = {"execution_id": str(row["execution_id"]), "status": row["status"]}
    if row.get("stage") and row["status"] in ACTIVE:
        out["stage"] = row["stage"]
    if row.get("error") and row["status"] == "failed":
        out["error"] = row["error"]
    return out


class Store:
    def __init__(self, pool: AsyncConnectionPool, authorizer: BatchAuthorizer, settings: Settings):
        self._pool = pool
        self._authz = authorizer
        self._settings = settings

    # ── Conversations ──

    def _conversation(self, row: dict[str, Any], readable: set[str]) -> dict[str, Any]:
        """row["turns"]: the batch_ids of each user turn, in order (absent for a new conversation)."""
        title = row["title"]
        visible = [set(t) <= readable for t in row.get("turns") or []]
        if visible and not any(visible):
            title = RESTRICTED_TITLE  # even a custom title may describe hidden content
        elif visible and not visible[0] and not row["title_is_custom"]:
            title = HIDDEN_TITLE  # derived from a turn the user can no longer see
        return {"id": str(row["id"]), "title": title, "updated_at": row["updated_at"]}

    async def list_conversations(self, user: str) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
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
            rows = await cur.fetchall()
        readable = await self._authz.readable(user, {b for r in rows for t in r["turns"] for b in t})
        return [self._conversation(r, readable) for r in rows]

    async def create_conversation(self, user: str, title: str | None) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "INSERT INTO assistant.conversations (id, owner_id, title, title_is_custom) VALUES (%s, %s, %s, %s) "
                "RETURNING id, title, title_is_custom, updated_at",
                (uuid.uuid4(), user, title if title is not None else NEW_TITLE, title is not None),
            )
            return self._conversation(await cur.fetchone(), set())

    async def get_session(self, user: str, conversation_id: str) -> dict[str, Any]:
        cid = _uuid(conversation_id)
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT id, title, title_is_custom, updated_at FROM assistant.conversations "
                "WHERE id = %s AND owner_id = %s", (cid, user))
            conversation = await cur.fetchone()
            if conversation is None:
                raise NotFound("Conversation not found")
            await cur.execute(
                "SELECT m.id, m.role, m.mode, m.batch_ids, m.content, m.created_at, m.execution_id, "
                "       a.status, a.stage, a.error "
                "FROM assistant.messages m "
                "JOIN assistant.messages a ON a.execution_id = m.execution_id AND a.role = 'assistant' "
                "WHERE m.conversation_id = %s ORDER BY m.sequence", (cid,))
            rows = await cur.fetchall()
        readable = await self._authz.readable(user, {b for r in rows for b in r["batch_ids"]})
        conversation["turns"] = [r["batch_ids"] for r in rows if r["role"] == "user"]
        messages = [
            {
                "id": str(r["id"]),
                "role": r["role"],
                "mode": r["mode"],
                "batch_ids": r["batch_ids"],
                "content": r["content"],
                "created_at": r["created_at"],
                "execution": _execution(r),
            }
            for r in rows
            if set(r["batch_ids"]) <= readable
        ]
        return {"conversation": self._conversation(conversation, readable), "messages": messages}

    async def rename(self, user: str, conversation_id: str, title: str) -> dict[str, Any]:
        if not title.strip():
            raise Invalid("Enter a title")
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "UPDATE assistant.conversations SET title = %s, title_is_custom = true, updated_at = now() "
                "WHERE id = %s AND owner_id = %s RETURNING id, title, title_is_custom, updated_at",
                (title, _uuid(conversation_id), user))
            row = await cur.fetchone()
        if row is None:
            raise NotFound("Conversation not found")
        return self._conversation(row, set())

    async def delete(self, user: str, conversation_id: str) -> None:
        cid = _uuid(conversation_id)
        async with self._pool.connection() as conn, conn.transaction():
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

    # ── Submission ──

    async def _authorize(self, user: str, batch_ids: list[str]) -> None:
        if not batch_ids:
            return
        denied = set(batch_ids) - await self._authz.readable(user, batch_ids)
        if not denied:
            return
        async with self._pool.connection() as conn:
            known = await existing_batches(conn, sorted(denied))
        unknown = sorted(denied - known)
        if unknown:
            raise NotFound(f"Unknown batch: {', '.join(unknown)}")
        raise Forbidden(f"You don't have access to {', '.join(sorted(denied))}")

    async def submit(self, user: str, conversation_id: str, body: Submit, key: uuid.UUID) -> tuple[dict[str, Any], bool]:
        """(execution, created). An identical retry returns the original execution, not created."""
        cid = _uuid(conversation_id)
        async with self._pool.connection() as conn:
            try:
                async with conn.transaction():
                    cur = conn.cursor(row_factory=dict_row)
                    await cur.execute(
                        "SELECT title_is_custom FROM assistant.conversations WHERE id = %s AND owner_id = %s FOR UPDATE",
                        (cid, user))
                    conversation = await cur.fetchone()
                    if conversation is None:
                        raise NotFound("Conversation not found")  # before batch checks: reveals nothing
                    await self._authorize(user, body.batch_ids)
                    await cur.execute(
                        "SELECT u.mode, u.content->>'text' AS text, u.batch_ids, a.execution_id, a.status, a.stage, a.error "
                        "FROM assistant.messages u JOIN assistant.messages a "
                        "  ON a.execution_id = u.execution_id AND a.role = 'assistant' "
                        "WHERE u.conversation_id = %s AND u.role = 'user' AND u.idempotency_key = %s", (cid, key))
                    seen = await cur.fetchone()
                    if seen is not None:
                        if (seen["mode"], seen["text"], seen["batch_ids"]) != (body.mode, body.content, body.batch_ids):
                            raise Invalid("This Idempotency-Key was already used for a different message")
                        return _execution(seen), False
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
                        (uuid.uuid4(), cid, last + 1, body.mode, body.batch_ids,
                         json.dumps({"text": body.content, "artifacts": []}), execution_id, key,
                         uuid.uuid4(), cid, last + 2, body.mode, body.batch_ids,
                         json.dumps({"text": "", "artifacts": []}), execution_id))
                    if last == 0 and not conversation["title_is_custom"]:
                        await cur.execute(
                            "UPDATE assistant.conversations SET title = %s WHERE id = %s",
                            (title_from(body.content, self._settings.title_max_chars), cid))
                    await cur.execute("UPDATE assistant.conversations SET updated_at = now() WHERE id = %s", (cid,))
            except errors.UniqueViolation:
                raise Conflict("Another reply is still running in this conversation") from None
        return {"execution_id": str(execution_id), "status": "queued"}, True

    # ── Executions ──

    async def get_execution(self, user: str, execution_id: str) -> dict[str, Any]:
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT a.execution_id, a.status, a.stage, a.error FROM assistant.messages a "
                "JOIN assistant.conversations c ON c.id = a.conversation_id "
                "WHERE a.execution_id = %s AND a.role = 'assistant' AND c.owner_id = %s",
                (_uuid(execution_id), user))
            row = await cur.fetchone()
        if row is None:
            raise NotFound("Execution not found")
        return _execution(row)

    async def cancel(self, user: str, execution_id: str) -> tuple[dict[str, Any], bool]:
        """(execution, cancelled_now). Repeating it, or cancelling a finished one, changes nothing."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "UPDATE assistant.messages a SET status = 'cancelled', stage = NULL, updated_at = now() "
                "FROM assistant.conversations c WHERE c.id = a.conversation_id AND c.owner_id = %s "
                "AND a.execution_id = %s AND a.role = 'assistant' AND a.status = ANY(%s) "
                "RETURNING a.execution_id, a.status",
                (user, _uuid(execution_id), list(ACTIVE)))
            row = await cur.fetchone()
        if row is not None:
            return _execution(row), True
        return await self.get_execution(user, execution_id), False

    # ── Worker side ──

    async def claim(self, execution_id: str) -> Job | None:
        """queued -> running. None if it was cancelled (or claimed) first."""
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "UPDATE assistant.messages a SET status = 'running', updated_at = now() "
                "FROM assistant.messages u, assistant.conversations c "
                "WHERE a.execution_id = %s AND a.role = 'assistant' AND a.status = 'queued' "
                "AND u.execution_id = a.execution_id AND u.role = 'user' AND c.id = a.conversation_id "
                "RETURNING a.conversation_id, a.sequence, a.mode, a.batch_ids, u.content->>'text' AS request, c.owner_id",
                (uuid.UUID(execution_id),))
            row = await cur.fetchone()
        if row is None:
            return None
        return Job(execution_id=execution_id, conversation_id=str(row["conversation_id"]), owner_id=row["owner_id"],
                   sequence=row["sequence"], mode=row["mode"], batch_ids=row["batch_ids"], request=row["request"])

    async def set_stage(self, execution_id: str, stage: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "UPDATE assistant.messages SET stage = %s, updated_at = now() "
                "WHERE execution_id = %s AND role = 'assistant' AND status = 'running'",
                (stage, uuid.UUID(execution_id)))

    async def complete(self, execution_id: str, content: dict[str, Any], trace: dict[str, Any]) -> bool:
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'completed', stage = NULL, content = %s, trace = %s, "
                "updated_at = now() WHERE execution_id = %s AND role = 'assistant' AND status = 'running' "
                "RETURNING conversation_id",
                (json.dumps(content), json.dumps(trace), uuid.UUID(execution_id)))
            row = await cur.fetchone()
            if row is not None:
                await conn.execute("UPDATE assistant.conversations SET updated_at = now() WHERE id = %s", (row[0],))
            return row is not None

    async def fail(self, execution_id: str, error: str) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = %s, updated_at = now() "
                "WHERE execution_id = %s AND role = 'assistant' AND status = ANY(%s)",
                (error, uuid.UUID(execution_id), list(ACTIVE)))
            return cur.rowcount == 1

    async def recover_orphans(self) -> int:
        """At startup: no worker owns earlier active replies (single replica)."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = %s, updated_at = now() "
                "WHERE role = 'assistant' AND status = ANY(%s)", (RESTART_ERROR, list(ACTIVE)))
            return cur.rowcount

    async def history(self, job: Job) -> list[Turn]:
        """Earlier turns the user can still read, oldest first, at most prompt_history_turns."""
        limit = self._settings.prompt_history_turns
        if limit == 0:
            return []
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT u.mode, u.batch_ids, u.content->>'text' AS request, a.status, "
                "       a.content->>'text' AS reply, a.trace "
                "FROM assistant.messages u JOIN assistant.messages a "
                "  ON a.execution_id = u.execution_id AND a.role = 'assistant' "
                "WHERE u.conversation_id = %s AND u.role = 'user' AND u.sequence < %s "
                "ORDER BY u.sequence DESC LIMIT %s",
                (uuid.UUID(job.conversation_id), job.sequence, limit * 2))
            rows = await cur.fetchall()
        readable = await self._authz.readable(job.owner_id, {b for r in rows for b in r["batch_ids"]})
        turns = [
            Turn(mode=r["mode"], batch_ids=r["batch_ids"], request=r["request"], status=r["status"],
                 reply=r["reply"] or "", charts=(r["trace"] or {}).get("charts", []))
            for r in rows if set(r["batch_ids"]) <= readable
        ][:limit]
        return list(reversed(turns))
