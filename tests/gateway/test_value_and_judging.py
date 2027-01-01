"""Choosing on real cost, speed and quality together, and learning about work with no single right answer.
Everything here is made up; nothing is called."""
import json
import random
from dataclasses import replace

import pytest

from aj_llm_layer.gateway import ErrorKind, judging
from aj_llm_layer.gateway.errors import ProviderError
from aj_llm_layer.gateway.insight import standing
from aj_llm_layer.gateway.providers import RawCompletion
from aj_llm_layer.gateway.types import Usage

from .test_brain import setup
from .test_selection import Rng, build, grade, req

SONNET, SOL = "claude-sonnet-5-5", "gpt-6.2-sol"       # the same tier at the same list price


def used(gw, model, *, calls=40, out=500, cost=None, ms=1000, family="coding"):
    for _ in range(calls):
        gw.ledger.record_attempt(family, model, ok=True, timeout=False, latency_ms=ms,
                                 cost_usd=(1000 * 2 + out * 10) / 1e6 if cost is None else cost,
                                 usage=Usage(input_tokens=1000, output_tokens=out))


def first(gw, **kw):
    return gw.selector.shortlist(req(**{"tier": "standard", "task_family": "coding", **kw}))[0][0]


def proven(*models, right=60, **settings):
    gw, *_ = build(**settings)
    for m in models:
        grade(gw, "coding", m, right)
    return gw


# ---- value -------------------------------------------------------------------------------

@pytest.mark.parametrize("cheap,dear", [(SONNET, SOL), (SOL, SONNET)])
@pytest.mark.parametrize("strategy", ["best_value", "cost_efficient"])
def test_what_a_model_really_bills_decides_not_its_list_price(cheap, dear, strategy):
    gw = proven(SONNET, SOL, strategy=strategy)
    used(gw, dear)
    used(gw, cheap, cost=.0007)
    assert (first(gw).model, first(gw).selection) == (cheap, "proven")


@pytest.mark.parametrize("brief,wordy", [(SONNET, SOL), (SOL, SONNET)])
def test_a_model_that_writes_or_thinks_at_length_costs_more(brief, wordy):
    gw = proven(SONNET, SOL)
    used(gw, brief, out=200)
    used(gw, wordy, out=900)
    assert first(gw).model == brief


@pytest.mark.parametrize("fast,slow", [(SONNET, SOL), (SOL, SONNET)])
def test_speed_decides_between_equals(fast, slow):
    gw = proven(SONNET, SOL)
    used(gw, fast, ms=2000)
    used(gw, slow, ms=9000)
    assert first(gw).model == fast


def test_real_calls_are_never_timed_against_self_tests():
    gw = proven(SONNET, SOL)
    used(gw, SONNET, ms=9000)
    for _ in range(30):
        gw.ledger.practised("coding", SOL, True, latency_ms=200, cost_usd=.001)
    from aj_llm_layer.gateway.value import typical_ms
    assert typical_ms(gw.ledger, "coding", [SONNET, SOL]) == {}
    used(gw, SOL, ms=4000)
    assert typical_ms(gw.ledger, "coding", [SONNET, SOL]) == {SONNET: 9000, SOL: 4000}


def test_quality_decides_at_the_same_price_and_the_owner_sets_what_a_mistake_costs():
    for wrong_usd, want in ((.05, SOL), (0.0, SONNET)):
        gw, *_ = build(wrong_usd=wrong_usd)
        grade(gw, "coding", SONNET, 180, wrong=20)     # 90%, and a little cheaper
        grade(gw, "coding", SOL, 198, wrong=2)         # 99%
        used(gw, SONNET, cost=.0060)
        used(gw, SOL, cost=.0070)
        assert first(gw).model == want


def test_a_low_price_cannot_buy_a_poor_model_a_place():
    gw, *_ = build(wrong_usd=0.0)
    grade(gw, "coding", SONNET, 60)
    grade(gw, "coding", SOL, 30, wrong=30)
    used(gw, SONNET)
    used(gw, SOL, cost=.000001)
    order = [(c.model, c.selection) for c in gw.selector.shortlist(req(tier="standard", task_family="coding"))[0]]
    assert order[0] == (SONNET, "proven") and (SOL, "proven_poor") in order


