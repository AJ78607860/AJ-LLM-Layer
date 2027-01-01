"""What the usage ledger and the evidence ledger say, worked out for the owner's dashboard.

Read only. Every figure comes from counts, timings and costs already recorded; anything without enough evidence is
None ("unknown"), never zero and never a guess.
"""
from __future__ import annotations

import calendar
import json
import os
from datetime import datetime, timedelta, timezone
from math import sqrt

from .appkeys import SkippedEntry
from .balances import accounts
from .catalog import TIER_RANK
from .types import CompletionRequest, Message, Usage
from .brain_settings import BrainSettings
from .evidence import COMPARED, HIGH_BAR, HIGH_STAKES
from .usage import ANY_TOOL, NONE, ONLY_CHOICE, UNMATCHED, answered, clean, own_delay, percentile
from .value import cost_of_wrong, forecasts, full_cost, typical_ms

ERROR_SHARE = .03        # a platform "needs a look" above this share of failed calls today...
CHECK_LASTS = 3 * 3600   # seconds an hourly check still says whether a company is working
ERROR_CALLS = 3          # ...and at least this many failures, so one unlucky call isn't an alarm
MIN_FINDING_CALLS = 30   # calls this month before a saving is worth suggesting
MIN_FINDING_SHARE = .05  # and it must be at least 5% cheaper
FORCED_SHARE = .1
BUDGET_WARNING = .8
TRYING = {"untested", "explore", "compare"}


# -- the brain ---------------------------------------------------------------------
def standing(gateway, family: str) -> list[dict]:
    """Every catalogued model in one task family, best value first, judged by the same bar routing uses."""
    s, now = gateway.selector.settings, gateway.wall()
    rows = []
    for m in gateway.catalog.models:
        e = gateway.ledger.summary(family, m.id)
        graded_at = float(gateway.ledger.store.fetch(f"lastgrade:{family}:{m.id}") or 0) if e["graded"] else now
        stale = now - graded_at > s.max_evidence_age_days * 86400
        if gateway.ledger.fails_checks(family, m.id, min_samples=s.min_samples, min_quality=s.min_quality,
                                       max_age=s.max_evidence_age_days * 86400):
            state = "poor"
        elif e["graded"] < s.min_samples:
            state = "learning"
        elif ((family not in COMPARED and e["accuracy_lower_bound"] < s.min_quality) or (e["failure_rate"] or 0) > s.max_failure
              or (e["latency_p95_ms"] or 0) > s.max_latency_ms):
            state = "poor"
        else:
            short = family in HIGH_STAKES and (
                e["graded"] < HIGH_BAR["samples"] or e["accuracy_lower_bound"] < HIGH_BAR["quality"]
                or (e["failure_rate"] or 0) > HIGH_BAR["failure"])
            state = "learning" if stale or short else "proven"
        rows.append({"model": m.id, "provider": m.provider, "tier": m.tier, "state": state, "stale": stale,
                     "restricted": family in HIGH_STAKES, "list_price": m.input + m.output,
                     "accuracy_upper_bound": round(_upper(e["correct"], e["graded"]), 4) if e["graded"] else None, **e})
    rank = {"proven": 0, "learning": 1, "poor": 2}
    value = _full_costs(gateway, family, [r for r in rows if r["state"] == "proven"]) if s.strategy == "best_value" else {}
    rows.sort(key=lambda r: (rank[r["state"]], value.get(r["model"], 0.0),
                             r["list_price"] if r["state"] == "learning" or r["cost_per_correct_usd"] is None
                             else r["cost_per_correct_usd"], r["model"]))
    return rows


def _full_costs(gateway, family: str, proven: list[dict]) -> dict[str, float]:
    """What the usual call of this kind costs on each model, counted as routing counts it."""
    s, ids = gateway.selector.settings, [r["model"] for r in proven]
    likely = forecasts(gateway.ledger, family, [gateway.catalog.get(i) for i in ids])
    ms = typical_ms(gateway.ledger, family, ids)
    return {r["model"]: full_cost(likely[r["model"]].usd, r["correct"], r["graded"], ms.get(r["model"], 0.0),
                                  wrong_usd=cost_of_wrong(family, s.wrong_usd), second_usd=s.second_usd) for r in proven}


def snapshot(rows: list[dict]) -> dict:
    best = next((r["model"] for r in rows if r["state"] == "proven"), None)
    return {"best": best, "models": {r["model"]: r["state"] for r in rows}}


