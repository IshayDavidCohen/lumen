"""assistant-api process: python -m app.api (uvicorn, app.main:app)."""

import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run("app.main:app", host=os.environ.get("ASSISTANT_API_HOST", "0.0.0.0"),
                port=int(os.environ.get("ASSISTANT_API_PORT", "8100")))
