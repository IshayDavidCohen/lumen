"""The Assistant's storage (assistant.conversations, assistant.messages) through
SQLAlchemy sessions. Plain SQL, every query scoped to the owner.

    repo = Repository(session_factory, enqueue, lease_s)

  session_factory()            a SQLAlchemy Session (your sessionmaker)
  enqueue(session, eid)        adds the event that starts execution eid to your
                               transactional outbox, in the submit transaction

Execution writes on the worker side are fenced: they need the claim token,
status 'running' and a lease that has not expired by the PostgreSQL clock, so a
late write after cancellation, expiry or a second terminal write changes
nothing, and an expired worker never regains ownership.

A lost or unreachable database raises Unavailable.
"""

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import exc, text
from sqlalchemy.orm import Session

from ..domain import ACTIVE, LEASE_ERROR, UNDELIVERABLE_ERROR, Conflict, Invalid, Job, NotFound, Turn, Unavailable

Enqueue = Callable[[Session, str], None]

CONVERSATION = "id, title, title_is_custom, updated_at"
_FENCE = ("execution_id = :eid AND role = 'assistant' AND status = 'running' "
          "AND claim_token = :token AND lease_expires_at > clock_timestamp()")


def _fence(job: Job, **values: Any) -> dict[str, Any]:
    return {"eid": uuid.UUID(job.execution_id), "token": job.claim_token, **values}


