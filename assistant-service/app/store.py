"""Conversation storage (assistant schema) and execution state transitions.

Every read checks ownership; another user's conversation or execution is a
404. Batch access is re-checked on every history read: a turn whose batches
the user can no longer read is hidden entirely, user message included
(decision 7). A derived title is masked when its first turn is hidden, and a
conversation with every turn hidden is listed as "Restricted conversation" so
the user can still delete it.

State transitions are single guarded UPDATEs, so a late write after
cancellation or a second terminal write changes nothing. Worker writes are
fenced: they need the claim token, status 'running' and a lease that has not
expired by the PostgreSQL clock. An expired worker never regains ownership.
"""

import json
import re
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any

from psycopg import AsyncConnection, OperationalError, errors
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from .authz import BatchAuthorizer
from .config import Settings
from .etl_access import existing_batches
from .outbox import Outbox
from .prompt import Turn
from .schemas import Submit

# Transient: the database is down or unreachable, or the connection broke
# (possibly mid-commit, so the outcome of the last write is unknown).
UNAVAILABLE = (OperationalError, PoolTimeout)

NEW_TITLE = "New conversation"
HIDDEN_TITLE = "Untitled conversation"
RESTRICTED_TITLE = "Restricted conversation"
ACTIVE = ("queued", "running")
# Shown on the reply. Neither is retried automatically: an investigation may be expensive.
LEASE_ERROR = "The assistant stopped while preparing this reply. Retry to run it again."
UNDELIVERABLE_ERROR = "The assistant could not start this reply. Retry to run it again."


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


class Conflict(Exception):
    pass


class Invalid(Exception):
    pass


class Outcome(Enum):
    """How a claimed execution ended, for the worker's acknowledgement."""

    SAVED = "saved"  # this claim's terminal state committed
    LOST = "lost"  # cancelled, expired or swept: the state is someone else's
    UNSAVED = "unsaved"  # the result could not be saved; the sweep will fail it


