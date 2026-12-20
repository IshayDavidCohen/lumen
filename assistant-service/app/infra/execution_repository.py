"""Execution state transitions on the worker side (assistant.messages).

Each transition is one guarded UPDATE, so a late write after cancellation or a
second terminal write changes nothing. Worker writes are fenced: they need the
claim token, status 'running' and a lease that has not expired by the
PostgreSQL clock. An expired worker never regains ownership.

A lost or unreachable database raises Unavailable (database.connection).
"""

import json
import uuid
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from ..domain.models import ACTIVE, LEASE_ERROR, UNDELIVERABLE_ERROR, Job, Turn
from .database import connection

_FENCE = ("execution_id = %(eid)s AND role = 'assistant' AND status = 'running' "
          "AND claim_token = %(token)s AND lease_expires_at > clock_timestamp()")


def _fence(job: Job, **values: Any) -> dict[str, Any]:
    return {"eid": uuid.UUID(job.execution_id), "token": job.claim_token, **values}


class ExecutionRepository:
    def __init__(self, pool: AsyncConnectionPool, lease_s: float):
        self._pool = pool
        self._lease_s = lease_s

    async def claim(self, execution_id: str, worker_id: str) -> Job | str:
        """queued -> running with a new claim token and lease. Otherwise the reason
        there is nothing to run: 'missing', 'terminal', 'running' (live lease
        elsewhere) or 'expired' (its lease had expired; now failed)."""
        eid = uuid.UUID(execution_id)
        token = uuid.uuid4()
        async with connection(self._pool) as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "UPDATE assistant.messages a SET status = 'running', worker_id = %s, claim_token = %s, "
                "  lease_expires_at = clock_timestamp() + make_interval(secs => %s), updated_at = now() "
                "FROM assistant.messages u, assistant.conversations c "
                "WHERE a.execution_id = %s AND a.role = 'assistant' AND a.status = 'queued' "
                "AND u.execution_id = a.execution_id AND u.role = 'user' AND c.id = a.conversation_id "
                "RETURNING a.conversation_id, a.sequence, a.mode, a.batch_ids, u.content->>'text' AS request, c.owner_id",
                (worker_id, token, self._lease_s, eid))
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

    async def renew(self, job: Job) -> bool:
        """Extend a live lease. False once cancelled, failed or expired: never resurrects."""
        async with connection(self._pool) as conn:
            cur = await conn.execute(
                "UPDATE assistant.messages SET lease_expires_at = clock_timestamp() + make_interval(secs => %(lease)s) "
                f"WHERE {_FENCE}", _fence(job, lease=self._lease_s))
            return cur.rowcount == 1

    async def owns(self, job: Job) -> bool:
        """Still running under this claim with a live lease (cancellation check)."""
        async with connection(self._pool) as conn:
            cur = await conn.execute(f"SELECT 1 FROM assistant.messages WHERE {_FENCE}", _fence(job))
            return await cur.fetchone() is not None

    async def set_stage(self, job: Job, stage: str) -> bool:
        async with connection(self._pool) as conn:
            cur = await conn.execute(
                f"UPDATE assistant.messages SET stage = %(stage)s, updated_at = now() WHERE {_FENCE}",
                _fence(job, stage=stage))
            return cur.rowcount == 1

    async def complete(self, job: Job, content: dict[str, Any], trace: dict[str, Any]) -> bool:
        async with connection(self._pool) as conn, conn.transaction():
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'completed', stage = NULL, content = %(content)s, "
                f"trace = %(trace)s, updated_at = now() WHERE {_FENCE} RETURNING conversation_id",
                _fence(job, content=json.dumps(content), trace=json.dumps(trace)))
            row = await cur.fetchone()
            if row is not None:
                await conn.execute("UPDATE assistant.conversations SET updated_at = now() WHERE id = %s", (row[0],))
            return row is not None

    async def fail(self, job: Job, error: str) -> bool:
        async with connection(self._pool) as conn:
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = %(error)s, updated_at = now() "
                f"WHERE {_FENCE}", _fence(job, error=error))
            return cur.rowcount == 1

    async def written(self, job: Job, status: str) -> bool:
        """Whether this claim's own terminal write already committed: resolves a
        write whose commit outcome was unknown. Only the claim holder writes a
        terminal state with its token (the sweep clears the token, cancellation
        writes 'cancelled'), so a match cannot be someone else's write."""
        async with connection(self._pool) as conn:
            cur = await conn.execute(
                "SELECT 1 FROM assistant.messages WHERE execution_id = %s AND role = 'assistant' "
                "AND claim_token = %s AND status = %s", (uuid.UUID(job.execution_id), job.claim_token, status))
            return await cur.fetchone() is not None

    async def expire_leases(self, execution_id: str | None = None) -> int:
        """Fail running executions whose lease has expired (the periodic sweep;
        with execution_id, just that one). Safe to run concurrently anywhere.
        Clears the claim token: the stale worker's written() never matches."""
        async with connection(self._pool) as conn:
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
        async with connection(self._pool) as conn:
            cur = await conn.execute(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = %s, updated_at = now() "
                "WHERE execution_id = %s AND role = 'assistant' AND status = 'queued'",
                (UNDELIVERABLE_ERROR, uuid.UUID(execution_id)))
            return "failed" if cur.rowcount == 1 else "unchanged"

    async def history(self, job: Job, limit: int) -> list[Turn]:
        """Up to limit turns before this one, oldest first. Unfiltered: the caller
        decides which the user may still read."""
        if limit <= 0:
            return []
        async with connection(self._pool) as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT u.mode, u.batch_ids, u.content->>'text' AS request, a.status, "
                "       a.content->>'text' AS reply, a.trace "
                "FROM assistant.messages u JOIN assistant.messages a "
                "  ON a.execution_id = u.execution_id AND a.role = 'assistant' "
                "WHERE u.conversation_id = %s AND u.role = 'user' AND u.sequence < %s "
                "ORDER BY u.sequence DESC LIMIT %s",
                (uuid.UUID(job.conversation_id), job.sequence, limit))
            rows = await cur.fetchall()
        return [Turn(mode=r["mode"], batch_ids=r["batch_ids"], request=r["request"], status=r["status"],
                     reply=r["reply"] or "", charts=(r["trace"] or {}).get("charts", []))
                for r in reversed(rows)]
