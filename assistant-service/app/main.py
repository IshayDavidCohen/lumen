"""assistant-api: the eight operations of openapi.yaml.

    python -m app.api

Persists conversations and messages, writes the execution event through the
outbox in the submit transaction, and records cancellation. It never runs an
execution and needs neither reader nor model credentials (app/worker.py does).

Without ASSISTANT_API_DATABASE_URL the app still starts: routes validate input
and identity, then answer 503.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api.identity import CurrentUser
from .api.schemas import Conversation, Create, Error, Execution, Rename, Session, Submit
from .config import Settings, get_settings
from .domain.errors import Conflict, Forbidden, Invalid, NotFound
from .infra.authz import make_authorizer
from .infra.database import Database, open_api_database
from .infra.outbox import make_outbox
from .infra.store import Store

ERRORS = {"default": {"model": Error, "description": "Error"}}
STATUS = {NotFound: 404, Forbidden: 403, Conflict: 409, Invalid: 422}


@dataclass
class Services:
    db: Database
    store: Store


def _error(status_code: int, message: str) -> JSONResponse:
    # Lumen's error convention: code is SERVER_ERROR and clients branch on the status.
    return JSONResponse(status_code=status_code, content={"code": "SERVER_ERROR", "message": message})


async def start_services(settings: Settings) -> Services:
    db = await open_api_database(settings)
    store = Store(db.app, make_authorizer(settings, db.app), settings, make_outbox(settings))
    return Services(db=db, store=store)


async def stop_services(services: Services) -> None:
    await services.db.close()


def services(request: Request) -> Services:
    # Called inside handlers, not as a dependency, so request validation (422)
    # and identity (401) are answered first even without storage.
    found = getattr(request.app.state, "services", None)
    if found is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Assistant storage is not configured")
    return found


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.services = None
        if settings.api_database_url:
            app.state.services = await start_services(settings)
        try:
            yield
        finally:
            if app.state.services is not None:
                await stop_services(app.state.services)

    app = FastAPI(title="Lumen Assistant", version="0.4.0", lifespan=lifespan)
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

    for kind, code in STATUS.items():
        async def store_error(_: Request, exc: Exception, code: int = code) -> JSONResponse:
            return _error(code, str(exc))

        app.add_exception_handler(kind, store_error)

    @app.get("/assistant/conversations", operation_id="listConversations",
             response_model=list[Conversation], responses=ERRORS)
    async def list_conversations(user: CurrentUser, request: Request):
        """Owned conversations that have at least one message, most recently updated first."""
        return await services(request).store.list_conversations(user)

    @app.post("/assistant/conversations", operation_id="createConversation",
              response_model=Conversation, status_code=201, responses=ERRORS)
    async def create_conversation(body: Create, user: CurrentUser, request: Request):
        """Without a title, the first user message names it (no model call)."""
        return await services(request).store.create_conversation(user, body.title)

    @app.get("/assistant/conversations/{conversation_id}", operation_id="getConversation",
             response_model=Session, responses=ERRORS)
    async def get_conversation(conversation_id: str, user: CurrentUser, request: Request):
        """Messages in submission order, including pending replies."""
        return await services(request).store.get_session(user, conversation_id)

    @app.patch("/assistant/conversations/{conversation_id}", operation_id="renameConversation",
               response_model=Conversation, responses=ERRORS)
    async def rename_conversation(conversation_id: str, body: Rename, user: CurrentUser, request: Request):
        return await services(request).store.rename(user, conversation_id, body.title)

    @app.delete("/assistant/conversations/{conversation_id}", operation_id="deleteConversation",
                status_code=204, responses=ERRORS)
    async def delete_conversation(conversation_id: str, user: CurrentUser, request: Request):
        """409 while a reply is active."""
        await services(request).store.delete(user, conversation_id)
        return Response(status_code=204)

    @app.post("/assistant/conversations/{conversation_id}/messages", operation_id="submitMessage",
              response_model=Execution, status_code=202, responses=ERRORS)
    async def submit_message(
        conversation_id: str,
        body: Submit,
        idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
        user: CurrentUser,
        request: Request,
    ):
        """Persist the user message, a queued reply and the outbox event in one
        transaction; 202 after it commits. The outbox publisher delivers the event.

        An Idempotency-Key already used in the conversation returns that execution
        (same body) or 422 (different mode, content or batch_ids), as batch notes do.
        409 if another execution is active.
        """
        execution, _ = await services(request).store.submit(user, conversation_id, body, idempotency_key)
        return execution

    @app.get("/assistant/executions/{execution_id}", operation_id="getExecution",
             response_model=Execution, responses=ERRORS)
    async def get_execution(execution_id: str, user: CurrentUser, request: Request):
        return await services(request).store.get_execution(user, execution_id)

    @app.post("/assistant/executions/{execution_id}/cancel", operation_id="cancelExecution",
              response_model=Execution, responses=ERRORS)
    async def cancel_execution(execution_id: str, user: CurrentUser, request: Request):
        """Cancelled, or the terminal state it already reached. Safe to repeat.
        PostgreSQL is the authority: the worker's monitor sees it and stops."""
        execution, _ = await services(request).store.cancel(user, execution_id)
        return execution

    return app


app = create_app()
