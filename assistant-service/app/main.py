"""FastAPI app: the eight operations of openapi.yaml.

Without database settings (ASSISTANT_APP_DATABASE_URL, ASSISTANT_READER_DATABASE_URL)
the app still starts: routes validate input and identity, then answer 503.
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

from .authz import make_authorizer
from .catalog import load_catalog
from .config import Settings, get_settings
from .db import Database, open_database
from .executor import Executor
from .identity import CurrentUser
from .model import ModelProvider, make_provider
from .orchestrator import Orchestrator
from .schemas import Conversation, Create, Error, Execution, Rename, Session, Submit
from .store import Conflict, Forbidden, Invalid, NotFound, Store
from .worker import Worker

ERRORS = {"default": {"model": Error, "description": "Error"}}
STATUS = {NotFound: 404, Forbidden: 403, Conflict: 409, Invalid: 422}


@dataclass
class Services:
    db: Database
    store: Store
    executor: Executor
    worker: Worker
    provider: ModelProvider


def _error(status_code: int, message: str) -> JSONResponse:
    # Lumen's error convention: code is SERVER_ERROR and clients branch on the status.
    return JSONResponse(status_code=status_code, content={"code": "SERVER_ERROR", "message": message})


async def start_services(settings: Settings) -> Services:
    db = await open_database(settings)
    catalog = load_catalog(str(settings.catalog_path))
    authorizer = make_authorizer(settings, db.app)
    store = Store(db.app, authorizer, settings)
    executor = Executor(db, settings)
    await executor.verify_isolation(catalog)
    provider = make_provider(settings)
    orchestrator = Orchestrator(store, db, executor, provider, authorizer, catalog, settings)
    worker = Worker(store, orchestrator, settings.max_concurrent_executions)
    await worker.start()
    return Services(db=db, store=store, executor=executor, worker=worker, provider=provider)


async def stop_services(services: Services) -> None:
    await services.worker.stop()
    close = getattr(services.provider, "close", None)
    if close is not None:
        await close()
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
        if settings.app_database_url and settings.reader_database_url:
            app.state.services = await start_services(settings)
        try:
            yield
        finally:
            if app.state.services is not None:
                await stop_services(app.state.services)

    app = FastAPI(title="Lumen Assistant", version="0.3.0", lifespan=lifespan)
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
        """Persist the user message and a pending reply atomically, then start the execution.

        An Idempotency-Key already used in the conversation returns that execution
        (same body) or 422 (different mode, content or batch_ids), as batch notes do.
        409 if another execution is active.
        """
        svc = services(request)
        execution, created = await svc.store.submit(user, conversation_id, body, idempotency_key)
        if created:
            svc.worker.enqueue(execution["execution_id"])
        return execution

    @app.get("/assistant/executions/{execution_id}", operation_id="getExecution",
             response_model=Execution, responses=ERRORS)
    async def get_execution(execution_id: str, user: CurrentUser, request: Request):
        return await services(request).store.get_execution(user, execution_id)

    @app.post("/assistant/executions/{execution_id}/cancel", operation_id="cancelExecution",
              response_model=Execution, responses=ERRORS)
    async def cancel_execution(execution_id: str, user: CurrentUser, request: Request):
        """Cancelled, or the terminal state it already reached. Safe to repeat."""
        svc = services(request)
        execution, cancelled_now = await svc.store.cancel(user, execution_id)
        if cancelled_now:
            svc.worker.cancel(execution_id)
        return execution

    return app


app = create_app()
