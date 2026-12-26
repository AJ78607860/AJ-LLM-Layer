"""HTTP surface for the gateway, so any app can call it over the network.

Off unless AJ_LLM_GATEWAY_ENABLED=true (returns 404 otherwise). Each app gets
its own key: AJ_LLM_GATEWAY_KEYS="aj_assistant:<key>,calibre:<key>" (keys at
least 32 characters). The app name from the key is what appears in logs.
"""
from __future__ import annotations

import logging
import os
import secrets
import threading

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from .errors import ErrorKind, GatewayError
from .router import Gateway
from .types import CompletionRequest

router = APIRouter()
log = logging.getLogger("aj.llm_layer.gateway.http")
MAX_BODY_BYTES = 2_000_000
MIN_KEY_CHARS = 32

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

    A malformed entry is skipped and named in the log (never its key), and the other apps keep working
    (AJ, 26 Dec 2026: one bad paste had switched off every app's key). With no valid entry at all the gateway
    still fails closed (503). A skipped entry grants nothing: only a well-formed key can ever match.
    """
    global _warned_config
    raw = os.getenv("AJ_LLM_GATEWAY_KEYS") or ""
    keys: dict[str, str] = {}
    problems: list[str] = []
    for n, entry in enumerate(raw.split(","), 1):
        entry = entry.strip()
        if not entry:
            continue
        app, sep, key = entry.partition(":")
        app = app.strip()
        name = app if app and app.isascii() and app.replace("_", "").replace("-", "").isalnum() else f"entry {n}"
        why = ("no `app:` before the key" if not (sep and app) else
               f"key shorter than {MIN_KEY_CHARS} characters" if len(key) < MIN_KEY_CHARS else
               "key has a character that isn't plain ASCII" if not key.isascii() else
               "key has a space or line break in it" if any(c.isspace() for c in key) else
               "the same app is listed twice" if app in keys else "")
        if why:
            problems.append(f"{name}: {why}")
            continue
        keys[app] = key
    if problems and raw != _warned_config:  # once per configuration, not on every request
        _warned_config = raw
        log.warning("AJ_LLM_GATEWAY_KEYS: skipped %d malformed entr%s (%s); %d app key(s) active",
                    len(problems), "y" if len(problems) == 1 else "ies", "; ".join(problems), len(keys))
    return keys


def _authenticate(authorization: str | None) -> str:
    if not _enabled():
        raise HTTPException(status_code=404, detail="not found")
    keys = _app_keys()
    if not keys:
        raise HTTPException(status_code=503, detail="gateway authentication not configured")
    if not authorization or not authorization.isascii() or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="unauthorized")
    supplied = authorization[7:]
    app = None
    for name, key in keys.items():  # check every key so timing doesn't reveal which matched
        if secrets.compare_digest(supplied.encode(), key.encode()):
            app = name
    if app is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    return app


_STATUS = {ErrorKind.BAD_REQUEST: 400, ErrorKind.REFUSED: 422, ErrorKind.NOT_CONFIGURED: 503,
           ErrorKind.QUOTA: 503, ErrorKind.AUTH: 503, ErrorKind.RATE_LIMIT: 429,
           ErrorKind.TIMEOUT: 504, ErrorKind.UNAVAILABLE: 502}


@router.post("/v1/complete")
async def complete(request: Request, authorization: str | None = Header(default=None)):
    app = _authenticate(authorization)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="request too large")
    try:
        parsed = CompletionRequest.model_validate_json(bytes(body))
    except ValidationError as exc:
        # Field locations and messages only, never input values.
        errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"error": "invalid_request", "details": errors})
    try:
        result = await run_in_threadpool(get_gateway().complete, parsed, app=app)
    except GatewayError as exc:
        return JSONResponse(status_code=_STATUS.get(exc.kind, 502), content={
            "error": exc.kind.value, "message": str(exc),
            "attempts": [a.model_dump() for a in exc.attempts]})
    return result.model_dump()


@router.post("/v1/complete/stream")
async def complete_stream(request: Request, authorization: str | None = Header(default=None)):
    """`/v1/complete` as server-sent events: `text`, `thinking` and `tool_call` events while the model works, then
    one `done` (data: the CompletionResult) or `error` (data: error, attempts). A request the Layer can't take at
    all (bad key, invalid body) gets the same JSON error as /v1/complete, before any event."""
    app = _authenticate(authorization)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="request too large")
    try:
        parsed = CompletionRequest.model_validate_json(bytes(body))
    except ValidationError as exc:
        errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"error": "invalid_request", "details": errors})
    gateway = get_gateway()

    def events():
        try:
            for event in gateway.stream(parsed, app=app):
                yield f"event: {event.type}\ndata: {event.model_dump_json(exclude_defaults=True)}\n\n"
        except Exception:  # noqa: BLE001 — the stream has started: report the failure as an event, never a trace
            log.exception("llm_stream_failed app=%s", app)
            yield 'event: error\ndata: {"type": "error", "error": "unavailable", "text": "the Layer failed mid-stream"}\n\n'

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    call_id: str = Field(pattern=r"^call_[a-f0-9]{24}$")
    correct: bool = Field(strict=True)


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
async def responses(request: Request, authorization: str | None = Header(default=None),
                    x_aj_data_class: str | None = Header(default=None)):
    """OpenAI-Responses-compatible: apps using the OpenAI SDK set base_url to the Layer and keep their code.
    The caller states its data class in `X-AJ-Data-Class` (missing = personal)."""
    from .responses import ResponsesError
    app = _authenticate(authorization)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 8_000_000:
            return JSONResponse(status_code=413, content={"error": {
                "message": "request too large", "type": "invalid_request_error", "code": "request_too_large"}})
    try:
        import json as _json
        payload = _json.loads(bytes(body) or b"{}")
    except ValueError:
        return JSONResponse(status_code=400, content={"error": {
            "message": "body must be JSON", "type": "invalid_request_error", "code": "invalid_json"}})
    try:
        return await run_in_threadpool(get_responses().respond, payload, app=app,
                                       data_class=(x_aj_data_class or "personal").strip().lower())
    except ResponsesError as exc:
        return JSONResponse(status_code=exc.status, content=exc.body())


@router.post("/v1/feedback")
def feedback(body: Feedback, authorization: str | None = Header(default=None)):
    """Grade an earlier answer (right / wrong). This is what teaches the Layer which model is best."""
    app = _authenticate(authorization)
    try:
        return get_gateway().feedback(body.call_id, body.correct, app=app)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown or expired call") from None
    except PermissionError:
        raise HTTPException(status_code=403, detail="call belongs to another app") from None
    except ValueError:
        raise HTTPException(status_code=409, detail="call already graded") from None


@router.get("/v1/models")
def models(task_family: str | None = None, authorization: str | None = Header(default=None)):
    """The leaderboard: every catalogued model with price and its track record per task family."""
    _authenticate(authorization)
    return get_gateway().leaderboard(task_family)


@router.post("/v1/admin/providers/{provider}/reset")
def reset_provider(provider: str, authorization: str | None = Header(default=None)):
    """Owner action after topping up credits or replacing a key: un-bench the provider now."""
    if not _enabled():
        raise HTTPException(status_code=404, detail="not found")
    admin = os.getenv("AJ_LLM_ADMIN_KEY") or ""
    if len(admin) < MIN_KEY_CHARS:
        raise HTTPException(status_code=503, detail="admin key not configured")
    supplied = (authorization or "")[7:] if (authorization or "").startswith("Bearer ") else ""
    if not supplied.isascii() or not secrets.compare_digest(supplied.encode(), admin.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")
    gateway = get_gateway()
    if provider not in {p.name for p in gateway.config.providers}:
        raise HTTPException(status_code=404, detail="unknown provider")
    gateway.health.reset(provider)
    log.warning("provider_reset provider=%s", provider)
    return {"provider": provider, **gateway.health.status(provider)}


@router.get("/v1/status")
def status(authorization: str | None = Header(default=None)):
    _authenticate(authorization)
    return {"providers": get_gateway().status()}
