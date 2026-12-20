"""FastAPI app: the eight operations of openapi.yaml.

M0 freezes the interface only. Every route validates its input, resolves the
caller and answers 501 until the store and orchestrator land in M2.
"""

from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .config import Settings, get_settings
from .identity import CurrentUser
from .schemas import Conversation, Create, Error, Execution, Rename, Session, Submit

ERRORS = {"default": {"model": Error, "description": "Error"}}


def _error(status_code: int, message: str) -> JSONResponse:
    # Lumen's error convention: code is SERVER_ERROR and clients branch on the status.
    return JSONResponse(status_code=status_code, content={"code": "SERVER_ERROR", "message": message})


def _not_implemented() -> HTTPException:
    return HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Not implemented until M2")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="Lumen Assistant", version="0.2.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "Idempotency-Key", settings.synthetic_user_header],
    )

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        return _error(exc.status_code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        message = first.get("msg", "Invalid request")
        return _error(422, f"{where}: {message}" if where else message)

    @app.get("/assistant/conversations", operation_id="listConversations",
             response_model=list[Conversation], responses=ERRORS)
    def list_conversations(user: CurrentUser):
        """Owned conversations that have at least one message, most recently updated first."""
        raise _not_implemented()

    @app.post("/assistant/conversations", operation_id="createConversation",
              response_model=Conversation, status_code=201, responses=ERRORS)
    def create_conversation(body: Create, user: CurrentUser):
        """Without a title, the first user message names it (no model call)."""
        raise _not_implemented()

    @app.get("/assistant/conversations/{conversation_id}", operation_id="getConversation",
             response_model=Session, responses=ERRORS)
    def get_conversation(conversation_id: str, user: CurrentUser):
        """Messages in submission order, including pending replies."""
        raise _not_implemented()

    @app.patch("/assistant/conversations/{conversation_id}", operation_id="renameConversation",
               response_model=Conversation, responses=ERRORS)
    def rename_conversation(conversation_id: str, body: Rename, user: CurrentUser):
        raise _not_implemented()

    @app.delete("/assistant/conversations/{conversation_id}", operation_id="deleteConversation",
                status_code=204, responses=ERRORS)
    def delete_conversation(conversation_id: str, user: CurrentUser):
        """409 while a reply is active."""
        raise _not_implemented()

    @app.post("/assistant/conversations/{conversation_id}/messages", operation_id="submitMessage",
              response_model=Execution, status_code=202, responses=ERRORS)
    def submit_message(
        conversation_id: str,
        body: Submit,
        idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
        user: CurrentUser,
    ):
        """Persist the user message and a pending reply atomically, then start the execution.

        An Idempotency-Key already used in the conversation returns that execution
        (same body) or 422 (different mode, content or batch_ids), as batch notes do.
        409 if another execution is active.
        """
        raise _not_implemented()

    @app.get("/assistant/executions/{execution_id}", operation_id="getExecution",
             response_model=Execution, responses=ERRORS)
    def get_execution(execution_id: str, user: CurrentUser):
        raise _not_implemented()

    @app.post("/assistant/executions/{execution_id}/cancel", operation_id="cancelExecution",
              response_model=Execution, responses=ERRORS)
    def cancel_execution(execution_id: str, user: CurrentUser):
        """Cancelled, or the terminal state it already reached. Safe to repeat."""
        raise _not_implemented()

    return app


app = create_app()
