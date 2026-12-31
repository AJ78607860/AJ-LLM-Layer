"""A gateway full of made-up figures, for tests and for looking at the dashboard without real data.

    python -m tests.gateway.dashboard_demo          # then open http://127.0.0.1:8099/dashboard
    python -m tests.gateway.dashboard_demo --calm   # nothing needs a look

The admin key it prints is made up too. It never calls a provider and never touches Redis.
"""
from __future__ import annotations

import calendar
import json
import os
import random
import sys

from aj_llm_layer.gateway import Gateway, load_config
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway.health import Add, Put
from aj_llm_layer.gateway.usage import DAY, KEEP_TOTALS, Billed, Call, day_of, grade_increments, increments

from .news_demo import fill as fill_news

NOW = calendar.timegm((2026, 12, 17, 16, 40, 0))
ADMIN = "made-up-admin-key-for-the-demo-only-0000"
APPS = ("aj_assistant", "calibre", "quadrahelm", "caliber_qa", "ledgers_lab", "sandbox")
KEYS = ",".join(f"{app}:{'made-up-key-' + app:-<40}" for app in APPS)
H, S, O = "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"
T, L, A = "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra"
TIER = {H: "fast", T: "fast", S: "standard", L: "standard", O: "smart", A: "smart"}

# app -> (growth a day, typical ms, share answered by a fallback, share graded right,
#         [(model, family, calls today, tokens in, tokens out, tier asked for, selection)], failures today)
WORK = {
    "aj_assistant": (.004, 1100, .012, .93, [(L, "conversation", 700, 1800, 260, "standard", "proven"),
                                             (L, "research", 300, 1900, 300, "standard", "proven"),
                                             (L, "writing", 180, 1700, 240, "standard", "explore"),
                                             (T, "conversation", 1400, 900, 160, "fast", "proven"),
                                             (T, "writing", 360, 900, 160, "fast", "proven")], {"timeout": 9, "unavailable": 5}),
    "calibre": (.006, 1600, .018, .95, [(S, "extraction", 720, 3200, 420, "standard", "proven"),
                                        (S, "writing", 200, 3000, 420, "standard", "proven"),
                                        (H, "extraction", 700, 2400, 300, "fast", "proven"),
                                        (H, "conversation", 480, 2200, 280, "fast", "proven"),
                                        (L, "extraction", 210, 3200, 420, "standard", "explore"),
                                        (O, "extraction", 90, 5200, 900, "smart", "proven"),
                                        (O, "writing", 50, 5200, 900, "smart", "proven")], {"timeout": 11, "rate_limit": 6}),
    "quadrahelm": (.013, 3900, .021, .94, [(O, "coding", 260, 6800, 1200, "smart", "proven"),
                                          (S, "coding", 240, 4200, 700, "standard", "proven"),
                                          (S, "research", 300, 4200, 700, "standard", "proven"),
                                          (H, "writing", 300, 3000, 400, "fast", "proven")], {"timeout": 7, "refused": 2}),
    "caliber_qa": (-.004, 1400, .094, .91, [(S, "coding", 180, 2600, 320, "standard", "proven"),
                                            (H, "extraction", 640, 2100, 260, "fast", "proven")],
                   {"rate_limit": 38, "timeout": 9, "unavailable": 4}),
    "ledgers_lab": (.002, 1900, .007, None, [(S, "writing", 310, 1500, 480, "standard", "pinned"),
                                             (H, "research", 260, 1300, 210, "fast", "untested")], {"timeout": 3}),
}
TOOLS = {"quadrahelm": (22, 9, 400), "aj_assistant": (12, 12, 400)}   # app -> (tools sent, of those used, calls)
# family -> model -> (graded, right, slowest-5% ms, failures in 1,000)
EVIDENCE = {
    "extraction": {H: (412, 384, 1900, 6), S: (388, 371, 4200, 5), L: (96, 90, 4600, 11), O: (12, 12, 7800, 0), T: (44, 34, 2100, 14)},
    "conversation": {T: (520, 478, 1600, 7), H: (210, 196, 1300, 5), L: (340, 322, 3300, 9), S: (88, 83, 3100, 4), O: (9, 9, 6200, 0)},
    "coding": {S: (236, 221, 8400, 8), O: (264, 251, 12100, 7), L: (64, 57, 9700, 12), A: (14, 13, 14600, 0), H: (71, 49, 3200, 9)},
    "writing": {H: (142, 131, 2200, 4), S: (128, 122, 5100, 5), L: (61, 57, 5400, 10), T: (22, 20, 2600, 0), O: (8, 8, 8100, 0)},
    "research": {S: (118, 110, 9200, 11), O: (74, 71, 13400, 9), L: (46, 41, 10300, 18), A: (11, 10, 16200, 0), H: (18, 13, 3600, 6)},
}
SIZE = {"extraction": (2600, 320), "conversation": (1300, 210), "coding": (5600, 950), "writing": (1500, 480), "research": (4200, 800)}


