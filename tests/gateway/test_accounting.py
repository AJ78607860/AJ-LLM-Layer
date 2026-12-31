"""The accounting specialism: which models are good at bookkeeping. Every figure is made up; nothing is called."""
import json
import random

import pytest

from aj_llm_layer.gateway import Message, practice

from .test_brain import ANSWERS, answers, ask, setup  # noqa: F401
from .test_understand import u


@pytest.mark.parametrize("make", practice.BOOKKEEPING)
@pytest.mark.parametrize("level", (0, 1, 2))
def test_every_job_varies_and_marks_a_right_answer_right(make, level):
    rng = random.Random(1)
    made = [make(rng, level) for _ in range(200)]
    assert len({q.prompt for q in made}) > 190
    for q in made:
        text = json.dumps(q.answer) if q.json_mode else str(q.answer)
        assert q.right(text) and not q.right("") and not q.right("{}")


@pytest.mark.parametrize("level", (0, 1, 2))
def test_every_entry_balances(level):
    for seed in range(200):
        a = practice._posting(random.Random(seed), level).answer
        assert sum(a["debit"].values()) == sum(a["credit"].values())
        assert min((*a["debit"].values(), *a["credit"].values())) > 0 and not set(a["debit"]) & set(a["credit"])


@pytest.mark.parametrize("level", (0, 1, 2))
def test_the_wrong_invoices_are_the_ones_the_table_shows(level):
    for seed in range(300):
        q = practice._audit(random.Random(seed), level)
        found, seen = {}, set()
        for line in q.prompt.split("total\n")[1].split("\n"):
            ref, *rest = line.split(",")
            billed, received, price, total = map(int, rest[1:])
            wrong = [kind for kind, is_so in (("duplicate", tuple(rest) in seen), ("short_delivery", received < billed),
                                              ("wrong_total", billed * price != total)) if is_so]
            seen.add(tuple(rest))
            assert ref not in found and len(wrong) < 2       # one problem each, so there is one right answer
            if wrong:
                found[ref] = wrong[0]
        assert found == q.answer and found


def test_worked_examples():
    """Answers worked out by hand from the printed question, not by the code that made it."""
    def one(make, seed, level):
        return make(random.Random(seed), level).answer
    assert one(practice._vat, 7, 2) == 2450                  # (35400 - (13310 - 1320) / 1.1) x 10%
    assert one(practice._bank, 7, 2) == {"cash_book": 23515, "statement": 22515}
    assert one(practice._asset, 7, 2) == {"carrying_amount": 3040, "gain": -190}
    assert one(practice._cut_off, 7, 2) == {"insurance_expense": 1665, "prepayment": 555, "accrual": 1717,
                                            "electricity_expense": 1676}
    assert one(practice._currency, 7, 2) == {"first_year_gain": -408, "second_year_gain": 255}


def test_the_brain_finds_the_best_accountant_and_calibers_calls_go_to_it():
    gw, pupils, brain, clock = setup(usd=100)
    pupils["anthropic"].good = False
    brain.practice()
    assert gw.ledger.models("accounting") and not gw.ledger.models("mathematics")     # practised first
    for _ in range(60):
        clock.now += 300
        brain.practice()
    question = Message(role="user", content="Which nominal code does this supplier's rent go to?")
    out = gw.complete(ask(task_family="auto", tier="auto", messages=(question,)), app="calibre")
    assert (out.task_family, out.provider, out.selection) == ("accounting", "openai", "proven")


@pytest.mark.parametrize("question,family", [
    ("Post a journal entry for the December rent", "accounting"),
    ("Calculate the VAT at 20% on a net amount of 450", "accounting"),
    ("Reconcile the March bank statement with these ledger lines", "accounting"),
    ("Return JSON with the debit and credit accounts for this supplier bill", "accounting"),
    ("Extract the VAT number and date from this invoice", "extraction"),
    ("Write a short email about the credit note", "writing"),
    ("Is this balance sheet healthy? Look at the trial balance too", "financial_analysis"),
    ("How do I reconcile with my sister after an argument?", "conversation"),
])
def test_bookkeeping_is_recognised(question, family):
    assert u(question).task_family == family


def test_bookkeeping_with_investment_questions_in_it_stays_high_stakes():
    r = u("Post the journal entry and the depreciation, then update the financial model")
    assert (r.task_family, r.risk, r.tier) == ("accounting", "high", "smart")


@pytest.mark.parametrize("app,sent,filed", [
    ("calibre", "extraction", "accounting"), ("Caliber", "writing", "accounting"), ("calibre", "auto", "accounting"),
    ("calibre", "financial_analysis", "financial_analysis"),                       # high-stakes work stays restricted
    ("caliber_qa", "coding", "code_review"), ("aj_assistant", "extraction", "extraction")])
def test_everything_from_caliber_counts_as_accounting(app, sent, filed):
    gw, *_ = setup()
    request = ask(task_family=sent, tier="fast")
    settled, how = gw.resolve(request, app)
    assert (settled.task_family, settled.tier, settled.messages) == (filed, "fast", request.messages)
    assert (how["family_source"] == "app_rule") == (filed in ("accounting", "code_review"))
    assert gw.complete(request, app=app).task_family == filed
    assert gw.ledger.models(filed)                             # and that is where its results are kept


def test_a_risky_question_from_caliber_still_gets_the_strongest_models():
    gw, *_ = setup()
    risky = ask(task_family="auto", tier="auto", messages=(Message(role="user", content="Approve the payment to the supplier"),))
    assert gw.resolve(risky, "calibre")[0].tier == "smart"
