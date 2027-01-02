"""The brain compares code reviewers on real reviews, then picks between them itself. All data is made up."""
import json

import pytest

from aj_llm_layer.gateway import ErrorKind, reviews
from aj_llm_layer.gateway.errors import ProviderError
from aj_llm_layer.gateway.health import MemoryStore
from aj_llm_layer.gateway.insight import overview, standing
from aj_llm_layer.gateway.providers import RawCompletion
from aj_llm_layer.gateway.types import Message, Usage

from .test_brain import ask, setup

ASTRA, SOL, TERRA = "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra"
CODE = "SECRET-code"
FAMILY = "code_review"
ON = {"AJ_LLM_SELECTION": "routed"}


def review(**kw):
    """What Caliber's review script sends."""
    return ask(**{"messages": (Message(role="user", content="Review this change: " + CODE),), "task_family": "auto",
                  "tier": "smart", "purpose": "caliber_pr_qa",
                  "providers": ("openai",), "json_mode": True, "max_tokens": 6000, **kw})


class Office:
    """Reviewers who write their own name, and a judge who knows who finds the bugs."""
    def __init__(self, good, verdict=None, broken=()):
        self.good, self.verdict, self.broken, self.seen = good, verdict, broken, []

    def complete(self, request, model):
        text = request.messages[0].content
        judging = text.startswith("Several reviewers")
        self.seen.append((model, judging, request))
        if model in self.broken and not judging:
            raise ProviderError(ErrorKind.TIMEOUT, "openai", "scripted")
        out = json.dumps({"by": model})
        if judging:
            who = {part[0]: next(m for m in (ASTRA, SOL, TERRA) if m in part.split("</review>")[0])
                   for part in text.split('<review by="')[1:]}
            out = self.verdict or json.dumps({"serious": [{"bug": "x", "found_by": [a for a, m in who.items() if m in self.good]}],
                                              "untrue": []})
        return RawCompletion(text=out, finish_reason="stop", usage=Usage(input_tokens=10_000, output_tokens=1500))


def office(good=(ASTRA,), usd=20.0, store=None, **kw):
    gw, _, brain, clock = setup(usd, env=ON, store=store)
    gw._providers["openai"] = people = Office(good, **kw)
    return gw, brain, clock, people


def rounds(gw, brain, clock, n, **kw):
    for i in range(n):
        change = (Message(role="user", content=f"PR #{i}: a change at {clock.now}\n{CODE}"),)
        out = gw.complete(review(**{"messages": change, **kw}), app="caliber_qa")
        brain.reviews()
        clock.now += 300
    return out


def learnt(gw):
    return {m: (s["graded"], s["correct"], s["self_tests"]) for m in (ASTRA, SOL, TERRA) if (s := gw.ledger.summary(FAMILY, m))["graded"]}


def test_every_model_gets_the_same_real_review_and_all_are_marked():
    gw, brain, clock, people = office()
    rounds(gw, brain, clock, 1)
    assert [(m, j) for m, j, _ in people.seen] == [(ASTRA, False), (TERRA, False), (SOL, False), (ASTRA, True)]
    assert len({r.messages for _, j, r in people.seen if not j}) == 1
    assert learnt(gw) == {ASTRA: (1, 1, 1), SOL: (1, 0, 1), TERRA: (1, 0, 1)}


def test_the_model_asked_for_keeps_the_work_until_the_others_have_proved_themselves():
    gw, brain, clock, _ = office(good=(SOL,))
    assert rounds(gw, brain, clock, 29).model == ASTRA
    rounds(gw, brain, clock, 1)
    out = gw.complete(review(), app="caliber_qa")
    assert (out.model, out.selection) == (SOL, "proven")


@pytest.mark.parametrize("good,winner", [((ASTRA,), ASTRA), ((ASTRA, SOL), SOL), ((ASTRA, SOL, TERRA), TERRA)])
def test_the_best_reviewer_wins_and_the_cheapest_of_equals(good, winner):
    gw, brain, clock, _ = office(good)
    rounds(gw, brain, clock, 30)
    assert gw.complete(review(), app="caliber_qa").model == winner
    assert standing(gw, FAMILY)[0]["model"] == winner                    # the dashboard says the same
    o = overview(gw, apps=["caliber_qa"])
    assert not o["findings"]                                             # no saving forecast on a choice already made
    assert o["how"]["chosen"] >= 1


