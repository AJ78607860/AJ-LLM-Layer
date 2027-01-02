"""The brain's own work, done behind the scenes so that no call ever waits for it.

One background thread wakes every few minutes and does whatever is due:

* **Prices**, once a day: read today's prices and models (prices.py), and put good new models on the shelf
  (newcomers.py).
* **Checks**, once an hour: a one-word question to every connected company, so an outage, an empty balance or a refused
  key is known before a platform runs into it, and a topped-up company is back in use within the hour.
* **Practice**, a few questions at a time: ask the models the brain knows least about something it can mark itself
  (practice.py) or another company's strong model can mark (judging.py), and feed the result to the same ranking real
  grades feed. That closes the loop: ask, mark, rank, route, and ask again where it is still unsure.
* **Reviews**, one at a time: give a real code review to other models its app may use, and have the strongest mark them all
  (reviews.py), so the best reviewer is found on real work.
* **Balances**, every few minutes: what each company says we have left, our key's limit and the spend (balances.py). Free.
* **News**, once an hour and last of all: read the AI companies' news and the public rankings (news.py). It is free.
* **Alerts**, if `AJ_LLM_ALERT_URL` is set: budgets, limits, credit running low (credit.py), empty balances, refused
  keys, outages.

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

from . import balances, credit, judging, newcomers, news, practice, prices, reviews, watch
from .appkeys import parse_app_keys
from .brain_settings import BrainSettings
from .catalog import disabled_models
from .errors import MODEL_FAULTS, RETRY_KINDS, ErrorKind, ProviderError
from .evidence import ENOUGH_REAL, tests_name
from .health import Put
from .insight import overview
from .router import _json_in as json_in
from .selector import estimated_input_tokens
from .types import CompletionRequest, Message
from .usage import DAY, KEEP_TOTALS, day_of

log = logging.getLogger("aj.llm_layer.gateway.brain")
HOUR = 3600
FIRST, EVERY = 30.0, 300.0       # seconds: before the first round, and between rounds
QUESTIONS = 5                    # at most this many practice questions a round
TESTS = 30                       # questions before a model is known well enough in one kind of task
JUDGED_FOR = 30 * DAY            # how long a judge's exam result lasts
AGAIN = 3 * DAY                  # then one more this often, so a model that gets worse is noticed
PASSING = RETRY_KINDS | {ErrorKind.RATE_LIMIT}      # failures that clear by themselves, so a judge is tried again soon
FOR_REVIEWS = .5                 # share of it self-tests leave to comparing reviews, while there are some to compare
RIVALS = 2                       # other models given the same review
FOR_CHECKS = .1                  # share of the day's allowance self-tests leave alone, so the hourly checks never stop
WANTED = {"accounting"}          # practised alongside what platforms already send: Caliber's work, so it is ready early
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
        self._price_again = 0.0                                  # after a failed read, when to try again
        self._unsent: set[str] = set()                           # alerts that couldn't be delivered yet
        self._compared: dict[str, float] = {}                    # changes compared in the last day, in memory only
        gateway.sampling = self.settings.usd_per_day > 0
        self._leave: dict[tuple[str, str], float] = {}           # (family, model) not to ask again before then

    # -- the loop ------------------------------------------------------------------
    def run(self, stop: threading.Event) -> None:
        self._try(self.warm)
        wait = FIRST
        while not stop.wait(wait):
            wait = EVERY
            self.round()

    def round(self) -> None:
        self.gw.brain_seen = self.gw.wall()
        for job in (self.gw.usage.flush_tools, self.prices, self.checks, self.reviews, self.practice, self.balances, self.alerts, self.news):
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

    def spare(self) -> float:
        """What self-tests may still spend today."""
        return self.left() - FOR_CHECKS * self.settings.usd_per_day

    def _for_reviews(self) -> float:
        """What self-tests leave for comparing reviews: nothing unless a real one came lately and is worth comparing."""
        if not self.gw.ledger.store.fetch("reviews:due"):
            return 0.0
        return max(0.0, FOR_REVIEWS * self.settings.usd_per_day - self.gw.usage.brain_day()["reviews_usd"])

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
        log.warning("company_answered provider=%s model=%s for=%s%s", m.provider, m.id, kind,
                    f" account={raw.account}" if raw.account else "")
        gw.health.note(m.provider, m.id, None)
        gw.usage.brain_spent(kind, cost or 0.0)
        return raw, cost, int((gw._clock() - t0) * 1000)

    # -- once a day ------------------------------------------------------------------
    def prices(self) -> None:
        """Every replica reads its own: the catalogue is in memory, and the read is free. A failed one is tried again in
        an hour."""
        now, market = self.gw.wall(), self.gw.market
        today = day_of(now)
        if self._priced != today and now >= self._price_again:
            changes = prices.refresh(self.gw, self.client, today)
            if not os.getenv("AJ_LLM_CATALOG_PATH"):         # an owner's own catalogue is left as they wrote it
                newcomers.refresh(self.gw, disabled_models(dict(os.environ)))
            if market.priced_on == today:
                self.gw.usage.note_prices(changes)
            seller = newcomers.SELLER
            if market.priced_on == today and (seller not in self.gw.selector.available or market.live(seller)):
                self._priced = today
            else:
                self._price_again = now + HOUR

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
        self._greet()

    def _greet(self) -> None:
        """The same one-word question to each model once a week. Self-tests take the cheapest models first, so without
        this a dearer one that can't be reached would go unnoticed for days. One that fails is asked again next day."""
        gw, question = self.gw, CHECK.model_copy(update={"model_pool": "all"})      # our own words: any host may see them
        for m in sorted(gw.catalog.models, key=lambda m: (m.cost(20, CHECK.max_tokens), m.id)):
            key, cost = f"greeted:{m.provider}:{m.id}", m.cost(20, CHECK.max_tokens)
            if m.provider not in gw.selector.available or gw.health.blocked(m.provider) or cost > self.spare() \
                    or gw.ledger.store.fetch(key):
                continue
            try:
                self._ask(m, question, "checks")
                gw.ledger.store.put(key, "ok", 7 * DAY)
            except ProviderError as exc:
                log.warning("model_check_failed provider=%s model=%s error=%s", m.provider, m.id, exc.kind.value)
                gw.ledger.store.put(key, exc.kind.value, DAY)

    # -- news --------------------------------------------------------------------------
    def news(self) -> None:
        now = self.gw.wall()
        if self._claim("news", int(now // HOUR), 2 * HOUR):
            news.refresh(self.gw, self.client, daily=self._claim("news-daily", day_of(now), 2 * DAY))

    # -- practice ------------------------------------------------------------------------
    def _next(self, left: float):
        """The model and kind of task the brain knows least about, cheapest first among equals."""
        gw, now = self.gw, self.gw.wall()
        families = (*practice.MAKERS, *judging.MAKERS)
        used = WANTED | {f for f in families
                         if any(gw.ledger.store.hgetall(f"ev:{f}:{m.id}").get("calls") for m in gw.catalog.models)}
        due = []
        for family in families:
            for m in gw.catalog.models:
                most = min(practice.MAX_TOKENS, m.output_limit)
                worst = m.cost(1500, most)
                if (m.provider not in gw.selector.available or worst > left or self._leave.get((family, m.id), 0) > now
                        or gw.health.blocked(m.provider) or gw.health.resting(m.provider, m.id)):
                    continue
                h = gw.ledger.store.hgetall(f"ev:{family}:{m.id}")
                tests = int(h.get("private_tests" if self._at_private_hosts(m) else tests_name(family), 0))
                if h.get("graded", 0) >= ENOUGH_REAL:
                    continue                                     # real grades say it better
                if tests >= TESTS:
                    if now - float(gw.ledger.store.fetch(f"lastgrade:{family}:{m.id}") or 0) < AGAIN:
                        continue
                    tests = TESTS
                first = family in WANTED and tests < TESTS and self._at_private_hosts(m)     # opens Caliber's work to it
                due.append((family not in used, not first, tests, worst, m.id, family, m, most))
        if not due:
            return None
        *_, family, m, most = min(due, key=lambda d: d[:5])
        return family, m, most

    def _at_private_hosts(self, m) -> bool:
        """Is this model tested at hosts that keep nothing, so that the result counts for private apps?"""
        cfg = next((p for p in self.gw.config.providers if p.name == m.provider), None)
        return bool(m.private_host and cfg and cfg.spec.get("routing_privacy"))

    def practice(self) -> None:
        if not self.settings.usd_per_day or not self._claim("practice", int(self.gw.wall() // EVERY), HOUR):
            return
        learned, asked, results = set(), 0, []
        while asked < QUESTIONS and (pick := self._next(self.spare() - self._for_reviews())) is not None:
            family, m, most = pick
            judge = None
            if family in judging.MAKERS:
                judge = self._judge(m)
                if judge is None:
                    self._leave[family, m.id] = self.gw.wall() + HOUR
                    continue
                q = judging.task(family, m.tier, self.rng)
            else:
                q = practice.question(family, m.tier, self.rng)
            asked += 1
            request = CompletionRequest(messages=(Message(role="user", content=q.prompt),), tier=m.tier,
                                        task_family=family, data_class="non_personal", max_tokens=most,
                                        json_mode=judge is None and q.json_mode,
                                        # Tested at the hosts a private call would get, where there are any.
                                        model_pool="private" if self._at_private_hosts(m) else "all")
            try:
                raw, cost, ms = self._ask(m, request, "practice")
            except ProviderError as exc:
                wait = HOUR if exc.kind is ErrorKind.RATE_LIMIT else DAY
                self._leave[family, m.id] = self.gw.wall() + wait  # says nothing about how good its answers are
                if exc.kind in MODEL_FAULTS:                       # but it does about how reliable it is
                    self.gw.ledger.practice_failed(family, m.id, timeout=exc.kind is ErrorKind.TIMEOUT)
                continue
            right, by = (q.right(raw.text), "") if judge is None else self._marked(judge, q, raw.text)
            if right is None:                       # the judge failed, not the model
                self._leave[family, m.id] = self.gw.wall() + HOUR
                continue
            self.gw.ledger.practised(family, m.id, right, latency_ms=ms, cost_usd=cost, private=self._at_private_hosts(m))
            learned.add(family)
            results.append(f"{family}/{m.id}:{'right' if right else 'wrong'}{by}")
        if results:
            log.warning("self_tests asked=%d results=%s", asked, ",".join(results))
        for family in learned:
            self.gw.learn(family)

    # -- reviews -------------------------------------------------------------------------
    def _tested(self, family: str, model: str) -> tuple[int, bool]:
        """(comparisons so far, whether another is due)"""
        h = self.gw.ledger.store.hgetall(f"ev:{family}:{model}")
        tests = int(h.get(tests_name(family), 0))
        last = float(self.gw.ledger.store.fetch(f"lastgrade:{family}:{model}") or 0)
        return tests, h.get("graded", 0) < ENOUGH_REAL and (tests < TESTS or self.gw.wall() - last >= AGAIN)

    def reviews(self) -> None:
        """Give the latest real review to other models its app may use, and mark them all. It is then forgotten."""
        gw, sample = self.gw, self.gw.sample
        gw.sample = None
        if sample is None or not self.settings.usd_per_day:
            return
        request, result = sample
        family, allowed = request.task_family, gw.selector.allowed(request)
        first = next((m for m in allowed if m.id == result.model and m.provider == result.provider), None)
        known = {m.id: self._tested(family, m.id) for m in allowed}
        size, change = estimated_input_tokens(request), reviews.about(request)
        now = gw.wall()
        self._compared = {c: at for c, at in self._compared.items() if now - at < DAY}
        if size > reviews.MOST_INPUT or change in self._compared:      # one change reviewed all night must not decide
            return
        rivals = sorted((m for m in allowed if m is not first), key=lambda m: (min(known[m.id][0], TESTS), m.cost(size, 2000), m.id))[:RIVALS]
        judges = [m for m in allowed if m.tier == "smart"]
        if first is None or not rivals or not judges or not any(known[m.id][1] for m in (first, *rivals)):
            return
        gw.ledger.store.put("reviews:due", "1", DAY)
        pupils = [first, *rivals]
        # The strongest, going by price, and if there is a choice one that isn't being marked.
        judge = max(judges, key=lambda m: (m not in pupils, m.cost(1000, 1000), m.id))
        need = sum(m.cost(size, request.max_tokens) for m in rivals) + judge.cost(size + 2000 * len(pupils), reviews.VERDICT_TOKENS)
        if need > self.spare() or not self._claim("reviews", int(gw.wall() // EVERY), HOUR):
            return
        # A review that isn't one (empty, or not the JSON asked for) is wrong without asking the judge.
        said = {first.id: (result.text, result.latency_ms, result.cost_usd)}
        for m in rivals:
            try:
                raw, cost, ms = self._ask(m, request, "reviews")
            except ProviderError as exc:
                log.warning("review_not_compared model=%s error=%s", m.id, exc.kind.value)
                continue
            said[m.id] = (json_in(raw.text) if request.json_mode else raw.text.strip(), ms, cost)
        usable = [i for i, (text, *_) in said.items() if text]
        if len(usable) < 2:
            return
        self.rng.shuffle(usable)
        who = dict(zip("ABCDEFGH", usable))
        try:
            raw, *_ = self._ask(judge, reviews.verdict_request(request, {a: said[i][0] for a, i in who.items()}), "reviews")
        except ProviderError as exc:
            log.warning("review_not_compared model=%s error=%s", judge.id, exc.kind.value)
            return
        right = reviews.marks(json_in(raw.text) or "", list(who))
        if right is None:
            log.warning("verdict_unreadable model=%s finish=%s out_tokens=%d", judge.id, raw.finish_reason, raw.usage.output_tokens)
            return
        marked = {i: right[a] for a, i in who.items()}
        self._compared[change] = now
        for i, (_, ms, cost) in said.items():
            gw.ledger.practised(family, i, marked.get(i, 0.0), latency_ms=ms, cost_usd=cost)
        log.warning("reviews_compared family=%s by=%s results=%s", family, judge.id,
                    ",".join(f"{i}:{marked.get(i, 0.0):.2f}" for i in said))
        gw.learn(family)

    # -- judging -------------------------------------------------------------------------
    def _judge(self, pupil):
        """The cheapest strong model from another maker that has passed its exam, or None. Examines those that haven't."""
        gw, mine = self.gw, judging.maker(pupil.provider, pupil.id)
        able = [m for m in gw.catalog.models if m.tier == "smart" and m.provider in gw.selector.available
                and judging.maker(m.provider, m.id) != mine and self._leave.get(("judging", m.id), 0) <= gw.wall()
                and not gw.health.blocked(m.provider) and not gw.health.resting(m.provider, m.id)]
        for m in sorted(able, key=lambda m: (m.cost(800, 400), m.id)):
            if self._examined(m):
                # Room for the pupil's question and for marking it, or neither is asked.
                need = m.cost(1500, judging.VERDICT_TOKENS) + pupil.cost(1500, min(practice.MAX_TOKENS, pupil.output_limit))
                return m if need <= self.spare() else None
        return None

    def _examined(self, m) -> bool:
        """Whether this judge has marked enough known answers rightly. An exam the day's budget cuts short goes on later."""
        store, key = self.gw.ledger.store, f"judge:5:{m.id}"     # 5: the way judges are asked and marked, so a change means a new exam
        marked, mistakes = map(int, (store.fetch(key) or "0:0").split(":"))
        while marked < len(judging.EXAM) and mistakes <= judging.PASS:
            t, answer, good = judging.EXAM[marked]
            if m.cost(800, judging.VERDICT_TOKENS) > self.spare():
                return False
            said = self._verdict(m, t, answer)
            if said is None and ("judging", m.id) in self._leave and self._leave["judging", m.id] > self.gw.wall():
                return False                        # it couldn't be reached: not a mistake
            # One that gives no verdict on a short, plain answer won't give one on real work: that fails it outright.
            marked, mistakes = marked + 1, judging.PASS + 1 if said is None else mistakes + ((not said) is not good)
            store.put(key, f"{marked}:{mistakes}", JUDGED_FOR)
            if marked == len(judging.EXAM) or mistakes > judging.PASS:
                log.warning("judge_examined model=%s passed=%s mistakes=%d", m.id, mistakes <= judging.PASS, mistakes)
        return mistakes <= judging.PASS

    def _verdict(self, judge, t, answer: str) -> list[int] | None:
        """The requirements the judge says aren't met, or None if it couldn't say."""
        try:
            raw, _, _ = self._ask(judge, judging.verdict_request(t, answer), "judging")
        except ProviderError as exc:
            self._leave["judging", judge.id] = self.gw.wall() + (HOUR if exc.kind in PASSING else DAY)
            return None
        said = judging.missed(t, raw.text)
        if said is None:
            log.warning("verdict_unreadable model=%s finish=%s out_tokens=%d", judge.id, raw.finish_reason,
                        raw.usage.output_tokens)
        return said

    def _marked(self, judge, t, text: str) -> tuple[bool | None, str]:
        """Right, wrong, or None if the judge couldn't say. Then, for the log, who marked it and which requirements failed."""
        if not t.passes_checks(text):
            return False, ":by:checks"
        said = self._verdict(judge, t, text)
        return None if said is None else not said, \
            f":by:{judge.id}" + (f":missed:{'+'.join(map(str, said))}" if said else "")

    def balances(self) -> None:
        if self._claim("balances", int(self.gw.wall() // EVERY), HOUR):
            balances.refresh(self.gw, self.client)

    # -- alerts ----------------------------------------------------------------------------
    def alerts(self) -> None:
        if not self.settings.alert_url:
            return
        today = day_of(self.gw.wall())
        apps, skipped = parse_app_keys(os.getenv("AJ_LLM_GATEWAY_KEYS"))
        hello = credit.hello(self.gw, self.settings.alert_url)
        for key, text in [hello, *messages(overview(self.gw, apps=list(apps), skipped=skipped), today), *credit.notices(self.gw)]:
            if key in self._unsent or self._claim("alert", key, KEEP_TOTALS if key == hello[0] else 32 * DAY):
                (self._unsent.discard if self._send(text) else self._unsent.add)(key)

        for w in credit.due(self.gw, self.settings.low_credit):
            if self._claim("credit", f"{w.key}:{w.level}:{int(self.gw.wall() // EVERY)}", HOUR) and self._send(w.text):
                credit.sent(self.gw, w)

    def _send(self, text: str) -> bool:
        for _ in range(2):
            try:
                if self.client.post(self.settings.alert_url, json={"text": "AJ-LLM: " + text}, timeout=10).is_success:
                    return True
            except httpx.HTTPError:
                pass
        log.warning("alert_not_delivered")          # never the address: a webhook's address is its password
        return False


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
           "daily_spend": "{app} has spent ${spend:,.2f} today, past the ${cap:,.0f} a day you asked to be told about. "
                          "Calls are still being answered.",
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
    watch.start(stop)
    return stop
