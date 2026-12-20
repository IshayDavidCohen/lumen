"""Model providers: prompt messages in, one text response out.

The orchestrator depends only on ModelProvider. Two implementations:

- ScriptedProvider (scripted.py): deterministic, local, no model. Default.
- OpenAICompatibleProvider: POST {model_url}/chat/completions, the API that
  vLLM, TGI and similar servers expose. UNVERIFIED against the on-prem model:
  built to the public API shape and tested only against a mock transport.

Connecting the on-prem model (M5) is configuration (ASSISTANT_MODEL_*) if its
server speaks this API. Otherwise replace only the request and response
mapping in OpenAICompatibleProvider.complete. Expect to tune prompts/system.md
and the limits in config.py to the model's context window and speed.
"""

from typing import Protocol

import httpx

from .config import Settings

PromptMessage = dict[str, str]  # {"role": "system" | "user" | "assistant", "content": str}


class ProviderError(Exception):
    """The model could not be reached or answered with an error. The message is safe to show."""


class ModelProvider(Protocol):
    async def complete(self, messages: list[PromptMessage], *, timeout: float) -> str: ...


class OpenAICompatibleProvider:
    def __init__(self, base_url: str, model: str, api_key: str | None = None, *, json_mode: bool = False,
                 transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers, transport=transport)
        self._model = model
        self._json_mode = json_mode

    async def complete(self, messages: list[PromptMessage], *, timeout: float) -> str:
        body: dict = {"model": self._model, "messages": messages, "temperature": 0}
        if self._json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            response = await self._client.post("/chat/completions", json=body, timeout=timeout)
        except httpx.TimeoutException:
            raise ProviderError("The model did not answer in time") from None
        except httpx.HTTPError:
            raise ProviderError("The model could not be reached") from None
        if response.status_code != 200:
            raise ProviderError(f"The model returned HTTP {response.status_code}")
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (ValueError, LookupError, TypeError):
            raise ProviderError("The model returned an unexpected response") from None
        if not isinstance(content, str):
            raise ProviderError("The model returned an unexpected response")
        return content

    async def close(self) -> None:
        await self._client.aclose()


def make_provider(settings: Settings) -> ModelProvider:
    if settings.model_provider == "openai":
        if not (settings.model_url and settings.model_name):
            raise RuntimeError("ASSISTANT_MODEL_URL and ASSISTANT_MODEL_NAME are required for the openai provider")
        key = settings.model_api_key.get_secret_value() if settings.model_api_key else None
        return OpenAICompatibleProvider(settings.model_url, settings.model_name, key, json_mode=settings.model_json_mode)
    from .scripted import ScriptedProvider

    return ScriptedProvider()
