"""Usage ledger: which app used which model, for what, and what it cost.

Written once per call, whatever the outcome. It holds counts, timings and costs, plus the caller's short label
for the task and where the call came from (`ORIGIN`). No prompt, answer or key is ever passed in here.

What is kept (all days are UTC, all keys carry their own expiry):

* `use:calls:<day>`   one row per call, 30 days (AJ_LLM_CALL_LOG_DAYS, up to 400)
* `use:detail:<day>`  per app: calls by task family, by selection reason and by quarter hour,
                        and how many were answered or failed in each hour, 62 days
* `use:owner:<month>` what was done with the owner's key, and every refused try of it, 430 days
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
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Callable, Iterable

from .errors import ErrorKind
from .health import Add, Put, Store

log = logging.getLogger("aj.llm_layer.gateway.usage")

DAY = 86400
KEEP_CALLS = 30 * DAY      # one row per call; AJ_LLM_CALL_LOG_DAYS changes it
KEEP_DETAIL = 62 * DAY
KEEP_TOTALS = 430 * DAY   # 13 months is at most 397 days
OWNER_MOST = 200          # different uses of the owner's key written in an hour
SEP = "|"
UNMATCHED = "?"
ONLY_CHOICE = "only_choice"   # the app named a company that sells one model of the tier asked for: nothing was chosen
_FAILED = {k.value for k in ErrorKind}
NONE = "-"                # no model was reached
ANY_TOOL = "*"            # counts calls that carried tools; no real tool can have this name
TOOLS_EVERY = 10          # seconds between writes of the tool counts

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


# Where the call being answered came from: {"source", "client", "address"}. Set by http.py for each request.
ORIGIN: ContextVar[dict[str, str]] = ContextVar("aj_llm_origin", default={})


def call_log_seconds(env: dict[str, str]) -> int:
    try:
        days = int(env.get("AJ_LLM_CALL_LOG_DAYS") or KEEP_CALLS // DAY)
    except ValueError:
        days = 0
    if not 1 <= days <= 400:
        log.warning("AJ_LLM_CALL_LOG_DAYS must be 1 to 400: using %d", KEEP_CALLS // DAY)
        return KEEP_CALLS
    return days * DAY


LABELS = ("app", "purpose", "family", "provider", "model", "error", "source", "client", "address")


def _words(text: str) -> str:
    """So that "code review" finds `code_review`."""
    return text.lower().replace("_", " ").replace("-", " ")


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
    own_ms: float | None = None   # time spent in the Layer itself, not waiting for a provider
    tools_sent: int = 0
    tools_used: int = 0
    tries: tuple[dict, ...] = ()  # every model and account asked, in order, when there is more to say than who answered
    data_class: str = ""          # what the app said the call held: personal, code or non_personal
    purpose: str = ""             # the app's own label for the call: lower-case letters, digits and _ only


def own_delay(row: dict[str, float], q: float) -> float | None:
    """The q-th delay the Layer itself added, in milliseconds. Kept in hundredths, so 1 ms isn't lost in a bucket."""
    found = percentile({int(k[3:]): v for k, v in row.items() if k.startswith("own")}, q)
    return None if found is None else found / 100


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
        if call.own_ms is not None:
            add(day, d, f"own{bucket(call.own_ms * 100)}")
    elif call.error != "stopped":
        add(day, d, f"err:{call.error}")
    if call.personal:
        add(month, m, "personal")
    add(month, m, f"tier:{call.tier}")
    if call.selection:
        add(month, m, f"sel:{call.selection}")
    if call.first_pick and call.selection not in ("pinned", ONLY_CHOICE):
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
    for t in call.tries:                  # what companies refused or failed, whether or not the call was answered
        if t["outcome"] in _FAILED:
            add(day, SEP.join((app, t["provider"], t["model"])), f"up:{t['outcome']}")
    detail = {f"{app}{SEP}family{SEP}{call.family}": 1.0, f"{app}{SEP}slot{SEP}{int(at % DAY // 900)}": 1.0}
    if call.selection:
        detail[f"{app}{SEP}sel{SEP}{call.selection}"] = 1.0
    if call.ok or call.error != "stopped":
        detail[f"{app}{SEP}{'ok' if call.ok else 'bad'}{SEP}{int(at % DAY // 3600)}"] = 1.0
    return [Add(f"use:day:{day_of(at)}", day, KEEP_TOTALS), Add(f"use:month:{month_of(at)}", month, KEEP_TOTALS),
            Add(f"use:detail:{day_of(at)}", detail, KEEP_DETAIL)]


def grade_increments(app: str, provider: str, model: str, family: str, correct: bool, at: float) -> list[Add]:
    """A grade counts towards the day of the call, so cost and correctness describe the same calls."""
    fields = {"graded": 1.0, **({"correct": 1.0} if correct else {})}
    d, m = SEP.join((clean(app), provider, model)), SEP.join((clean(app), provider, model, family))
    return [Add(f"use:day:{day_of(at)}", {d + SEP + k: v for k, v in fields.items()}, KEEP_TOTALS),
            Add(f"use:month:{month_of(at)}", {m + SEP + k: v for k, v in fields.items()}, KEEP_TOTALS)]


