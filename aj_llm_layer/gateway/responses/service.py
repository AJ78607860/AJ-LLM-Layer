"""OpenAI-Responses-compatible execution: AJ's existing requests, any provider.

`POST /v1/responses` accepts the subset of the OpenAI Responses API that AJ
Assistant uses (instructions, input items, function tools, tool outputs, web
search, JSON output, `previous_response_id`) and runs it through the same
machinery as `/v1/complete`: the question reader, evidence + price selection,
the personal-data gate, credit benching, spend limits and fallback.

Apps keep using the official OpenAI SDK; only `base_url` and the key change.
Errors come back in OpenAI's error shape (e.g. `insufficient_quota`) so an
app's existing error handling keeps working.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Iterator

from ..errors import FALLBACK_KINDS, MODEL_FAULTS, RETRY_KINDS, ErrorKind, GatewayError, ProviderError
from ..providers.base import Delta
from ..types import Attempt, CompletionRequest, Message, Usage
from .events import Events
from .items import Conversation, UnsupportedInput, parse_input
from ..router import _FALLBACK_SKIPS, Run, _json_in
from ..selector import BACKUP
from ..usage import Billed
from .store import ResponseStore
from .translate import (anthropic_output, anthropic_request, can_serve, items_to_conversation, kept_turn, new_id,
                        openai_output, openai_request, wants_json)

log = logging.getLogger("aj.llm_layer.gateway.responses")

# AJ waits at most AJ_OPENAI_TIMEOUT_SECONDS (120 s) for a reply. Each provider attempt gets 45 s and the whole
# request 100 s, so a fallback to the next provider still lands inside the caller's wait.
ATTEMPT_TIMEOUT = 45.0
REQUEST_BUDGET = 100.0

_BUILD = {"openai": (openai_request, "/responses", openai_output),
          "anthropic": (anthropic_request, "/messages", anthropic_output)}

# Failure -> (HTTP status, OpenAI error type, OpenAI error code). Credit problems keep OpenAI's
# `insufficient_quota` code so callers classify them exactly as before.
NO_OUTPUT_LIMIT = 64_000     # tokens held against an app's weekly limit when the call names no maximum
_ERROR = {
    ErrorKind.QUOTA: (429, "insufficient_quota", "insufficient_quota"),
    ErrorKind.RATE_LIMIT: (429, "rate_limit_error", "rate_limit_exceeded"),
    ErrorKind.TIMEOUT: (504, "server_error", "upstream_timeout"),
    ErrorKind.UNAVAILABLE: (503, "server_error", "upstream_unavailable"),
    ErrorKind.AUTH: (503, "server_error", "upstream_auth"),        # the Layer's provider key, not the caller's
    ErrorKind.NOT_CONFIGURED: (503, "server_error", "no_provider_available"),
    ErrorKind.TOO_COSTLY: (503, "server_error", "call_too_large"),
    ErrorKind.APP_LIMIT: (429, "insufficient_quota", "app_limit"),
    ErrorKind.BAD_REQUEST: (400, "invalid_request_error", "upstream_rejected"),
    ErrorKind.REFUSED: (400, "invalid_request_error", "content_policy_violation"),
}


class ResponsesError(Exception):
    def __init__(self, status: int, message: str, etype: str, code: str | None = None, param: str | None = None,
                 attempts: tuple = (), retry_after: float | None = None):
        super().__init__(message)
        self.status, self.etype, self.code, self.param, self.attempts = status, etype, code, param, attempts
        self.retry_after = retry_after

    def body(self) -> dict:
        return {"error": {"message": str(self), "type": self.etype, "code": self.code, "param": self.param},
                "aj_layer": {"attempts": [a.model_dump() for a in self.attempts]}}


def _bad(message: str, param: str | None = None, code: str | None = None) -> ResponsesError:
    return ResponsesError(400, message, "invalid_request_error", code, param)


def _checked(body: dict) -> list:
    """The request's tools, after refusing what a provider's translation would trip over. A 400 that names the field
    is something a caller can fix; a 500 isn't."""
    tools = body.get("tools") or []
    if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
        raise _bad("tools must be a list of objects", "tools")
    for i, tool in enumerate(tools):
        if tool.get("type") == "function" and not (isinstance(tool.get("name"), str) and tool["name"]):
            raise _bad("a function tool needs a name", f"tools[{i}].name")
    most = body.get("max_output_tokens")
    if most is not None and (isinstance(most, bool) or not isinstance(most, int) or most < 1):
        raise _bad("max_output_tokens must be a whole number of at least 1", "max_output_tokens")
    if not isinstance(body.get("instructions") or "", str):
        raise _bad("instructions must be a string", "instructions")
    return tools


