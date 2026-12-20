"""Who is calling.

Local development only: synthetic identities from a header (see app/config.py).
Production takes the user from the trusted gateway (ingestion-api); that
mechanism is confirmed during on-prem integration (M5) and is not built here.
The model never supplies an identity.
"""

from fastapi import HTTPException, Request

from ..config import Settings


def current_user(request: Request) -> str:
    """The caller, under the settings this app was created with (main.create_app)."""
    settings: Settings = request.app.state.settings
    user = request.headers.get(settings.synthetic_user_header) or settings.synthetic_users[0]
    if user not in settings.synthetic_users:
        raise HTTPException(status_code=401, detail="Unknown user")
    return user
