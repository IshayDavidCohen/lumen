"""Conversation rules for assistant-api.

- Ownership first: another user's conversation or execution is a 404, before
  any batch check, so nothing about it is revealed.
- Batch access is re-checked on every read: a turn whose batches the user can
  no longer read is hidden entirely, user message included (decision 7). A
  derived title is masked when its first turn is hidden; a conversation with
  every turn hidden is "Restricted conversation", still listed so the user can
  delete it.
- Submission uses one database connection at a time: ownership, then batch
  access (the authorizer may not be a database, and must not run under the row
  lock), then one transaction that re-checks ownership and writes the turn
  with its outbox event (ConversationRepository.submit).
"""

import re
import uuid
from typing import TYPE_CHECKING, Any

from ..domain.errors import Forbidden, Invalid, NotFound
from ..domain.models import ACTIVE
from .ports import BatchAuthorizer

if TYPE_CHECKING:  # the only implementation; not replaced, so no protocol
    from ..infra.conversation_repository import ConversationRepository

NEW_TITLE = "New conversation"
HIDDEN_TITLE = "Untitled conversation"
RESTRICTED_TITLE = "Restricted conversation"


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


def _conversation(row: dict[str, Any], turns: list[list[str]], readable: set[str]) -> dict[str, Any]:
    title = row["title"]
    visible = [set(t) <= readable for t in turns]
    if visible and not any(visible):
        title = RESTRICTED_TITLE  # even a custom title may describe hidden content
    elif visible and not visible[0] and not row["title_is_custom"]:
        title = HIDDEN_TITLE  # derived from a turn the user can no longer see
    return {"id": str(row["id"]), "title": title, "updated_at": row["updated_at"]}


class ConversationService:
    def __init__(self, repository: "ConversationRepository", authorizer: BatchAuthorizer, title_max_chars: int):
        self._repo = repository
        self._authz = authorizer
        self._title_max_chars = title_max_chars

    async def list_conversations(self, user: str) -> list[dict[str, Any]]:
        rows = await self._repo.listed(user)
        readable = await self._authz.readable(user, {b for r in rows for t in r["turns"] for b in t})
        return [_conversation(r, r["turns"], readable) for r in rows]

    async def create_conversation(self, user: str, title: str | None) -> dict[str, Any]:
        row = await self._repo.create(user, title if title is not None else NEW_TITLE, title is not None)
        return _conversation(row, [], set())

    async def get_session(self, user: str, conversation_id: str) -> dict[str, Any]:
        conversation, rows = await self._repo.session(user, _uuid(conversation_id))
        readable = await self._authz.readable(user, {b for r in rows for b in r["batch_ids"]})
        turns = [r["batch_ids"] for r in rows if r["role"] == "user"]
        messages = [
            {"id": str(r["id"]), "role": r["role"], "mode": r["mode"], "batch_ids": r["batch_ids"],
             "content": r["content"], "created_at": r["created_at"], "execution": _execution(r)}
            for r in rows
            if set(r["batch_ids"]) <= readable
        ]
        return {"conversation": _conversation(conversation, turns, readable), "messages": messages}

    async def rename(self, user: str, conversation_id: str, title: str) -> dict[str, Any]:
        if not title.strip():
            raise Invalid("Enter a title")
        return _conversation(await self._repo.rename(user, _uuid(conversation_id), title), [], set())

    async def delete(self, user: str, conversation_id: str) -> None:
        """409 while a reply is active."""
        await self._repo.delete(user, _uuid(conversation_id))

    async def submit(self, user: str, conversation_id: str, mode: str, text: str, batch_ids: list[str],
                     key: uuid.UUID) -> tuple[dict[str, Any], bool]:
        """(execution, created). An identical retry returns the original execution, not created."""
        cid = _uuid(conversation_id)
        if not await self._repo.owns(user, cid):
            raise NotFound("Conversation not found")  # before batch checks: reveals nothing
        await self._authorize(user, batch_ids)
        row, created = await self._repo.submit(user, cid, mode, text, batch_ids, key,
                                               title_from(text, self._title_max_chars))
        return _execution(row), created

    async def _authorize(self, user: str, batch_ids: list[str]) -> None:
        if not batch_ids:
            return
        denied = set(batch_ids) - await self._authz.readable(user, batch_ids)
        if not denied:
            return
        unknown = sorted(denied - await self._repo.existing_batches(sorted(denied)))
        if unknown:
            raise NotFound(f"Unknown batch: {', '.join(unknown)}")
        raise Forbidden(f"You don't have access to {', '.join(sorted(denied))}")

    async def get_execution(self, user: str, execution_id: str) -> dict[str, Any]:
        row = await self._repo.execution(user, _uuid(execution_id))
        if row is None:
            raise NotFound("Execution not found")
        return _execution(row)

    async def cancel(self, user: str, execution_id: str) -> tuple[dict[str, Any], bool]:
        """(execution, cancelled_now). Repeating it, or cancelling a finished one, changes nothing."""
        row = await self._repo.cancel(user, _uuid(execution_id))
        if row is not None:
            return _execution(row), True
        return await self.get_execution(user, execution_id), False
