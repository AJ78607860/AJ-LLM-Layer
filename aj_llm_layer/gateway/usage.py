"""Usage ledger: which app used which model, for what, and what it cost.

Written once per call, whatever the outcome. It holds counts, timings and costs only: no prompt, answer, key or
free-text label from a caller is ever passed in here.

What is kept (all days are UTC, all keys carry their own expiry):

* `use:calls:<day>`   one row per call, 7 days
* `use:detail:<day>`  per app: calls by task family, by selection reason and by quarter hour, 62 days
* `use:auth:<day>`    failed sign-ins per app, 62 days
* `use:day:<day>`     daily totals per app, provider and model, 430 days (more than 13 months)
* `use:month:<month>` monthly totals per app, provider, model and task family, 430 days
* `use:last`, `use:lastfail`, `use:since`, `use:decision`, `use:standing`, `use:learned`  latest facts

Nothing here may stop a reply, so every write swallows its own errors.
"""
from __future__ import annotations

import json
import logging
import math
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from typing import Callable, Iterable

from .health import Add, Put, Store

log = logging.getLogger("aj.llm_layer.gateway.usage")

DAY = 86400
KEEP_CALLS = 7 * DAY
KEEP_DETAIL = 62 * DAY
KEEP_TOTALS = 430 * DAY   # 13 months is at most 397 days
SEP = "|"
UNMATCHED = "?"
NONE = "-"                # no model was reached

# Latency buckets grow by 12% each, so a percentile read back from them is within about 6% of the real one.
_BASE_MS, _GROWTH, _BUCKETS = 20.0, 1.12, 92


def bucket(ms: float) -> int:
    return 0 if ms <= _BASE_MS else min(_BUCKETS, math.ceil(math.log(ms / _BASE_MS) / math.log(_GROWTH)))


def percentile(buckets: dict[int, float], q: float) -> int | None:
    """The q-th latency in milliseconds, from bucket counts."""
    total = sum(buckets.values())
    if total <= 0:
        return None
    target, seen = q * total, 0.0
    for i in sorted(buckets):
        seen += buckets[i]
        if seen >= target - 1e-9:
            return round(_BASE_MS * _GROWTH ** (i - .5)) if i else round(_BASE_MS)
    return None


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def month_of(ts: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(ts))


@dataclass(frozen=True)
class Billed:
    """One provider answer that was paid for. A call can have several (a failed check, then a stronger model)."""
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float | None


@dataclass(frozen=True)
class Call:
    app: str
    family: str
    tier: str
    personal: bool
    selection: str            # why this model (selector.Candidate.selection), "" if none could be tried
    first_pick: str           # the model routing tried first, "" if none
    provider: str             # who answered, or who failed last
    model: str
    ok: bool
    fallback: bool
    error: str                # ErrorKind value when it failed; "stopped" if the app hung up; "internal"
    latency_ms: int
    billed: tuple[Billed, ...] = ()
    correct: bool | None = None
    call_id: str = ""


def clean(name: str) -> str:
    """An app name that is safe inside a field name."""
    return (name or "unknown").replace(SEP, "_")[:64]


def increments(call: Call, at: float) -> list[Add]:
    """Every counter one call moves. Pure, so tests can check it and the demo can scale it."""
    app, provider, model = clean(call.app), call.provider or NONE, call.model or NONE
    day: dict[str, float] = {}
    month: dict[str, float] = {}

    def add(to, prefix, field, n=1.0):
        key = prefix + SEP + field
        to[key] = to.get(key, 0.0) + n
    d, m = SEP.join((app, provider, model)), SEP.join((app, provider, model, call.family))
    for to, prefix in ((day, d), (month, m)):
        add(to, prefix, "calls")
        if not call.ok:   # the app hanging up mid-answer isn't a failure of ours
            add(to, prefix, "stopped" if call.error == "stopped" else "failed")
    if call.ok:
        if call.fallback:
            add(day, d, "fallback")
        add(day, d, f"ms{bucket(call.latency_ms)}")
    elif call.error != "stopped":
        add(day, d, f"err:{call.error}")
    if call.personal:
        add(month, m, "personal")
    add(month, m, f"tier:{call.tier}")
    if call.selection:
        add(month, m, f"sel:{call.selection}")
    if call.first_pick and call.selection != "pinned":
        month[SEP.join((app, NONE, call.first_pick, call.family, "picked"))] = 1.0
    for b in call.billed:
        for to, prefix in ((day, SEP.join((app, b.provider, b.model))),
                           (month, SEP.join((app, b.provider, b.model, call.family)))):
            add(to, prefix, "in", b.tokens_in)
            add(to, prefix, "out", b.tokens_out)
            if b.cost_usd is None:
                add(to, prefix, "unpriced")
            else:
                add(to, prefix, "cost", b.cost_usd)
    detail = {f"{app}{SEP}family{SEP}{call.family}": 1.0, f"{app}{SEP}slot{SEP}{int(at % DAY // 900)}": 1.0}
    if call.selection:
        detail[f"{app}{SEP}sel{SEP}{call.selection}"] = 1.0
    return [Add(f"use:day:{day_of(at)}", day, KEEP_TOTALS), Add(f"use:month:{month_of(at)}", month, KEEP_TOTALS),
            Add(f"use:detail:{day_of(at)}", detail, KEEP_DETAIL)]


