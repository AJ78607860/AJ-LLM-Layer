"""The brain's own work, done behind the scenes so that no call ever waits for it.

One background thread wakes every few minutes and does whatever is due:

* **Prices**, once a day: read today's prices and models (prices.py), and put good new models on the shelf
  (newcomers.py).
* **Checks**, once an hour: a one-word question to every connected company, so an outage, an empty balance or a refused
  key is known before a platform runs into it, and a topped-up company is back in use within the hour.
* **Practice**, a few questions at a time: ask the models the brain knows least about something it can mark itself
  (practice.py), and feed the result to the same ranking real grades feed. That closes the loop: ask, mark, rank,
  route, and ask again where it is still unsure.
* **Balances**, every few minutes: what each company says we have left, our key's limit and the spend (balances.py). Free.
* **News**, once an hour and last of all: read the AI companies' news and the public rankings (news.py). It is free.
* **Alerts**, if `AJ_LLM_ALERT_URL` is set: budgets, limits, empty balances, refused keys, outages.

It can only move models up and down inside the rules: it never touches privacy, data approvals, spend limits or the
quality bar, and high-stakes work is left out. Checks and practice cost money, so both stop for the day at
`AJ_LLM_BRAIN_USD_PER_DAY` (default 0.50; 0 switches them off). Several replicas share the work through the store.
"""
from __future__ import annotations

import logging
import os
import random
import secrets
import threading
from typing import Callable

import httpx

from . import balances, newcomers, news, practice, prices
from .appkeys import parse_app_keys
from .brain_settings import BrainSettings
from .catalog import disabled_models
from .errors import ErrorKind, ProviderError
from .evidence import ENOUGH_REAL
from .health import Put
from .insight import overview
from .types import CompletionRequest, Message
from .usage import DAY, day_of

log = logging.getLogger("aj.llm_layer.gateway.brain")
HOUR = 3600
FIRST, EVERY = 30.0, 300.0       # seconds: before the first round, and between rounds
QUESTIONS = 5                    # at most this many practice questions a round
TESTS = 30                       # questions before a model is known well enough in one kind of task
AGAIN = 3 * DAY                  # then one more this often, so a model that gets worse is noticed
CHECK = CompletionRequest(messages=(Message(role="user", content="Reply with one word: ready"),), tier="fast",
                          task_family="conversation", data_class="non_personal", max_tokens=64, timeout_seconds=20)


