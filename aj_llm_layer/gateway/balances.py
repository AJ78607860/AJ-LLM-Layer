"""What each AI company says about our account with it: the balance left, the limit set on our key, and this month's spend.

The brain's thread (brain.py) runs `refresh` every few minutes, for one replica, and keeps the result in the store. The
dashboard only reads what is kept, so neither a call nor the page ever waits for a company. Companies share different
things, so each figure is known, or says why it isn't: never a guess, and never zero for "unknown".

| Company    | Balance                    | Limit                      | Spend                     | Checked in its docs, 30 Dec 2026 |
| OpenRouter | OPENROUTER_MANAGEMENT_KEY  | our key                    | our key                   | /credits, /key                   |
| its second | OPENROUTER_MANAGEMENT_KEY_2 | our second key           | our second key            | the same                         |
| OpenAI     | not shared                 | OPENAI_ADMIN_KEY           | OPENAI_ADMIN_KEY          | /organization/costs, spend_limit |
| Anthropic  | not shared                 | not shared                 | ANTHROPIC_ADMIN_KEY       | /organizations/analytics/cost    |
| DeepSeek   | our key                    | not shared                 | not shared                | /user/balance                    |
| Moonshot   | our key                    | not shared                 | not shared                | /users/me/balance                |
| Portkey    | not shared                 | not shared                 | our key                   | /analytics/graphs/cost           |

The admin and management keys can do far more than read. They are used here alone, only to GET, and only ever sent to the
company's own address, written out below. They never take a call, and are never logged, kept in the store or returned.
"""
from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Callable, NamedTuple

import httpx

from .health import Put
from .usage import DAY

log = logging.getLogger("aj.llm_layer.gateway.balances")
KEEP = 40 * DAY
FIGURES = ("balance", "limit", "spend")
OPENROUTER, OPENAI, ANTHROPIC = "https://openrouter.ai/api/v1", "https://api.openai.com/v1", "https://api.anthropic.com/v1"
OLD = 1800                # seconds after which a figure nobody has refreshed is shown with its time
EVERY = {"daily": "day", "day": "day", "weekly": "week", "week": "week", "monthly": "month", "month": "month"}
MOST_PROJECTS = 20       # OpenAI projects searched for our key


class Refused(Exception):
    """The company didn't accept the key for this question."""


class Ask:
    """GETs with one key."""

    def __init__(self, client: httpx.Client, headers: dict[str, str], now: datetime):
        self._client, self._headers, self.now = client, headers, now
        self.month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    def __call__(self, url: str, *, missing_ok: bool = False, **params) -> dict:
        r = self._client.get(url, params=params or None, headers=self._headers, timeout=10, follow_redirects=False)
        if r.status_code in (401, 403):
            raise Refused
        if missing_ok and r.status_code == 404:
            return {}
        if r.status_code != 200:
            raise ValueError(f"status {r.status_code}")
        body = r.json()
        if not isinstance(body, dict):
            raise ValueError("not an object")
        return body


def amount(value) -> float:
    """A sum of money, or an error: a missing one must never read as zero."""
    if isinstance(value, bool) or not abs(n := float(value)) < 1e12:
        raise ValueError("not an amount")
    return n


def usd(value, **more) -> dict:
    return {"amount": amount(value), "currency": "USD", **more}


def every(period) -> str:
    """How often a limit starts again: "day", "week", "month", or "" for never. Anything else is an error, not a guess."""
    return "" if period is None else EVERY[period]


# -- one reader for each question. Each returns the figures it found -------------------------------------------------------
def _openrouter_key(ask: Ask, base: str, key: str) -> dict:
    d = ask(f"{base}/key")["data"]
    out = {"spend": usd(d["usage_monthly"], of="key")}
    budget = d.get("effective_budget") or {}
    if d["limit"] is not None:
        out["limit"] = usd(d["limit"], left=amount(d["limit_remaining"]), every=every(d.get("limit_reset")), of="key")
    elif budget.get("limit_usd") is not None:       # none on the key itself, but one set above it holds it back
        out["limit"] = usd(budget["limit_usd"], left=amount(budget["remaining_usd"]), every=every(budget.get("reset_interval")), of="account")
    else:
        out["limit"] = {"none": True}
    return out


def _openrouter_credits(ask: Ask, base: str, key: str) -> dict:
    d = ask(f"{OPENROUTER}/credits")["data"]
    return {"balance": usd(amount(d["total_credits"]) - amount(d["total_usage"]))}


def _openai_costs(ask: Ask, base: str, key: str) -> dict:
    total, page = 0.0, {}
    for _ in range(5):
        d = ask(f"{OPENAI}/organization/costs", start_time=int(ask.month.timestamp()), limit=31, **page)
        for r in (r for bucket in d["data"] for r in bucket["results"]):
            if r["amount"]["currency"].lower() != "usd":
                raise ValueError("another currency")
            total += amount(r["amount"]["value"])
        if not d.get("has_more"):
            return {"spend": usd(total, of="account")}
        page = {"page": d["next_page"]}
    raise ValueError("too many pages")


