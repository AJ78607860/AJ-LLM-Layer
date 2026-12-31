"""OpenAI Chat Completions adapter: text, native tool calling (function tools), reasoning effort and streaming."""
from __future__ import annotations

import json
from typing import Iterator

import httpx

from ..errors import ErrorKind, ProviderError
from ..types import CompletionRequest, ToolCall, Usage
from .base import (JSON_ONLY, Delta, RawCompletion, StreamItem, cached_tokens, generic_status, parse_arguments, post_json,
                   stream_sse)

NAME = "openai"
DEFAULT_BASE_URL = "https://api.openai.com/v1"
_QUOTA_CODES = {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active",
                "organization_spend_limit_exceeded", "project_spend_limit_exceeded"}


def classify(status: int, payload: dict) -> ProviderError:
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    code = str(error.get("code") or "")
    etype = str(error.get("type") or "")
    if code in _QUOTA_CODES or etype in _QUOTA_CODES:
        return ProviderError(ErrorKind.QUOTA, NAME, "out of credits", status)
    if code == "content_policy_violation" or etype == "content_policy_violation":
        return ProviderError(ErrorKind.REFUSED, NAME, "content policy", status)
    if code == "model_not_found" or status == 404:
        return ProviderError(ErrorKind.NOT_CONFIGURED, NAME, "model not found", status)
    if code == "context_length_exceeded":
        return ProviderError(ErrorKind.BAD_REQUEST, NAME, "context too long", status)
    return generic_status(NAME, status)


_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}


