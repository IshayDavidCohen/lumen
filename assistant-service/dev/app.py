"""SYNTHETIC: a standalone API for local development, standing in for the host
application that would include the Assistant's router.

    uvicorn dev.app:app --host 0.0.0.0 --port 8100

Adds what the host normally provides: Lumen's error format, CORS for the Vite
dev server, and synthetic identities from the X-Lumen-Dev-User header
(synthetic-user-1 by default, or synthetic-user-2). Without
ASSISTANT_DATABASE_URL the routes validate input and identity, then answer 503.
"""

import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from assistant.presentation import routes

USER_HEADER = "X-Lumen-Dev-User"
USERS = ("synthetic-user-1", "synthetic-user-2")


def synthetic_user(request: Request) -> str:
    user = request.headers.get(USER_HEADER) or USERS[0]
    if user not in USERS:
        raise HTTPException(status_code=401, detail="Unknown user")
    return user


def _error(status_code: int, message: str) -> JSONResponse:
    # Lumen's error convention: code is SERVER_ERROR and clients branch on the status.
    return JSONResponse(status_code=status_code, content={"code": "SERVER_ERROR", "message": message})


def create_app() -> FastAPI:
    app = FastAPI(title="Lumen Assistant", version="0.5.0")
    origins = os.environ.get("ASSISTANT_CORS_ORIGINS", "http://localhost:5173").split(",")
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "PATCH", "DELETE"],
                       allow_headers=["Content-Type", "Idempotency-Key", USER_HEADER])

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        return _error(exc.status_code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        message = first.get("msg", "Invalid request")
        return _error(422, f"{where}: {message}" if where else message)

    app.include_router(routes.router)
    app.dependency_overrides[routes.current_user] = synthetic_user
    return app


if os.environ.get("ASSISTANT_DATABASE_URL"):
    from .wiring import configure_from_env

    configure_from_env()
app = create_app()
