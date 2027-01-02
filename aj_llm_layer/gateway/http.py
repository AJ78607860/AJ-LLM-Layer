"""HTTP surface for the gateway, so any app can call it over the network.

Off unless AJ_LLM_GATEWAY_ENABLED=true (returns 404 otherwise). Each app gets
its own key: AJ_LLM_GATEWAY_KEYS="aj_assistant:<key>,calibre:<key>" (keys at
least 32 characters). The app name from the key is what appears in logs.
"""
from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import logging
import math
import os
import secrets
import threading
from contextlib import closing
from functools import partial
from itertools import chain
from typing import Iterator, Literal

import anyio
from anyio.to_thread import run_sync
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .appkeys import MIN_KEY_CHARS, parse_app_keys, skipped_app
from .errors import ErrorKind, GatewayError
from .insight import tool_review
from .router import Gateway
from .types import CompletionRequest
from .usage import ORIGIN

router = APIRouter()
log = logging.getLogger("aj.llm_layer.gateway.http")
MAX_BODY_BYTES = 2_000_000
MAX_RESPONSES_BYTES = 8_000_000

# Model calls get threads of their own. In the shared pool (40), that many slow answers left none for health checks,
# the dashboard or anything else, and the whole service froze. A call beyond this many is told to come back.
MAX_CALLS = 200
BUSY_RETRY = 5          # seconds
_slots: anyio.CapacityLimiter | None = None

_gateway: Gateway | None = None
_lock = threading.Lock()


def get_gateway() -> Gateway:
    global _gateway
    with _lock:
        if _gateway is None:
            _gateway = Gateway()
        return _gateway


def set_gateway(gateway: Gateway | None) -> None:
    """Test hook and hot-reload hook."""
    global _gateway
    with _lock:
        _gateway = gateway


def _enabled() -> bool:
    return (os.getenv("AJ_LLM_GATEWAY_ENABLED") or "").strip().lower() == "true"


_warned_config: str | None = None


def _app_keys() -> dict[str, str]:
    """Per-app keys from AJ_LLM_GATEWAY_KEYS (`app:key,app:key`).

    A malformed entry is skipped and named in the log (never its key), and the other apps keep working: one bad
    paste once switched off every app's key. With no valid entry at all the gateway still fails closed (503).
    A skipped entry grants nothing: only a well-formed key can ever match. See appkeys.py for what is safe to name.
    """
    global _warned_config
    raw = os.getenv("AJ_LLM_GATEWAY_KEYS") or ""
    keys, skipped = parse_app_keys(raw)
    if skipped and raw != _warned_config:  # once per configuration, not on every request
        _warned_config = raw
        log.warning("AJ_LLM_GATEWAY_KEYS: skipped %d malformed entr%s (%s); %d app key(s) active",
                    len(skipped), "y" if len(skipped) == 1 else "ies",
                    "; ".join(f"{e.app or e.label}: {e.why}" for e in skipped), len(keys))
    return keys


def _authenticate(authorization: str | None, claimed: str | None = None) -> str:
    """The app this key belongs to. `claimed` (the X-AJ-App header) is never trusted: it only says which app's
    count a failed sign-in goes to, and only if it names an app in AJ_LLM_GATEWAY_KEYS. A key that matches a skipped
    entry says it without the header."""
    if not _enabled():
        raise HTTPException(status_code=404, detail="not found")
    keys = _app_keys()
    if not keys:
        raise HTTPException(status_code=503, detail="gateway authentication not configured")
    if not authorization or not authorization.isascii() or not authorization.startswith("Bearer "):
        if authorization or claimed:   # a bare visit with neither is a passer-by, not an app
            _sign_in_failed(claimed, keys)
        raise HTTPException(status_code=401, detail="unauthorized")
    supplied = authorization[7:]
    app = None
    for name, key in keys.items():  # check every key so timing doesn't reveal which matched
        if secrets.compare_digest(supplied.encode(), key.encode()):
            app = name
    if app is None:
        _sign_in_failed(skipped_app(os.getenv("AJ_LLM_GATEWAY_KEYS"), supplied) or claimed, keys)
        raise HTTPException(status_code=401, detail="unauthorized")
    return app


