"""An OpenRouter model may answer an app on private models, but only once it is proven for that kind of task."""
import pytest

from aj_llm_layer.gateway import ErrorKind, Message, SelectorSettings
from aj_llm_layer.gateway.evidence import HIGH_BAR
from aj_llm_layer.gateway.types import ToolDef

from .test_backup import OUT, ask
from .test_backup import build as build_gateway

NEW = "xiaomi/mimo-v2.6-pro"          # standard tier at OpenRouter, sold by a host that keeps nothing
TOOL = ToolDef(name="look", description="d", parameters={"type": "object", "properties": {}})


def build(env=None, **fails):
    gw, fakes = build_gateway(env, **fails)
    gw.selector.settings = SelectorSettings(explore_rate=0)        # the one call in twenty that tries something else
    return gw, fakes


def prove(gw, family="accounting", model=NEW, right=60, wrong=0, tests=True):
    for i in range(right + wrong):
        if tests:
            gw.ledger.practised(family, model, i < right, latency_ms=500, cost_usd=.0001, private=True)
        else:
            gw.ledger.grade(family, model, i < right)


def offered(gw, app="calibre", **kw):
    request, _ = gw.resolve(ask(**{"task_family": "accounting", **kw}), app)
    return [(c.provider, c.model, c.selection) for c in gw.ready(request, app)[0]]


def first_choices(gw, **kw):
    return {p for p, _, how in offered(gw, **kw) if how != "backup"}


def test_an_untested_model_never_answers_and_a_proven_one_does():
    gw, fakes = build()
    assert first_choices(gw) == {"openai", "anthropic"}
    prove(gw)
    assert offered(gw)[0] == ("openrouter", NEW, "proven")
    got = gw.complete(ask(task_family="accounting"), app="calibre")
    assert (got.provider, got.model, got.selection) == ("openrouter", NEW, "proven") and fakes["openrouter"].calls == [NEW]
    assert [m for p, m, how in offered(gw) if p == "openrouter" and how != "backup"] == [NEW]


@pytest.mark.parametrize("right,wrong", [(29, 0), (30, 30)])
def test_too_few_or_too_poor_results_are_not_enough(right, wrong):
    gw, _ = build()
    prove(gw, right=right, wrong=wrong)
    assert first_choices(gw) == {"openai", "anthropic"}


def test_proof_in_one_kind_of_task_says_nothing_about_another():
    gw, _ = build()
    prove(gw, family="writing")
    assert first_choices(gw) == {"openai", "anthropic"}
    assert first_choices(gw, app="new_app", task_family="writing") == {"openrouter", "openai", "anthropic"}


@pytest.mark.parametrize("call", [{"data_class": "personal"}, {"data_class": "code"}, {"providers": ("openai",)},
                                  {"tools": (TOOL,)}, {"tier": "fast"}])
def test_sensitive_data_named_companies_tools_and_other_tiers_stay_closed(call):
    gw, _ = build()
    prove(gw)
    assert "openrouter" not in first_choices(gw, **call)


def test_self_tests_never_open_high_stakes_work_or_reviews():
    gw, _ = build()
    prove(gw, "financial_analysis", right=HIGH_BAR["samples"])
    prove(gw, "code_review")
    assert "openrouter" not in first_choices(gw, task_family="financial_analysis")
    assert "openrouter" not in first_choices(gw, app="caliber_qa", task_family="code_review")


def test_a_company_that_is_not_private_and_a_model_whose_hosts_keep_prompts_stay_closed():
    gw, _ = build()
    prove(gw, model="deepseek-v4-pro")
    prove(gw, model="qwen/qwen3.7-plus")
    assert first_choices(gw) == {"openai", "anthropic"}


def test_when_it_fails_the_usual_companies_answer_and_the_backup_is_still_there():
    gw, fakes = build(openrouter=OUT["openai"])
    prove(gw)
    assert gw.complete(ask(task_family="accounting"), app="calibre").provider in ("openai", "anthropic")
    gw, fakes = build(**OUT)
    prove(gw)
    listed = offered(gw)
    assert len({(p, m) for p, m, _ in listed}) == len(listed) and sum(how == "backup" for *_, how in listed) > 3