def demo_gateway(*, calm: bool = False, now: float = NOW, extra: dict | None = None) -> Gateway:
    env = {"OPENAI_API_KEY": "made-up", "ANTHROPIC_API_KEY": "made-up", "AJ_LLM_SPEND_LIMITS": '{"anthropic": 900, "openai": 400}',
           "AJ_LLM_APP_BUDGETS": json.dumps({"aj_assistant": 320, "calibre": 420, "caliber_qa": 60,
                                             "quadrahelm": 420 if calm else 180})}
    gateway = Gateway(load_config({**env, **(extra or {})}), wall_clock=lambda: now, retry_delay=0)
    store, rng = gateway.health.store, random.Random(7)

    def provider(model):
        return gateway.catalog.get(model).provider

    def scaled(adds, n):
        store.apply([Add(a.key, {k: v * n for k, v in a.amounts.items()}, a.ttl) for a in adds])

    month = day_of(now)[:7]
    spent = {"anthropic": 0.0, "openai": 0.0}
    for back in range(200):
        at = now - back * DAY
        weekend = .52 if calendar.weekday(*map(int, day_of(at).split("-"))) > 4 else 1.0
        for app, (growth, typical, fallback, right, work, failures) in WORK.items():
            size = max(.05, 1 - growth * back) * weekend * rng.uniform(.95, 1.05) if back else 1.0
            failed = failures if not (calm and app == "caliber_qa") else {"rate_limit": 4}
            bad = sum(failed.values()) / sum(w[2] for w in work)
            for model, family, calls, tin, tout, tier, selection in work:
                n = max(1, round(calls * size))
                base = dict(own_ms=1.4 if app == "quadrahelm" else .7, app=app, family=family, tier=tier, personal=app == "aj_assistant", selection=selection,
                            first_pick=model, provider=provider(model), model=model)
                cost = gateway.catalog.get(model).cost(tin, tout)
                paid = (Billed(provider(model), model, tin, tout, cost),)
                lost, second = round(n * bad), round(n * fallback * (.1 if calm else 1))
                for part in range(20):   # a spread of speeds: most near typical, a slow tail
                    ms = round(typical * (.6 + .05 * part) if part < 18 else typical * (2.4 + .7 * (part - 18)))
                    # the calls come through the day so far
                    hour = at - (now % DAY) * (part * 7 % 20 / 20) if not back else at + (DAY - 1 - now % DAY) * (part / 19) if back == 1 else at
                    scaled(increments(Call(**base, ok=True, fallback=False, error="", latency_ms=ms, billed=paid), hour),
                           (n - lost - second) / 20)
                if second:
                    scaled(increments(Call(**base, ok=True, fallback=True, error="", latency_ms=typical * 2, billed=paid), at), second)
                for kind, k in failed.items():
                    if lost:
                        scaled(increments(Call(**base, ok=False, fallback=False, error=kind, latency_ms=typical), at),
                               lost * k / sum(failed.values()))
                if right:
                    good = round(n * .02 * right, 2)
                    for ok, k in ((True, good), (False, round(n * .02 - good, 2))):
                        scaled(grade_increments(app, provider(model), model, family, ok, at), k)
                if day_of(at).startswith(month):
                    spent[provider(model)] += cost * (n - lost)
            if back == 0:
                store.apply([], [Put("use:last", app, str(int(now - 60 * {"caliber_qa": 9, "ledgers_lab": 48}.get(app, 1))), KEEP_TOTALS)])
    for name, usd in spent.items():
        store.add_spend(name, month, usd)
    for family, models in EVIDENCE.items():
        tin, tout = SIZE[family]
        for model, (graded, correct, slow, failures) in models.items():
            for field, value in (("calls", 1000), ("failures", failures), ("graded", graded), ("correct", correct),
                                 ("cost", 1000 * gateway.catalog.get(model).cost(tin, tout))):
                store.hincr(f"ev:{family}:{model}", field, value)
            store.push_capped(f"lat:{family}:{model}", slow, 500)
            store.put(f"lastgrade:{family}:{model}", str(int(now - 3600)), DAY)
    learned = [(5, {"kind": "best", "model": S, "over": O, "family": "coding"}), (13, {"kind": "poor", "model": T, "family": "extraction"}),
               (20, {"kind": "proven", "model": H, "family": "writing", "best": True})]
    store.apply([Add(f"use:auth:{day_of(now)}", {"calibre": 2.0, **({} if calm else {"caliber_qa": 5.0}), "?": 14.0}, DAY)], [
        Put("use:since", "at", str(int(now - 199 * DAY)), KEEP_TOTALS), Put("use:lastfail", "?", str(int(now - 26880)), DAY),
        Put("use:decision", "calibre", json.dumps({
            "at": int(now), "family": "extraction", "tier": "standard", "asked": True, "picked": S, "selection": "proven",
            "candidates": [[S, "proven"], [L, "proven"], [O, "stronger_tier"], [A, "stronger_tier"]], "skipped": []}), KEEP_TOTALS),
        *(Put("use:learned", f"{n}", json.dumps({**e, "at": int(now - n * DAY)}), KEEP_TOTALS) for n, e in learned)])
    for app, (tools, used, calls) in TOOLS.items():
        for _ in range(calls):
            gateway.usage.tools(app, [(f"{app}_tool_{i}", "x" * 640) for i in range(tools)],
                                [f"{app}_tool_{rng.randrange(used)}"])
    for n in range(46):
        gateway.usage.brain_spent("practice" if n % 5 else "checks", .004)
    for name in ("openai", "anthropic"):
        gateway.usage.checked(name, "a-model", "", 640)
    gateway.usage.note_prices([])
    fill_news(gateway)
    fill_balances(gateway, now)
    store.describe = lambda: {"kind": "redis", "ok": True}   # as it looks once a Redis is set
    return gateway