def _sign_in_failed(claimed: str | None, keys: dict[str, str]) -> None:
    known = {*keys, *(e.app for e in parse_app_keys(os.getenv("AJ_LLM_GATEWAY_KEYS"))[1] if e.app)}
    name = (claimed or "").strip()
    get_gateway().usage.sign_in_failed(name if name in known else None)


def caller(authorization: str | None = Header(default=None), x_aj_app: str | None = Header(default=None)) -> str:
    return _authenticate(authorization, x_aj_app)


def require_admin(request: Request, authorization: str | None = Header(default=None)) -> None:
    """The owner's key (AJ_LLM_ADMIN_KEY). App keys never open an admin route."""
    if not _enabled():
        raise HTTPException(status_code=404, detail="not found")
    admin = os.getenv("AJ_LLM_ADMIN_KEY") or ""
    if len(admin) < MIN_KEY_CHARS:
        raise HTTPException(status_code=503, detail="admin key not configured")
    _note_origin(request)
    action = f"{request.method} {request.scope['route'].path}"
    supplied = (authorization or "")[7:] if (authorization or "").startswith("Bearer ") else ""
    if not supplied.isascii() or not secrets.compare_digest(supplied.encode(), admin.encode()):
        if authorization:       # a bare visit isn't a try
            get_gateway().usage.owner("refused", action)
        raise HTTPException(status_code=401, detail="unauthorized")
    get_gateway().usage.owner("used", " ".join([action, *map(str, request.path_params.values())]),
                              always=request.method != "GET")       # a change is always on record


# A request may carry its JSON body base64-encoded, marked with the header
# ``X-AJ-Body-Encoding: base64``. Render's edge (Cloudflare) blocks some request
# bodies that hold source code, such as SQL in a code review, before they reach
# the Layer (Caliber QA, 27 Dec 2026: "403 from cloudflare: Blocked"). Encoded,
# the body is plain letters and digits. Nothing else changes: the decoded body
# is validated exactly as a plain one, and the same size limit applies to both.
BODY_ENCODING_HEADER = "x-aj-body-encoding"


async def _read_body(request: Request, most: int | None = None) -> bytes:
    most = most or MAX_BODY_BYTES
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > most * 4 // 3 + 4:
            raise HTTPException(status_code=413, detail="request too large")
    encoding = (request.headers.get(BODY_ENCODING_HEADER) or "").strip().lower()
    if not encoding:
        if len(body) > most:
            raise HTTPException(status_code=413, detail="request too large")
        return bytes(body)
    if encoding != "base64":
        raise HTTPException(status_code=400, detail="unsupported body encoding")
    try:
        decoded = base64.b64decode(bytes(body), validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="body is not valid base64") from None
    if len(decoded) > most:
        raise HTTPException(status_code=413, detail="request too large")
    return decoded


_STATUS = {ErrorKind.BAD_REQUEST: 400, ErrorKind.REFUSED: 422, ErrorKind.NOT_CONFIGURED: 503,
           ErrorKind.QUOTA: 503, ErrorKind.AUTH: 503, ErrorKind.RATE_LIMIT: 429,
           ErrorKind.TIMEOUT: 504, ErrorKind.UNAVAILABLE: 502, ErrorKind.TOO_COSTLY: 503,
           ErrorKind.APP_LIMIT: 402}


def _note_origin(request: Request) -> None:
    """Put where this call came from in the call log: what the app says it is (`X-AJ-Source`, such as a repository or
    a workflow), its client program, and the address our host saw. A label for the owner to read, never trusted."""
    def text(name: str, most: int) -> str:
        return "".join(c for c in request.headers.get(name) or "" if " " <= c <= "~").strip()[:most]
    seen = (text("cf-connecting-ip", 60) or text("x-forwarded-for", 200).split(",")[0].strip()
            or (request.client.host if request.client else ""))
    try:
        address = str(ipaddress.ip_address(seen))
    except ValueError:
        address = ""
    ORIGIN.set({"source": text("x-aj-source", 120), "client": text("user-agent", 80), "address": address})


