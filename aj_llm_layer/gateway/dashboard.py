"""The owner's dashboard: a static page and the read-only endpoints behind it.

`GET /dashboard` serves the page and its files; `/login` opens the same page, and `/` leads there. They hold no data, so they need no key. The page asks for the
owner's admin key, keeps it in memory only, and reads:

    GET /v1/admin/usage/overview   everything the dashboard shows
    GET /v1/admin/usage/daily      daily totals per app and model, up to 13 months back
    GET /v1/admin/usage/calls      one row per call, last 30 days
    GET /v1/admin/usage/live       the calls being answered now, and those that ended in the last five minutes
    GET /v1/admin/usage/owner      what was done with the owner's key, and every refused try of it, 13 months
    GET /v1/admin/usage/news       AI news, new models and public rankings, as last read by the brain

All of it needs AJ_LLM_ADMIN_KEY. Nothing here writes: keys, budgets and routing are changed elsewhere, by hand.
"""
from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from importlib import resources
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, RedirectResponse, Response

from .appkeys import parse_app_keys
from .http import _enabled, get_gateway, require_admin
from . import news
from .insight import overview, period_days
from .usage import DAY, clean

router = APIRouter()

_TYPES = {"html": "text/html; charset=utf-8", "css": "text/css; charset=utf-8", "js": "text/javascript; charset=utf-8",
          "svg": "image/svg+xml", "woff2": "font/woff2", "txt": "text/plain; charset=utf-8"}
# Nothing from anywhere else can run, load or frame this page, and it can only talk to this gateway.
_PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                               "font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
                               "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
    "Cache-Control": "no-cache", "X-Robots-Tag": "noindex"}
MOST_CALLS = 10_000     # rows in one answer, which is also the most a download holds
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


@lru_cache(maxsize=1)
def _shipped() -> tuple[dict[str, bytes], str]:
    """The page's files and their version. Its scripts and styles carry this version in their addresses, so a browser can never mix files
    from two deploys."""
    files = _read()
    mark = hashlib.sha256(b"".join(files[k] for k in sorted(files))).hexdigest()[:12]
    page = files["index.html"].decode().replace('content="this build"', f'content="{mark}"')
    files["index.html"] = re.sub(r'(/dashboard/(?:app|blocks|live|orb|view)\.(?:css|js))"', rf'\1?v={mark}"', page).encode()
    return files, mark


def _read() -> dict[str, bytes]:
    return {f.name: f.read_bytes() for f in resources.files("aj_llm_layer.gateway").joinpath("web").iterdir()
            if f.is_file() and f.name.rsplit(".", 1)[-1] in _TYPES}


@router.get("/dashboard", include_in_schema=False)
@router.get("/dashboard/{name}", include_in_schema=False)
def page(name: str = "index.html"):
    if not _enabled():
        raise HTTPException(status_code=404, detail="not found")
    files, _ = _shipped()
    if name not in files:   # only the files we ship, looked up by exact name: no path is ever opened
        raise HTTPException(status_code=404, detail="not found")
    return Response(files[name], media_type=_TYPES[name.rsplit(".", 1)[-1]], headers=_PAGE_HEADERS)


@router.get("/login", include_in_schema=False)
def login():
    return page()


@router.get("/", include_in_schema=False)
def front_door():
    """Someone who types only the address. The path is relative, so they stay on the domain they came by."""
    if not _enabled():
        raise HTTPException(status_code=404, detail="not found")
    return RedirectResponse("/login", status_code=302, headers={"Cache-Control": "no-store"})


@router.get("/v1/admin/usage/overview", dependencies=[Depends(require_admin)])
def usage_overview(period: Literal["today", "week", "month"] = "today"):
    keys, skipped = parse_app_keys(os.getenv("AJ_LLM_GATEWAY_KEYS"))
    figures = overview(get_gateway(), apps=list(keys), skipped=skipped, period=period)
    return JSONResponse({**figures, "build": _shipped()[1]}, headers=_NO_STORE)