def grade_increments(app: str, provider: str, model: str, family: str, correct: bool, at: float) -> list[Add]:
    """A grade counts towards the day of the call, so cost and correctness describe the same calls."""
    fields = {"graded": 1.0, **({"correct": 1.0} if correct else {})}
    d, m = SEP.join((clean(app), provider, model)), SEP.join((clean(app), provider, model, family))
    return [Add(f"use:day:{day_of(at)}", {d + SEP + k: v for k, v in fields.items()}, KEEP_TOTALS),
            Add(f"use:month:{month_of(at)}", {m + SEP + k: v for k, v in fields.items()}, KEEP_TOTALS)]


class UsageLedger:
    def __init__(self, store: Store, *, clock: Callable[[], float] = time.time):
        self.store = store
        self._clock = clock
        self._lock = threading.Lock()
        self._failed: dict[tuple[str, str], int] = {}   # (day, app) waiting to be written
        self._flushed = 0.0

    # -- writing -------------------------------------------------------------------
    def record(self, call: Call, decision: dict | None = None) -> None:
        try:
            now = self._clock()
            row = {**asdict(call), "at": int(now), "tokens_in": sum(b.tokens_in for b in call.billed),
                   "tokens_out": sum(b.tokens_out for b in call.billed),
                   "cost_usd": None if any(b.cost_usd is None for b in call.billed)
                   else round(sum(b.cost_usd for b in call.billed), 8)}
            row.pop("billed")
            row_id = row.pop("call_id") or "failed_" + secrets.token_hex(12)
            sets = [Put(f"use:calls:{day_of(now)}", row_id, json.dumps(row), KEEP_CALLS),
                    Put("use:last", clean(call.app), str(int(now)), KEEP_TOTALS),
                    Put("use:since", "at", str(int(now)), KEEP_TOTALS, keep_first=True)]
            if decision and call.selection != "pinned":
                sets.append(Put("use:decision", clean(call.app), json.dumps({**decision, "at": int(now)}), KEEP_TOTALS))
            self.store.apply(increments(call, now), sets)
        except Exception as exc:  # noqa: BLE001 - counting must never cost anyone their answer
            log.warning("usage_not_recorded error=%s", type(exc).__name__)

    def graded(self, call_id: str, call: dict, correct: bool) -> None:
        """`call` is the evidence ledger's own record of the call: app, provider, model, family and when."""
        try:
            at = float(call.get("at") or self._clock())
            sets = []
            key = f"use:calls:{day_of(at)}"
            raw = self.store.read_many([key])[0].get(call_id) if call.get("at") else None
            if raw:
                sets.append(Put(key, call_id, json.dumps({**json.loads(raw), "correct": correct}), KEEP_CALLS))
            self.store.apply(grade_increments(call["app"], call["provider"], call["model"], call["family"],
                                              correct, at), sets)
        except Exception as exc:  # noqa: BLE001
            log.warning("usage_grade_not_recorded error=%s", type(exc).__name__)

    def sign_in_failed(self, app: str | None) -> None:
        """Counted in memory and written at most once a second, so a flood of bad keys can't become a flood of
        writes."""
        with self._lock:
            now = self._clock()
            key = (day_of(now), clean(app) if app else UNMATCHED)
            self._failed[key] = self._failed.get(key, 0) + 1
            due = now - self._flushed >= 1
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            waiting, self._failed = self._failed, {}
            self._flushed = now = self._clock()
        if not waiting:
            return
        try:
            self.store.apply([Add(f"use:auth:{day}", {app: float(n)}, KEEP_DETAIL) for (day, app), n in waiting.items()],
                             [Put("use:lastfail", app, str(int(now)), KEEP_DETAIL) for _, app in waiting])
        except Exception as exc:  # noqa: BLE001
            log.warning("sign_ins_not_recorded error=%s", type(exc).__name__)

    def learned(self, family: str, before: dict, after: dict) -> None:
        """Note what changed in a task family after a grade. At most one line of each kind per model a day."""
        now = self._clock()
        events = []
        for model, state in after["models"].items():
            was = before["models"].get(model)
            if was and was != state and state in ("proven", "poor"):
                events.append({"kind": state, "model": model,
                               **({"best": True} if state == "proven" and after["best"] == model
                                  and not before["best"] else {})})
        if before["best"] and after["best"] and before["best"] != after["best"]:
            events.append({"kind": "best", "model": after["best"], "over": before["best"]})
        self.store.apply([], [
            Put("use:standing", family, json.dumps(after), KEEP_TOTALS),
            *(Put("use:learned", f"{day_of(now)}{SEP}{family}{SEP}{e['kind']}{SEP}{e['model'] if e['kind'] != 'best' else ''}",
                  json.dumps({**e, "family": family, "at": int(now)}), KEEP_TOTALS) for e in events)])

    def standing(self, family: str) -> dict | None:
        raw = self.store.read_many(["use:standing"])[0].get(family)
        return json.loads(raw) if raw else None

    # -- reading ---------------------------------------------------------------------
    def days(self, dates: Iterable[str]) -> dict[str, dict]:
        """date -> (app, provider, model) -> {field: number}"""
        dates = list(dates)
        return {d: _split(row, 3) for d, row in zip(dates, self.store.read_many([f"use:day:{d}" for d in dates]))}

    def months(self, months: Iterable[str]) -> dict[str, dict]:
        """month -> (app, provider, model, family) -> {field: number}"""
        months = list(months)
        return {m: _split(row, 4) for m, row in zip(months, self.store.read_many([f"use:month:{m}" for m in months]))}

    def detail(self, date: str) -> dict:
        """(app, "family" | "slot" | "sel") -> {name: calls}"""
        return _split(self.store.read_many([f"use:detail:{date}"])[0], 2)

    def failed_sign_ins(self, dates: Iterable[str]) -> dict[str, int]:
        self.flush()
        out: dict[str, int] = {}
        for row in self.store.read_many([f"use:auth:{d}" for d in dates]):
            for app, n in row.items():
                out[app] = out.get(app, 0) + int(float(n))
        return out

    def latest(self) -> dict:
        last, lastfail, since, decisions, learned = self.store.read_many(
            ["use:last", "use:lastfail", "use:since", "use:decision", "use:learned"])
        return {"last": {a: int(t) for a, t in last.items()}, "lastfail": {a: int(t) for a, t in lastfail.items()},
                "since": int(since["at"]) if "at" in since else None,
                "decisions": {a: json.loads(v) for a, v in decisions.items()},
                "learned": sorted((json.loads(v) for v in learned.values()), key=lambda e: -e["at"])}

    def calls(self, *, app: str | None = None, limit: int = 100) -> list[dict]:
        """Newest first, over the last 7 days."""
        now, out = self._clock(), []
        for back in range(KEEP_CALLS // DAY + 1):
            rows = [{"id": i, **json.loads(v)}
                    for i, v in self.store.read_many([f"use:calls:{day_of(now - back * DAY)}"])[0].items()]
            out += sorted((r for r in rows if (app is None or r["app"] == app) and r["at"] > now - KEEP_CALLS),
                          key=lambda r: -r["at"])
            if len(out) >= limit:
                break
        return out[:limit]


def answered(row: dict[str, float]) -> float:
    return row.get("calls", 0.0) - row.get("failed", 0.0) - row.get("stopped", 0.0)


def _split(row: dict[str, str], parts: int) -> dict[tuple, dict[str, float]]:
    out: dict[tuple, dict[str, float]] = {}
    for field, value in row.items():
        bits = field.split(SEP)
        if len(bits) == parts + 1:
            out.setdefault(tuple(bits[:parts]), {})[bits[parts]] = float(value)
    return out