def test_a_model_that_gets_worse_loses_its_place():
    gw, _ = build()
    prove(gw)
    prove(gw, right=10, wrong=40, tests=False)
    assert first_choices(gw) == {"openai", "anthropic"}


def test_the_owner_can_switch_it_off():
    assert SelectorSettings.from_env({}).open_to_proven and not SelectorSettings.from_env({"AJ_LLM_OPEN_TO_PROVEN": "off"}).open_to_proven
    gw, _ = build()
    gw.selector.settings = SelectorSettings(open_to_proven=False)
    prove(gw)
    assert first_choices(gw) == {"openai", "anthropic"}


def test_a_conversation_that_used_tools_stays_with_the_usual_companies():
    from aj_llm_layer.gateway.types import ToolCall, ToolResult
    gw, _ = build()
    prove(gw)
    talk = (Message(role="user", content="hi"), Message(role="assistant", content="", tool_calls=(ToolCall(id="1", name="look", arguments={}),)),
            Message(role="user", content="", tool_results=(ToolResult(call_id="1", content="x"),)))
    assert "openrouter" not in first_choices(gw, messages=talk)


def test_a_company_called_directly_stays_closed_even_when_proven():
    gw, _ = build({"XAI_API_KEY": "x", "AJ_LLM_CODE_PROVIDERS": "openai,xai"})
    prove(gw, model="grok-4.7")
    assert first_choices(gw) == {"openai", "anthropic"} and first_choices(gw, data_class="code") == {"openai"}


@pytest.mark.parametrize("tier,model", [("standard", NEW), ("smart", "z-ai/glm-5.4")])
def test_an_answer_that_will_not_do_goes_on_to_the_usual_companies(tier, model):
    gw, fakes = build()
    fakes["openai"].text = fakes["anthropic"].text = '{"a": 1}'
    prove(gw, model=model)
    got = gw.complete(ask(task_family="accounting", tier=tier, json_mode=True), app="calibre")
    assert got.provider in ("openai", "anthropic") and got.tier == tier and got.text == '{"a": 1}'
    assert gw.catalog.get(got.model).tier == tier and got.selection != "escalated"
    assert fakes["openrouter"].calls == [model]


def test_a_refusal_goes_on_to_the_usual_companies():
    gw, fakes = build(openrouter=ErrorKind.REFUSED)
    prove(gw)
    prove(gw, model="minimax/minimax-m3")
    assert gw.complete(ask(task_family="accounting"), app="calibre").provider in ("openai", "anthropic")
    assert list(gw.stream(ask(task_family="accounting"), app="calibre"))[-1].result.provider in ("openai", "anthropic")
    assert len(fakes["openrouter"].calls) == 2          # one each: its other models aren't asked


def test_the_responses_api_never_sees_them():
    gw, _ = build()
    prove(gw)
    request, _ = gw.resolve(ask(task_family="accounting"), "calibre")
    assert {c.provider for c in gw.ready(request, "calibre", open_to_proven=False)[0] if c.selection != "backup"} == {"openai", "anthropic"}


def test_reliability_counts_self_tests_both_ways():
    gw, _ = build()
    prove(gw)
    gw.ledger.record_attempt("accounting", NEW, ok=False, timeout=False, latency_ms=1, cost_usd=None)
    assert "openrouter" in first_choices(gw)             # one bad minute isn't a verdict
    for _ in range(30):
        gw.ledger.practice_failed("accounting", NEW, timeout=True)
    assert "openrouter" not in first_choices(gw)


def test_a_slow_newcomer_pays_for_being_slow():
    gw, _ = build()
    for m in ("gpt-6.2-sol", "claude-sonnet-5-5"):
        for _ in range(60):
            gw.ledger.grade("accounting", m, True)
            gw.ledger.record_attempt("accounting", m, ok=True, timeout=False, latency_ms=1500, cost_usd=.001)
    for _ in range(60):
        gw.ledger.practised("accounting", NEW, True, latency_ms=70_000, cost_usd=.0001, private=True)
    assert [c[1] for c in offered(gw)][0] != NEW