def fill_balances(gateway, now: float) -> None:
    def put(key, **figure):
        return Put("balances:now", key, json.dumps({"at": int(now - 120), "error": "", "currency": "USD", **figure}), DAY)
    gateway.usage.store.apply([], [
        put("openrouter:balance", amount=212.4), put("openrouter:limit", amount=500.0, left=38.25, every="month", of="key"),
        put("openrouter:spend", amount=461.75, of="key"), put("openai:limit", amount=400.0, every="month", of="key"),
        put("openai:spend", amount=301.18, of="account"), put("deepseek:balance", amount=18.02, also=[{"amount": 40.0, "currency": "CNY"}]),
        put("moonshot:balance", amount=-1.5, error="failed")])


def demo_env(*, calm: bool = False) -> dict[str, str]:
    return {"AJ_LLM_GATEWAY_ENABLED": "true", "AJ_LLM_ADMIN_KEY": ADMIN,
            "AJ_LLM_OFF_PROVIDERS": "none", "AJ_LLM_GATEWAY_KEYS": KEYS + ("" if calm else ",treasury_bot:too-short")}


if __name__ == "__main__":
    import uvicorn

    from aj_llm_layer.api import app
    quiet = "--calm" in sys.argv
    os.environ.update(demo_env(calm=quiet))
    gateway_http.set_gateway(demo_gateway(calm=quiet))
    port = int(os.environ.get("PORT", "8099"))
    print(f"Made-up figures at http://127.0.0.1:{port}/dashboard   admin key: {ADMIN}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
