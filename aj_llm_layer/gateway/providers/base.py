"""Shared HTTP plumbing for provider adapters (httpx, no vendor SDKs)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Iterator, Protocol, Union

import httpx

from ..errors import ErrorKind, ProviderError
from ..types import CompletionRequest, Replay, ToolCall, Usage


@dataclass(frozen=True)
class RawCompletion:
    text: str
    finish_reason: str   # stop | max_tokens | tool_calls | refused | ...
    usage: Usage
    tool_calls: tuple[ToolCall, ...] = ()
    replay: Replay | None = None
    cost_usd: float | None = None   # what the provider says it charged, where it says so


@dataclass(frozen=True)
class Delta:
    """A streamed piece: kind "text" (with text) or "thinking" (the model is reasoning; no content)."""
    kind: str
    text: str = ""


StreamItem = Union[Delta, ToolCall, RawCompletion]   # deltas and tool calls in order, then one RawCompletion


class Provider(Protocol):
    name: str

    def complete(self, request: CompletionRequest, model: str) -> RawCompletion: ...

    def stream(self, request: CompletionRequest, model: str) -> Iterator[StreamItem]: ...


def parse_arguments(raw: str | dict | None) -> dict | None:
    """Tool arguments as a dict, or None when they are not a JSON object (cut off at the token limit)."""
    if isinstance(raw, dict):
        return raw
    if not raw or not str(raw).strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def stream_sse(client: httpx.Client, provider: str, url: str, *, headers: dict, body: dict,
               timeout: float, classify) -> Iterator[tuple[str, dict]]:
    """POST and yield (event name, parsed data) for each server-sent event, or raise a classified ProviderError.

    An HTTP error before the stream starts is classified like a plain POST. A network failure or timeout
    mid-stream raises TIMEOUT / UNAVAILABLE; the caller decides whether anything already sent can stand."""
    try:
        with client.stream("POST", url, headers=headers, json=body, timeout=timeout) as response:
            if response.status_code >= 400:
                response.read()
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
                if isinstance(payload, list) and payload:
                    payload = payload[0]
                raise classify(response.status_code, payload if isinstance(payload, dict) else {})
            event, data = "", []
            for line in response.iter_lines():
                if line.startswith(":"):
                    continue
                if not line:
                    if data:
                        yield event or "message", _sse_data("\n".join(data))
                    event, data = "", []
                    continue
                field, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if field == "event":
                    event = value
                elif field == "data":
                    data.append(value)
            if data:
                yield event or "message", _sse_data("\n".join(data))
    except httpx.TimeoutException:
        raise ProviderError(ErrorKind.TIMEOUT, provider, "request timed out") from None
    except httpx.HTTPError:
        raise ProviderError(ErrorKind.UNAVAILABLE, provider, "network error") from None


def _sse_data(raw: str) -> dict:
    if raw.strip() == "[DONE]":
        return {"type": "[DONE]"}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def post_json(client: httpx.Client, provider: str, url: str, *, headers: dict, body: dict,
              timeout: float, classify) -> dict:
    """POST and return parsed JSON, or raise a classified ProviderError."""
    try:
        response = client.post(url, headers=headers, json=body, timeout=timeout)
    except httpx.TimeoutException:
        raise ProviderError(ErrorKind.TIMEOUT, provider, "request timed out") from None
    except httpx.HTTPError:
        raise ProviderError(ErrorKind.UNAVAILABLE, provider, "network error") from None
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if isinstance(payload, list) and payload:    # Gemini wraps an error in a one-item list
        payload = payload[0]
    if response.status_code >= 400:
        raise classify(response.status_code, payload if isinstance(payload, dict) else {})
    if not isinstance(payload, dict):
        raise ProviderError(ErrorKind.UNAVAILABLE, provider, "malformed response", response.status_code)
    return payload


def generic_status(provider: str, status: int) -> ProviderError:
    if status in (401, 403):
        return ProviderError(ErrorKind.AUTH, provider, "authentication failed", status)
    if status == 429:
        return ProviderError(ErrorKind.RATE_LIMIT, provider, "rate limited", status)
    if status == 408:
        return ProviderError(ErrorKind.TIMEOUT, provider, "provider timeout", status)
    if status >= 500:
        return ProviderError(ErrorKind.UNAVAILABLE, provider, "provider error", status)
    return ProviderError(ErrorKind.BAD_REQUEST, provider, "request rejected", status)