class OpenAIProvider:
    name = NAME
    classify = staticmethod(classify)
    efforts = _EFFORT

    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE_URL,
                 client: httpx.Client | None = None):
        self._key = api_key
        self._base = base_url.rstrip("/")
        self._url = self._base + "/chat/completions"
        self._client = client or httpx.Client()

    @property
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._key}"}

    def post(self, path: str, body: dict, timeout: float) -> dict:
        """Raw authenticated POST to this provider (used by the Responses translator)."""
        return post_json(self._client, self.name, self._base + path, headers=self._headers,
                         body=body, timeout=timeout, classify=self.classify)

    def post_stream(self, path: str, body: dict, timeout: float) -> Iterator[Delta]:
        """`post` to the Responses API, streamed: the text as it is written, then the whole answer as the return value."""
        for event, data in stream_sse(self._client, self.name, self._base + path, headers=self._headers,
                                      body={**body, "stream": True}, timeout=timeout, classify=self.classify):
            kind = data.get("type") or event
            if kind == "response.created":
                yield Delta("thinking")
            elif kind == "response.output_text.delta" and data.get("delta"):
                yield Delta("text", str(data["delta"]), str(data.get("item_id") or ""))
            elif kind in ("response.completed", "response.incomplete"):
                return data.get("response") or {}
            elif kind == "response.failed":
                raise self.classify(500, data.get("response") or {})
            elif kind == "error":
                raise self.classify(500, {"error": data.get("error") if isinstance(data.get("error"), dict) else data})
        raise ProviderError(ErrorKind.UNAVAILABLE, self.name, "stream ended early")

    def body(self, request: CompletionRequest, model: str) -> dict:
        messages = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for m in request.messages:
            messages += _messages(m)
        if request.json_mode and not any("json" in str(m.get("content") or "").lower() for m in messages):
            # JSON mode is refused (400) unless the word is in the messages.
            messages.insert(1 if request.system else 0, {"role": "system", "content": JSON_ONLY})
        body: dict = {"model": model, "messages": messages,
                      "max_completion_tokens": request.max_tokens}
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.json_mode:
            body["response_format"] = {"type": "json_object"}
        if request.tools:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                               "parameters": t.parameters}} for t in request.tools]
            if request.tool_choice == "none":
                body["tool_choice"] = "none"
        if request.effort:
            body["reasoning_effort"] = self.efforts[request.effort]
        return body

    @staticmethod
    def usage(raw: dict) -> Usage:
        return Usage(input_tokens=int(raw.get("prompt_tokens") or 0),
                     output_tokens=int(raw.get("completion_tokens") or 0), cached_tokens=cached_tokens(raw))

    def complete(self, request: CompletionRequest, model: str) -> RawCompletion:
        payload = post_json(self._client, self.name, self._url, headers=self._headers,
                            body=self.body(request, model), timeout=request.timeout_seconds, classify=self.classify)
        try:
            choice = payload["choices"][0]
            message = choice["message"]
            text = message.get("content") or ""
            finish = choice.get("finish_reason") or "stop"
            raw_calls = message.get("tool_calls") or []
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ProviderError(ErrorKind.UNAVAILABLE, self.name, "malformed response") from None
        calls = []
        for c in raw_calls if isinstance(raw_calls, list) else []:
            fn = (c or {}).get("function") or {}
            args = parse_arguments(fn.get("arguments"))
            if c.get("id") and fn.get("name") and args is not None:
                calls.append(ToolCall(id=str(c["id"]), name=str(fn["name"]), arguments=args))
        if finish == "content_filter" and not text:
            raise ProviderError(ErrorKind.REFUSED, self.name, "content filter")
        usage = payload.get("usage") or {}
        return RawCompletion(text=text, finish_reason=_finish(finish), tool_calls=tuple(calls),
                             usage=self.usage(usage))

    def stream(self, request: CompletionRequest, model: str) -> Iterator[StreamItem]:
        body = {**self.body(request, model), "stream": True, "stream_options": {"include_usage": True}}
        text, finish, used, done = [], "", {}, False
        pending: dict[int, dict] = {}
        for _event, data in stream_sse(self._client, self.name, self._url, headers=self._headers, body=body,
                                       timeout=request.timeout_seconds, classify=self.classify):
            if data.get("type") == "[DONE]":
                done = True
                break
            if data.get("error"):    # OpenAI nests it; xAI may send plain text
                raise self.classify(500, data)
            used.update({k: v for k, v in (data.get("usage") or {}).items() if v})
            for choice in data.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    text.append(str(delta["content"]))
                    yield Delta("text", str(delta["content"]))
                for tc in delta.get("tool_calls") or []:
                    slot = pending.setdefault(int(tc.get("index") or 0), {"id": "", "name": "", "arguments": ""})
                    fn = tc.get("function") or {}
                    slot["id"] = tc.get("id") or slot["id"]
                    slot["name"] = fn.get("name") or slot["name"]
                    slot["arguments"] += str(fn.get("arguments") or "")
                finish = choice.get("finish_reason") or finish
        if not (finish or done):     # the connection dropped: half an answer must not pass for a whole one
            raise ProviderError(ErrorKind.UNAVAILABLE, self.name, "stream ended early")
        finish = finish or "stop"
        calls = []
        for i in sorted(pending):
            slot = pending[i]
            args = parse_arguments(slot["arguments"])
            if slot["id"] and slot["name"] and args is not None:
                call = ToolCall(id=slot["id"], name=slot["name"], arguments=args)
                calls.append(call)
                yield call
        if finish == "content_filter" and not text:
            raise ProviderError(ErrorKind.REFUSED, self.name, "content filter")
        yield RawCompletion(text="".join(text), finish_reason=_finish(finish), tool_calls=tuple(calls),
                            usage=self.usage(used))


def _messages(m) -> list[dict]:
    """One neutral Message as Chat Completions messages (tool results become `tool` messages)."""
    if m.role == "assistant":
        out: dict = {"role": "assistant", "content": m.content or None}
        if m.tool_calls:
            out["tool_calls"] = [{"id": c.id, "type": "function",
                                  "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                                 for c in m.tool_calls]
        return [out]
    out_list = [{"role": "tool", "tool_call_id": r.call_id, "content": r.content or "(empty)"} for r in m.tool_results]
    if m.content:
        out_list.append({"role": "user", "content": m.content})
    return out_list


def _finish(reason: str) -> str:
    return {"length": "max_tokens", "stop": "stop", "content_filter": "refused",
            "tool_calls": "tool_calls"}.get(reason, reason)