@pytest.mark.parametrize("draws,want", [((.1, .9), SONNET), ((.9, .1), SOL)])
@pytest.mark.parametrize("strategy", ["best_value", "cost_efficient", "quality_first"])
def test_a_dead_heat_is_drawn_not_settled_by_name(draws, want, strategy):
    gw = proven(SONNET, SOL, strategy=strategy)
    order = [m.id for m in gw.catalog.models if m.id in (SONNET, SOL)]
    luck = dict(zip((SONNET, SOL), draws))

    class Draw(Rng):
        def random(self):
            self.n = getattr(self, "n", -1) + 1
            pool = [m.id for m in gw.catalog.models if m.provider in gw.selector.available and m.tier != "fast"]
            return luck.get(pool[self.n], .5) if self.n < len(pool) else 1.0
    gw.selector._rng = Draw(0)
    assert order and first(gw).model == want


def test_the_dashboard_names_the_model_routing_picks():
    gw = proven(SONNET, SOL)
    used(gw, SONNET, ms=9000)
    used(gw, SOL, ms=2000, out=520)                    # a little dearer, much quicker
    assert standing(gw, "coding")[0]["model"] == first(gw).model == SOL


def test_every_answered_call_saves_what_it_used():
    gw, *_ = build()
    out = gw.complete(req(tier="fast"))
    t = gw.ledger.tokens("conversation", out.model)
    assert (t.calls, t.input, t.output) == (1, 1000, 500) and t.cost == pytest.approx(out.cost_usd)


# ---- judging: the tasks --------------------------------------------------------------------

@pytest.mark.parametrize("family", judging.MAKERS)
@pytest.mark.parametrize("tier", ["fast", "standard", "smart"])
def test_tasks_vary_and_can_be_marked(family, tier):
    rng = random.Random(1)
    tasks = [judging.task(family, tier, rng) for _ in range(200)]
    assert len({t.prompt for t in tasks}) > 150
    for t in tasks:
        assert t.needs and not t.passes_checks("") and t.passes_checks(" ".join(t.facts) or "yes")
        assert judging.missed(t, json.dumps({"met": [True] * len(t.needs)})) == []
        assert judging.missed(t, json.dumps({"met": [True] * (len(t.needs) - 1) + [False]})) == [len(t.needs)]


def test_facts_count_in_any_script_and_length_is_checked():
    t = judging.Task("", ("x",), facts=("4821",), most_words=3)
    assert t.passes_checks("الطلب ٤٨٢١") and not t.passes_checks("order 4812") and not t.passes_checks("order 4821 is late")


@pytest.mark.parametrize("text", ["", "yes", "[true]", '{"met": true}', '{"met": [true, true]}', '{"met": ["true"]}'])
def test_a_verdict_that_is_not_as_asked_is_no_verdict(text):
    assert judging.missed(judging.Task("", ("x",)), text) is None


def test_a_reseller_is_not_the_maker():
    assert judging.maker("openrouter", "google/gemini-4-carbon") == judging.maker("gemini", "gemini-4-carbon")
    assert judging.maker("openrouter", "mistralai/mistral-large-4-0") == judging.maker("mistral", "mistral-large-latest")


# ---- judging: the brain ----------------------------------------------------------------------

class Judge:
    """Answers tasks, and marks answers: exam answers rightly unless told not to, pupils' by whether they say "good"."""
    def __init__(self, name, *, answers="good", fair=True, garbled=False, silent_on=None):
        self.name, self.answers, self.fair, self.garbled, self.judged = name, answers, fair, garbled, []
        self.silent_on = silent_on              # the exam answer it runs out of room on

    def complete(self, request, model):
        prompt = request.messages[-1].content
        text = f"{self.answers} {' '.join(w for w in prompt.split() if any(c.isdigit() for c in w))}".replace(".", "")
        if request.system:
            answer = prompt.split("<answer>\n")[1].split("\n</answer>")[0]
            known = {a: good for _, a, good in judging.EXAM}
            self.judged.append((model, answer))
            good = known[answer] == self.fair if answer in known else answer.startswith("good")
            needs = prompt.split("a list of ")[1].split()[0]
            silent = self.silent_on is not None and answer == judging.EXAM[self.silent_on][1]
            text = "" if silent else "hm" if self.garbled and answer not in known else json.dumps({"met": [good] * int(needs)})
        return RawCompletion(text=text, finish_reason="stop", usage=Usage(input_tokens=200, output_tokens=100))


def school(rounds=300, usd=100, **kw):
    gw, _, brain, clock = setup(usd=usd)
    staff = {n: Judge(n, **kw.get(n, {})) for n in ("openai", "anthropic")}
    gw._providers.update(staff)
    gw.complete(req(tier="fast", task_family="writing"), app="ledgers_lab")     # real work, so it is practised first
    for _ in range(rounds):
        clock.now += 300
        brain.practice()
    return gw, staff, brain