def _openai_limit(ask: Ask, base: str, key: str) -> dict:
    """The monthly limit on our own key if it has one, otherwise the whole account's."""
    def cents(limit: dict, of: str) -> dict:
        return {"limit": usd(amount(limit["threshold_amount"]) / 100, every=every(limit.get("interval")), of=of)}
    projects = ask(f"{OPENAI}/organization/projects", limit=MOST_PROJECTS)
    found, more = [], bool(projects.get("has_more"))
    for project in projects["data"]:
        if not re.fullmatch(r"[\w-]+", project["id"]):
            continue
        keys = ask(f"{OPENAI}/organization/projects/{project['id']}/api_keys", limit=100)
        more = more or bool(keys.get("has_more"))
        found += [k for k in keys["data"] if _same_key(k.get("redacted_value"), key)]
    if len(found) == 1 and found[0].get("spend_limit"):
        return cents(found[0]["spend_limit"], "key")
    if more and not found:                           # our key may have a tighter limit that wasn't seen
        raise ValueError("too many keys")
    limit = ask(f"{OPENAI}/organization/spend_limit", missing_ok=True)
    return cents(limit, "account") if limit.get("threshold_amount") is not None else {"limit": {"none": True}}


def _same_key(redacted, key: str) -> bool:
    """Whether 'sk-abc...def' is how the company writes our key."""
    parts = re.split(r"[.*…]+", str(redacted or ""))
    return len(parts) == 2 and len(parts[1]) >= 3 and key.startswith(parts[0]) and key.endswith(parts[1])


def _anthropic_costs(ask: Ask, base: str, key: str) -> dict:
    """The month as one total. Its amounts are in cents, and can be up to a day behind."""
    d = ask(f"{ANTHROPIC}/organizations/analytics/cost", starting_at=ask.month.strftime("%Y-%m-%dT%H:%M:%SZ"), limit=1000)
    if d.get("has_more"):
        raise ValueError("more than a total")
    if not d.get("data_refreshed_at"):
        raise ValueError("no figures yet")
    if any(r["cost"]["currency"] != "USD" for r in d["data"]):
        raise ValueError("another currency")
    return {"spend": usd(sum(amount(r["cost"]["amount"]) for r in d["data"]) / 100, of="account")}


def _deepseek(ask: Ask, base: str, key: str) -> dict:
    held = [{"amount": amount(b["total_balance"]), "currency": str(b["currency"])[:3]} for b in ask(f"{base}/user/balance")["balance_infos"]]
    held.sort(key=lambda b: (b["amount"] == 0, b["currency"] != "USD"))
    return {"balance": {**held[0], "also": [b for b in held[1:] if b["amount"]]}}


def _moonshot(ask: Ask, base: str, key: str) -> dict:
    return {"balance": usd(ask(f"{base}/users/me/balance")["data"]["available_balance"])}


def _portkey(ask: Ask, base: str, key: str) -> dict:
    form = "%Y-%m-%dT%H:%M:%SZ"
    d = ask(f"{base}/analytics/graphs/cost", time_of_generation_min=ask.month.strftime(form), time_of_generation_max=ask.now.strftime(form))
    return {"spend": usd(amount(d["summary"]["total"]) / 100, of="seen")}


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


class Source(NamedTuple):
    company: str
    gives: tuple[str, ...]
    read: Callable[[Ask, str, str], dict]
    needs: str = ""                                      # another key, by its variable's name. "": the key calls use
    headers: Callable[[str], dict[str, str]] = _bearer
    second: bool = False                                 # asked with the key of our second account there


SOURCES = (
    Source("openrouter", ("limit", "spend"), _openrouter_key),
    Source("openrouter", ("limit", "spend"), _openrouter_key, second=True),
    Source("openrouter", ("balance",), _openrouter_credits, "OPENROUTER_MANAGEMENT_KEY"),
    Source("openrouter", ("balance",), _openrouter_credits, "OPENROUTER_MANAGEMENT_KEY_2", second=True),
    Source("openai", ("spend",), _openai_costs, "OPENAI_ADMIN_KEY"),
    Source("openai", ("limit",), _openai_limit, "OPENAI_ADMIN_KEY"),
    Source("anthropic", ("spend",), _anthropic_costs, "ANTHROPIC_ADMIN_KEY",
           lambda key: {"x-api-key": key, "anthropic-version": "2026-10-21", "anthropic-beta": "analytics-usage-cost-2026-08-24"}),
    Source("deepseek", ("balance",), _deepseek),
    Source("moonshot", ("balance",), _moonshot),
    Source("portkey", ("spend",), _portkey, headers=lambda key: {"x-portkey-api-key": key}),
)