@router.get("/v1/admin/usage/daily", dependencies=[Depends(require_admin)])
def usage_daily(days: int = Query(default=31, ge=1, le=397), app: str | None = Query(default=None, max_length=64)):
    """Daily totals per app and model, oldest first. Days are UTC."""
    gateway = get_gateway()
    today = datetime.fromtimestamp(gateway.wall(), timezone.utc)
    dates = [(today - timedelta(days=n)).strftime("%Y-%m-%d") for n in range(days - 1, -1, -1)]
    rows = [{"date": date, "app": a, "provider": provider, "model": model,
             **{name: int(v.get(field, 0)) for name, field in (
                 ("calls", "calls"), ("failed", "failed"), ("stopped", "stopped"), ("fallback", "fallback"),
                 ("tokens_in", "in"), ("tokens_out", "out"), ("graded", "graded"), ("correct", "correct"),
                 ("unpriced", "unpriced"))},
             "cost_usd": round(v.get("cost", 0.0), 8),
             "failed_tries": {k[3:]: int(n) for k, n in v.items() if k.startswith("up:")},
             "errors": {k[4:]: int(n) for k, n in v.items() if k.startswith("err:")}}
            for date, day in gateway.usage.days(dates).items() for (a, provider, model), v in sorted(day.items())
            if app is None or a == clean(app)]
    return JSONResponse({"days": days, "rows": rows}, headers=_NO_STORE)


@router.get("/v1/admin/usage/market", dependencies=[Depends(require_admin)])
def usage_market(q: str = Query(default="", max_length=100), provider: str = Query(default="", max_length=40),
                 status: Literal["ready", "no_key", "picked"] | None = None, private: bool = False,
                 sort: Literal["ready", "price", "name"] = "ready", limit: int = Query(default=60, ge=1, le=2000)):
    """Every model the Layer can call or could with a key, OpenRouter's first, and how many each company sells."""
    market = get_gateway().market
    found = market.search("private" if private else "all", search=q, provider=provider, ready=status in ("ready", "picked"),
                          no_key=status == "no_key", picked=status == "picked", sort=sort, limit=limit)
    everything = market.search("all", limit=0)["providers"]
    picked = market.search("all", ready=True, picked=True, limit=0)["total"]
    sellers = {name: {k: c[k] for k in ("label", "state", "models", "live")} for name, c in everything.items() if c["models"]}
    return JSONResponse({"models": found["models"], "total": found["total"], "picked": picked, "sellers": sellers},
                        headers=_NO_STORE)


@router.get("/v1/admin/usage/calls", dependencies=[Depends(require_admin)])
def usage_calls(limit: int = Query(default=100, ge=1, le=MOST_CALLS), app: str | None = Query(default=None, max_length=64),
                period: Literal["today", "week", "month"] | None = None,
                model: str | None = Query(default=None, max_length=200), result: Literal["answered", "failed"] | None = None,
                min_cost: float = Query(default=0.0, ge=0, le=1000), q: str = Query(default="", max_length=100)):
    """The newest calls: who, from where, what for, which model, what it cost and how it went. Never what was said.
    With a period, only the calls in it that match the other filters, and how many match and cost altogether."""
    gateway = get_gateway()
    usage, app = gateway.usage, app and clean(app)
    if period is None:
        found = {"calls": usage.calls(app=app, limit=limit)}
    else:
        now = datetime.fromtimestamp(gateway.wall(), timezone.utc)
        first = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=period_days(period, now) - 1)
        found = usage.find(since=first.timestamp(), app=app, model=model, min_cost=min_cost, text=q, limit=limit,
                           answered=None if result is None else result == "answered")
    return JSONResponse({**found, "days": usage.keep_calls // DAY}, headers=_NO_STORE)


@router.get("/v1/admin/usage/owner", dependencies=[Depends(require_admin)])
def usage_owner(months: int = Query(default=1, ge=1, le=14)):
    """What was done with the owner's key and from where, newest first. Refused tries too."""
    gateway = get_gateway()
    now = datetime.fromtimestamp(gateway.wall(), timezone.utc)
    last = now.year * 12 + now.month - 1
    names = [f"{m // 12}-{m % 12 + 1:02d}" for m in range(last, last - months, -1)]
    return JSONResponse({"months": months, "rows": gateway.usage.owner_log(names)}, headers=_NO_STORE)


@router.get("/v1/admin/usage/live", dependencies=[Depends(require_admin)])
def usage_live():
    """What this process is answering now (live.py). Read from memory, so the page can ask every second."""
    gateway = get_gateway()
    return JSONResponse(gateway.live.snapshot(gateway.usage), headers=_NO_STORE)


@router.get("/v1/admin/usage/news", dependencies=[Depends(require_admin)])
def usage_news():
    """What the brain last read (news.py). This never fetches anything itself."""
    return JSONResponse(news.page(get_gateway()), headers=_NO_STORE)
