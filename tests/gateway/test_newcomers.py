"""New OpenRouter models that join the brain's shelf by themselves: who gets in, who doesn't, and what stays private."""
import httpx
import pytest

from aj_llm_layer.gateway import Gateway, load_config, newcomers
from aj_llm_layer.gateway.catalog import TIER_RANK
from aj_llm_layer.gateway.types import CompletionRequest, Message

NOW = 1_798_459_200.0            # 28 Dec 2026
ROUTER = {"OPENAI_API_KEY": "o", "ANTHROPIC_API_KEY": "a", "OPENROUTER_API_KEY": "r"}


def row(model, tin, tout, score, *, tools=True, days=30, context=200_000, **more):
    return {"id": model, "context_length": context, "created": NOW - days * 86400,
            "pricing": {"prompt": str(tin / 1e6), "completion": str(tout / 1e6), "input_cache_read": str(tin / 1e7)},
            "supported_parameters": ["tools"] if tools else [], "top_provider": {"max_completion_tokens": 32_000},
            "benchmarks": {"artificial_analysis": {"intelligence_index": score}} if score else None, **more}


GOOD = [row("maker/quick-1", .1, .5, 25), row("maker/solid-1", 1, 5, 40), row("maker/genius-1", 4, 20, 60),
        row("maker/keeps-prompts-1", .1, .4, 30)]
BAD = [row("maker/no-score", .1, .5, None), row("maker/no-tools", .1, .5, 25, tools=False), row("maker/old", .1, .5, 25, days=400),
       row("maker/quick-1:free", .1, .5, 25), row("maker/weak", .1, .5, 19), row("maker/dear-for-its-score", 4, 20, 44),
       row("anthropic/claude-opus-5.5", 4, 20, 55), row("maker/free", 0, 0, 40), row("maker/no-length", .1, .5, 25, context=None)]


def shop(rows, env=None):
    state = {"rows": rows, "asked": []}

    def handler(request):
        if request.url.path.endswith("/endpoints/zdr"):
            return httpx.Response(200, json={"data": [{"model_id": r["id"]} for r in GOOD if "keeps" not in r["id"]]})
        if request.url.path.endswith("/models") and state["rows"] is not None:
            return httpx.Response(200, json={"data": state["rows"]})
        return httpx.Response(500)
    gw = Gateway(load_config({**ROUTER, **(env or {})}), http_client=httpx.Client(transport=httpx.MockTransport(handler)),
                 retry_delay=0, wall_clock=lambda: state.get("now", NOW))
    return gw, state


def renew(gw, state, hours=0, disabled=frozenset()):
    state["now"] = state.get("now", NOW) + hours * 3600
    gw.market.refresh()
    return {(c["model"], c["change"]) for c in newcomers.refresh(gw, disabled)}


def joined(gw):
    return {m.id: m.tier for m in gw.catalog.models if m.joined}


def test_good_new_models_join_the_tier_their_price_belongs_to():
    gw, state = shop(GOOD + BAD)
    shipped = [m for m in gw.catalog.models]
    changes = renew(gw, state)
    assert joined(gw) == {"maker/quick-1": "fast", "maker/solid-1": "standard", "maker/genius-1": "smart", "maker/keeps-prompts-1": "fast"}
    assert changes == {(m, "joined") for m in joined(gw)}
    assert [m for m in gw.catalog.models if not m.joined] == shipped and gw.selector.catalog is gw.catalog is gw.market.catalog
    m = gw.catalog.get("maker/solid-1")
    assert (m.input, m.cached, m.output, m.context_limit, m.output_limit) == (1, .1, 5, 200_000, 32_000)
    assert renew(gw, state) == set()


def test_a_model_leaves_when_it_stops_passing_and_a_failed_read_changes_nothing():
    gw, state = shop(GOOD)
    renew(gw, state)
    state["rows"] = None
    assert renew(gw, state, 7) == set() and len(joined(gw)) == 4
    state["rows"] = [row("maker/quick-1", .2, .6, 25), GOOD[1], row("maker/genius-1", 4, 20, 30)]
    assert renew(gw, state, 7) == {("maker/genius-1", "left"), ("maker/keeps-prompts-1", "left")}
    assert gw.catalog.get("maker/quick-1").input == .2


def test_the_owner_can_switch_one_off_and_the_shelf_has_an_end():
    gw, state = shop(GOOD + [row(f"many/model-{i}", .1, .5, 21) for i in range(60)])
    renew(gw, state, disabled={"maker/genius-1"})
    assert len(joined(gw)) == newcomers.MOST and "maker/genius-1" not in joined(gw) and "maker/solid-1" in joined(gw)


@pytest.mark.parametrize("pool,data,offered", [("all", "non_personal", True), ("all", "personal", False),
                                               ("all", "code", False), ("private", "non_personal", False)])
def test_a_model_whose_hosts_keep_prompts_is_only_for_open_calls(pool, data, offered):
    gw, state = shop(GOOD, {"AJ_LLM_PERSONAL_DATA_PROVIDERS": "openai,openrouter", "AJ_LLM_CODE_PROVIDERS": "openai,openrouter"})
    renew(gw, state)
    ask = CompletionRequest(messages=(Message(role="user", content="hi"),), tier="fast", task_family="conversation",
                            data_class=data, model_pool=pool, providers=("openrouter",))
    names = {c.model for c in gw.selector.shortlist(ask)[0]}
    assert ("maker/keeps-prompts-1" in names) is offered and "maker/quick-1" in names


def test_an_app_on_private_models_is_never_moved_to_an_untested_newcomer():
    gw, state = shop(GOOD)
    renew(gw, state)
    ask = CompletionRequest(messages=(Message(role="user", content="hi"),), tier="fast", task_family="conversation", data_class="non_personal")
    request, _ = gw.resolve(ask, "calibre")
    assert {c.provider for c in gw.selector.shortlist(request)[0]} == {"openai", "anthropic"}


@pytest.mark.parametrize("env,name", [({}, "x-ai/grok-4.7"), ({"XAI_API_KEY": "x"}, None)])
def test_a_model_we_have_no_direct_key_for_joins_through_openrouter(env, name):
    gw, state = shop([row("x-ai/grok-4.7", 2, 6, 34)], env)
    renew(gw, state)
    assert list(joined(gw)) == ([name] if name else [])


def test_every_tier_has_a_rule():
    assert [t[0] for t in newcomers.TIERS] == sorted(TIER_RANK, key=TIER_RANK.get)