def test_the_brain_learns_who_writes_well_and_routing_follows():
    gw, staff, _ = school(rounds=90, anthropic={"answers": "bad"})
    rows = {r["model"]: r for r in gw.leaderboard("writing")["families"]["writing"]}
    assert rows["claude-haiku-5-5"]["self_tests"] >= 30 and rows["claude-haiku-5-5"]["correct"] == 0
    assert rows["gpt-6.1-terra"]["self_tests"] >= 30 and rows["gpt-6.1-terra"]["accuracy"] == 1
    pick = gw.selector.shortlist(req(tier="fast", task_family="writing"))[0][0]
    assert (pick.model, pick.selection) == ("gpt-6.1-terra", "proven")   # though the other is far cheaper


def test_no_model_is_marked_by_its_own_maker():
    _, staff, _ = school(rounds=60, openai={"answers": "good o"}, anthropic={"answers": "good a"})
    marked = {n: {a[:6] for _, a in s.judged if a.startswith("good ")} for n, s in staff.items()}
    assert marked == {"openai": {"good a"}, "anthropic": {"good o"}}


def test_a_judge_that_fails_its_exam_never_marks_anyone():
    gw, staff, _ = school(rounds=20, openai={"fair": False})
    assert len(staff["openai"].judged) == judging.PASS + 1                 # stopped as soon as it had failed
    assert not [m for m in gw.ledger.models("writing") if m.startswith("claude") and gw.ledger.summary("writing", m)["self_tests"]]
    assert gw.ledger.summary("writing", "gpt-6.1-terra")["self_tests"]     # the other judge passed


def test_a_judge_that_gives_no_verdict_in_its_exam_fails_it_at_once(caplog):
    gw, staff, _ = school(rounds=20, openai={"silent_on": 2})
    assert len(staff["openai"].judged) == 3                                # one silence is enough, unlike one mistake
    assert "passed=False" in caplog.text
    assert gw.ledger.summary("writing", "gpt-6.1-terra")["self_tests"]     # the other judge passed


def test_a_judge_that_cannot_be_reached_has_not_failed_its_exam():
    gw, _, brain, clock = setup()
    judge = next(m for m in gw.catalog.models if m.provider == "anthropic")
    staff = Judge("anthropic")
    working, calls = staff.complete, []

    def flaky(request, model):
        calls.append(model)
        if len(calls) == 3:
            raise ProviderError(ErrorKind.TIMEOUT, "anthropic", "slow")
        return working(request, model)
    staff.complete = flaky
    gw._providers["anthropic"] = staff
    assert not brain._examined(judge) and len(calls) == 3
    clock.now += 2 * 3600
    assert brain._examined(judge) and len(staff.judged) == len(judging.EXAM)      # it went on where it stopped


def test_a_garbled_verdict_does_not_count_against_the_model(caplog):
    gw, _, _ = school(rounds=20, openai={"garbled": True}, anthropic={"garbled": True})
    assert all(not gw.ledger.summary(f, m.id)["graded"] for f in judging.MAKERS for m in gw.catalog.models)
    assert "verdict_unreadable model=" in caplog.text and "finish=stop" in caplog.text


def test_marking_stays_inside_the_days_budget():
    gw, staff, brain = school(rounds=100, usd=.2)
    assert staff["openai"].judged or staff["anthropic"].judged
    assert gw.usage.brain_day()["cost"] <= .2 and brain.left() >= 0


def test_the_log_says_who_was_tested_and_who_marked_but_not_what_was_said(caplog):
    school(rounds=3)
    text = caplog.text
    assert "judge_examined model=" in text and "passed=True" in text and "writing/" in text and ":right:by:" in text
    assert "good " not in text and "Order" not in text


def test_the_log_says_which_requirements_an_answer_missed(caplog):
    school(rounds=3, anthropic={"answers": "bad"})
    assert "writing/claude-haiku-5-5:wrong:by:" in caplog.text and ":missed:1+2+3+4" in caplog.text


def test_a_corrected_cached_price_with_many_decimals_does_not_break_the_choice():
    """The daily price check scales the cached price, which can leave 18 decimals: every call that weighed the model failed."""
    gw, *_ = build()
    gw.selector.catalog = replace(gw.selector.catalog, models=tuple(
        replace(m, cached=0.03 * (0.1 / 1.4)) for m in gw.selector.catalog.models))
    assert first(gw).model