def _unfence(output: list[dict]) -> None:
    """The app asked for JSON: take off the code fence some models put round it, as /v1/complete does."""
    texts = [c for i in output if i.get("type") == "message" for c in i.get("content") or []
             if isinstance(c, dict) and c.get("type") == "output_text"]
    if len(texts) == 1 and (found := _json_in(texts[0].get("text") or "")) is not None:
        texts[0]["text"] = found


def _tool_name(item: dict, ending: str = "") -> str:
    """A function's own name; a hosted tool goes by its type, whatever its version."""
    if item.get("name"):
        return str(item["name"])
    kind = str(item.get("type") or "unknown").removesuffix(ending)
    return "web_search" if kind.startswith("web_search") else kind


@dataclass
class _Heard:
    """What one streamed attempt has given so far."""
    began: bool = False      # the company is answering, so it charges
    written: int = 0         # characters
    sent: bool = False       # the app has seen some of it, so no other model may take over


class ResponsesService:
    def __init__(self, gateway, store: ResponseStore | None = None, *, retry_delay: float | None = None):
        self.gw = gateway
        self.store = store if store is not None else ResponseStore()  # an empty store is falsy
        self._retry_delay = gateway._retry_delay if retry_delay is None else retry_delay

    # -- request -> routing view ----------------------------------------------
    def _routing_request(self, body: dict, convo: Conversation, data_class: str,
                         model_pool: str | None = None) -> CompletionRequest:
        latest = convo.latest_user_text() or "(continue the task)"
        history = convo.text_for_routing()
        messages = [Message(role="user", content=latest[:190_000])]
        if history and history != latest:
            # Older turns count toward size/limits only; the question reader looks at the latest user text.
            # The copies are cut to fit one request (MAX_CHARS); `input_chars` carries the real length.
            messages = [Message(role="user", content=history[:200_000]), Message(role="assistant", content="."),
                        messages[0]]
        hinted = self.gw.catalog.get(str(body.get("model") or ""))
        max_out = body.get("max_output_tokens")
        return CompletionRequest(
            messages=tuple(messages), input_chars=convo.chars() + len(str(body.get("instructions") or ""))
            + len(str(body.get("tools") or "")), system=(body.get("instructions") or None) and str(body["instructions"])[:390_000],
            tier=hinted.tier if hinted else "auto", data_class=data_class, model_pool=model_pool,
            max_tokens=max(1, min(int(max_out), 64_000)) if isinstance(max_out, int) else 4096,
            json_mode=wants_json(body.get("text")))

    # -- main ------------------------------------------------------------------
    def respond(self, body: dict, *, app: str, data_class: str = "personal", model_pool: str | None = None) -> dict:
        """The whole answer at once, as OpenAI's `response` object."""
        steps = self._answer(body, app=app, data_class=data_class, model_pool=model_pool)
        while True:
            try:
                next(steps)
            except StopIteration as end:
                return end.value

    def stream(self, body: dict, *, app: str, data_class: str = "personal", model_pool: str | None = None) -> Iterator[dict]:
        """The answer as OpenAI's stream events. Nothing comes out until a model has begun to answer: until then a
        failure is raised as a ResponsesError, like `respond`'s. After that it is a `response.failed` event."""
        events, response_id = Events(), new_id("resp")
        shell = {"id": response_id, "object": "response", "created_at": int(time.time()), "status": "in_progress",
                 "model": "", "output": [], "error": None, "incomplete_details": None, "usage": None, "metadata": {}}
        if isinstance(body, dict):
            shell |= {"instructions": body.get("instructions"), "tools": body.get("tools") or [],
                      "tool_choice": body.get("tool_choice", "auto"), "metadata": body.get("metadata") or {},
                      "parallel_tool_calls": bool(body.get("parallel_tool_calls", True)),
                      "previous_response_id": body.get("previous_response_id")}
        steps = self._answer(body, app=app, data_class=data_class, model_pool=model_pool, streamed=True,
                             response_id=response_id)
        try:
            while True:
                try:
                    model, delta = next(steps)
                except StopIteration as end:
                    yield from events.begin({**shell, "model": end.value["model"]})
                    yield from events.finish(end.value)
                    return
                shell["model"] = model
                yield from events.begin(dict(shell))
                if delta.text:
                    yield from events.text(delta.text, delta.part)
        except ResponsesError as exc:
            if not events.begun:
                raise
            yield from events.fail(shell, exc.code, str(exc))
        finally:
            steps.close()

    def _answer(self, body: dict, *, app: str, data_class: str, model_pool: str | None, streamed: bool = False,
                response_id: str | None = None):
        """Runs the call. Streamed, it yields (model, Delta) as the answer is written; the return value is the answer."""
        began = time.monotonic()
        if not isinstance(body, dict):
            raise _bad("request body must be a JSON object")
        # AJ's classes: "public"/"non_personal" may go anywhere; everything else (personal, sensitive, unknown)
        # is personal data and only goes to providers approved for it.
        data_class = "non_personal" if data_class in ("non_personal", "public") else "personal"

        previous = None
        prev_id = body.get("previous_response_id")
        if prev_id:
            previous = self.store.get(str(prev_id), app=app)
            if previous is None:
                raise _bad("previous_response_id not found or expired; resend the full conversation",
                           "previous_response_id", "previous_response_not_found")
            if previous.data_class == "personal":
                data_class = "personal"      # a conversation never becomes less private
        try:
            convo = Conversation(items=(list(previous.items) if previous else []) + parse_input(body.get("input")).items)
        except UnsupportedInput as exc:
            raise _bad(str(exc), "input") from None
        if not convo.items:
            raise _bad("input is required", "input")
        tools = _checked(body)
        instructions = body.get("instructions")

        request, understanding = self.gw.resolve(self._routing_request(body, convo, data_class, model_pool), app)
        candidates, attempts, _ = self.gw.ready(request, app, open_to_proven=False)     # only OpenAI and Anthropic have this API
        candidates = [c for c in candidates if c.selection != BACKUP]      # a gateway can't take this API's calls
        if previous is not None:   # keep a tool loop on the model that started it, when it's still usable
            sticky = [c for c in candidates if (c.provider, c.model) == (previous.provider, previous.model)]
            candidates = sticky + [c for c in candidates if c not in sticky]
        run = Run(app, request, candidates, tuple(attempts), understanding["tier_source"] == "app", started=began,
                  tools=tuple((_tool_name(t), t) for t in tools if isinstance(t, dict)),
                  live=self.gw.now_live(app, request))

        started = time.monotonic()
        try:
            most = body.get("max_output_tokens")     # without one, the company's own maximum applies
            self.gw.admit(run, attempts, self.gw._clock(), chars=len(json.dumps([body, convo.items], default=str)),
                          tokens_out=most if isinstance(most, int) and most > 0 else NO_OUTPUT_LIMIT)
        except GatewayError as exc:
            status, etype, code = _ERROR[exc.kind]
            raise ResponsesError(status, str(exc), etype, code, attempts=exc.attempts) from None
        try:
            return (yield from self._run(
                run, attempts, started, body=body, convo=convo, previous=previous, data_class=data_class, tools=tools,
                instructions=instructions, understanding=understanding, streamed=streamed,
                response_id=response_id or new_id("resp")))
        except BaseException as exc:
            if not run.counted:   # the app hung up, or a fault of ours: still a call
                self.gw.count(run, attempts, error="stopped" if isinstance(exc, GeneratorExit) else "internal",
                              latency_ms=int((time.monotonic() - started) * 1000))
            raise

    @staticmethod
    def _listen(upstream, heard: _Heard, model: str, whole: bool):
        """Pass a provider's stream on. `whole`: the text is checked first, so it goes out at the end instead."""
        try:
            while True:
                try:
                    item = next(upstream)
                except StopIteration as end:
                    return end.value
                heard.began = True
                if not isinstance(item, Delta):
                    continue                     # a tool call: sent whole with the finished answer
                heard.written += len(item.text)
                if item.text and not whole:
                    heard.sent = True
                    yield model, item
                else:
                    yield model, Delta("thinking")
        finally:
            upstream.close()

    def _run(self, run: Run, attempts: list[Attempt], started: float, *, body: dict, convo: Conversation, previous,
             data_class: str, tools: list, instructions, understanding: dict, streamed: bool, response_id: str):
        app, request, candidates, prev_id = run.app, run.request, run.candidates, body.get("previous_response_id")
        last: ProviderError | None = None
        rejected: set[str] = set()   # providers that answered 400: try a different provider, not their other models
        for place, cand in enumerate(candidates):
            name, model = cand.provider, cand.model
            if name in rejected:
                attempts.append(Attempt(provider=name, model=model, outcome="skipped:bad_request"))
                continue
            left = REQUEST_BUDGET - (time.monotonic() - started)
            if left < 5:
                attempts.append(Attempt(provider=name, model=model, outcome="skipped:time_budget"))
                last = last or ProviderError(ErrorKind.TIMEOUT, name, "request time budget used up")
                break
            reason = can_serve(name, tools, convo) or self.gw.health.blocked(name)
            if reason:
                attempts.append(Attempt(provider=name, model=model, outcome=f"skipped:{reason}"))
                continue
            build, path, parse = _BUILD[name]
            payload = build(model, instructions, convo, body)
            self.gw.live.trying(run.live, name, self.gw.label(name, model), attempts)
            run.asking = (name, model)
            for attempt_no in (1, 2, 3):
                t0, heard = time.monotonic(), _Heard()
                try:
                    timeout = min(ATTEMPT_TIMEOUT, max(5.0, REQUEST_BUDGET - (time.monotonic() - started)))
                    provider = self.gw._providers[name]
                    if streamed and hasattr(provider, "post_stream"):
                        raw = yield from self._listen(provider.post_stream(path, payload, timeout), heard, model,
                                                      wants_json(body.get("text")))
                    else:
                        raw = provider.post(path, payload, timeout=timeout)
                    output, usage, status = parse(raw)
                except GeneratorExit:            # the app hung up: the company still charges for what it wrote
                    self.gw._bill_part(run, name, model, heard.written)
                    raise
                except ProviderError as exc:
                    run.waited += time.monotonic() - t0
                    ms = int((time.monotonic() - t0) * 1000)
                    attempts.append(Attempt(provider=name, model=model, outcome=exc.kind.value, latency_ms=ms))
                    last = exc
                    if heard.began:
                        self.gw._bill_part(run, name, model, heard.written)
                    self.gw.health.record_failure(name, exc.kind, exc.retry_after)
                    self.gw.health.note(name, model, exc.kind)
                    if exc.kind in MODEL_FAULTS:
                        self.gw.ledger.record_attempt(request.task_family, model, ok=False,
                                                      timeout=exc.kind is ErrorKind.TIMEOUT, latency_ms=ms,
                                                      cost_usd=None)
                    if heard.sent:
                        raise self._failed(run, attempts, started, exc) from None
                    if exc.kind in RETRY_KINDS and attempt_no == 1 and time.monotonic() - started < REQUEST_BUDGET / 2:
                        if self._retry_delay:
                            time.sleep(self._retry_delay)
                        continue
                    if exc.kind is ErrorKind.RATE_LIMIT and attempt_no < 3:
                        others = [c for c in candidates[place + 1:]
                                  if c.provider not in rejected and not can_serve(c.provider, tools, convo)]
                        wait = self.gw.wait_for(name, others, REQUEST_BUDGET - (time.monotonic() - started))
                        if wait is not None:
                            self.gw._pause(wait)
                            continue
                    break
                run.waited += time.monotonic() - t0
                ms = int((time.monotonic() - t0) * 1000)
                attempts.append(Attempt(provider=name, model=model, outcome="ok", latency_ms=ms))
                if wants_json(body.get("text")):
                    _unfence(output)
                cost = self.gw._cost(model, Usage(**usage))
                run.billed.append(Billed(name, model, usage["input_tokens"], usage["output_tokens"], cost))
                self.gw.health.record_success(name, cost)
                self.gw.health.note(name, model, None)
                self.gw.ledger.record_attempt(request.task_family, model, ok=True, timeout=False,
                                              latency_ms=ms, cost_usd=cost, usage=Usage(**usage))
                call_id = self.gw.ledger.new_call(family=request.task_family, model=model, provider=name, app=app)
                reply = items_to_conversation(output)
                if name == "anthropic":
                    reply = kept_turn(model, raw, len(reply)) + reply
                self.store.put(response_id, app=app, data_class=data_class, items=convo.items + reply, provider=name,
                               model=model)
                fallback = any((not a.outcome.startswith("skipped:") or a.outcome.startswith(_FALLBACK_SKIPS))
                               and a.outcome != "ok" for a in attempts[:-1])
                text = "".join(c.get("text") or "" for i in output if i.get("type") == "message"
                               for c in i.get("content") or [] if isinstance(c, dict)
                               and c.get("type") == "output_text")
                log.info("llm_responses app=%s family=%s tier=%s provider=%s model=%s selection=%s latency_ms=%d "
                         "in_tokens=%d cached=%d stored=%d out_tokens=%d tool_calls=%d chained=%s fallback=%s attempts=%s",
                         app, request.task_family, request.tier, name, model, cand.selection,
                         int((time.monotonic() - started) * 1000), usage["input_tokens"],
                         usage.get("cached_tokens", 0), usage.get("stored_tokens", 0), usage["output_tokens"],
                         sum(1 for i in output if i.get("type") == "function_call"), previous is not None, fallback,
                         ",".join(f"{a.provider}/{a.model}:{a.outcome}" for a in attempts))
                self.gw.count(run, attempts, provider=name, model=model, selection=cand.selection, fallback=fallback,
                              latency_ms=int((time.monotonic() - started) * 1000), call_id=call_id,
                              tools_used=tuple(_tool_name(i, "_call") for i in output
                                               if i.get("type") in ("function_call", "web_search_call")))
                return {
                    "id": response_id, "object": "response", "created_at": int(time.time()), "status": status,
                    "model": model, "output": output, "output_text": text,
                    "usage": {"input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
                              "total_tokens": usage["input_tokens"] + usage["output_tokens"],
                              "input_tokens_details": {"cached_tokens": usage.get("cached_tokens", 0)},
                              "output_tokens_details": {"reasoning_tokens": 0}},
                    "instructions": instructions, "tools": tools, "tool_choice": body.get("tool_choice", "auto"),
                    "parallel_tool_calls": bool(body.get("parallel_tool_calls", True)),
                    "previous_response_id": prev_id, "error": None,
                    "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
                    "metadata": body.get("metadata") or {},
                    "aj_layer": {"provider": name, "selection": cand.selection, "call_id": call_id,
                                 "task_family": request.task_family, "tier": request.tier, "cost_usd": cost,
                                 "fallback_used": fallback, "understanding": understanding,
                                 "attempts": [a.model_dump() for a in attempts]},
                }
            if last is not None and last.kind is ErrorKind.BAD_REQUEST and attempts and attempts[-1].provider == name \
                    and attempts[-1].outcome == ErrorKind.BAD_REQUEST.value:
                rejected.add(name)   # model-specific 400: another provider may accept the same request
                continue
            if last is not None and last.kind not in FALLBACK_KINDS:
                break
        raise self._failed(run, attempts, started, last)

    def _failed(self, run: Run, attempts: list[Attempt], started: float, last: ProviderError | None) -> ResponsesError:
        """Count and log a call no model could answer, and say so in OpenAI's shape."""
        app, request = run.app, run.request
        kind = last.kind if last else self._skip_kind(attempts)
        status, etype, code = _ERROR[kind]
        if last is None and kind is ErrorKind.BAD_REQUEST:
            code = "context_length_exceeded"
        log.warning("llm_responses app=%s family=%s tier=%s outcome=%s attempts=%s", app, request.task_family,
                    request.tier, kind.value, ",".join(f"{a.provider}/{a.model}:{a.outcome}" for a in attempts))
        self.gw.count(run, attempts, error=kind.value, latency_ms=int((time.monotonic() - started) * 1000))
        message = (f"no model could answer ({kind.value})" if last is None else f"all models failed (last: {last})")
        return ResponsesError(status, message, etype, code, attempts=tuple(attempts),
                              retry_after=self.gw.retry_after(attempts))

    def _skip_kind(self, attempts) -> ErrorKind:
        for a in attempts:
            if a.outcome.startswith("skipped:cooling_down") or a.outcome == "skipped:spend_limit_reached":
                return self.gw.health.bench_reason(a.provider) or ErrorKind.QUOTA
        if any(a.outcome == "skipped:context_limit" for a in attempts):
            return ErrorKind.BAD_REQUEST        # too long for every model that may answer
        return ErrorKind.NOT_CONFIGURED