class UsageLedger:
    def __init__(self, store: Store, *, clock: Callable[[], float] = time.time, keep_calls: int = KEEP_CALLS):
        self.store = store
        self.keep_calls = keep_calls
        self._clock = clock
        self._lock = threading.Lock()
        self._failed: dict[tuple[str, str], int] = {}   # (day, app) waiting to be written
        self._flushed = 0.0
        self._tools: dict[str, dict[str, float]] = {}   # key -> field -> amount, waiting to be written
        self._sizes: dict[tuple[str, str], int] = {}    # (app, tool) -> tokens its definition takes
        self._tools_flushed = 0.0
        self._owner_seen: dict[tuple, int] = {}         # (action, detail, address) -> hour it was last written

    # -- writing -------------------------------------------------------------------
    def record(self, call: Call, decision: dict | None = None) -> None:
        try:
            now = self._clock()
            row = {**asdict(call), **ORIGIN.get(), "at": int(now), "tokens_in": sum(b.tokens_in for b in call.billed),
                   "tokens_out": sum(b.tokens_out for b in call.billed),
                   "cost_usd": None if any(b.cost_usd is None for b in call.billed)
                   else round(sum(b.cost_usd for b in call.billed), 8)}
            row.pop("billed")
            if not call.tries:
                row.pop("tries")
            row_id = row.pop("call_id") or "failed_" + secrets.token_hex(12)
            sets = [Put(f"use:calls:{day_of(now)}", row_id, json.dumps(row), self.keep_calls),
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
                sets.append(Put(key, call_id, json.dumps({**json.loads(raw), "correct": correct}),
                                max(1, int((at // 86400 + 1) * 86400 + self.keep_calls - self._clock()))))   # a late grade never keeps the day longer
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

    def owner(self, action: str, detail: str = "", *, always: bool = False) -> None:
        """Something done, or tried, with the owner's key. The dashboard asks again every minute, so the same thing from
        the same address is written once an hour, unless `always`. Past OWNER_MOST different ones in an hour, the rest are left out: a
        flood of bad keys must not fill the store."""
        try:
            now, origin = self._clock(), ORIGIN.get()
            hour, key = int(now // 3600), (action, detail, origin.get("address", ""))
            with self._lock:
                self._owner_seen = {k: h for k, h in self._owner_seen.items() if h == hour}
                if not always and (key in self._owner_seen or len(self._owner_seen) >= OWNER_MOST):
                    return
                self._owner_seen[key] = hour
            row = {"at": int(now), "action": action, "detail": detail, "address": origin.get("address", ""),
                   "client": origin.get("client", "")}
            self.store.apply([], [Put(f"use:owner:{month_of(now)}", secrets.token_hex(12), json.dumps(row), KEEP_TOTALS)])
        except Exception as exc:  # noqa: BLE001 - the record must never lock the owner out
            log.warning("owner_action_not_recorded error=%s", type(exc).__name__)

    def owner_log(self, months: Iterable[str]) -> list[dict]:
        """Newest first."""
        return sorted((json.loads(v) for row in self.store.read_many([f"use:owner:{m}" for m in months]) for v in row.values()),
                      key=lambda r: -r["at"])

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

    # -- tools: counted in memory and written every few seconds, so 60 tools on a call aren't 60 writes ----------
    def tools(self, app: str, sent: Iterable[tuple[str, object]], used: Iterable[str]) -> None:
        """One answered call that carried tools: each tool's name and definition, and the names the model asked for.
        Only names, counts and sizes are kept, never what a tool was asked or what it returned."""
        try:
            app, now = clean(app), self._clock()
            with self._lock:
                row = self._tools.setdefault(f"use:tools:{day_of(now)}", {})

                def add(name, field, n=1):
                    key = SEP.join((app, name, field))
                    row[key] = row.get(key, 0.0) + n
                add(ANY_TOOL, "calls")
                for name, definition in sent:
                    name = clean(name)
                    size = self._sizes.get((app, name))
                    if size is None:       # measured again after each write, in case the definition changed
                        size = self._sizes[app, name] = max(1, len(str(definition)) // 4)
                    add(name, "sent")
                    add(name, "tokens", size)
                for name in used:
                    add(clean(name), "used")
                due = now - self._tools_flushed >= TOOLS_EVERY
            if due:
                self.flush_tools()
        except Exception as exc:  # noqa: BLE001 - counting must never cost anyone their answer
            log.warning("tools_not_recorded error=%s", type(exc).__name__)

    def flush_tools(self) -> None:
        with self._lock:
            waiting, self._tools, self._sizes = self._tools, {}, {}
            self._tools_flushed = self._clock()
        if waiting:
            self.store.apply([Add(key, row, KEEP_DETAIL) for key, row in waiting.items()])

    def tool_use(self, dates: Iterable[str], app: str | None = None) -> dict[str, dict[str, dict[str, float]]]:
        """app -> tool -> {sent, tokens, used}, with the calls that carried tools under ANY_TOOL."""
        self.flush_tools()
        out: dict[str, dict[str, dict[str, float]]] = {}
        for day in self.store.read_many([f"use:tools:{d}" for d in dates]):
            for (a, name), row in _split(day, 2).items():
                if app is None or a == clean(app):
                    kept = out.setdefault(a, {}).setdefault(name, {})
                    for k, v in row.items():
                        kept[k] = kept.get(k, 0.0) + v
        return out

    # -- the brain's own work (brain.py) ------------------------------------------------------------------------
    def brain_spent(self, kind: str, usd: float) -> None:
        self.store.apply([Add(f"use:brain:{day_of(self._clock())}", {"cost": usd, kind: 1.0, kind + "_usd": usd}, KEEP_DETAIL)])

    def brain_day(self) -> dict[str, float]:
        row = self.store.read_many([f"use:brain:{day_of(self._clock())}"])[0]
        return {k: float(row.get(k, 0)) for k in ("cost", "checks", "practice", "judging", "reviews", "reviews_usd")}

    def checked(self, provider: str, model: str, error: str, ms: int | None) -> None:
        self.store.apply([], [Put("use:checks", provider, json.dumps(
            {"at": int(self._clock()), "model": model, "error": error, "latency_ms": ms}), KEEP_DETAIL)])

    def note_prices(self, changes: list[dict]) -> None:
        self.store.apply([], [Put("use:prices", "last", json.dumps({"at": int(self._clock()), "changes": changes}),
                                  KEEP_DETAIL)])

    def brain_facts(self) -> tuple[dict[str, dict], dict | None]:
        """(each company's last check, the last price update)"""
        checks, priced = self.store.read_many(["use:checks", "use:prices"])
        return ({p: json.loads(v) for p, v in checks.items()}, json.loads(priced["last"]) if "last" in priced else None)

    def learned(self, family: str, before: dict, after: dict, evidence: dict | None = None) -> None:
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
        for e in events:
            e.update((evidence or {}).get(e["model"], {}))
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

    def detail(self, dates: Iterable[str]) -> dict:
        """(app, "family" | "slot" | "sel" | "ok" | "bad") -> {name: calls}, over these days"""
        out: dict[tuple, dict[str, float]] = {}
        for day in self.store.read_many([f"use:detail:{d}" for d in dates]):
            for key, row in _split(day, 2).items():
                into = out.setdefault(key, {})
                for name, n in row.items():
                    into[name] = into.get(name, 0) + n
        return out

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
        """Newest first, over the days kept."""
        now, out = self._clock(), []
        for back in range(self.keep_calls // DAY + 1):
            rows = [{"id": i, **json.loads(v)}
                    for i, v in self.store.read_many([f"use:calls:{day_of(now - back * DAY)}"])[0].items()]
            out += sorted((r for r in rows if (app is None or r["app"] == app) and r["at"] > now - self.keep_calls),
                          key=lambda r: -r["at"])
            if len(out) >= limit:
                break
        return out[:limit]

    def find(self, *, since: float, app: str | None = None, model: str | None = None, answered: bool | None = None,
             min_cost: float = 0.0, text: str = "", limit: int = 100) -> dict:
        """The calls since then that match, newest first, with how many match and what they cost altogether.
        `text` looks in the call's own labels: what for, which model, and where it came from."""
        now, words, found = self._clock(), _words(text).split(), []
        since = max(since, now - self.keep_calls)
        for back in range(self.keep_calls // DAY + 1):
            date = day_of(now - back * DAY)
            if date < day_of(since):
                break
            for i, raw in self.store.read_many([f"use:calls:{date}"])[0].items():
                r = json.loads(raw)
                if (r["at"] >= since and (app is None or r["app"] == app) and (model is None or r["model"] == model)
                        and (answered is None or r["ok"] == answered) and (r["cost_usd"] or 0) >= min_cost):
                    said = _words(" ".join(str(r.get(k) or "") for k in LABELS)) if words else ""
                    if all(w in said for w in words):
                        found.append({"id": i, **r})
        found.sort(key=lambda r: -r["at"])
        return {"calls": found[:limit], "matched": len(found), "cost": sum(r["cost_usd"] or 0 for r in found)}


def answered(row: dict[str, float]) -> float:
    return row.get("calls", 0.0) - row.get("failed", 0.0) - row.get("stopped", 0.0)


def _split(row: dict[str, str], parts: int) -> dict[tuple, dict[str, float]]:
    out: dict[tuple, dict[str, float]] = {}
    for field, value in row.items():
        bits = field.split(SEP)
        if len(bits) == parts + 1:
            out.setdefault(tuple(bits[:parts]), {})[bits[parts]] = float(value)
    return out
