"""A model of any private company may answer an app on private models, but only once it is proven for that kind of task."""
import pytest

from aj_llm_layer.gateway import Message, SelectorSettings
from aj_llm_layer.gateway.evidence import HIGH_BAR
from aj_llm_layer.gateway.types import ToolDef

from .test_backup import OUT, ask, build

NEW = "xiaomi/mimo-v2.6-pro"          # standard tier at OpenRouter, sold by a host that keeps nothing
TOOL = ToolDef(name="look", description="d", parameters={"type": "object", "properties": {}})


def prove(gw, family="accounting", model=NEW, right=60, wrong=0, tests=True):
    for i in range(right + wrong):
        if tests:
            gw.ledger.practised(family, model, i < right, latency_ms=500, cost_usd=.0001)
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
