"""The eight operations of openapi.yaml, as a FastAPI router for the host app:

    from assistant.presentation import routes
    app.include_router(routes.router)
    app.dependency_overrides[routes.current_user] = your_current_user   # -> user id (str)

Handlers are synchronous (FastAPI runs them in its thread pool) and translate
HTTP to the conversation service and back. Domain errors become HTTPException
here (404, 403, 409, 422; 503 while the database is unavailable), so the host
app's own HTTPException handler formats every error.
"""

from collections.abc import Callable
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.routing import APIRoute

from .. import bootstrap
from ..application.conversations import ConversationService
from ..domain import Conflict, Forbidden, Invalid, NotFound, Unavailable
from .schemas import Conversation, Create, Error, Execution, Rename, Session, Submit

STATUS = {NotFound: 404, Forbidden: 403, Conflict: 409, Invalid: 422}
UNAVAILABLE = "The assistant database is unavailable. Try again shortly."


def current_user() -> str:
    """The caller's user ID. The host app overrides this dependency with its own
    authentication (app.dependency_overrides); the model never supplies an identity."""
    raise HTTPException(status_code=401, detail="Authentication is not configured")


class _DomainErrors(APIRoute):
    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Any:
            try:
                return await handler(request)
            except tuple(STATUS) as exc:
                raise HTTPException(status_code=STATUS[type(exc)], detail=str(exc)) from None
            except Unavailable:
                raise HTTPException(status_code=503, detail=UNAVAILABLE) from None

        return handle


def _service() -> ConversationService:
    """Read when the handler runs, after validation and identity (422 and 401 come first)."""
    if bootstrap.container is None:
        raise HTTPException(status_code=503, detail="The assistant is not configured")
    return bootstrap.container.conversations


router = APIRouter(prefix="/assistant", route_class=_DomainErrors,
                   responses={"default": {"model": Error, "description": "Error"}})
User = Annotated[str, Depends(current_user)]


@router.get("/conversations", operation_id="listConversations", response_model=list[Conversation])
def list_conversations(user: User):
    """Owned conversations that have at least one message, most recently updated first."""
    return _service().list_conversations(user)


@router.post("/conversations", operation_id="createConversation", response_model=Conversation, status_code=201)
def create_conversation(body: Create, user: User):
    """Without a title, the first user message names it (no model call)."""
    return _service().create_conversation(user, body.title)


@router.get("/conversations/{conversation_id}", operation_id="getConversation", response_model=Session)
def get_conversation(conversation_id: str, user: User):
    """Messages in submission order, including pending replies."""
    return _service().get_session(user, conversation_id)


@router.patch("/conversations/{conversation_id}", operation_id="renameConversation", response_model=Conversation)
def rename_conversation(conversation_id: str, body: Rename, user: User):
    return _service().rename(user, conversation_id, body.title)


@router.delete("/conversations/{conversation_id}", operation_id="deleteConversation", status_code=204)
def delete_conversation(conversation_id: str, user: User):
    """409 while a reply is active."""
    _service().delete(user, conversation_id)
    return Response(status_code=204)


@router.post("/conversations/{conversation_id}/messages", operation_id="submitMessage",
             response_model=Execution, status_code=202)
def submit_message(conversation_id: str, body: Submit,
                   idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")], user: User):
    """Persist the user message, a queued reply and the outbox event in one
    transaction; 202 after it commits. The outbox delivers the event.

    An Idempotency-Key already used in the conversation returns that execution
    (same body) or 422 (different mode, content or batch_ids), as batch notes do.
    409 if another execution is active.
    """
    execution, _ = _service().submit(user, conversation_id, body.mode, body.content, body.batch_ids,
                                     idempotency_key)
    return execution


@router.get("/executions/{execution_id}", operation_id="getExecution", response_model=Execution)
def get_execution(execution_id: str, user: User):
    return _service().get_execution(user, execution_id)


@router.post("/executions/{execution_id}/cancel", operation_id="cancelExecution", response_model=Execution)
def cancel_execution(execution_id: str, user: User):
    """Cancelled, or the terminal state it already reached. Safe to repeat.
    PostgreSQL is the authority: the running task sees it at its next checkpoint."""
    execution, _ = _service().cancel(user, execution_id)
    return execution