def _invalid(exc: ValidationError, app: str) -> JSONResponse:
    """What is wrong with a request: field locations and messages only, never input values. The log names the app and
    the fields, so the owner can find a caller that sends broken requests; a field's name can be the caller's own
    text, so only names we know are written."""
    errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
    known = CompletionRequest.model_fields
    fields = sorted({str(e["loc"][0]) if e["loc"] and e["loc"][0] in known else "other" for e in exc.errors()})
    log.warning("llm_request_invalid app=%s fields=%s", app, ",".join(fields))
    return JSONResponse(status_code=422, content={"error": "invalid_request", "details": errors})


def _call_slots() -> anyio.CapacityLimiter:
    global _slots
    if _slots is None:      # made on first use: a limiter belongs to a running event loop
        _slots = anyio.CapacityLimiter(MAX_CALLS)
    return _slots


def _retry_header(seconds: float | None) -> dict[str, str]:
    return {} if seconds is None else {"Retry-After": str(max(1, math.ceil(seconds)))}


def _busy(app: str) -> dict[str, str] | None:
    """The headers of a "come back shortly" answer when every slot is taken, else None."""
    if _call_slots().available_tokens >= 1:
        return None
    log.warning("llm_busy app=%s calls=%d", app, MAX_CALLS)
    return _retry_header(BUSY_RETRY)


_BUSY_TEXT = "the Layer is answering as many calls as it can; try again shortly"


@router.post("/v1/complete")
async def complete(request: Request, app: str = Depends(caller)):
    _note_origin(request)
    body = await _read_body(request)
    try:
        parsed = CompletionRequest.model_validate_json(body)
    except ValidationError as exc:
        return _invalid(exc, app)
    if busy := _busy(app):
        return JSONResponse(status_code=503, headers=busy, content={
            "error": ErrorKind.UNAVAILABLE.value, "message": _BUSY_TEXT, "attempts": []})
    try:
        result = await run_sync(partial(get_gateway().complete, parsed, app=app), limiter=_call_slots())
    except GatewayError as exc:
        return JSONResponse(status_code=_STATUS.get(exc.kind, 502), headers=_retry_header(exc.retry_after), content={
            "error": exc.kind.value, "message": str(exc),
            "attempts": [a.model_dump() for a in exc.attempts]})
    return result.model_dump()