@dataclass(frozen=True)
class Job:
    execution_id: str
    claim_token: uuid.UUID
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
    def __init__(self, pool: AsyncConnectionPool, authorizer: BatchAuthorizer, settings: Settings,
                 outbox: Outbox | None = None):
        self._pool = pool
        self._authz = authorizer
        self._settings = settings
        self._outbox = outbox  # API only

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

    async def _owns_conversation(self, user: str, cid: uuid.UUID) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM assistant.conversations WHERE id = %s AND owner_id = %s", (cid, user))
            return await cur.fetchone() is not None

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
        """(execution, created). An identical retry returns the original execution, not created.

        One connection at a time: ownership, then batch access (the authorizer may
        not be a database, and must not run under the row lock), then one
        transaction that re-checks ownership, handles replays and writes the
        turn and its outbox event together."""
        cid = _uuid(conversation_id)
        if not await self._owns_conversation(user, cid):
            raise NotFound("Conversation not found")  # before batch checks: reveals nothing
        await self._authorize(user, body.batch_ids)
        async with self._pool.connection() as conn:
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
                    # Same transaction: the event exists if and only if the turn does.
                    await self._outbox.add(conn, exchange=self._settings.rabbitmq_exchange,
                                           routing_key=self._settings.rabbitmq_queue,
                                           payload={"execution_id": str(execution_id)},
                                           message_id=str(execution_id))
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

    async def claim(self, execution_id: str, worker_id: str) -> Job | str:
        """queued -> running with a new claim token and lease. Otherwise the reason
        there is nothing to run: 'missing', 'terminal', 'running' (live lease
        elsewhere) or 'expired' (its lease had expired; now failed)."""
        eid = uuid.UUID(execution_id)
        token = uuid.uuid4()
        async with self._pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "UPDATE assistant.messages a SET status = 'running', worker_id = %s, claim_token = %s, "
                "  lease_expires_at = clock_timestamp() + make_interval(secs => %s), updated_at = now() "
                "FROM assistant.messages u, assistant.conversations c "
                "WHERE a.execution_id = %s AND a.role = 'assistant' AND a.status = 'queued' "
                "AND u.execution_id = a.execution_id AND u.role = 'user' AND c.id = a.conversation_id "
                "RETURNING a.conversation_id, a.sequence, a.mode, a.batch_ids, u.content->>'text' AS request, c.owner_id",
                (worker_id, token, self._settings.lease_s, eid))
            row = await cur.fetchone()
            if row is not None:
                return Job(execution_id=execution_id, claim_token=token, conversation_id=str(row["conversation_id"]),
                           owner_id=row["owner_id"], sequence=row["sequence"], mode=row["mode"],
                           batch_ids=row["batch_ids"], request=row["request"])
            if await self._expire(conn, execution_id):
                return "expired"
            await cur.execute(
                "SELECT status FROM assistant.messages WHERE execution_id = %s AND role = 'assistant'", (eid,))
            found = await cur.fetchone()
        if found is None:
            return "missing"
        return "running" if found["status"] in ACTIVE else "terminal"

    _FENCE = ("execution_id = %(eid)s AND role = 'assistant' AND status = 'running' "
              "AND claim_token = %(token)s AND lease_expires_at > clock_timestamp()")

    @staticmethod
    def _fence(job: Job, **values: Any) -> dict[str, Any]:
        return {"eid": uuid.UUID(job.execution_id), "token": job.claim_token, **values}

    async def renew(self, job: Job) -> bool:
        """Extend a live lease. False once cancelled, failed or expired: never resurrects."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE assistant.messages SET lease_expires_at = clock_timestamp() + make_interval(secs => %(lease)s) "
                f"WHERE {self._FENCE}", self._fence(job, lease=self._settings.lease_s))
            return cur.rowcount == 1

    async def owns(self, job: Job) -> bool:
        """Still running under this claim with a live lease (cancellation check)."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT 1 FROM assistant.messages WHERE {self._FENCE}", self._fence(job))
            return await cur.fetchone() is not None

    async def set_stage(self, job: Job, stage: str) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"UPDATE assistant.messages SET stage = %(stage)s, updated_at = now() WHERE {self._FENCE}",
                self._fence(job, stage=stage))
            return cur.rowcount == 1

    async def complete(self, job: Job, content: dict[str, Any], trace: dict[str, Any]) -> bool:
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'completed', stage = NULL, content = %(content)s, "
                f"trace = %(trace)s, updated_at = now() WHERE {self._FENCE} RETURNING conversation_id",
                self._fence(job, content=json.dumps(content), trace=json.dumps(trace)))
            row = await cur.fetchone()
            if row is not None:
                await conn.execute("UPDATE assistant.conversations SET updated_at = now() WHERE id = %s", (row[0],))
            return row is not None

    async def fail(self, job: Job, error: str) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = %(error)s, updated_at = now() "
                f"WHERE {self._FENCE}", self._fence(job, error=error))
            return cur.rowcount == 1

    async def written(self, job: Job, status: str) -> bool:
        """Whether this claim's own terminal write already committed: resolves a
        write whose commit outcome was unknown. Only the claim holder writes a
        terminal state with its token (the sweep clears the token, cancellation
        writes 'cancelled'), so a match cannot be someone else's write."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM assistant.messages WHERE execution_id = %s AND role = 'assistant' "
                "AND claim_token = %s AND status = %s", (uuid.UUID(job.execution_id), job.claim_token, status))
            return await cur.fetchone() is not None

    async def expire_leases(self, execution_id: str | None = None) -> int:
        """Fail running executions whose lease has expired (the periodic sweep;
        with execution_id, just that one). Safe to run concurrently anywhere.
        Clears the claim token: the stale worker's written() never matches."""
        async with self._pool.connection() as conn:
            return await self._expire(conn, execution_id)

    @staticmethod
    async def _expire(conn: AsyncConnection, execution_id: str | None) -> int:
        cur = await conn.execute(
            "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = %s, claim_token = NULL, "
            "updated_at = now() "
            "WHERE role = 'assistant' AND status = 'running' AND lease_expires_at <= clock_timestamp() "
            "AND (%s::uuid IS NULL OR execution_id = %s::uuid)",
            (LEASE_ERROR, execution_id, execution_id))
        return cur.rowcount

    async def fail_undeliverable(self, execution_id: str) -> str:
        """A dead-lettered event: a queued execution no worker could start fails.
        Returns 'failed', or 'unchanged' when nothing needed doing (already
        running, finished or deleted; a running one is the sweep's)."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = %s, updated_at = now() "
                "WHERE execution_id = %s AND role = 'assistant' AND status = 'queued'",
                (UNDELIVERABLE_ERROR, uuid.UUID(execution_id)))
            return "failed" if cur.rowcount == 1 else "unchanged"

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
