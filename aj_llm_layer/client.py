"""Thin client for apps that call the LLM Layer over HTTP (AJ Assistant, Calibre, ...).

    from aj_llm_layer.client import LLMClient
    llm = LLMClient(base_url=os.environ["AJ_LLM_LAYER_URL"], api_key=os.environ["AJ_LLM_LAYER_KEY"])
    reply = llm.chat("Summarise this email", system="You are AJ.", purpose="email_summary",
                     data_class="personal")
    print(reply.text, reply.provider, reply.fallback_used)

Only depends on httpx and the shared pydantic types.
"""
from __future__ import annotations

import json
from typing import Iterator

import httpx

from .gateway.errors import ErrorKind, GatewayError
from .gateway.types import Attempt, CompletionRequest, CompletionResult, Message, StreamEvent


class LLMClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 120.0,
                 client: httpx.Client | None = None, app: str | None = None, source: str | None = None):
        """`app` is this app's own name, as listed in AJ_LLM_GATEWAY_KEYS. It is only used to say whose sign-in
        failed when the key is wrong: the key alone decides who the caller is.
        `source` says where the calls come from, such as a repository or a service. The owner sees it in the call log."""
        self._url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}"}
        if app:
            self._headers["X-AJ-App"] = app
        if source:
            self._headers["X-AJ-Source"] = source
        self._timeout = timeout
        self._client = client or httpx.Client()

    def complete(self, request: CompletionRequest) -> CompletionResult:
        try:
            response = self._client.post(f"{self._url}/v1/complete", headers=self._headers,
                                         content=request.model_dump_json(),
                                         timeout=self._timeout)
        except httpx.TimeoutException:
            raise GatewayError(ErrorKind.TIMEOUT, (), "LLM Layer timed out") from None
        except httpx.HTTPError:
            raise GatewayError(ErrorKind.UNAVAILABLE, (), "LLM Layer unreachable") from None
        if response.status_code == 200:
            return CompletionResult.model_validate(response.json())
        raise self._error(response)

    def stream(self, request: CompletionRequest) -> Iterator[StreamEvent]:
        """POST /v1/complete/stream: StreamEvents as they arrive, ending with one `done` or `error` event.
        Raises GatewayError only when the Layer refuses the call before streaming (bad key, invalid request)."""
        try:
            with self._client.stream("POST", f"{self._url}/v1/complete/stream", headers=self._headers,
                                     content=request.model_dump_json(), timeout=self._timeout) as response:
                if response.status_code != 200:
                    response.read()
                    raise self._error(response)
                data: list[str] = []
                ended = False
                for line in response.iter_lines():
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip())
                    elif not line and data:
                        event = StreamEvent.model_validate(json.loads("\n".join(data)))
                        data = []
                        yield event
                        if event.type in ("done", "error"):
                            ended = True
                            return
                if not ended:
                    yield StreamEvent(type="error", error=ErrorKind.UNAVAILABLE.value, text="LLM Layer stream ended early")
        except httpx.TimeoutException:
            yield StreamEvent(type="error", error=ErrorKind.TIMEOUT.value, text="LLM Layer timed out")
        except httpx.HTTPError:
            yield StreamEvent(type="error", error=ErrorKind.UNAVAILABLE.value, text="LLM Layer unreachable")

    @staticmethod
    def _error(response) -> GatewayError:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        try:
            kind = ErrorKind(payload.get("error"))
        except ValueError:
            kind = ErrorKind.BAD_REQUEST if response.status_code in (400, 422) else ErrorKind.UNAVAILABLE
        attempts = tuple(Attempt.model_validate(a) for a in payload.get("attempts", []))
        return GatewayError(kind, attempts,
                            payload.get("message") or f"LLM Layer returned HTTP {response.status_code}")

    def feedback(self, call_id: str, correct: bool, *, by: str = "person") -> dict:
        """Tell the Layer whether an answer was right; this is how it learns which model is best.
        `by`: "person", or "check" when your own program decided. A check says so in the body too: a Layer too old to tell the two
        apart then refuses it, instead of counting it as a person's."""
        response = self._client.post(f"{self._url}/v1/feedback", headers={**self._headers, "X-AJ-Graded-By": by},
                                     json={"call_id": call_id, "correct": correct, **({"by": by} if by != "person" else {})},
                                     timeout=self._timeout)
        response.raise_for_status()
        return response.json()

    def supermarket(self, **filters) -> dict:
        """Models this app may choose, with price and privacy rating. Filters: search, provider, pool ("private" or
        "all"), ready, max_input_price, sort ("name" or "price"), limit, offset."""
        response = self._client.get(f"{self._url}/v1/supermarket", headers=self._headers, timeout=self._timeout,
                                    params={k: v for k, v in filters.items() if v is not None})
        response.raise_for_status()
        return response.json()

    def tool_review(self) -> dict:
        """This app's tools over 30 days: `unused` names the ones no model ever asked for. Leave them out of the
        next calls and every answer gets faster and cheaper."""
        response = self._client.get(f"{self._url}/v1/tools/review", headers=self._headers, timeout=self._timeout)
        response.raise_for_status()
        return response.json()

    def chat(self, prompt: str, *, system: str | None = None, history: list[dict] | None = None,
             **options) -> CompletionResult:
        messages = [Message(**m) for m in (history or [])]
        messages.append(Message(role="user", content=prompt))
        return self.complete(CompletionRequest(messages=tuple(messages), system=system, **options))
