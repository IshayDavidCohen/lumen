"""The eight operations of openapi.yaml. Handlers translate HTTP to the
conversation service and back; domain errors map to statuses in main.py."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Response

from ..dependencies import Conversations, CurrentUser
from .schemas import Conversation, Create, Error, Execution, Rename, Session, Submit

router = APIRouter(prefix="/assistant", responses={"default": {"model": Error, "description": "Error"}})


@router.get("/conversations", operation_id="listConversations", response_model=list[Conversation])
async def list_conversations(user: CurrentUser, service: Conversations):
    """Owned conversations that have at least one message, most recently updated first."""
    return await service.list_conversations(user)


@router.post("/conversations", operation_id="createConversation", response_model=Conversation, status_code=201)
async def create_conversation(body: Create, user: CurrentUser, service: Conversations):
    """Without a title, the first user message names it (no model call)."""
    return await service.create_conversation(user, body.title)


@router.get("/conversations/{conversation_id}", operation_id="getConversation", response_model=Session)
async def get_conversation(conversation_id: str, user: CurrentUser, service: Conversations):
    """Messages in submission order, including pending replies."""
    return await service.get_session(user, conversation_id)


@router.patch("/conversations/{conversation_id}", operation_id="renameConversation", response_model=Conversation)
async def rename_conversation(conversation_id: str, body: Rename, user: CurrentUser, service: Conversations):
    return await service.rename(user, conversation_id, body.title)


@router.delete("/conversations/{conversation_id}", operation_id="deleteConversation", status_code=204)
async def delete_conversation(conversation_id: str, user: CurrentUser, service: Conversations):
    """409 while a reply is active."""
    await service.delete(user, conversation_id)
    return Response(status_code=204)


@router.post("/conversations/{conversation_id}/messages", operation_id="submitMessage",
             response_model=Execution, status_code=202)
async def submit_message(
    conversation_id: str,
    body: Submit,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
    user: CurrentUser,
    service: Conversations,
):
    """Persist the user message, a queued reply and the outbox event in one
    transaction; 202 after it commits. The outbox publisher delivers the event.

    An Idempotency-Key already used in the conversation returns that execution
    (same body) or 422 (different mode, content or batch_ids), as batch notes do.
    409 if another execution is active.
    """
    execution, _ = await service.submit(user, conversation_id, body.mode, body.content, body.batch_ids,
                                        idempotency_key)
    return execution


@router.get("/executions/{execution_id}", operation_id="getExecution", response_model=Execution)
async def get_execution(execution_id: str, user: CurrentUser, service: Conversations):
    return await service.get_execution(user, execution_id)


@router.post("/executions/{execution_id}/cancel", operation_id="cancelExecution", response_model=Execution)
async def cancel_execution(execution_id: str, user: CurrentUser, service: Conversations):
    """Cancelled, or the terminal state it already reached. Safe to repeat.
    PostgreSQL is the authority: the worker's monitor sees it and stops."""
    execution, _ = await service.cancel(user, execution_id)
    return execution
