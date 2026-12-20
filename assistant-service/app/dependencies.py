"""FastAPI dependencies: what routes receive through Depends."""

from typing import Annotated

from fastapi import Depends, HTTPException, Request, status

from .api.identity import current_user
from .application.conversations import ConversationService


class _Unconfigured:
    """The service when ASSISTANT_API_DATABASE_URL is unset. It fails on first
    use, inside the handler: a dependency that raised would answer 503 before
    request validation (422) and identity (401)."""

    def __getattr__(self, name: str):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Assistant storage is not configured")


_UNCONFIGURED = _Unconfigured()


def conversation_service(request: Request) -> ConversationService:
    container = getattr(request.app.state, "container", None)
    return container.conversations if container is not None else _UNCONFIGURED  # type: ignore[return-value]


Conversations = Annotated[ConversationService, Depends(conversation_service)]
CurrentUser = Annotated[str, Depends(current_user)]
