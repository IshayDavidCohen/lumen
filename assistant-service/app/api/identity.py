"""Who is calling.

Local development only: synthetic identities from a header (see config.py).
Production takes the user from the trusted gateway (ingestion-api); that
mechanism is confirmed during on-prem integration (M5) and is not built here.
The model never supplies an identity.
"""

from typing import Annotated

from fastapi import Depends, HTTPException, Request

from ..config import Settings, get_settings


def current_user(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> str:
    user = request.headers.get(settings.synthetic_user_header) or settings.synthetic_users[0]
    if user not in settings.synthetic_users:
        raise HTTPException(status_code=401, detail="Unknown user")
    return user


CurrentUser = Annotated[str, Depends(current_user)]
