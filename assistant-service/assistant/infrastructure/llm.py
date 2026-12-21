"""The model client: prompt messages in, one text response out.

    llm = OpenAICompatibleClient(base_url, model, api_key, json_mode=False)
    investigate(..., complete=llm.complete, ...)

POST {base_url}/chat/completions, the API that vLLM, TGI and similar servers
expose. UNVERIFIED against the on-prem model: built to the public API shape
and tested only against a mock transport. If the on-prem server speaks another
API, replace only the request and response mapping in complete(), or pass any
other function with the same signature as `complete`. Expect to tune
application/system.md and Limits to the model's context window and speed.
"""

import httpx

from ..domain import ProviderError


class OpenAICompatibleClient:
    def __init__(self, base_url: str, model: str, api_key: str | None = None, *, json_mode: bool = False,
                 transport: httpx.BaseTransport | None = None):
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, transport=transport)
        self._model = model
        self._json_mode = json_mode

    def complete(self, messages: list[dict[str, str]], timeout_s: float) -> str:
        body: dict = {"model": self._model, "messages": messages, "temperature": 0}
        if self._json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            response = self._client.post("/chat/completions", json=body, timeout=timeout_s)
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

    def close(self) -> None:
        self._client.close()