class Repository:
    def __init__(self, session_factory: Callable[[], Session], enqueue: Enqueue, lease_s: float):
        self._sessions = session_factory
        self._enqueue = enqueue
        self._lease_s = lease_s

    @contextmanager
    def _tx(self) -> Iterator[Session]:
        """One transaction. Connection loss, pool exhaustion, a broken commit: Unavailable."""
        try:
            with self._sessions() as session, session.begin():
                yield session
        except exc.DBAPIError as e:
            if isinstance(e, exc.OperationalError) or e.connection_invalidated:
                raise Unavailable(type(e.orig).__name__) from e
            raise
        except exc.TimeoutError as e:  # pool exhausted
            raise Unavailable("pool timeout") from e

    # ── Conversations (HTTP side) ──

    def listed(self, user: str) -> list[dict[str, Any]]:
        """Conversations with at least one message, most recent first; turns: each user turn's batch_ids."""
        with self._tx() as s:
            return [dict(r) for r in s.execute(text(
                "SELECT c.id, c.title, c.title_is_custom, c.updated_at, f.turns "
                "FROM assistant.conversations c "
                "CROSS JOIN LATERAL (SELECT jsonb_agg(m.batch_ids ORDER BY m.sequence) AS turns "
                "                    FROM assistant.messages m "
                "                    WHERE m.conversation_id = c.id AND m.role = 'user') f "
                "WHERE c.owner_id = :user AND f.turns IS NOT NULL ORDER BY c.updated_at DESC"),
                {"user": user}).mappings()]

    def create(self, user: str, title: str, custom: bool) -> dict[str, Any]:
        with self._tx() as s:
            return dict(s.execute(text(
                "INSERT INTO assistant.conversations (id, owner_id, title, title_is_custom) "
                f"VALUES (:id, :user, :title, :custom) RETURNING {CONVERSATION}"),
                {"id": uuid.uuid4(), "user": user, "title": title, "custom": custom}).mappings().one())

    def session(self, user: str, cid: uuid.UUID) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The conversation and all its messages, in order, each with its execution state."""
        with self._tx() as s:
            conversation = s.execute(text(
                f"SELECT {CONVERSATION} FROM assistant.conversations WHERE id = :cid AND owner_id = :user"),
                {"cid": cid, "user": user}).mappings().one_or_none()
            if conversation is None:
                raise NotFound("Conversation not found")
            messages = s.execute(text(
                "SELECT m.id, m.role, m.mode, m.batch_ids, m.content, m.created_at, m.execution_id, "
                "       a.status, a.stage, a.error "
                "FROM assistant.messages m "
                "JOIN assistant.messages a ON a.execution_id = m.execution_id AND a.role = 'assistant' "
                "WHERE m.conversation_id = :cid ORDER BY m.sequence"), {"cid": cid}).mappings()
            return dict(conversation), [dict(m) for m in messages]

    def rename(self, user: str, cid: uuid.UUID, title: str) -> dict[str, Any]:
        with self._tx() as s:
            row = s.execute(text(
                "UPDATE assistant.conversations SET title = :title, title_is_custom = true, updated_at = now() "
                f"WHERE id = :cid AND owner_id = :user RETURNING {CONVERSATION}"),
                {"title": title, "cid": cid, "user": user}).mappings().one_or_none()
        if row is None:
            raise NotFound("Conversation not found")
        return dict(row)

    def delete(self, user: str, cid: uuid.UUID) -> None:
        with self._tx() as s:
            if s.execute(text("SELECT 1 FROM assistant.conversations WHERE id = :cid AND owner_id = :user FOR UPDATE"),
                         {"cid": cid, "user": user}).first() is None:
                raise NotFound("Conversation not found")
            if s.execute(text("SELECT 1 FROM assistant.messages WHERE conversation_id = :cid AND role = 'assistant' "
                              "AND status = ANY(:active)"), {"cid": cid, "active": list(ACTIVE)}).first() is not None:
                raise Conflict("Stop the running reply before deleting this conversation")
            s.execute(text("DELETE FROM assistant.conversations WHERE id = :cid"), {"cid": cid})

    def owns(self, user: str, cid: uuid.UUID) -> bool:
        with self._tx() as s:
            return s.execute(text("SELECT 1 FROM assistant.conversations WHERE id = :cid AND owner_id = :user"),
                             {"cid": cid, "user": user}).first() is not None

    def submit(self, user: str, cid: uuid.UUID, mode: str, request: str, batch_ids: list[str],
               key: uuid.UUID, first_title: str) -> tuple[dict[str, Any], bool]:
        """(execution row, created), in one transaction under the conversation's row
        lock: ownership re-checked, an identical replay returns the original
        execution, a different body with the same key is Invalid, another active
        reply is a Conflict; otherwise the user message, the queued reply and the
        outbox event are written together. first_title names an untitled
        conversation on its first turn."""
        try:
            with self._tx() as s:
                conversation = s.execute(text(
                    "SELECT title_is_custom FROM assistant.conversations WHERE id = :cid AND owner_id = :user "
                    "FOR UPDATE"), {"cid": cid, "user": user}).mappings().one_or_none()
                if conversation is None:
                    raise NotFound("Conversation not found")  # deleted meanwhile
                seen = s.execute(text(
                    "SELECT u.mode, u.content->>'text' AS text, u.batch_ids, a.execution_id, a.status, a.stage, a.error "
                    "FROM assistant.messages u JOIN assistant.messages a "
                    "  ON a.execution_id = u.execution_id AND a.role = 'assistant' "
                    "WHERE u.conversation_id = :cid AND u.role = 'user' AND u.idempotency_key = :key"),
                    {"cid": cid, "key": key}).mappings().one_or_none()
                if seen is not None:
                    if (seen["mode"], seen["text"], seen["batch_ids"]) != (mode, request, batch_ids):
                        raise Invalid("This Idempotency-Key was already used for a different message")
                    return dict(seen), False
                if s.execute(text("SELECT 1 FROM assistant.messages WHERE conversation_id = :cid "
                                  "AND role = 'assistant' AND status = ANY(:active)"),
                             {"cid": cid, "active": list(ACTIVE)}).first() is not None:
                    raise Conflict("Another reply is still running in this conversation")
                last = s.execute(text("SELECT coalesce(max(sequence), 0) FROM assistant.messages "
                                      "WHERE conversation_id = :cid"), {"cid": cid}).scalar_one()
                eid = uuid.uuid4()
                s.execute(text(
                    "INSERT INTO assistant.messages (id, conversation_id, sequence, role, mode, batch_ids, content, "
                    "  execution_id, idempotency_key, status) VALUES "
                    "(:u, :cid, :seq, 'user', :mode, :batches, CAST(:question AS jsonb), :eid, :key, NULL), "
                    "(:a, :cid, :seq + 1, 'assistant', :mode, :batches, CAST(:empty AS jsonb), :eid, NULL, 'queued')"),
                    {"u": uuid.uuid4(), "a": uuid.uuid4(), "cid": cid, "seq": last + 1, "mode": mode,
                     "batches": batch_ids, "question": json.dumps({"text": request, "artifacts": []}),
                     "empty": json.dumps({"text": "", "artifacts": []}), "eid": eid, "key": key})
                if last == 0 and not conversation["title_is_custom"]:
                    s.execute(text("UPDATE assistant.conversations SET title = :title WHERE id = :cid"),
                              {"title": first_title, "cid": cid})
                s.execute(text("UPDATE assistant.conversations SET updated_at = now() WHERE id = :cid"), {"cid": cid})
                # Same transaction: the event exists if and only if the turn does.
                self._enqueue(s, str(eid))
        except exc.IntegrityError as e:
            if getattr(e.orig, "sqlstate", None) == "23505":  # messages_one_active: a concurrent submit won
                raise Conflict("Another reply is still running in this conversation") from None
            raise
        return {"execution_id": eid, "status": "queued"}, True

    def execution(self, user: str, eid: uuid.UUID) -> dict[str, Any] | None:
        with self._tx() as s:
            row = s.execute(text(
                "SELECT a.execution_id, a.status, a.stage, a.error FROM assistant.messages a "
                "JOIN assistant.conversations c ON c.id = a.conversation_id "
                "WHERE a.execution_id = :eid AND a.role = 'assistant' AND c.owner_id = :user"),
                {"eid": eid, "user": user}).mappings().one_or_none()
            return dict(row) if row else None

    def cancel(self, user: str, eid: uuid.UUID) -> dict[str, Any] | None:
        """The cancelled execution, or None if it was not active (or not the user's)."""
        with self._tx() as s:
            row = s.execute(text(
                "UPDATE assistant.messages a SET status = 'cancelled', stage = NULL, updated_at = now() "
                "FROM assistant.conversations c WHERE c.id = a.conversation_id AND c.owner_id = :user "
                "AND a.execution_id = :eid AND a.role = 'assistant' AND a.status = ANY(:active) "
                "RETURNING a.execution_id, a.status"), {"user": user, "eid": eid, "active": list(ACTIVE)}
            ).mappings().one_or_none()
            return dict(row) if row else None

    # ── Executions (worker side) ──

    def claim(self, execution_id: str, worker_id: str, stages: dict[str, str]) -> Job | None:
        """queued -> running with a new claim token, a lease and the stage for its mode.
        None when there is nothing to run: missing, finished, cancelled, or
        already claimed (a duplicate delivery)."""
        token = uuid.uuid4()
        with self._tx() as s:
            row = s.execute(text(
                "UPDATE assistant.messages a SET status = 'running', stage = CAST(:stages AS jsonb)->>a.mode, "
                "  worker_id = :worker, "
                "  claim_token = :token, lease_expires_at = clock_timestamp() + make_interval(secs => :lease), "
                "  updated_at = now() "
                "FROM assistant.messages u, assistant.conversations c "
                "WHERE a.execution_id = :eid AND a.role = 'assistant' AND a.status = 'queued' "
                "AND u.execution_id = a.execution_id AND u.role = 'user' AND c.id = a.conversation_id "
                "RETURNING a.conversation_id, a.sequence, a.mode, a.batch_ids, u.content->>'text' AS request, "
                "          c.owner_id"),
                {"stages": json.dumps(stages), "worker": worker_id, "token": token, "lease": self._lease_s,
                 "eid": uuid.UUID(execution_id)}).mappings().one_or_none()
        if row is None:
            return None
        return Job(execution_id=execution_id, claim_token=token, conversation_id=str(row["conversation_id"]),
                   owner_id=row["owner_id"], sequence=row["sequence"], mode=row["mode"],
                   batch_ids=row["batch_ids"], request=row["request"])

    def renew(self, job: Job) -> bool:
        """Extend a live lease. False once cancelled, failed or expired: never resurrects."""
        with self._tx() as s:
            return s.execute(text(
                "UPDATE assistant.messages SET lease_expires_at = clock_timestamp() + make_interval(secs => :lease) "
                f"WHERE {_FENCE}"), _fence(job, lease=self._lease_s)).rowcount == 1

    def complete(self, job: Job, content: dict[str, Any], trace: dict[str, Any]) -> bool:
        with self._tx() as s:
            cid = s.execute(text(
                "UPDATE assistant.messages SET status = 'completed', stage = NULL, content = CAST(:content AS jsonb), "
                f"trace = CAST(:trace AS jsonb), updated_at = now() WHERE {_FENCE} RETURNING conversation_id"),
                _fence(job, content=json.dumps(content), trace=json.dumps(trace))).scalar_one_or_none()
            if cid is not None:
                s.execute(text("UPDATE assistant.conversations SET updated_at = now() WHERE id = :cid"), {"cid": cid})
            return cid is not None

    def fail(self, job: Job, error: str) -> bool:
        with self._tx() as s:
            return s.execute(text(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = :error, updated_at = now() "
                f"WHERE {_FENCE}"), _fence(job, error=error)).rowcount == 1

    def written(self, job: Job, status: str) -> bool:
        """Whether this claim's own terminal write already committed: resolves a
        write whose commit outcome was unknown. Only the claim holder writes a
        terminal state with its token (recovery clears the token, cancellation
        writes 'cancelled'), so a match cannot be someone else's write."""
        with self._tx() as s:
            return s.execute(text(
                "SELECT 1 FROM assistant.messages WHERE execution_id = :eid AND role = 'assistant' "
                "AND claim_token = :token AND status = :status"),
                _fence(job, status=status)).first() is not None

    def expire_stale(self, queued_timeout_s: float) -> tuple[int, int]:
        """Periodic recovery (Celery Beat), safe to run anywhere, any number of times:
        running executions whose lease expired (a crashed or stuck worker), and
        queued executions no worker started within queued_timeout_s (an event
        lost before a worker claimed it). Both fail; nothing is re-run: the user
        retries. Clears the claim token, so a stale worker's written() never
        matches. Returns (expired, undeliverable)."""
        with self._tx() as s:
            expired = s.execute(text(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = :error, claim_token = NULL, "
                "updated_at = now() "
                "WHERE role = 'assistant' AND status = 'running' AND lease_expires_at <= clock_timestamp()"),
                {"error": LEASE_ERROR}).rowcount
            undeliverable = s.execute(text(
                "UPDATE assistant.messages SET status = 'failed', stage = NULL, error = :error, updated_at = now() "
                "WHERE role = 'assistant' AND status = 'queued' "
                "AND created_at < clock_timestamp() - make_interval(secs => :timeout)"),
                {"error": UNDELIVERABLE_ERROR, "timeout": queued_timeout_s}).rowcount
            return expired, undeliverable

    def history(self, job: Job, limit: int) -> list[Turn]:
        """Up to limit turns before this one, oldest first. Unfiltered: the caller
        decides which the user may still read."""
        if limit <= 0:
            return []
        with self._tx() as s:
            rows = s.execute(text(
                "SELECT u.mode, u.batch_ids, u.content->>'text' AS request, a.status, "
                "       a.content->>'text' AS reply, a.trace "
                "FROM assistant.messages u JOIN assistant.messages a "
                "  ON a.execution_id = u.execution_id AND a.role = 'assistant' "
                "WHERE u.conversation_id = :cid AND u.role = 'user' AND u.sequence < :seq "
                "ORDER BY u.sequence DESC LIMIT :limit"),
                {"cid": uuid.UUID(job.conversation_id), "seq": job.sequence, "limit": limit}).mappings().all()
        return [Turn(mode=r["mode"], batch_ids=r["batch_ids"], request=r["request"], status=r["status"],
                     reply=r["reply"] or "", charts=(r["trace"] or {}).get("charts", []))
                for r in reversed(rows)]
