"""assistant-api: the eight operations of openapi.yaml (api/routes.py).

    python -m app.api

Persists conversations and messages, writes the execution event through the
outbox in the submit transaction, and records cancellation. It never runs an
execution and needs neither reader, broker nor model credentials
(bootstrap.ApiContainer; app/worker.py runs executions).

Without ASSISTANT_API_DATABASE_URL the app still starts: routes validate input
and identity, then answer 503.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api.routes import router
from .bootstrap import ApiContainer
from .config import Settings, get_settings
from .domain.errors import Conflict, Forbidden, Invalid, NotFound, Unavailable

STATUS = {NotFound: 404, Forbidden: 403, Conflict: 409, Invalid: 422}


def _error(status_code: int, message: str) -> JSONResponse:
    # Lumen's error convention: code is SERVER_ERROR and clients branch on the status.
    return JSONResponse(status_code=status_code, content={"code": "SERVER_ERROR", "message": message})


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.container = await ApiContainer.open(settings) if settings.api_database_url else None
        try:
            yield
        finally:
            if app.state.container is not None:
                await app.state.container.close()

    app = FastAPI(title="Lumen Assistant", version="0.4.0", lifespan=lifespan)
    app.state.settings = settings  # identity and CORS follow this app's settings, not the process default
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
        async def domain_error(_: Request, exc: Exception, code: int = code) -> JSONResponse:
            return _error(code, str(exc))

        app.add_exception_handler(kind, domain_error)

    @app.exception_handler(Unavailable)
    async def unavailable(_: Request, exc: Unavailable) -> JSONResponse:
        # The database is down or unreachable: transient, and the client may retry.
        return _error(503, "The assistant database is unavailable. Try again shortly.")

    app.include_router(router)
    return app


app = create_app()