@router.post("/v1/complete/stream")
async def complete_stream(request: Request, app: str = Depends(caller)):
    """`/v1/complete` as server-sent events: `text`, `thinking` and `tool_call` events while the model works, then
    one `done` (data: the CompletionResult) or `error` (data: error, attempts). A request the Layer can't take at
    all (bad key, invalid body) gets the same JSON error as /v1/complete, before any event."""
    _note_origin(request)
    body = await _read_body(request)
    try:
        parsed = CompletionRequest.model_validate_json(body)
    except ValidationError as exc:
        return _invalid(exc, app)
    if busy := _busy(app):
        return JSONResponse(status_code=503, headers=busy, content={
            "error": ErrorKind.UNAVAILABLE.value, "message": _BUSY_TEXT, "attempts": []})
    gateway = get_gateway()

    def events():
        try:
            with closing(gateway.stream(parsed, app=app)) as stream:
                for event in stream:
                    yield f"event: {event.type}\ndata: {event.model_dump_json(exclude_defaults=True)}\n\n"
        except Exception:  # noqa: BLE001 — the stream has started: report the failure as an event, never a trace
            log.exception("llm_stream_failed app=%s", app)
            yield 'event: error\ndata: {"type": "error", "error": "unavailable", "text": "the Layer failed mid-stream"}\n\n'

    return StreamingResponse(_in_slots(events()), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _in_slots(events: Iterator[str]):
    """Run a stream's blocking steps on the model calls' own threads. If the app hangs up, the stream is closed at
    once, so the provider stops writing and what it wrote so far is counted."""
    end = object()
    try:
        while (item := await run_sync(next, events, end, limiter=_call_slots())) is not end:
            yield item
    finally:
        with anyio.CancelScope(shield=True):
            await run_sync(events.close, limiter=_call_slots())


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    call_id: str = Field(pattern=r"^call_[a-f0-9]{24}$")
    correct: bool = Field(strict=True)
    by: Literal["person", "check"] | None = None


_responses = None


def get_responses():
    global _responses
    from .responses import ResponsesService
    gw = get_gateway()
    with _lock:
        if _responses is None or _responses.gw is not gw:
            _responses = ResponsesService(gw)
        return _responses


@router.post("/v1/responses")
async def responses(request: Request, app: str = Depends(caller),
                    x_aj_data_class: str | None = Header(default=None),
                    x_aj_model_pool: str | None = Header(default=None)):
    """OpenAI-Responses-compatible: apps using the OpenAI SDK set base_url to the Layer and keep their code.
    The caller states its data class in `X-AJ-Data-Class` (missing = personal), and the user's
    choice of models in `X-AJ-Model-Pool: private | all | open` (missing = the app's own rule)."""
    from .responses import ResponsesError
    _note_origin(request)
    try:
        body = await _read_body(request, MAX_RESPONSES_BYTES)
    except HTTPException as exc:
        code = "request_too_large" if exc.status_code == 413 else "invalid_body"
        return JSONResponse(status_code=exc.status_code, content={"error": {
            "message": exc.detail, "type": "invalid_request_error", "code": code}})
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return JSONResponse(status_code=400, content={"error": {
            "message": "body must be JSON", "type": "invalid_request_error", "code": "invalid_json"}})
    pool = (x_aj_model_pool or "").strip().lower() or None
    if pool not in (None, "private", "all", "open"):
        pool = "private"       # a choice we can't read is taken as the careful one
    if busy := _busy(app):
        return JSONResponse(status_code=503, headers=busy, content={"error": {
            "message": _BUSY_TEXT, "type": "server_error", "code": "upstream_unavailable"}})
    ask = {"app": app, "data_class": (x_aj_data_class or "personal").strip().lower(), "model_pool": pool}
    try:
        if not (isinstance(payload, dict) and payload.get("stream")):
            return await run_sync(partial(get_responses().respond, payload, **ask), limiter=_call_slots())
        events = get_responses().stream(payload, **ask)
        first = await run_sync(next, events, limiter=_call_slots())      # up to here, a failure is a plain HTTP error
        return StreamingResponse(_in_slots(_response_events(first, events, app)), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    except ResponsesError as exc:
        return JSONResponse(status_code=exc.status, headers=_retry_header(exc.retry_after), content=exc.body())


def _response_events(first: dict, events: Iterator[dict], app: str) -> Iterator[str]:
    with closing(events):
        try:
            for event in chain((first,), events):
                yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
        except Exception:  # noqa: BLE001 — the stream has started: report the failure as an event, never a trace
            log.exception("llm_responses_stream_failed app=%s", app)
            yield ('event: error\ndata: {"type": "error", "code": "server_error", '
                   '"message": "the Layer failed mid-stream", "param": null}\n\n')


@router.post("/v1/feedback")
def feedback(body: Feedback, app: str = Depends(caller), x_aj_graded_by: str | None = Header(default=None)):
    """Grade an earlier answer (right / wrong). This is what teaches the Layer which model is best.
    `X-AJ-Graded-By: check` says a program decided, not a person. It is a header so that an app can send it to a Layer
    that doesn't know it yet. Missing means a person; a word we don't know is taken as the weaker of the two.
    `by` in the body says the same, for an app that must not have a check taken for a person's: a Layer that doesn't
    know it refuses the whole request (422) instead. Where the two differ, the weaker one counts."""
    by = "person" if (x_aj_graded_by or "person").strip().lower() == "person" and body.by != "check" else "check"
    try:
        return get_gateway().feedback(body.call_id, body.correct, app=app, by=by)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown or expired call") from None
    except PermissionError:
        raise HTTPException(status_code=403, detail="call belongs to another app") from None
    except ValueError:
        raise HTTPException(status_code=409, detail="call already graded") from None


@router.get("/v1/models")
def models(task_family: str | None = None, _app: str = Depends(caller)):
    """The leaderboard: every catalogued model with price and its track record per task family."""
    return get_gateway().leaderboard(task_family)


@router.get("/v1/supermarket")
def supermarket(app: str = Depends(caller), search: str = Query(default="", max_length=100),
                provider: str = Query(default="", max_length=40), pool: Literal["private", "all"] | None = None,
                ready: bool = False, max_input_price: float | None = Query(default=None, ge=0),
                sort: Literal["name", "price"] = "name", limit: int = Query(default=100, ge=1, le=1000),
                offset: int = Query(default=0, ge=0)):
    """Every model on the market the calling app may choose, with price and the seller's data-privacy rating."""
    gateway = get_gateway()
    return gateway.market.search(gateway.config.pool(app, pool), search=search, provider=provider.lower(), ready=ready,
                                 max_input_price=max_input_price, sort=sort, limit=limit, offset=offset)


@router.get("/v1/limit")
def my_limit(app: str = Depends(caller)):
    """The calling app's weekly limit and what is left of it. `weekly_limit_usd` is null when it has none, so an app
    that must not spend without one can check first."""
    return get_gateway().app_limits.status(app)


@router.get("/v1/tools/review")
def review_tools(app: str = Depends(caller)):
    """The calling app's own tools over 30 days: how often each was sent and used, and the ones never used."""
    return tool_review(get_gateway(), app)


@router.post("/v1/admin/providers/{provider}/reset")
def reset_provider(provider: str, _admin: None = Depends(require_admin)):
    """Owner action after topping up credits or replacing a key: un-bench the provider now."""
    gateway = get_gateway()
    if provider not in {p.name for p in gateway.config.providers}:
        raise HTTPException(status_code=404, detail="unknown provider")
    gateway.health.reset(provider)
    log.warning("provider_reset provider=%s", provider)
    return {"provider": provider, **gateway.health.status(provider)}


BRAIN_LATE = 3600.0     # seconds without a new round before the brain counts as stopped; a slow one takes minutes


@router.get("/readyz")
def readyz():
    """Whether calls can really be answered, for a monitor outside: one word for each part, never a name or a figure.
    503 when they can't; 200 with "degraded" when they can but something needs a look. Everything is read from memory,
    so asking is free. A host's own health check should use /healthz instead: a restart cures none of this."""
    if not _enabled():
        raise HTTPException(status_code=404, detail="not found")
    gateway = get_gateway()
    answering = [p for p in gateway.config.providers
                 if p.private and p.name in gateway.selector.available and gateway.health.answering(p.name)]
    parts = {"keys": bool(_app_keys()), "companies": bool(answering)}
    able = all(parts.values())
    history = gateway.usage.store.describe()
    parts |= {"personal": not answering or any(p.personal_data_approved for p in answering)
              or not any(p.personal_data_approved for p in gateway.config.providers),
              "history": history["ok"] and history["kind"] == "redis",
              "brain": gateway.wall() - gateway.brain_seen < BRAIN_LATE}
    return JSONResponse(status_code=200 if able else 503, headers={"Cache-Control": "no-store"}, content={
        "status": "ready" if all(parts.values()) else "degraded" if able else "not_ready",
        "parts": {name: "ok" if fine else "down" for name, fine in parts.items()}})


@router.get("/v1/status")
def status(_app: str = Depends(caller)):
    return {"providers": get_gateway().status()}
