"""Warns the owner while there is still time to top up: credit running low, or a key's own limit nearly used.

Read from what the companies say (balances.py), and sent with the other alerts (brain.py). A warning comes twice at most:
when credit is low, and again when it is nearly gone. A top-up, or a limit that starts again, makes both ready again.
Where a company doesn't share its balance nothing can be warned about, and the first message after switching on says so.
"""
from __future__ import annotations

import hashlib
from typing import NamedTuple

from .balances import accounts
from .health import Put
from .usage import DAY, day_of

SOON, NEARLY_GONE = 1, 2
DAYS = {SOON: 3, NEARLY_GONE: 1}              # credit that lasts no longer than this at the recent pace
LIMIT_LEFT = {SOON: .2, NEARLY_GONE: .05}     # share of a key's own limit
LAST = .25                                   # "nearly gone" is this share of the amount that counts as low
KEEP = 40 * DAY
CNY = 7.0                                    # yuan to a dollar, roughly: only decides whether DeepSeek's balance is low
TOP_UP = {"openrouter": "https://openrouter.ai/settings/credits", "deepseek": "https://platform.deepseek.com/top_up"}
WARNED = "credit:warned"


class Low(NamedTuple):
    key: str
    level: int
    amount: float
    text: str


def _accounts(gateway):
    """(id, name, company, figures) of every account at a company whose models we use."""
    sells = {m.provider for m in gateway.catalog.models}
    figures = accounts(gateway)
    for p in gateway.config.providers:
        own = figures.get(p.name)
        if own is None or p.name not in sells:
            continue
        name = p.spec.get("label") or p.name
        yield p.name, name + (" (first account)" if "second" in own else ""), p.name, own
        if "second" in own:
            yield p.name + "/2", name + " (second account)", p.name, own["second"]


def _pace(gateway, company: str) -> float:
    """Dollars a day through the Layer: the last seven days' average, or yesterday's if that was more."""
    dates = [day_of(gateway.wall() - n * DAY) for n in range(1, 8)]
    spent = [sum(v.get("cost", 0.0) for (_, p, _), v in day.items() if p == company)
             for day in gateway.usage.days(dates).values()]
    return max(sum(spent) / 7, spent[0])


def _usd(held: dict) -> float | None:
    rate = {"USD": 1.0, "CNY": CNY}.get(held["currency"])
    return held["amount"] / rate if rate else None


def _low(gateway, low_usd: float):
    """Every figure that can be watched, with its level: 0 for nothing to say."""
    for key, name, company, own in _accounts(gateway):
        balance, limit = own["balance"], own["limit"]
        if balance["state"] == "known" and not balance["error"]:
            parts = [_usd(b) for b in (balance, *balance.get("also", ()))]
            if None not in parts:
                left, pace = sum(parts), _pace(gateway, company)
                lasts = left / pace if pace > 0 else float("inf")
                level = (NEARLY_GONE if left <= low_usd * LAST or lasts <= DAYS[NEARLY_GONE] else
                         SOON if left <= low_usd or lasts <= DAYS[SOON] else 0)
                about = "" if left <= 0 or lasts > 60 else \
                    f", {'less than a day' if lasts < 1 else 'about %d day%s' % (lasts, '' if int(lasts) == 1 else 's')} at the recent pace"
                where = f" Top up at {TOP_UP[company]}" if company in TOP_UP else " Top it up soon."
                yield Low(key + ":balance", level, left, f"{name} has {_money(left)} of credit left{about}.{where}")
        if limit["state"] == "known" and not limit["error"] and "left" in limit and limit["amount"] > 0:
            left = limit["left"]
            level = next((n for n in (NEARLY_GONE, SOON) if left <= limit["amount"] * LIMIT_LEFT[n]), 0)
            again = f" It starts again each {limit['every']}." if limit["every"] else ""
            whose = "our key's" if limit["of"] == "key" else "the account's"
            yield Low(key + ":limit", level, left, f"{name} has {_money(left)} left of {whose} "
                                                       f"{_money(limit['amount'])} limit.{again} Raise it if you need more.")


def _money(usd: float) -> str:
    return f"{'-' if usd < 0 else ''}${abs(usd):,.2f}"


def due(gateway, low_usd: float) -> list[Low]:
    """The warnings to send now. Call `sent` for each one that was delivered."""
    kept, out = gateway.usage.store.read_many([WARNED])[0], []
    for w in _low(gateway, low_usd):
        level, _, amount = kept.get(w.key, "0:0").partition(":")
        level = int(level)
        if level and w.amount > float(amount) + max(.5, abs(float(amount)) * .1):       # topped up, or a new month
            level = 0
            if not w.level:
                sent(gateway, w)
        if w.level > level:
            out.append(w)
    return out


def sent(gateway, w: Low) -> None:
    gateway.usage.store.apply([], [Put(WARNED, w.key, f"{w.level}:{w.amount}", KEEP)])


def notices(gateway) -> list[tuple[str, str]]:
    """What else to say about credit, as brain.messages does: (key, text), each key sent once."""
    out, week = [], int(gateway.wall() // (7 * DAY))
    for key, name, company, own in _accounts(gateway):
        f = own["balance"]
        if f["state"] == "refused" or f.get("error") and gateway.wall() - f["at"] > DAY:
            out.append((f"{week}:unread:{key}", f"{name}'s balance can't be read, so I can't warn you before its credit runs out."))
        short = getattr(gateway._providers.get(company), "short_of_credit", None)
        if short and "account)" in name and (2 if key.endswith("/2") else 1) in short():
            out.append((f"{week}:short:{key}", f"{name} turned a call down over credit or its limit. "
                                               "The other account takes over while it can. Top this one up to keep both."))
    return out


def hello(gateway, url: str) -> tuple[str, str]:
    """Sent when alerts are switched on, and again when what can be watched changes: proof that they arrive."""
    seen, hidden, wants = [], [], []
    for _, name, _, own in _accounts(gateway):
        f = own["balance"]
        if f["state"] == "needs_key":
            wants.append(f"{name} (needs {f['key']})")
        else:
            (hidden if f["state"] == "not_shared" else seen).append(name)
    text = "alerts are on." + (f" I'll warn you before credit runs out at {', '.join(seen)}." if seen else "")
    if wants:
        text += f" I can't see the credit left at {', '.join(wants)}."
    if hidden:
        text += (f" These don't share their balance, so I can only tell you once they refuse a call: {', '.join(hidden)}."
                 " Switch on automatic top-up there if they offer it.")
    return "hello:" + hashlib.sha256((url + text).encode()).hexdigest()[:16], text
