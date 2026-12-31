"""Adapter for every other company: OpenAI's Chat Completions shape, plus the differences providers.json lists.

One class serves them all. What differs between companies is data in providers.json, not code:

max_tokens_field    name of the output limit (default `max_tokens`)
efforts             missing: effort levels clamped to low/medium/high; null: effort isn't sent; {}: sent unchanged;
                    a map: these levels are replaced, the rest sent unchanged
temperature         false: never sent, the company fixes it
extra               fields added to every request
auth_header         header that carries the key, instead of `Authorization: Bearer`
json_object         false: no `response_format`; the instruction alone asks for JSON
stream_usage        false: rejects `stream_options`; usage arrives by itself
signatures          Gemini: a tool call made by another model needs a placeholder signature
reasoning_required  a tool conversation is refused unless every assistant turn carries its reasoning
routing_privacy     a gateway that can be told to use only hosts that keep nothing (OpenRouter)
live_prices         its model list carries prices, in USD per token (market.py)
private_hosts_path  its list of hosts that keep nothing (market.py)
reports_cost        `usage.cost` is what was charged, in USD
"""
from __future__ import annotations

import logging
import re
import time
from contextlib import closing
from dataclasses import replace
from typing import Iterator

import httpx

from ..errors import ErrorKind, ProviderError
from ..types import CompletionRequest, Message, Replay, ToolCall, Usage
from .base import (JSON_ONLY, Delta, RawCompletion, StreamItem, cached_tokens, generic_status, parse_arguments, post_json,
                   stream_sse)
from .openai import _EFFORT, _finish, _messages

log = logging.getLogger(__name__)

_NO_CREDIT = ("insufficient_quota", "balance", "credit", "arrear", "recharge", "spending limit", "exceeded_current_quota")
_NO_MODEL = ("not found", "not_found", "not exist", "not a valid model")
_FREE_USED = "allocationquota.freetieronly"          # Alibaba: free quota used, and paying is switched off
# Refusals that are about one account, so a second one may do better: seconds the refused one goes to the back. Mildest
# first: when both refuse, the mildest is reported, so a company that can still take small calls isn't paused.
_ACCOUNT = {ErrorKind.TOO_COSTLY: 600, ErrorKind.RATE_LIMIT: 20, ErrorKind.QUOTA: 600, ErrorKind.AUTH: 600}
_ONE_MODEL = ("model.accessdenied", "endpoint.accessdenied")    # Alibaba: the key works, but not for this model
_NO_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}


class Visible:
    """Drops a `<think>...</think>` block that opens an answer. Some hosts leave the model's reasoning in the text."""

    def __init__(self):
        self._state, self._held = "start", ""

    def feed(self, text: str) -> str:
        if self._state == "out":
            return text
        if self._state == "after":        # blank lines between the reasoning and the answer
            text = text.lstrip()
            self._state = "out" if text else "after"
            return text
        self._held += text
        if self._state == "start":
            seen = self._held.lstrip()
            if "<think>".startswith(seen[:7]) and len(seen) < 7:
                return ""
            if not seen.startswith("<think>"):
                self._state = "out"
                return self._held
            self._state = "thinking"
        _, end, rest = self._held.partition("</think>")
        if not end:
            return ""
        self._state = "after"
        return self.feed(rest)

    def end(self) -> str:
        """Text held back in case it was the start of a tag."""
        return self._held if self._state == "start" else ""


def _text(content) -> str:
    """Message content as text; some companies send a list of parts, with the reasoning as its own part."""
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return content if isinstance(content, str) else ""


def _label(value) -> str:
    """A company's short code, fit for the log. Anything that could be a sentence, a name or a key becomes `other`."""
    if value in (None, ""):
        return "-"
    return str(value) if re.fullmatch(r"[A-Za-z_]{1,40}(\.[A-Za-z_]{1,40}){0,2}|\d{1,5}", str(value)) else "other"


def _who(refused: list[ProviderError]) -> tuple[tuple[int, str], ...]:
    return tuple((e.account, e.kind.value) for e in refused)


