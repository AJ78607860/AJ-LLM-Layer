"""Anthropic Messages API adapter: text, native tool calling, adaptive thinking and streaming.

Tools go out as `tools` (input_schema) and come back as tool_use blocks; tool results go back as tool_result
blocks at the start of the next user turn. Thinking: current Claude models think adaptively by default; the
request's `effort` becomes `output_config.effort`. The assistant turn's own blocks (thinking with its signature,
text, tool_use) come back as `replay` and are sent back unchanged on the next call, as the API requires for
thinking to carry across a tool loop. No forced tool_choice: current models reject it with a 400.
"""
from __future__ import annotations

from typing import Iterator

import httpx

from ..errors import ErrorKind, ProviderError
from ..types import CompletionRequest, Replay, ToolCall, Usage
from .base import Delta, RawCompletion, StreamItem, generic_status, parse_arguments, post_json, stream_sse

NAME = "anthropic"
DEFAULT_BASE_URL = "https://api.anthropic.com/v1"
API_VERSION = "2023-06-01"


def classify(status: int, payload: dict) -> ProviderError:
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    etype = str(error.get("type") or "")
    message = str(error.get("message") or "").lower()
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    # A spend limit set in the Console comes back as a 400, the usage tier's own cap as a 429.
    capped = details.get("error_code") == "enforced_spend_limit_reached" or (
        status in (400, 429) and "usage limits" in message and "reached" in message)
    if status == 402 or etype == "billing_error" or "credit balance" in message or capped:
        return ProviderError(ErrorKind.QUOTA, NAME, "out of credits", status)
    if etype == "overloaded_error" or status == 529:
        return ProviderError(ErrorKind.UNAVAILABLE, NAME, "overloaded", status)
    if etype == "rate_limit_error":
        return ProviderError(ErrorKind.RATE_LIMIT, NAME, "rate limited", status)
    if etype == "not_found_error" or status == 404:
        return ProviderError(ErrorKind.NOT_CONFIGURED, NAME, "model not found", status)
    if etype in ("authentication_error", "permission_error"):
        return ProviderError(ErrorKind.AUTH, NAME, "authentication failed", status)
    return generic_status(NAME, status)


class AnthropicProvider:
    name = NAME

    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE_URL,
                 client: httpx.Client | None = None):
        self._key = api_key
        self._base = base_url.rstrip("/")
        self._url = self._base + "/messages"
        self._client = client or httpx.Client()

    @property
    def _headers(self) -> dict:
        return {"x-api-key": self._key, "anthropic-version": API_VERSION}

    def post(self, path: str, body: dict, timeout: float) -> dict:
        """Raw authenticated POST to this provider (used by the Responses translator)."""
        return post_json(self._client, NAME, self._base + path, headers=self._headers,
                         body=body, timeout=timeout, classify=classify)

    def body(self, request: CompletionRequest, model: str) -> dict:
        system = request.system or ""
        if request.json_mode:
            system = (system + "\n\n" if system else "") + \
                "Respond with a single valid JSON object and nothing else."
        body: dict = {"model": model, "max_tokens": request.max_tokens,
                      "messages": _merge_turns(request)}
        if system:
            body["system"] = system
        if request.tools:
            body["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                             for t in request.tools]
            if request.tool_choice == "none":
                body["tool_choice"] = {"type": "none"}
        if request.effort:
            body["output_config"] = {"effort": request.effort}
        # No temperature/top_p/top_k: current Claude models reject sampling parameters
        # with HTTP 400 invalid_request_error, which made every Anthropic call fail as bad_request on staging.
        return body

    def complete(self, request: CompletionRequest, model: str) -> RawCompletion:
        payload = post_json(self._client, NAME, self._url, headers=self._headers,
                            body=self.body(request, model), timeout=request.timeout_seconds, classify=classify)
        blocks = payload.get("content")
        if not isinstance(blocks, list):
            raise ProviderError(ErrorKind.UNAVAILABLE, NAME, "malformed response")
        usage = payload.get("usage") or {}
        return _result([b for b in blocks if isinstance(b, dict)], payload.get("stop_reason") or "end_turn", model,
                       int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0))

    def stream(self, request: CompletionRequest, model: str) -> Iterator[StreamItem]:
        body = {**self.body(request, model), "stream": True}
        blocks: dict[int, dict] = {}
        partial: dict[int, str] = {}
        stop, tokens_in, tokens_out, done = "", 0, 0, False
        for event, data in stream_sse(self._client, NAME, self._url, headers=self._headers, body=body,
                                      timeout=request.timeout_seconds, classify=classify):
            kind = data.get("type") or event
            if kind == "message_start":
                usage = (data.get("message") or {}).get("usage") or {}
                tokens_in = int(usage.get("input_tokens") or 0)
                tokens_out = int(usage.get("output_tokens") or 0)
            elif kind == "content_block_start":
                i, block = int(data.get("index") or 0), dict(data.get("content_block") or {})
                blocks[i] = block
                if block.get("type") == "tool_use":
                    partial[i] = ""
                elif block.get("type") in ("thinking", "redacted_thinking"):
                    yield Delta("thinking")
            elif kind == "content_block_delta":
                i, delta = int(data.get("index") or 0), data.get("delta") or {}
                block = blocks.setdefault(i, {"type": "text", "text": ""})
                dtype = delta.get("type")
                if dtype == "text_delta":
                    block["text"] = block.get("text", "") + str(delta.get("text") or "")
                    if delta.get("text"):
                        yield Delta("text", str(delta["text"]))
                elif dtype == "thinking_delta":
                    block["thinking"] = block.get("thinking", "") + str(delta.get("thinking") or "")
                elif dtype == "signature_delta":
                    block["signature"] = str(delta.get("signature") or "")
                elif dtype == "input_json_delta":
                    partial[i] = partial.get(i, "") + str(delta.get("partial_json") or "")
            elif kind == "content_block_stop":
                i = int(data.get("index") or 0)
                block = blocks.get(i) or {}
                if block.get("type") == "tool_use":
                    args = parse_arguments(partial.pop(i, ""))
                    if args is None:
                        block["_incomplete"] = True
                    else:
                        block["input"] = args
                        yield ToolCall(id=str(block.get("id") or ""), name=str(block.get("name") or ""), arguments=args)
            elif kind == "message_delta":
                stop = (data.get("delta") or {}).get("stop_reason") or stop
                tokens_out = int((data.get("usage") or {}).get("output_tokens") or tokens_out)
            elif kind == "message_stop":
                done = True
            elif kind == "error":
                err = data.get("error") if isinstance(data.get("error"), dict) else {}
                status = 529 if err.get("type") == "overloaded_error" else 500
                raise classify(status, data)
        if not (stop or done):       # the connection dropped: half an answer must not pass for a whole one
            raise ProviderError(ErrorKind.UNAVAILABLE, NAME, "stream ended early")
        ordered = []
        for i in sorted(blocks):
            b = blocks[i]
            if b.pop("_incomplete", False) or (b.get("type") == "tool_use" and i in partial):
                continue                    # a tool call cut off before its arguments closed is never run or replayed
            ordered.append(b)
        yield _result(ordered, stop or "end_turn", model, tokens_in, tokens_out)