def test_tests_at_hosts_a_private_call_would_not_use_prove_nothing_here():
    gw, _ = build()
    for _ in range(60):
        gw.ledger.practised("accounting", NEW, True, latency_ms=500, cost_usd=.0001)
    assert first_choices(gw) == {"openai", "anthropic"}
    assert offered(gw, app="quadrahelm", model_pool="all")       # other apps go by them as before


@pytest.mark.parametrize("stream", [False, True])
def test_a_short_rate_limit_is_waited_out_after_a_refusal(stream):
    gw, fakes = build(openrouter=ErrorKind.REFUSED)
    prove(gw)
    prove(gw, model="minimax/minimax-m3")
    slept = []
    gw._sleep = lambda s: (slept.append(s), [setattr(fakes[n], "fail", None) for n in ("openai", "anthropic")])
    for n in ("openai", "anthropic"):
        fakes[n].fail = ErrorKind.RATE_LIMIT
    call = ask(task_family="accounting")
    got = list(gw.stream(call, app="calibre"))[-1].result if stream else gw.complete(call, app="calibre")
    assert got.provider in ("openai", "anthropic") and len(fakes["openrouter"].calls) == 1


def test_a_poor_answer_then_a_refusal_still_asks_the_last_usual_company():
    gw, fakes = build()
    prove(gw)
    fakes["openai"].fail = ErrorKind.REFUSED
    fakes["anthropic"].text = '{"a": 1}'
    for _ in range(6):                                       # whichever of the two comes first
        got = gw.complete(ask(task_family="accounting", json_mode=True), app="calibre")
        assert got.provider == "anthropic"


def test_an_open_only_call_tries_the_next_proven_open_model():
    gw, fakes = build()
    names = [m.id for m in gw.catalog.models if m.open and m.provider == "openrouter" and m.tier == "standard" and m.private_host]
    for m in names:
        prove(gw, model=m)
    answers = iter(["prose", '{"a": 1}'])
    real = fakes["openrouter"].complete

    def complete(request, model):
        fakes["openrouter"].text = next(answers)
        return real(request, model)
    fakes["openrouter"].complete = complete
    assert len(names) > 1
    got = gw.complete(ask(task_family="accounting", json_mode=True, model_pool="open"), app="calibre")
    assert got.text == '{"a": 1}' and len(fakes["openrouter"].calls) == 2


def test_the_brain_tests_accounting_first_at_private_hosts_and_that_opens_the_work(monkeypatch):
    from aj_llm_layer.gateway import brain as brain_module, practice
    from aj_llm_layer.gateway.brain_settings import BrainSettings
    gw, fakes = build()
    pools, real = {}, fakes["openrouter"].complete

    def complete(request, model):
        pools.setdefault(model, set()).add(request.model_pool)
        return real(request, model)
    fakes["openrouter"].complete = complete
    monkeypatch.setattr(practice.Question, "right", lambda self, text: True)
    for _ in range(30):                                      # old tests, at any host
        gw.ledger.practised("accounting", NEW, True, latency_ms=500, cost_usd=.0001)
    brain = brain_module.Brain(gw, BrainSettings(usd_per_day=1000))
    brain._claim = lambda *a: True
    brain.practice()
    assert pools and set.union(*pools.values()) == {"private"}
    assert all(gw.ledger.store.hgetall(f"ev:accounting:{m}")["private_tests"] for m in pools)
    while True:
        family, m, _ = brain._next(1000)
        if not (family == "accounting" and brain._at_private_hosts(m)):
            break
        brain.gw.ledger.practised(family, m.id, True, latency_ms=500, cost_usd=.0001, private=True)
    assert NEW in {m for p, m, how in offered(gw) if p == "openrouter" and how == "proven"}