def test_a_cheap_model_cannot_win_before_the_one_asked_for_is_graded():
    gw, *_ = office()
    for _ in range(60):
        gw.ledger.practised(FAMILY, SOL, True, latency_ms=100, cost_usd=.01)
    assert gw.complete(review(), app="caliber_qa").model == ASTRA


def test_other_work_keeps_the_tier_it_asked_for():
    gw, *_ = office()
    for m in (ASTRA, SOL):
        for _ in range(60):
            gw.ledger.practised("coding", m, True, latency_ms=100, cost_usd=.01)
    assert gw.complete(review(task_family="coding"), app="ledgers_lab").model == ASTRA


def test_the_code_goes_only_to_the_company_the_app_named():
    gw, brain, clock, _ = office()
    claude = gw._providers["anthropic"]
    rounds(gw, brain, clock, 3)
    assert claude.seen == []


@pytest.mark.parametrize("kw", [{"data_class": "personal"}, {"model": ASTRA}, {"task_family": "coding"}])
def test_personal_named_and_other_calls_are_never_kept(kw):
    gw, _, _, _ = office()
    gw.complete(review(**kw), app="ledgers_lab" if "task_family" in kw else "caliber_qa")
    assert gw.sample is None


def test_nothing_is_kept_when_the_brain_has_no_money_or_after_a_round():
    gw, brain, clock, _ = office(usd=0)
    gw.complete(review(), app="caliber_qa")
    assert gw.sample is None
    store = MemoryStore()
    gw, brain, clock, _ = office(store=store)
    gw.complete(review(), app="caliber_qa")
    assert gw.sample is not None
    brain.reviews()
    assert gw.sample is None and CODE not in json.dumps([store._rows, store._values, store._hashes], default=str)


def test_comparing_stays_inside_the_days_allowance():
    gw, brain, clock, _ = office(usd=1.0)
    rounds(gw, brain, clock, 12)
    assert 0 < gw.usage.brain_day()["reviews_usd"] <= .9


def test_self_tests_leave_half_the_allowance_while_reviews_are_being_compared():
    gw, brain, clock, _ = office(usd=2.0)
    assert brain._for_reviews() == 0
    rounds(gw, brain, clock, 1)
    assert brain._for_reviews() == pytest.approx(1.0 - gw.usage.brain_day()["reviews_usd"])


@pytest.mark.parametrize("kw", [{"verdict": "no idea"}, {"verdict": '{"serious": [{"bug": "x", "found_by": ["Z"]}], "untrue": []}'},
                                {"broken": (SOL, TERRA)}])
def test_what_cannot_be_judged_counts_for_nobody(kw):
    gw, brain, clock, _ = office(**kw)
    rounds(gw, brain, clock, 1)
    assert learnt(gw) == {}


def test_one_change_reviewed_again_and_again_counts_once_a_day():
    gw, brain, clock, _ = office()
    again = (Message(role="user", content="PR #7: a change\n" + CODE),)
    rounds(gw, brain, clock, 5, messages=again)
    assert learnt(gw)[SOL][0] == 1
    clock.now += 86400
    rounds(gw, brain, clock, 1, messages=again)
    assert learnt(gw)[SOL][0] == 2


def test_a_very_big_review_is_left_out():
    gw, brain, clock, _ = office()
    rounds(gw, brain, clock, 1, messages=(Message(role="user", content="x" * 130_000),))
    assert learnt(gw) == {}


def test_other_work_on_the_same_key_is_not_a_code_review():
    gw, *_ = office()
    out = gw.complete(review(purpose="cfo_answer"), app="caliber_qa")
    assert out.task_family == "accounting" and gw.sample is None


def test_a_verdict_scores_the_share_found_and_false_alarms():
    def said(serious, untrue=()):
        return reviews.marks(json.dumps({"serious": [{"bug": "x", "found_by": f} for f in serious], "untrue": list(untrue)}), ["A", "B"])
    assert said([["A"], ["A", "B"]]) == {"A": 1, "B": .5}
    assert said([["A"], ["B"]]) == {"A": .5, "B": .5}                    # missing one of several is not missing them all
    assert said([["A", "B"]], "A") == {"A": .5, "B": 1}
    assert said([], "A") == {"A": 0, "B": 1}


def test_a_review_of_code_about_money_is_still_a_code_review():
    gw, *_ = office()
    out = gw.complete(review(messages=(Message(role="user", content="Should I invest my pension savings in shares or pay off debt? "
                                                                    "What is the portfolio risk?"),)), app="caliber_qa")
    assert out.task_family == FAMILY