def _extra(name: str) -> str:
    return (os.getenv(name) or "").strip()


# -- every few minutes ---------------------------------------------------------------------------------------------------
def refresh(gateway, client: httpx.Client) -> None:
    """Ask every company we hold a key for, all at once. One that fails keeps its last figures, marked as old."""
    now = datetime.fromtimestamp(gateway.wall(), timezone.utc)
    configs = {p.name: p for p in gateway.config.providers if p.api_key}

    def read(s: Source) -> dict[str, dict]:
        cfg = configs[s.company]
        key = cfg.spare_key if s.second else cfg.api_key
        try:
            found = s.read(Ask(client, s.headers(_extra(s.needs) if s.needs else key), now),
                           (cfg.base_url or "").rstrip("/"), key)
            return {f: {**found[f], "at": int(now.timestamp()), "error": ""} for f in s.gives}
        except Exception as exc:  # noqa: BLE001 - one company's odd answer must not hide the others
            error = "refused" if isinstance(exc, Refused) else "failed"
            if any(kept.get(f"{_row(s)}:{f}", {}).get("error") != error for f in s.gives):      # once, not every few minutes
                log.warning("balance_not_read company=%s figures=%s error=%s", _row(s), ",".join(s.gives),
                            exc if type(exc) is ValueError and str(exc).startswith("status ") else type(exc).__name__)
            return {f: {"error": error} for f in s.gives}

    kept = _kept(gateway)
    due = [s for s in SOURCES if s.company in configs and (not s.needs or _extra(s.needs))
           and (not s.second or configs[s.company].spare_key)]
    if not due:
        return
    with ThreadPoolExecutor(max_workers=len(due)) as pool:
        results = list(pool.map(read, due))
    gateway.usage.store.apply([], [
        Put("balances:now", f"{_row(s)}:{name}", json.dumps({**kept.get(f"{_row(s)}:{name}", {}), **figure} if figure["error"] else figure), KEEP)
        for s, result in zip(due, results) for name, figure in result.items()])
    for s, result in zip(due, results):
        _say_limit(s, result.get("limit") or {})


_said: dict[str, tuple] = {}


def _say_limit(s: Source, limit: dict) -> None:
    """Each key's spending limit in the log, at the start and when it changes, so an owner can tell which key we hold."""
    if limit.get("error") or not limit:
        return
    now = (limit.get("amount"), limit.get("every") or "-", limit.get("of") or "-")
    if _said.get(_row(s)) != now:
        _said[_row(s)] = now
        log.warning("key_limit company=%s account=%s limit=%s left=%s every=%s of=%s", s.company, 2 if s.second else 1,
                    *("none" if limit.get(k) is None else f"{limit[k]:g}" for k in ("amount", "left")), now[1], now[2])


def _row(s: Source) -> str:
    return s.company + ("/2" if s.second else "")


def _kept(gateway) -> dict[str, dict]:
    return {k: json.loads(v) for k, v in gateway.usage.store.read_many(["balances:now"])[0].items()}


# -- for the page ----------------------------------------------------------------------------------------------------------
def accounts(gateway) -> dict[str, dict[str, dict]]:
    """Company -> balance, limit and spend, each with a `state`: "known", "none" (no limit is set), "needs_key" (and
    which), "refused", "failed", "waiting" (not read yet) or "not_shared". Nothing is fetched. A company where we have a
    second account also has `second`, with the same figures for that one."""
    kept, month = _kept(gateway), datetime.fromtimestamp(gateway.wall(), timezone.utc).strftime("%Y-%m")

    def figure(company: str, name: str, second: bool = False) -> dict:
        source = next((s for s in SOURCES if s.company == company and s.second == second and name in s.gives), None)
        if source is None:
            return {"state": "not_shared"}
        if source.needs and not _extra(source.needs):
            return {"state": "needs_key", "key": source.needs}
        found = kept.get(f"{_row(source)}:{name}")
        if not found:
            return {"state": "waiting"}
        old_month = name == "spend" and "at" in found and datetime.fromtimestamp(found["at"], timezone.utc).strftime("%Y-%m") != month
        if "at" not in found or old_month:               # last month's spend says nothing about this month's
            return {"state": found["error"] or "waiting"}
        old = gateway.wall() - found["at"] > OLD
        return {**found, "error": found["error"] or ("failed" if old else ""), "state": "none" if found.get("none") else "known"}
    return {p.name: {**{name: figure(p.name, name) for name in FIGURES},
                     **({"second": {name: figure(p.name, name, True) for name in FIGURES}} if p.spare_key else {})} for p in gateway.config.providers if p.api_key}
