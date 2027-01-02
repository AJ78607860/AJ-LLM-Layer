"""What the owner is shown about a call, a grade and a day's spend. All data is made up."""
import json

import httpx
import pytest

from aj_llm_layer.gateway.brain import messages
from aj_llm_layer.gateway.config import load_config
from aj_llm_layer.gateway.errors import ErrorKind, GatewayError
from aj_llm_layer.gateway.insight import overview

from .test_dashboard import fill
from .test_two_accounts import BUSY, LOW, Company
from .test_usage import ROUTED, TODAY, ask, gateway, today

QA = dict(task_family="auto", tier="smart", purpose="caliber_pr_qa", providers=("openai",))


def test_a_review_is_filed_as_code_review_and_counted_as_restricted():
    gw, _, _ = gateway(env=ROUTED)
    out = gw.complete(ask(**QA), app="caliber_qa")
    o = overview(gw, apps=["caliber_qa"])
    assert out.task_family == "code_review" and out.model == "gpt-6.2-astra"
    assert (o["how"]["chosen"], o["how"]["trying"], o["how"]["forced"]) == (0, 0, 1)
    assert [f["how"] for f in o["how"]["forced_by"]] == ["only_choice"]
    assert "left the brain only one model" in fill(o)["choose"]


def test_companies_with_several_models_at_the_tier_is_still_a_choice():
    gw, _, _ = gateway(env=ROUTED)
    gw.complete(ask(providers=("openai", "anthropic"), tier="smart"), app="ledgers_lab")
    assert overview(gw, apps=["ledgers_lab"])["how"]["forced"] == 0


def test_tries_that_failed_are_kept_with_an_answered_call_and_not_called_errors():
    gw, _, _ = gateway(openai=[ErrorKind.QUOTA])
    gw.complete(ask(), app="calibre")
    call = gw.usage.calls()[0]
    assert [(t["provider"], t["outcome"]) for t in call["tries"]] == [("openai", "quota"), ("anthropic", "ok")]
    o = overview(gw, apps=["calibre"])
    assert o["platforms"][0]["failed_tries"] == {"quota": 1}
    assert o["platforms"][0]["errors"] == {} and o["totals"]["failed"] == 0 and o["totals"]["failed_tries"] == 1
    shown = fill({**o, "calls": gw.usage.calls()})
    assert "Tried first: OpenAI" in shown["calls"] and "Single try failed: out of credit" in shown["platform/calibre"]


def test_a_call_nobody_answered_keeps_its_tries_too():
    gw, _, _ = gateway(openai=[ErrorKind.TIMEOUT] * 2, anthropic=[ErrorKind.RATE_LIMIT] * 3)
    with pytest.raises(GatewayError):
        gw.complete(ask(), app="calibre")
    call = gw.usage.calls()[0]
    assert not call["ok"] and {t["outcome"] for t in call["tries"]} >= {"timeout", "rate_limit"}


@pytest.mark.parametrize("stream", [False, True])
def test_the_account_that_answered_and_the_one_that_refused_are_named(stream):
    c = Company(one=LOW)
    raw = list(c.provider.stream(_req(), "m"))[-1] if stream else c.provider.complete(_req(), "m")
    assert (raw.account, raw.refused) == (2, ((1, "too_costly"),))
    raw = c.provider.complete(_req(), "m")                      # the first is resting, so nothing was refused this time
    assert (raw.account, raw.refused) == (2, ())


def test_when_both_accounts_refuse_each_is_counted_once():
    from aj_llm_layer.gateway.errors import ProviderError
    c = Company(one=LOW, two=BUSY)
    with pytest.raises(ProviderError) as e:
        c.provider.complete(_req(), "m")
    assert sorted([(e.value.account, e.value.kind.value), *e.value.refused]) == [(1, "too_costly"), (2, "rate_limit")]


def _req():
    from .test_supermarket import req
    return req()


def test_accounts_reach_the_call_log_but_never_the_app_or_a_key():
    from aj_llm_layer.gateway.types import Attempt
    gw, _, _ = gateway()
    a = Attempt(provider="openrouter", model="m", outcome="ok", account=2, refused=((1, "quota"),))
    assert set(a.model_dump()) == {"provider", "model", "outcome", "latency_ms"}
    assert [(t["account"], t["outcome"]) for t in gw._tries([a])] == [(1, "quota"), (2, "ok")]


def test_a_day_past_its_amount_is_told_once_and_blocks_nothing():
    gw, _, _ = gateway(env={**ROUTED, "AJ_LLM_DAILY_ALERTS": '{"caliber_qa": 0.02}'})
    said = lambda: [m for m in messages(overview(gw, apps=["caliber_qa"]), TODAY) if "daily_spend" in m[0]]
    assert said() == []
    gw.complete(ask(**QA), app="caliber_qa")
    first = said()
    assert len(first) == 1 and "caliber_qa has spent $" in first[0][1]
    gw.complete(ask(**QA), app="caliber_qa")
    assert [k for k, _ in said()] == [first[0][0]]              # the same key, so it isn't sent again
    assert "passed its daily spend alert" in fill(overview(gw, apps=["caliber_qa"]))["platforms"]


@pytest.mark.parametrize("raw,kept", [(None, {"caliber_qa": 20.0}), ('{"calibre": 5}', {"caliber_qa": 20.0, "calibre": 5.0}),
                                      ('{"caliber_qa": 0}', {}), ("broken", {"caliber_qa": 20.0}), ("[1]", {"caliber_qa": 20.0})])
def test_daily_amounts(raw, kept):
    assert load_config({} if raw is None else {"AJ_LLM_DAILY_ALERTS": raw}).daily_alerts == kept


def test_the_leaderboard_tells_real_grades_from_its_own_tests():
    from .dashboard_demo import APPS, demo_gateway
    o = overview(demo_gateway(), apps=list(APPS))
    f = o["findings"][0]
    for row in (r for rows in o["families"].values() for r in rows if r["graded"] > 12):
        row["self_tests"] = 12
    assert "12 own tests" in fill(o)["brain"]
    f["real"] = False
    for s in o["plan"]["steps"]:
        s.update(real=False)
    o["plan"]["saving_real"] = 0
    shown = fill(o)
    assert "try it on real work first" in shown["efficiency"] and "resting on the brain’s own tests" in " ".join(shown.values())