class Brain:
    def __init__(self, gateway, settings: BrainSettings | None = None, *, client: httpx.Client | None = None,
                 rng: random.Random | None = None):
        self.gw = gateway
        self.settings = settings or BrainSettings.from_env()
        self.client = client or httpx.Client()
        self.rng = rng or random.Random()
        self._priced = ""                                        # the day this process last read prices
        self._leave: dict[tuple[str, str], float] = {}           # (family, model) not to ask again before then

    # -- the loop ------------------------------------------------------------------
    def run(self, stop: threading.Event) -> None:
        self._try(self.warm)
        wait = FIRST
        while not stop.wait(wait):
            wait = EVERY
            self.round()

    def round(self) -> None:
        for job in (self.gw.usage.flush_tools, self.prices, self.checks, self.practice, self.balances, self.alerts, self.news):
            self._try(job)

    @staticmethod
    def _try(job: Callable[[], None]) -> None:
        try:
            job()
        except Exception as exc:  # noqa: BLE001 - one job's bug must not stop the others
            log.warning("brain_job_failed job=%s error=%s", job.__name__, type(exc).__name__)

    def _claim(self, job: str, bucket: object, ttl: int) -> bool:
        """True once, for one replica only."""
        key, mine = f"brain:claim:{job}:{bucket}", secrets.token_hex(8)
        self.gw.usage.store.apply([], [Put(key, "by", mine, ttl, keep_first=True)])
        return self.gw.usage.store.read_many([key])[0].get("by") == mine

    def warm(self) -> None:
        """Read the evidence once, so the first call after a restart doesn't wait for it."""
        for family in self.gw.ledger.families():
            for tier in practice.LEVEL:
                self.gw.selector.shortlist(CHECK.model_copy(update={"task_family": family, "tier": tier,
                                                                    "model_pool": "all"}))

    # -- money ---------------------------------------------------------------------
    def left(self) -> float:
        return self.settings.usd_per_day - self.gw.usage.brain_day()["cost"]

    def _ask(self, m, request: CompletionRequest, kind: str):
        """One paid question. Its cost counts towards the company's limit and the brain's own."""
        gw, t0 = self.gw, self.gw._clock()
        try:
            raw = gw._providers[m.provider].complete(request, m.id)
        except ProviderError as exc:
            gw.health.record_failure(m.provider, exc.kind)
            gw.health.note(m.provider, m.id, exc.kind)
            gw.usage.brain_spent(kind, 0.0)
            raise
        cost = gw._cost(m.id, raw.usage, m.provider) if raw.cost_usd is None else raw.cost_usd
        gw.health.record_success(m.provider, cost)
        log.warning("company_answered provider=%s model=%s for=%s", m.provider, m.id, kind)
        gw.health.note(m.provider, m.id, None)
        gw.usage.brain_spent(kind, cost or 0.0)
        return raw, cost, int((gw._clock() - t0) * 1000)

    # -- once a day ------------------------------------------------------------------
    def prices(self) -> None:
        """Every replica reads its own: the catalogue is in memory, and the read is free."""
        today = day_of(self.gw.wall())
        if self._priced != today:
            self._priced = today
            changes = prices.refresh(self.gw, self.client, today)
            if not os.getenv("AJ_LLM_CATALOG_PATH"):         # an owner's own catalogue is left as they wrote it
                newcomers.refresh(self.gw, disabled_models(dict(os.environ)))
            self.gw.usage.note_prices(changes)

    # -- once an hour ------------------------------------------------------------------
    def checks(self) -> None:
        hour = int(self.gw.wall() // HOUR)
        if not self.settings.usd_per_day or not self._claim("checks", hour, 2 * HOUR):
            return
        for name in sorted(self.gw.selector.available):
            models = [m for m in self.gw.catalog.models if m.provider == name]
            if not models or self.gw.health.blocked(name) == "spend_limit_reached":
                continue
            awake = [m for m in models if not self.gw.health.resting(name, m.id)] or models
            m = min(awake, key=lambda m: (m.cost(20, CHECK.max_tokens), m.id))
            if m.cost(20, CHECK.max_tokens) > self.left():
                return
            try:
                _, _, ms = self._ask(m, CHECK, "checks")
                self.gw.usage.checked(name, m.id, "", ms)
            except ProviderError as exc:
                log.warning("company_check_failed provider=%s model=%s error=%s", name, m.id, exc.kind.value)
                self.gw.usage.checked(name, m.id, exc.kind.value, None)

    # -- news --------------------------------------------------------------------------
    def news(self) -> None:
        now = self.gw.wall()
        if self._claim("news", int(now // HOUR), 2 * HOUR):
            news.refresh(self.gw, self.client, daily=self._claim("news-daily", day_of(now), 2 * DAY))

    # -- practice ------------------------------------------------------------------------
    def _next(self, left: float):
        """The model and kind of task the brain knows least about, cheapest first among equals."""
        gw, now = self.gw, self.gw.wall()
        used = {f for f in practice.MAKERS
                if any(gw.ledger.store.hgetall(f"ev:{f}:{m.id}").get("calls") for m in gw.catalog.models)}
        due = []
        for family in practice.MAKERS:
            for m in gw.catalog.models:
                most = min(practice.MAX_TOKENS, m.output_limit)
                worst = m.cost(1500, most)
                if (m.provider not in gw.selector.available or worst > left or self._leave.get((family, m.id), 0) > now
                        or gw.health.blocked(m.provider) or gw.health.resting(m.provider, m.id)):
                    continue
                h = gw.ledger.store.hgetall(f"ev:{family}:{m.id}")
                tests = int(h.get("practice", 0))
                if h.get("graded", 0) >= ENOUGH_REAL:
                    continue                                     # real grades say it better
                if tests >= TESTS:
                    if now - float(gw.ledger.store.fetch(f"lastgrade:{family}:{m.id}") or 0) < AGAIN:
                        continue
                    tests = TESTS
                due.append((family not in used, tests, worst, m.id, family, m, most))
        if not due:
            return None
        *_, family, m, most = min(due, key=lambda d: d[:4])
        return family, m, most

    def practice(self) -> None:
        if not self.settings.usd_per_day or not self._claim("practice", int(self.gw.wall() // EVERY), HOUR):
            return
        learned = set()
        for _ in range(QUESTIONS):
            pick = self._next(self.left())
            if pick is None:
                break
            family, m, most = pick
            q = practice.question(family, m.tier, self.rng)
            request = CompletionRequest(messages=(Message(role="user", content=q.prompt),), tier=m.tier,
                                        task_family=family, data_class="non_personal", max_tokens=most,
                                        json_mode=q.json_mode, model_pool="all")
            try:
                raw, cost, ms = self._ask(m, request, "practice")
            except ProviderError as exc:
                wait = HOUR if exc.kind is ErrorKind.RATE_LIMIT else DAY
                self._leave[family, m.id] = self.gw.wall() + wait  # says nothing about how good its answers are
                continue
            self.gw.ledger.practised(family, m.id, q.right(raw.text), latency_ms=ms, cost_usd=cost)
            learned.add(family)
        for family in learned:
            self.gw.learn(family)

    def balances(self) -> None:
        if self._claim("balances", int(self.gw.wall() // EVERY), HOUR):
            balances.refresh(self.gw, self.client)

    # -- alerts ----------------------------------------------------------------------------
    def alerts(self) -> None:
        if not self.settings.alert_url:
            return
        today = day_of(self.gw.wall())
        apps, skipped = parse_app_keys(os.getenv("AJ_LLM_GATEWAY_KEYS"))
        for key, text in messages(overview(self.gw, apps=list(apps), skipped=skipped), today):
            if self._claim("alert", key, 32 * DAY):
                self._send(text)

    def _send(self, text: str) -> None:
        for _ in range(2):
            try:
                if self.client.post(self.settings.alert_url, json={"text": "AJ-LLM: " + text}, timeout=10).is_success:
                    return
            except httpx.HTTPError:
                pass
        log.warning("alert_not_delivered")          # never the address: a webhook's address is its password


def messages(o: dict, today: str) -> list[tuple[str, str]]:
    """What is worth telling the owner, each with a key that keeps it from being sent twice. Names and sums only."""
    month, out = o["month"]["name"], []
    for a in o["alerts"]:
        what = "budget" if a["kind"] == "app" else "limit"
        stops = "" if a["kind"] == "app" or a["level"] < 1 else " Calls to it have stopped."
        out.append((f"{month}:{a['kind']}:{a['id']}:{a['level']}:{a['cap']}",
                    f"{a['id']} has used {a['level']:.0%} of its ${a['cap']:,.0f} {what} this month.{stops}"))
    say = {"storage_down": "the history store can't be reached. Calls still work, but figures may be missing.",
           "provider_quota": "{provider} is out of credit. Its models are skipped until it is topped up.",
           "provider_auth": "{provider} refused our key. Its models are skipped until the key is fixed.",
           "errors": "{app} has more errors than usual today ({share:.1%} of calls)."}
    for n in o["attention"]:
        if n["kind"] in say:
            out.append((f"{today}:{n['kind']}:{n.get('provider') or n.get('app') or ''}", say[n["kind"]].format(**n)))
    for p in o["providers"]:
        c = p.get("check")
        if c and c["error"] in (ErrorKind.TIMEOUT.value, ErrorKind.UNAVAILABLE.value):
            out.append((f"{today}:down:{p['id']}", f"{p['id']} didn't answer its hourly check ({c['error']}). "
                                                   "Other companies are answering instead."))
    return out


def start(get_gateway: Callable[[], object]) -> threading.Event:
    """Start the thread. Set the returned event to stop it."""
    stop = threading.Event()

    def work():
        try:
            brain = Brain(get_gateway())
        except Exception as exc:  # noqa: BLE001 - a bad setting is reported by the calls themselves
            log.warning("brain_not_started error=%s", type(exc).__name__)
            return
        brain.run(stop)
    threading.Thread(target=work, name="aj-llm-brain", daemon=True).start()
    return stop