def _upper(correct: int, graded: int) -> float:
    """Wilson 95% upper bound, the partner of the lower bound routing uses."""
    p, z = correct / graded, 1.96
    return (p + z * z / (2 * graded) + z * sqrt(p * (1 - p) / graded + z * z / (4 * graded * graded))) / (1 + z * z / graded)


# -- helpers -----------------------------------------------------------------------
def _merge(rows) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in rows:
        for k, v in row.items():
            out[k] = out.get(k, 0.0) + v
    return out


def _latency(row: dict, q: float) -> int | None:
    return percentile({int(k[2:]): v for k, v in row.items() if k.startswith("ms")}, q)


def _of(day: dict, app: str | None = None, model: str | None = None) -> dict[str, float]:
    return _merge(v for (a, _, m), v in day.items() if (app is None or a == app) and (model is None or m == model))


def _cost_per_right(row: dict, min_samples: int) -> float | None:
    graded, correct = row.get("graded", 0), row.get("correct", 0)
    if graded < min_samples or not correct or answered(row) <= 0 or row.get("unpriced"):
        return None
    return row.get("cost", 0.0) / (answered(row) * correct / graded)


def _iso(d) -> str:
    return d.strftime("%Y-%m-%d")


def _months_back(first: datetime, n: int) -> datetime:
    y, m = divmod(first.year * 12 + first.month - 1 - n, 12)
    return first.replace(year=y, month=m + 1)


