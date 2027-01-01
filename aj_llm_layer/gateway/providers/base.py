"""Shared HTTP plumbing for provider adapters (httpx, no vendor SDKs)."""
from __future__ import annotations

import json
import time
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
    account: int = 0                # which of our two accounts there answered: 1 or 2. 0 when we have only one
    refused: tuple[tuple[int, str], ...] = ()   # accounts that turned the call down first, and why


@dataclass(frozen=True)
class Delta:
    """A streamed piece: kind "text" (with text) or "thinking" (the model is reasoning; no content)."""
    kind: str
    text: str = ""
    part: str = ""     # which message of the answer it belongs to, for an answer that has several


StreamItem = Union[Delta, ToolCall, RawCompletion]   # deltas and tool calls in order, then one RawCompletion


def cached_tokens(usage: dict) -> int:
    """Input tokens billed at the lower price for text the company had just read. Each has its own name for them."""
    for field in ("prompt_tokens_details", "input_tokens_details"):
        if isinstance(usage.get(field), dict):
            return max(0, int(usage[field].get("cached_tokens") or 0))
    return max(0, int(usage.get("prompt_cache_hit_tokens") or 0))        # DeepSeek


JSON_ONLY = "Respond with a single valid JSON object and nothing else."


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


def _refused(response: httpx.Response, classify) -> ProviderError:
    """The classified error for an HTTP error answer, with how long the provider asked us to wait."""
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if isinstance(payload, list) and payload:    # Gemini wraps an error in a one-item list
        payload = payload[0]
    exc = classify(response.status_code, payload if isinstance(payload, dict) else {})
    for header, unit in (("retry-after-ms", 1000), ("retry-after", 1)):
        try:
            seconds = float(response.headers[header]) / unit
        except (KeyError, ValueError):           # missing, or a date: rare, and not worth a guess
            continue
        if 0 <= seconds < float("inf"):
            exc.retry_after = seconds
            break
    return exc


def stream_sse(client: httpx.Client, provider: str, url: str, *, headers: dict, body: dict,
               timeout: float, classify) -> Iterator[tuple[str, dict]]:
    """POST and yield (event name, parsed data) for each server-sent event, or raise a classified ProviderError.

    An HTTP error before the stream starts is classified like a plain POST. A network failure or timeout
    mid-stream raises TIMEOUT / UNAVAILABLE; the caller decides whether anything already sent can stand."""
    try:
        with client.stream("POST", url, headers=headers, json=body, timeout=timeout) as response:
            if response.status_code >= 400:
                response.read()
                raise _refused(response, classify)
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
    """POST and return parsed JSON, or raise a classified ProviderError. `timeout` covers the whole answer: httpx
    alone only limits the gap between two pieces, and some hosts send blank lines to keep a slow call open."""
    ends = time.monotonic() + timeout
    try:
        with client.stream("POST", url, headers=headers, json=body, timeout=timeout) as streamed:
            content = bytearray()
            for piece in streamed.iter_bytes():
                content += piece
                if time.monotonic() > ends:
                    raise ProviderError(ErrorKind.TIMEOUT, provider, "request timed out")
        # Already decompressed, so the headers that describe the wire form no longer apply.
        response = httpx.Response(streamed.status_code, content=bytes(content), headers=[
            (k, v) for k, v in streamed.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")])
    except httpx.TimeoutException:
        raise ProviderError(ErrorKind.TIMEOUT, provider, "request timed out") from None
    except httpx.HTTPError:
        raise ProviderError(ErrorKind.UNAVAILABLE, provider, "network error") from None
    if response.status_code >= 400:
        raise _refused(response, classify)
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if isinstance(payload, list) and payload:
        payload = payload[0]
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
