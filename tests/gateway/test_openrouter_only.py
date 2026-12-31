"""Qwen, Kimi and GLM are bought through OpenRouter only, whatever keys are set."""
import json
from importlib import resources

import pytest

from aj_llm_layer.gateway import Gateway, GatewayError, load_config
from .test_backup import KEYS, Fake, ask

DIRECT = {"DASHSCOPE_API_KEY": "q", "MOONSHOT_API_KEY": "m", "ZAI_API_KEY": "z"}
OFF = {"qwen", "moonshot", "zai"}
MADE = ("qwen/", "moonshotai/", "z-ai/")


def build(env=None):
    config = load_config({**KEYS, **DIRECT, **(env or {})})
    fakes = {p.name: Fake(p.name) for p in config.providers if p.api_key}
    return Gateway(config, providers=fakes, retry_delay=0), fakes


def test_the_direct_companies_are_not_loaded_listed_or_called():
    gw, fakes = build()
    assert not OFF & set(fakes) and not OFF & set(gw.market.companies()) and not OFF & set(gw.status())
    with pytest.raises(GatewayError) as exc:
        gw.complete(ask(providers=("moonshot",), model="kimi-k3"), app="aj_assistant")
    assert [a.outcome for a in exc.value.attempts] == ["skipped:switched_off"]


def test_their_models_are_picked_and_named_through_openrouter():
    gw, fakes = build()
    ours = {m.id for m in gw.catalog.models if m.id.startswith(MADE)}
    assert {"moonshotai/kimi-k3", "z-ai/glm-5.4", "qwen/qwen4-max"} <= ours
    assert {m.provider for m in gw.catalog.models if m.id in ours} == {"openrouter"}
    offered = {c.model for tier in ("fast", "smart") for c in gw._candidates(ask(tier=tier, model_pool="all"), "aj_assistant")[0]}
    assert ours <= offered
    got = gw.complete(ask(providers=("openrouter",), model="moonshotai/kimi-k3"), app="aj_assistant")
    assert (got.provider, got.model) == ("openrouter", "moonshotai/kimi-k3")


def test_a_private_call_skips_those_no_private_host_sells():
    gw, _ = build()
    private = {c.model for c in gw.selector.shortlist(ask(tier="fast", model_pool="private", providers=("openrouter",)))[0]}
    assert "z-ai/glm-5.4" in private and not any(m.startswith("qwen/") for m in private)


def test_the_owner_can_bring_them_back():
    _, fakes = build({"AJ_LLM_OFF_PROVIDERS": "none"})
    assert OFF <= set(fakes)


def test_no_shipped_model_belongs_to_a_company_that_is_off():
    raw = json.loads(resources.files("aj_llm_layer.gateway").joinpath("catalog.json").read_text())
    assert not OFF & {m["provider"] for m in raw["models"]}