def _result(blocks: list[dict], stop: str, model: str, tokens_in: int, tokens_out: int) -> RawCompletion:
    text = "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
    calls = tuple(ToolCall(id=str(b.get("id") or ""), name=str(b.get("name") or ""),
                           arguments=b.get("input") if isinstance(b.get("input"), dict) else {})
                  for b in blocks if b.get("type") == "tool_use" and b.get("id") and b.get("name"))
    if stop == "refusal" and not text and not calls:
        raise ProviderError(ErrorKind.REFUSED, NAME, "refusal")
    replay = None
    if any(b.get("type") != "text" for b in blocks):
        replay = Replay(provider=NAME, model=model, content=tuple(blocks))
    return RawCompletion(text=text, finish_reason=_finish(stop), tool_calls=calls, replay=replay,
                         usage=Usage(input_tokens=tokens_in, output_tokens=tokens_out))


def _blocks(m) -> list[dict]:
    """One neutral Message as Anthropic content blocks."""
    if m.role == "assistant" and m.replay is not None and m.replay.provider == NAME and m.replay.content:
        # Unchanged, thinking signatures included. A model that can't read a thinking block has it dropped by
        # the API itself, unbilled, so a fallback within Anthropic still works.
        return [dict(b) for b in m.replay.content]
    out: list[dict] = []
    for r in m.tool_results:            # tool results come first in a user turn
        block = {"type": "tool_result", "tool_use_id": r.call_id, "content": r.content or "(empty)"}
        if r.is_error:
            block["is_error"] = True
        out.append(block)
    if m.content:
        out.append({"type": "text", "text": m.content})
    for c in m.tool_calls:
        out.append({"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments})
    return out


def _merge_turns(request: CompletionRequest) -> list[dict]:
    """Anthropic needs alternating roles starting with user; merge consecutive same-role turns.
    Plain text turns stay plain strings; a turn with tools, tool results or replayed blocks becomes a block list."""
    merged: list[dict] = []
    for m in request.messages:
        plain = not m.tool_calls and not m.tool_results and m.replay is None
        content = m.content if plain else _blocks(m)
        if merged and merged[-1]["role"] == m.role:
            prev = merged[-1]["content"]
            if isinstance(prev, str) and isinstance(content, str):
                merged[-1]["content"] = prev + "\n\n" + content
            else:
                as_blocks = lambda c: [{"type": "text", "text": c}] if isinstance(c, str) else c  # noqa: E731
                merged[-1]["content"] = as_blocks(prev) + as_blocks(content)
        else:
            merged.append({"role": m.role, "content": content})
    for turn in merged:                 # the API wants tool results ahead of any text in a user turn
        if turn["role"] == "user" and isinstance(turn["content"], list):
            turn["content"].sort(key=lambda b: b.get("type") != "tool_result")
    if merged[0]["role"] != "user":
        merged.insert(0, {"role": "user", "content": "(conversation continues)"})
    return merged


def _finish(reason: str) -> str:
    return {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "max_tokens",
            "refusal": "refused", "tool_use": "tool_calls"}.get(reason, reason)