# -- the whole dashboard -------------------------------------------------------------
def overview(gateway, *, apps: list[str], skipped: tuple[SkippedEntry, ...] = (), period: str = "today") -> dict:
    """`period` is what calls, spend, tokens, speed and errors cover: "today", "week" (the last 7 days) or "month"
    (this month so far). Budgets, savings and quality keep their own spans, whichever is asked for."""
    usage, s = gateway.usage, gateway.selector.settings
    now = datetime.fromtimestamp(gateway.wall(), timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    first = today.replace(day=1)
    before = _months_back(first, 1)
    start = min(before, today - timedelta(days=29))
    dates = [_iso(start + timedelta(days=i)) for i in range((today - start).days + 1)]
    days = usage.days(dates)
    month_names = [_months_back(first, n).strftime("%Y-%m") for n in range(12, -1, -1)]
    months = usage.months(month_names)
    chosen = dates[-period_days(period, now):]
    detail, facts = usage.detail(chosen), usage.latest()
    week = [_iso(today - timedelta(days=i)) for i in range(7)]
    failed = usage.failed_sign_ins(week)
    since = datetime.fromtimestamp(facts["since"], timezone.utc) if facts["since"] else None

    this, month = _add_days(days[d] for d in chosen), months[month_names[-1]]
    in_month = [d for d in dates if d >= _iso(first)]
    recent = _add_days(days[d] for d in dates[-30:])
    ids = [clean(a) for a in apps]
    ids += sorted({k[0] for k in month} - set(ids))
    days_in_month = calendar.monthrange(first.year, first.month)[1]
    began = max(first, since.replace(hour=0, minute=0, second=0, microsecond=0)) if since else first
    elapsed = max(1.0, (now - began).total_seconds() / 86400)
    calendar_now = {"name": first.strftime("%Y-%m"), "day": now.day, "days": days_in_month,
                    "share": (now - first).total_seconds() / 86400 / days_in_month,
                    "to_full_month": days_in_month / elapsed}

    platforms = [_platform(gateway, a, "active" if a in {clean(x) for x in apps} else "removed", this, month, days,
                           in_month, recent, detail, facts, failed, before, since, now, days[_iso(today)]) for a in ids]
    tools = usage.tool_use(dates[-30:])
    for p in platforms:
        p["tools"] = _tools(gateway, tools.get(p["id"], {}), recent, p["id"])
    platforms.sort(key=lambda p: (-p["calls"], -p["spend_month"], p["id"]))
    families = sorted(set(gateway.ledger.families()) | {k[3] for k in month})
    boards = {f: standing(gateway, f) for f in families}
    picks: dict[str, dict[str, float]] = {}
    for (_, provider, model, family), row in month.items():
        if row.get("picked"):
            by = picks.setdefault(family, {})
            by[model] = by.get(model, 0) + row["picked"]
    for f, rows in boards.items():
        total = sum(picks.get(f, {}).values())
        for r in rows:
            r["picked_share"] = picks.get(f, {}).get(r["model"], 0) / total if total else None

    providers = _providers(gateway, days, in_month, this)
    findings, rejected = _findings(gateway, month, boards)
    out = {
        "generated_at": int(now.timestamp()), "period": period, "since": facts["since"], "storage": usage.store.describe(),
        "month": calendar_now, "totals": _totals(this, month),
        "settings": {"min_quality": s.min_quality, "min_samples": s.min_samples, "explore_rate": s.explore_rate,
                     "strategy": s.strategy, "selection": gateway.config.selection},
        "platforms": platforms, "models": _models(gateway, boards, this), "providers": providers,
        "families": boards, "families_by_use": _families_by_use(month, boards),
        "brain": _brain(gateway), "how": _how(detail, month), "decision": _decision(gateway, facts["decisions"], boards),
        "learned": {"months": [{"month": m, "cost_per_correct": _month_cost_per_right(months[m], s.min_samples)}
                               for m in month_names[-6:]], "events": facts["learned"][:12]},
        "keys": {"active": len(apps), "never_called": sum(1 for a in {clean(x) for x in apps} if a not in facts["last"]),
                 "skipped": [{"entry": e.entry, "app": e.app, "why": e.why,
                              "failed_sign_ins": failed.get(clean(e.app), 0) if e.app else 0} for e in skipped],
                 "failed_sign_ins": sum(failed.values()),
                 "unmatched": {"count": failed.get(UNMATCHED, 0), "last": facts["lastfail"].get(UNMATCHED)
                               if failed.get(UNMATCHED) else None}},
        "findings": findings, "not_suggested": rejected,
        "spend_by_month": [{"month": m, "spend": sum(v.get("cost", 0) for v in months[m].values())} for m in month_names],
        "alerts": _alerts(platforms, providers, days, in_month, gateway), "hours": _hours(usage, now)}
    out["storage"] = usage.store.describe()
    out["plan"] = _plan(out)
    out["attention"] = _attention(out)
    return out


def _hours(usage, now: datetime) -> list[dict]:
    """Calls answered and failed, by every platform, in each of the last 24 clock hours, oldest first. The last is the
    hour now running. `state` is "good", "warn", "bad", or "none" when no call was recorded."""
    this = now.replace(minute=0, second=0, microsecond=0)
    wanted = [this - timedelta(hours=n) for n in range(23, -1, -1)]
    by_day = {}
    for date in {_iso(h) for h in wanted}:
        counts = by_day[date] = {"ok": {}, "bad": {}}
        for (_, kind), row in usage.detail([date]).items():
            for hour, n in row.items() if kind in counts else ():
                counts[kind][hour] = counts[kind].get(hour, 0) + n
    out = []
    for h in wanted:
        ok, bad = (int(by_day[_iso(h)][kind].get(str(h.hour), 0)) for kind in ("ok", "bad"))
        many = bad >= ERROR_CALLS
        state = ("none" if not ok + bad else "bad" if many and bad >= ok else
                 "warn" if not ok or (many and bad / (ok + bad) > ERROR_SHARE) else "good")
        out.append({"at": int(h.timestamp()), "answered": ok, "failed": bad, "state": state})
    return out


def period_days(period: str, now: datetime) -> int:
    """How many days, counting today, a period covers."""
    return {"today": 1, "week": 7, "month": now.day}[period]


def _add_days(rows) -> dict[tuple, dict[str, float]]:
    out: dict[tuple, dict[str, float]] = {}
    for day in rows:
        for k, v in day.items():
            out[k] = _merge((out.get(k, {}), v))
    return out


def _totals(this, month) -> dict:
    day = _of(this)
    return {"calls": int(day.get("calls", 0)), "failed": int(day.get("failed", 0)), "spend": day.get("cost", 0.0),
            "failed_tries": sum(_errors(day, "up:").values()),
            "p50_ms": _latency(day, .5), "p95_ms": _latency(day, .95), "tokens": int(day.get("in", 0) + day.get("out", 0)),
            "per_call": day.get("cost", 0.0) / answered(day) if answered(day) > 0 and not day.get("unpriced") else None,
            "spend_month": sum(v.get("cost", 0) for v in month.values()), "unpriced": int(day.get("unpriced", 0))}


def _key_notes() -> dict[str, str]:
    """What the owner wrote down about each key: AJ_LLM_KEY_NOTES={"qa": "Quadrahelm's code review on GitHub"}."""
    try:
        notes = json.loads(os.getenv("AJ_LLM_KEY_NOTES") or "{}")
        return {clean(str(k)): str(v)[:200] for k, v in notes.items()}
    except (ValueError, AttributeError):
        return {}


def _platform(gateway, app, key, this, month, days, in_month, recent, detail, facts, failed, before, since, now,
              today) -> dict:
    day = _of(this, app)
    calls, bad = int(day.get("calls", 0)), int(day.get("failed", 0))
    last30 = _of(recent, app)
    graded, right = int(last30.get("graded", 0)), int(last30.get("correct", 0))
    spend = [_of(days[d], app).get("cost", 0.0) for d in in_month]
    # Month so far against the same days of last month, and only if last month was recorded from its start.
    same = sum(_of(days.get(_iso(before + timedelta(days=i)), {}), app).get("cost", 0.0)
               for i in range(min(now.day, calendar.monthrange(before.year, before.month)[1])))
    known = since is not None and since <= before + timedelta(days=1)
    total, budget = sum(spend), gateway.config.app_budgets.get(app)
    enough = graded >= gateway.selector.settings.min_samples
    models = [{"model": m, "provider": p, "calls": int(v.get("calls", 0)), "spend": v.get("cost", 0.0)}
              for (a, p, m), v in this.items() if a == app and m != NONE and (v.get("calls") or v.get("cost"))]
    trouble = []
    if budget and total > budget:
        trouble.append("over_budget")
    now_row = _of(today, app)     # trouble is about today, whatever period is on show
    lately, wrong = now_row.get("calls", 0), now_row.get("failed", 0)
    if wrong >= ERROR_CALLS and wrong / lately > ERROR_SHARE:
        trouble.append("errors")
    return {
        "id": app, "key": key, "private": gateway.config.pool(app, None) == "private", "note": _key_notes().get(app, ""), "calls": calls, "failed": bad, "fallback": int(day.get("fallback", 0)),
        "stopped": int(day.get("stopped", 0)),
        "failed_tries": _errors(day, "up:"), "spend_today": now_row.get("cost", 0.0),
        "daily_alert": gateway.config.daily_alerts.get(app),
        "errors": _errors(day), "error_share_today": wrong / lately if lately else 0.0, "errors_today": _errors(now_row),
        "tokens_in": int(day.get("in", 0)), "tokens_out": int(day.get("out", 0)), "unpriced": int(day.get("unpriced", 0)),
        "spend": day.get("cost", 0.0), "spend_month": total, "spend_days": spend,
        "trend": total / same - 1 if known and same > 0 else None, "budget": budget,
        "p50_ms": _latency(day, .5), "p95_ms": _latency(day, .95),
        "own_p50_ms": own_delay(day, .5), "own_p95_ms": own_delay(day, .95),
        "graded": graded, "quality": right / graded if enough else None,
        "cost_per_correct": _cost_per_right(last30, gateway.selector.settings.min_samples),
        "last_call": facts["last"].get(app), "failed_sign_ins": failed.get(app, 0),
        "families": dict(sorted(((k, int(v)) for k, v in detail.get((app, "family"), {}).items()), key=lambda kv: -kv[1])),
        "slots": sorted(int(k) for k in detail.get((app, "slot"), {})),
        "models": sorted(models, key=lambda m: (-m["calls"], -m["spend"])), "trouble": trouble}


def _errors(row: dict, kind: str = "err:") -> dict[str, int]:
    """How calls failed ("err:"), or how single tries did, including those of calls answered in the end ("up:")."""
    return {k[len(kind):]: int(v) for k, v in sorted(row.items(), key=lambda kv: -kv[1]) if k.startswith(kind)}


def _tools(gateway, used: dict, recent, app: str) -> dict | None:
    """What this platform's tools cost it over 30 days, and which ones no model ever asked for. The Layer itself
    never adds a tool to a call, and never removes one either: that is the platform's decision."""
    calls = used.get(ANY_TOOL, {}).get("calls", 0)
    if not calls:
        return None
    rows = {name: r for name, r in used.items() if name != ANY_TOOL and r.get("sent")}
    unused = sorted((n for n, r in rows.items() if not r.get("used") and r["sent"] >= MIN_FINDING_CALLS),
                    key=lambda n: (-rows[n]["tokens"], n))
    read = {m.id: m.input for m in gateway.catalog.models}
    tokens = [(v.get("in", 0), read[m]) for (a, _, m), v in recent.items() if a == app and m in read]
    price = sum(n * p for n, p in tokens) / total if (total := sum(n for n, _ in tokens)) else None
    wasted = sum(rows[n]["tokens"] for n in unused)
    return {"calls": int(calls), "different": len(rows), "per_call": sum(r["sent"] for r in rows.values()) / calls,
            "tokens_per_call": sum(r["tokens"] for r in rows.values()) / calls, "unused": unused,
            "unused_tokens_per_call": wasted / calls,
            "unused_usd": wasted * price / 1_000_000 if price is not None else None}     # before any cache discount


def tool_review(gateway, app: str) -> dict:
    """The same figures for one platform, so it can trim its own list."""
    now = datetime.fromtimestamp(gateway.wall(), timezone.utc)
    dates = [_iso(now - timedelta(days=i)) for i in range(30)]
    used = gateway.usage.tool_use(dates, app).get(clean(app), {})
    found = _tools(gateway, used, _add_days(gateway.usage.days(dates).values()), clean(app))
    return {"app": app, "days": 30, **(found or {"calls": 0, "unused": []}),
            "tools": {n: {k: int(r.get(k, 0)) for k in ("sent", "used", "tokens")}
                      for n, r in sorted(used.items()) if n != ANY_TOOL}}


def _brain(gateway) -> dict:
    checks, priced = gateway.usage.brain_facts()
    day = gateway.usage.brain_day()
    return {"spend_today": day["cost"], "cap": BrainSettings.from_env().usd_per_day, "tests_today": int(day["practice"]),
            "checked": len(checks), "answering": sum(1 for c in checks.values() if not c["error"]),
            "last_check": max((c["at"] for c in checks.values()), default=None),
            "prices_at": priced["at"] if priced else None,
            "prices_changed": sum(1 for c in priced["changes"] if c["used"]) if priced else 0}


def _models(gateway, boards, total) -> list[dict]:
    names = {m.id: m.provider for m in gateway.catalog.models}
    names.update({m: p for (_, p, m) in total if m != NONE and m not in names})
    out = []
    for model, provider in names.items():
        row = _of(total, model=model)
        by = [(v.get("calls", 0), a) for (a, _, m), v in total.items() if m == model and v.get("calls")]
        evidence = [r for rows in boards.values() for r in rows if r["model"] == model]
        graded, right = sum(r["graded"] for r in evidence), sum(r["correct"] for r in evidence)
        calls, done = int(row.get("calls", 0)), answered(row)
        out.append({"model": model, "provider": provider, "calls": calls, "spend": row.get("cost", 0.0),
                    "per_call": row.get("cost", 0.0) / done if done and not row.get("unpriced") else None,
                    "p95_ms": _latency(row, .95), "used_most_by": max(by)[1] if by else None, "graded": graded,
                    "quality": right / graded if graded >= gateway.selector.settings.min_samples else None})
    return sorted(out, key=lambda m: (-m["calls"], -m["spend"], m["model"]))


def _providers(gateway, days, in_month, this) -> list[dict]:
    out, now, sells = [], gateway.wall(), {m.provider for m in gateway.catalog.models}
    checks, _ = gateway.usage.brain_facts()
    account = accounts(gateway)
    for p in gateway.config.providers:
        h, key = gateway.health.status(p.name), bool(p.api_key) or p.name in gateway.selector.available
        row = _merge(v for (_, q, _), v in this.items() if q == p.name)
        out.append({"id": p.name, "key_configured": key,
                    "personal_data_approved": p.personal_data_approved, "code_approved": p.code_approved,
                    "spend_month": h["spend_this_month_usd"], "limit": gateway.config.spend_limits.get(p.name),
                    "benched": h["benched"], "check": checks.get(p.name), "account": account.get(p.name),
                    **_state(key, p.name in sells, gateway.health.blocked(p.name), h["benched"], checks.get(p.name), now),
                    "calls": int(row.get("calls", 0)), "failed": int(row.get("failed", 0)), "spend": row.get("cost", 0.0),
                    "p50_ms": _latency(row, .5),
                    "spend_days": [sum(v.get("cost", 0) for (_, q, _), v in days[d].items() if q == p.name)
                                   for d in in_month]})
    return out


def _state(key: bool, sells: bool, blocked: str | None, benched: dict | None, check: dict | None, now: float) -> dict:
    """Whether a company is answering: "working", "failing" (with why), "limit", "unchecked", "no_models" (we list
    none of its models, so nothing is sent to it and nothing is checked) or "no_key".

    The hourly check is what says a company is down for good: the rest after a failure is only minutes long.
    """
    if not key:
        return {"state": "no_key", "why": None}
    if not sells:
        return {"state": "no_models", "why": None}
    if blocked == "spend_limit_reached":
        return {"state": "limit", "why": None}
    if benched:
        return {"state": "failing", "why": benched["reason"]}
    if check and now - check["at"] <= CHECK_LASTS:
        return {"state": "failing" if check["error"] else "working", "why": check["error"] or None}
    return {"state": "unchecked", "why": None}


def _families_by_use(month, boards) -> list[str]:
    n: dict[str, float] = {}
    for (_, _, _, family), row in month.items():
        n[family] = n.get(family, 0) + row.get("calls", 0)
    return sorted(boards, key=lambda f: (-n.get(f, 0), f))


# -- how models are chosen --------------------------------------------------------------
def _how(detail, month) -> dict:
    chosen = trying = pinned = fixed = 0
    for (_, kind), row in detail.items():
        if kind == "sel":
            for name, n in row.items():
                if name in TRYING:
                    trying += n
                elif name in ("pinned", ONLY_CHOICE):
                    pinned += n
                elif name == "ordered":
                    fixed += n
                else:
                    chosen += n
    by: dict[tuple, float] = {}
    calls: dict[str, float] = {}
    for (app, _, model, _), row in month.items():
        calls[app] = calls.get(app, 0) + row.get("calls", 0)
        for name in ("pinned", ONLY_CHOICE):
            if row.get("sel:" + name):
                by[app, model, name] = by.get((app, model, name), 0) + row["sel:" + name]
    forced_by = [{"app": a, "model": m, "how": how, "calls": int(n), "share": n / calls[a]}
                 for (a, m, how), n in sorted(by.items(), key=lambda kv: -kv[1])]
    return {"chosen": int(chosen), "trying": int(trying), "forced": int(pinned + fixed), "fixed_order": int(fixed),
            "forced_by": forced_by}


def _month_cost_per_right(month, min_samples) -> float | None:
    cost = right = graded = 0.0
    for row in month.values():
        done = answered(row)
        if row.get("graded") and done > 0 and not row.get("unpriced"):
            cost += row.get("cost", 0)
            right += done * row.get("correct", 0) / row["graded"]
            graded += row["graded"]
    return cost / right if right and graded >= min_samples else None


def _decision(gateway, decisions, boards) -> dict | None:
    """The newest routed call, with why each model was or wasn't used. Evidence is as it stands now."""
    if not decisions:
        return None
    app, d = max(decisions.items(), key=lambda kv: kv[1]["at"])
    rows = {r["model"]: r for r in boards.get(d["family"], [])}
    listed = []

    def line(model, why):
        r = rows.get(model, {})
        listed.append({"model": model, "why": why, "accuracy_lower_bound": r.get("accuracy_lower_bound"),
                       "accuracy_upper_bound": r.get("accuracy_upper_bound"),
                       "graded": r.get("graded", 0), "self_tests": r.get("self_tests", 0), "cost_per_correct_usd": r.get("cost_per_correct_usd"),
                       "latency_p95_ms": r.get("latency_p95_ms")})
    picked = d.get("picked")
    if picked:
        line(picked, "picked:" + d.get("selection", ""))
    for model, selection in d.get("candidates", []):
        if model != picked:
            line(model, selection)
    for model, reason in d.get("skipped", []):
        if model != picked and model not in {x["model"] for x in listed}:
            line(model, "skipped:" + reason)
    for m in gateway.catalog.models:
        if TIER_RANK[m.tier] < TIER_RANK.get(d["tier"], 0) and m.id not in {x["model"] for x in listed}:
            line(m.id, "weaker_tier:" + m.tier)
    return {"app": app, "family": d["family"], "tier": d["tier"], "asked": bool(d.get("asked")), "at": d["at"],
            "models": listed}


# -- savings --------------------------------------------------------------------------
def _findings(gateway, month, boards) -> tuple[list[dict], list[dict]]:
    """Where the same work would cost less on a model not proven worse. That isn't proof the two are equal.

    "Not proven worse" means the cheaper model passes the same bar routing uses (lower bound, graded answers,
    reliability, speed, fresh evidence) and its likely range reaches the current model's. The saving is this app's
    own calls and tokens this month, at the cheaper model's price.
    """
    configs = {p.name: p for p in gateway.config.providers}
    found, rejected = [], []
    for (app, provider, model, family), u in month.items():
        done = answered(u)
        if model == NONE or done < MIN_FINDING_CALLS or not u.get("cost") or u.get("unpriced"):
            continue
        rows = {r["model"]: r for r in boards.get(family, [])}
        place = {m: i for i, m in enumerate(rows)}
        x = rows.get(model)
        asked = max(((v, k[5:]) for k, v in u.items() if k.startswith("tier:")), default=(0, "standard"))[1]
        pinned = u.get("sel:pinned", 0) > u.get("calls", 0) / 2
        limited = u.get("sel:" + ONLY_CHOICE, 0) > u.get("calls", 0) / 2       # the app wants this company
        base = {"app": app, "family": family, "model": model, "calls": int(done), "spend": u["cost"],
                "asked_tier": asked, "pinned": pinned}
        cheaper = []
        for r in rows.values():
            if not _may_use(gateway, app, r, provider) or limited and r["provider"] != provider:
                continue      # a saving there isn't promised: only some of an app's calls may go to it
            per_call = gateway._cost(r["model"], Usage(input_tokens=int(u.get("in", 0) / done),
                                                       output_tokens=int(u.get("out", 0) / done)))
            if r["model"] != model and per_call is not None and per_call * done < u["cost"] * (1 - MIN_FINDING_SHARE):
                cheaper.append((per_call * done, r))
        if not cheaper:
            continue
        if x is None or x["state"] != "proven":
            rejected.append({**base, "reason": "current_unproven", "graded": x["graded"] if x else 0,
                             "restricted": family in HIGH_STAKES})
            continue
        good, blocked = [], []
        for cost, r in cheaper:
            cfg = configs.get(r["provider"])
            overlap = r["graded"] and _upper(r["correct"], r["graded"]) >= x["accuracy_lower_bound"]
            why = (("learning" if r["state"] == "learning" else "below_bar" if r["state"] == "poor" else None)
                   or (None if overlap else "lower_quality")
                   or (None if cfg and r["provider"] in gateway.selector.available else "no_key")
                   or ("personal_data" if u.get("personal") and not cfg.personal_data_approved else None)
                   or (("routing_already_prefers" if place[r["model"]] < place[model] else "worse_value")
                       if not pinned and (r["tier"] == asked or family in COMPARED)
                       and gateway.config.selection == "routed" else None))
            (blocked if why else good).append((cost / r["accuracy"] if r["accuracy"] else cost, cost, r, why))
        if good:
            _, cost, y, _ = min(good, key=lambda g: g[0])
            found.append({**base, "suggested": y["model"], "suggested_tier": y["tier"], "saving": u["cost"] - cost,
                          "real": not x["self_tests"] and not y["self_tests"],     # false: it rests on the brain's own tests
                          "less": 1 - (cost / y["accuracy"]) / (u["cost"] / x["accuracy"]),
                          "rows": [_evidence(x, "used now", u["cost"]), _evidence(y, "suggested", cost)]})
        else:
            order = ("personal_data", "routing_already_prefers", "worse_value", "learning", "no_key", "lower_quality", "below_bar")
            _, _, y, why = min(blocked, key=lambda b: (order.index(b[3]), b[0]))
            rejected.append({**base, "reason": why, "other": y["model"], "other_provider": y["provider"],
                             "graded": y["graded"], "stale": y["stale"], "restricted": y["restricted"]})
    found.sort(key=lambda f: -f["saving"])
    done = {(f["app"], f["family"]) for f in found}
    rejected = [r for r in sorted(rejected, key=lambda r: -r["spend"]) if (r["app"], r["family"]) not in done]
    return found, rejected[:6]


def _may_use(gateway, app: str, row: dict, provider: str) -> bool:
    """Whether the Layer could send this app's calls to that model by itself, whatever the call. A proven OpenRouter model may also
    win some of a private app's calls (selector._earned), which isn't counted here."""
    cfg = next((p for p in gateway.config.providers if p.name == row["provider"]), None)
    if cfg is None or row["provider"] == provider:
        return True
    ask = CompletionRequest(messages=(Message(role="user", content="-"),), data_class="non_personal",
                            model_pool=gateway.config.pool(app, None))
    return cfg.refuses(ask, row["model"]) is None


def _evidence(r: dict, role: str, cost: float) -> dict:
    return {"model": r["model"], "role": role, "self_tests": r["self_tests"],
            "accuracy_upper_bound": r["accuracy_upper_bound"], "accuracy_lower_bound": r["accuracy_lower_bound"], "graded": r["graded"],
            "cost_per_correct_usd": r["cost_per_correct_usd"], "latency_p95_ms": r["latency_p95_ms"], "cost": cost}


def _plan(o: dict) -> dict:
    scale = o["month"]["to_full_month"]
    now = o["totals"]["spend_month"] * scale
    moves: dict[tuple, dict] = {}
    for f in o["findings"]:   # one change can cover several models used today
        s = moves.setdefault((f["app"], f["family"], f["suggested"], f["asked_tier"], f["pinned"]), {
            "kind": "move", **{k: f[k] for k in ("app", "family", "suggested", "suggested_tier", "asked_tier", "pinned")},
            "real": True, "saving": 0.0, "cost_now": 0.0, "cost_after": 0.0, "model": f["model"],
            "p95_now": f["rows"][0]["latency_p95_ms"], "p95_after": f["rows"][1]["latency_p95_ms"]})
        s["saving"] += f["saving"] * scale
        s["real"] = s["real"] and f["real"]
        s["cost_now"] += f["rows"][0]["cost"]
        s["cost_after"] += f["rows"][1]["cost"]
    steps = sorted(moves.values(), key=lambda s: -s["saving"])
    moved = {f["app"] for f in o["findings"] if f["pinned"]}
    seen = set()
    for f in o["how"]["forced_by"]:
        if f["how"] == "pinned" and f["share"] >= FORCED_SHARE and f["calls"] >= MIN_FINDING_CALLS and f["app"] not in moved | seen:
            seen.add(f["app"])
            steps.append({"kind": "stop_forcing", "app": f["app"], "model": f["model"], "share": f["share"],
                          "calls": f["calls"], "saving": None})
    steps += [{"kind": "drop_tools", "app": p["id"], "unused": len(p["tools"]["unused"]), "different": p["tools"]["different"],
               "calls": p["tools"]["calls"], "tokens": p["tools"]["unused_tokens_per_call"], "saving": None}
              for p in o["platforms"] if p["tools"] and p["tools"]["unused"]]
    steps += [{"kind": "set_budget", "app": p["id"], "saving": None}
              for p in o["platforms"] if p["spend_month"] > 0 and not p["budget"]]
    save = sum(s["saving"] or 0 for s in steps)
    return {"month_now": now, "month_after": now - save, "saving": save, "steps": steps,
            "saving_real": sum(s["saving"] for s in steps if s.get("real"))}


# -- budgets and what needs a look -----------------------------------------------------------
def _alerts(platforms, providers, days, in_month, gateway) -> list[dict]:
    """The day each budget passed 80% and 100%, from the daily totals."""
    out = []
    for kind, rows, cap in (("app", platforms, "budget"), ("provider", providers, "limit")):
        for r in rows:
            if not r[cap]:
                continue
            total = 0.0
            passed = {BUDGET_WARNING: False, 1.0: False}
            for date, spend in zip(in_month, r["spend_days"]):
                total += spend
                for level in passed:
                    if not passed[level] and total >= r[cap] * level:
                        passed[level] = True
                        out.append({"date": date, "kind": kind, "id": r["id"], "level": level, "cap": r[cap]})
    return sorted(out, key=lambda a: (a["date"], a["level"]), reverse=True)


def _attention(o: dict) -> list[dict]:
    items = []
    if not o["storage"]["ok"]:
        items.append({"kind": "storage_down"})
    for p in o["providers"]:
        if p["state"] == "failing":
            known = p["why"] in ("quota", "auth")
            items.append({"kind": "provider_" + (p["why"] if known else "down"), "provider": p["id"], "why": p["why"]})
        if p["limit"] and p["spend_month"] >= p["limit"]:
            items.append({"kind": "provider_limit", "provider": p["id"], "cap": p["limit"]})
    for p in o["platforms"]:
        if "over_budget" in p["trouble"]:
            items.append({"kind": "over_budget", "app": p["id"], "spend": p["spend_month"], "cap": p["budget"]})
        if p["daily_alert"] and p["spend_today"] >= p["daily_alert"]:
            items.append({"kind": "daily_spend", "app": p["id"], "spend": p["spend_today"], "cap": p["daily_alert"]})
        if "errors" in p["trouble"]:
            items.append({"kind": "errors", "app": p["id"], "share": p["error_share_today"],
                          "mostly": next(iter(p["errors_today"]), None)})
    items += [{"kind": "skipped_key", **e} for e in o["keys"]["skipped"]]
    if o["storage"]["kind"] == "memory":
        items.append({"kind": "storage_memory"})
    return items