class CompatibleProvider:
    def __init__(self, name: str, spec: dict, api_key: str, *, base_url: str, client: httpx.Client | None = None,
                 spare_key: str = "", spare_first: bool = False, clock=time.monotonic):
        self.name = name
        self._spec = spec
        self._keys = [k for k in (api_key, spare_key) if k]
        self._first = 1 if spare_first and len(self._keys) > 1 else 0
        self._rest = [0.0] * len(self._keys)        # when each account is first choice again
        self._short: set[int] = set()               # accounts whose last refusal was over credit or a limit
        self._clock = clock
        self._base = base_url.rstrip("/")
        self._url = self._base + "/chat/completions"
        self._client = client or httpx.Client()

    def _headers(self, key: str) -> dict:
        header = self._spec.get("auth_header")
        return {header: key} if header else {"Authorization": f"Bearer {key}"}

    # -- two accounts ----------------------------------------------------------------
    def _accounts(self) -> list[int]:
        """The accounts in the order to try them: our first choice, unless it has just turned a call down."""
        now = self._clock()
        return sorted(range(len(self._keys)), key=lambda i: (self._rest[i] > now, i != self._first))

    def _turned_down(self, account: int, exc: ProviderError) -> bool:
        """Whether the other account may take the call that this one refused. It then goes first for a while."""
        if len(self._keys) < 2 or exc.kind not in _ACCOUNT:
            return False
        now, seconds = self._clock(), _ACCOUNT[exc.kind]
        if self._rest[account] <= now:
            log.warning("account_resting provider=%s account=%s reason=%s seconds=%s", self.name, account + 1,
                        exc.kind.value, seconds)
        self._rest[account] = now + seconds
        (self._short.add if exc.kind in (ErrorKind.QUOTA, ErrorKind.TOO_COSTLY) else self._short.discard)(account)
        return True

    def short_of_credit(self) -> list[int]:
        """Accounts resting because they turned a call down over credit or a limit: 1 is the first, 2 the second."""
        return [i + 1 for i in sorted(self._short) if self._rest[i] > self._clock()]

    # -- errors --------------------------------------------------------------------
    def classify(self, status: int, payload: dict) -> ProviderError:
        """Works out what failed from the status and the company's wording, which is never passed on."""
        exc = self._classify(status, payload)
        if exc.kind in (ErrorKind.QUOTA, ErrorKind.AUTH, ErrorKind.TOO_COSTLY) or status == 402:
            # The company's own labels, never its message: they tell an empty account from a limit on one call.
            error = payload.get("error")
            parts = error if isinstance(error, dict) else payload
            meta = parts.get("metadata") if isinstance(parts.get("metadata"), dict) else {}
            log.warning("provider_refused provider=%s status=%s kind=%s code=%s type=%s source=%s reason=%s", self.name,
                        status, exc.kind.value, _label(parts.get("code")), _label(parts.get("type")),
                        _label(meta.get("limit_source")), _label(meta.get("reason")))
        return exc

    def _classify(self, status: int, payload: dict) -> ProviderError:
        def failed(kind: ErrorKind, why: str) -> ProviderError:
            return ProviderError(kind, self.name, why, status)
        error = payload.get("error")
        parts = error if isinstance(error, dict) else {**payload, "message": error or payload.get("message")}
        text = " ".join(str(parts.get(k) or "") for k in ("code", "type", "status", "message")).lower()
        code = str(parts.get("code") or "")
        meta = parts.get("metadata") if isinstance(parts.get("metadata"), dict) else {}
        budget = bool(meta.get("limit_source")) or "limit exceeded" in text and "rate" not in text   # OpenRouter's key and budget limits
        # OpenRouter answers 402 to accounts that do have credit: too much running at once, or one call that could cost
        # more than it lets run at once. Neither means the account is empty.
        if status == 402 and meta.get("limit_source") == "openrouter_in_flight_budget":
            return failed(ErrorKind.RATE_LIMIT, "too much running at once")
        if status == 402 and (meta.get("reason") == "weight_exceeds_budget" or "fewer max_tokens" in text):
            return failed(ErrorKind.TOO_COSTLY, "call too large")
        if status == 402 or code == "1113" or code.lower() == _FREE_USED or (status == 403 and budget) or (status == 400 and "arrear" in text) \
                or (status in (403, 429) and any(w in text for w in _NO_CREDIT)):
            return failed(ErrorKind.QUOTA, "out of credits")
        if status == 404 or (status in (400, 403, 422) and "model" in text and any(w in text for w in _NO_MODEL)):
            return failed(ErrorKind.NOT_CONFIGURED, "model not found")
        if status == 403 and code.lower() in _ONE_MODEL:
            return failed(ErrorKind.NOT_CONFIGURED, "model not allowed for this key")
        if status == 400 and ("api key" in text or "api_key" in text):
            return failed(ErrorKind.AUTH, "authentication failed")
        if status == 403 and self._spec.get("kind") == "gateway":
            # The host behind the gateway said no, or the prompt was flagged: the gateway's own key still works.
            flagged = "moderation" in text or "flagged" in text
            return failed(ErrorKind.REFUSED, "content policy") if flagged \
                else failed(ErrorKind.NOT_CONFIGURED, "model not available")
        return generic_status(self.name, status)

    def _raise_error(self, payload: dict) -> None:
        """An error sent with HTTP 200, or in the middle of a stream."""
        error = payload.get("error")
        if error:
            code = error.get("code") if isinstance(error, dict) else None
            raise self.classify(code if isinstance(code, int) and 400 <= code < 600 else 500, payload)

    # -- request -------------------------------------------------------------------
    def body(self, request: CompletionRequest, model: str) -> dict:
        spec = self._spec
        system = "\n\n".join(s for s in (request.system, JSON_ONLY if request.json_mode else None) if s)
        messages = [{"role": "system", "content": system}] if system else []
        for m in request.messages:
            messages += self._turn(m, model, bool(request.tools))
        body: dict = {"model": model, "messages": messages,
                      spec.get("max_tokens_field", "max_tokens"): request.max_tokens, **spec.get("extra", {})}
        if request.temperature is not None and spec.get("temperature", True):
            body["temperature"] = request.temperature
        if request.json_mode and spec.get("json_object", True):
            body["response_format"] = {"type": "json_object"}
        if request.tools:
            body["tools"] = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                               "parameters": t.parameters}} for t in request.tools]
            if request.tool_choice == "none":
                body["tool_choice"] = "none"
        efforts = spec.get("efforts", _EFFORT)
        if request.effort and efforts is not None:
            body["reasoning_effort"] = efforts.get(request.effort, request.effort)
        if spec.get("routing_privacy") and not (request.model_pool == "all" and request.data_class == "non_personal"):
            body["provider"] = {"zdr": True, "data_collection": "deny"}
        return body

    def _turn(self, m: Message, model: str, tools: bool) -> list[dict]:
        if m.role != "assistant":
            return _messages(m)
        if m.replay and (m.replay.provider, m.replay.model) == (self.name, model) and m.replay.content:
            out = dict(m.replay.content[0])
        else:
            out = _messages(m)[0]
            if self._spec.get("signatures") and out.get("tool_calls"):
                out["tool_calls"][0]["extra_content"] = _NO_SIGNATURE
        if self._spec.get("reasoning_required") and (tools or m.tool_calls) and not out.get("reasoning_content"):
            out["reasoning_content"] = " "
        return [out]

    # -- answer --------------------------------------------------------------------
    @staticmethod
    def usage(raw: dict) -> Usage:
        """Reasoning is billed as output, but some companies count it beside `completion_tokens`: take whichever is
        larger, the reported count or everything in the total that wasn't the prompt."""
        prompt, completion = int(raw.get("prompt_tokens") or 0), int(raw.get("completion_tokens") or 0)
        return Usage(input_tokens=prompt, output_tokens=max(completion, int(raw.get("total_tokens") or 0) - prompt), cached_tokens=cached_tokens(raw))

    def _cost(self, raw: dict) -> float | None:
        cost = raw.get("cost")
        if not self._spec.get("reports_cost") or isinstance(cost, bool) or not isinstance(cost, (int, float)):
            return None
        if raw.get("is_byok"):      # the company behind the gateway bills the rest on the owner's own key
            cost += (raw.get("cost_details") or {}).get("upstream_inference_cost") or 0
        return float(cost)

    def _result(self, message: dict, text: str, finish: str, usage: dict, model: str) -> RawCompletion:
        raw_calls = message.get("tool_calls") or []
        calls, whole = [], True
        for c in raw_calls if isinstance(raw_calls, list) else []:
            fn = (c or {}).get("function") or {}
            args = parse_arguments(fn.get("arguments"))
            if c.get("id") and fn.get("name") and args is not None:
                calls.append(ToolCall(id=str(c["id"]), name=str(fn["name"]), arguments=args))
            else:
                whole = False      # cut off at the token limit
        if finish == "content_filter" and not text:
            raise ProviderError(ErrorKind.REFUSED, self.name, "content filter")
        keep = {k: v for k, v in message.items()
                if k in ("content", "tool_calls", "reasoning_content", "reasoning", "reasoning_details") and v}
        replay = Replay(provider=self.name, model=model, content=({"role": "assistant", "content": None, **keep},)) \
            if keep and whole else None
        finish = "tool_calls" if calls and finish in ("stop", "function_call") else _finish(finish)
        return RawCompletion(text=text, finish_reason=finish, tool_calls=tuple(calls), replay=replay,
                             usage=self.usage(usage), cost_usd=self._cost(usage))

    def complete(self, request: CompletionRequest, model: str) -> RawCompletion:
        refused: list[ProviderError] = []
        for account in self._accounts():
            try:
                return self._named(self._complete(request, model, self._keys[account]), account, refused)
            except ProviderError as exc:
                self._blame(exc, account, refused)
                if not self._turned_down(account, exc):
                    raise
                refused.append(exc)
        raise self._mildest(refused)

    def stream(self, request: CompletionRequest, model: str) -> Iterator[StreamItem]:
        refused: list[ProviderError] = []
        for account in self._accounts():
            started = False
            try:
                with closing(self._stream(request, model, self._keys[account])) as items:
                    for item in items:
                        started = True
                        yield self._named(item, account, refused) if isinstance(item, RawCompletion) else item
                return
            except ProviderError as exc:
                self._blame(exc, account, refused)
                if started or not self._turned_down(account, exc):
                    raise
                refused.append(exc)
        raise self._mildest(refused)

    # Which account did what, for the call log. Nothing is named where we have only one.
    def _named(self, raw: RawCompletion, account: int, refused: list[ProviderError]) -> RawCompletion:
        return replace(raw, account=account + 1, refused=_who(refused)) if len(self._keys) > 1 else raw

    def _blame(self, exc: ProviderError, account: int, refused: list[ProviderError]) -> None:
        if len(self._keys) > 1:
            exc.account, exc.refused = account + 1, _who(refused)

    @staticmethod
    def _mildest(refused: list[ProviderError]) -> ProviderError:
        exc = min(refused, key=lambda e: list(_ACCOUNT).index(e.kind))
        exc.refused = _who([e for e in refused if e is not exc])
        return exc

    def _complete(self, request: CompletionRequest, model: str, key: str) -> RawCompletion:
        payload = post_json(self._client, self.name, self._url, headers=self._headers(key),
                            body=self.body(request, model), timeout=request.timeout_seconds, classify=self.classify)
        if not payload.get("choices"):
            self._raise_error(payload)
        try:
            choice = payload["choices"][0]
            message, finish = dict(choice["message"]), choice.get("finish_reason") or "stop"
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise ProviderError(ErrorKind.UNAVAILABLE, self.name, "malformed response") from None
        if finish == "error":
            raise ProviderError(ErrorKind.UNAVAILABLE, self.name, "provider error")
        visible = Visible()
        text = visible.feed(_text(message.get("content"))) + visible.end()
        return self._result(message, text, finish, payload.get("usage") or {}, model)

    def _stream(self, request: CompletionRequest, model: str, key: str) -> Iterator[StreamItem]:
        body = {**self.body(request, model), "stream": True}
        if self._spec.get("stream_usage", True):
            body["stream_options"] = {"include_usage": True}
        visible, shown, content, finish, used = Visible(), [], [], "", {}
        reasoning: dict[str, str] = {}
        details: list = []
        pending: dict[int, dict] = {}
        thinking = done = False
        for _event, data in stream_sse(self._client, self.name, self._url, headers=self._headers(key), body=body,
                                       timeout=request.timeout_seconds, classify=self.classify):
            if data.get("type") == "[DONE]":
                done = True
                break
            self._raise_error(data)
            for choice in data.get("choices") or []:
                used.update({k: v for k, v in (choice.get("usage") or {}).items() if v})   # Moonshot puts it here
                delta = choice.get("delta") or {}
                for field in ("reasoning_content", "reasoning"):
                    if isinstance(delta.get(field), str) and delta[field]:
                        reasoning[field] = reasoning.get(field, "") + delta[field]
                details += delta.get("reasoning_details") or []
                piece = _text(delta.get("content"))
                content.append(piece)
                show = visible.feed(piece) if piece else ""
                if not thinking and not show and (piece or reasoning or details or delta.get("content")):
                    thinking = True
                    yield Delta("thinking")
                if show:
                    shown.append(show)
                    yield Delta("text", show)
                for n, tc in enumerate(delta.get("tool_calls") or []):
                    index = tc.get("index")
                    slot = pending.setdefault(n if index is None else int(index),
                                              {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    fn = tc.get("function") or {}
                    slot["id"] = tc.get("id") or slot["id"]
                    slot["function"]["name"] = fn.get("name") or slot["function"]["name"]
                    slot["function"]["arguments"] += str(fn.get("arguments") or "")
                    if tc.get("extra_content"):
                        slot["extra_content"] = tc["extra_content"]
                finish = choice.get("finish_reason") or finish
            used.update({k: v for k, v in (data.get("usage") or {}).items() if v})
        if finish == "error" or not (finish or done):
            raise ProviderError(ErrorKind.UNAVAILABLE, self.name, "stream ended early")
        if tail := visible.end():
            shown.append(tail)
            yield Delta("text", tail)
        message = {"content": "".join(content), "tool_calls": [pending[i] for i in sorted(pending)],
                   "reasoning_details": details, **reasoning}
        result = self._result(message, "".join(shown), finish or "stop", used, model)
        yield from result.tool_calls
        yield result
