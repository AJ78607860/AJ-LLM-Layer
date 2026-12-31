"""Warnings before credit runs out: when they come, how often, and what is said when a balance can't be seen. Made-up data."""
from __future__ import annotations

import json

import httpx
import pytest

from aj_llm_layer.gateway import Gateway, load_config
from aj_llm_layer.gateway.brain import Brain
from aj_llm_layer.gateway.brain_settings import BrainSettings
from aj_llm_layer.gateway.errors import ErrorKind, ProviderError
from aj_llm_layer.gateway.usage import Billed, Call

from .dashboard_demo import DAY, NOW
from .test_balances import EXTRA, Companies

HOOK = "https://hooks.example/secret-path"
MANAGE = {"OPENROUTER_MANAGEMENT_KEY": "manage-one", "OPENROUTER_MANAGEMENT_KEY_2": "manage-two"}


class Owner:
    """The gateway's alerts, and an inbox. `balance` is DeepSeek's."""

    def __init__(self, monkeypatch, extra=(), **settings):
        for name in (*EXTRA, *MANAGE, "AJ_LLM_GATEWAY_KEYS"):
            monkeypatch.delenv(name, raising=False)
        for name in extra:
            monkeypatch.setenv(name, MANAGE[name])
        self.sites, self.clock, self.inbox, self.hook = Companies(), [NOW], [], 200
        self.key = self.sites.answers["openrouter.ai/api/v1/key"]["data"]
        client = httpx.Client(transport=httpx.MockTransport(self))
        self.gw = Gateway(load_config({"OPENAI_API_KEY": "a", "ANTHROPIC_API_KEY": "b", "DEEPSEEK_API_KEY": "c",
                                       "OPENROUTER_API_KEY": "d", "OPENROUTER_API_KEY_2": "e"}),
                          wall_clock=lambda: self.clock[0], retry_delay=0, http_client=client)
        self.brain = Brain(self.gw, BrainSettings(0, HOOK, **settings), client=client)
        self.limit(500)

    def __call__(self, request):
        if request.url.host != "hooks.example":
            return self.sites(request)
        if self.hook == 200:
            self.inbox.append(json.loads(request.content)["text"])
        return httpx.Response(self.hook)

    def balance(self, usd, currency="USD"):
        self.sites.answers["api.deepseek.com/user/balance"] = {"balance_infos": [{"currency": currency, "total_balance": str(usd)}]}

    def limit(self, left):
        self.key.update(limit=500, limit_remaining=left)

    def round(self, about="DeepSeek has"):
        """What arrives about `about` in the next five minutes."""
        self.clock[0] += 300
        self.inbox.clear()
        self.brain.balances()
        self.brain.alerts()
        return [t for t in self.inbox if about in t]


def test_low_then_nearly_gone_then_again_after_a_top_up(monkeypatch):
    o = Owner(monkeypatch)
    for left, warns in [(50, 0), (10.01, 0), (9.5, 1), (9.5, 0), (4, 0), (2.4, 1), (1, 0), (0, 0), (50, 0), (9, 1), (8, 0),
                        (2, 1), (6, 1), (5, 0)]:        # topped up to 6: still low, so it is said again
        o.balance(left)
        assert len(o.round()) == warns, left


def test_the_words(monkeypatch):
    o = Owner(monkeypatch)
    o.balance(9.5)
    assert o.round() == ["AJ-LLM: DeepSeek has $9.50 of credit left. Top up at https://platform.deepseek.com/top_up"]
    o.balance(14, "CNY")
    assert "$2.00 of credit" in o.round()[0]


def test_a_fast_pace_warns_sooner(monkeypatch):
    o = Owner(monkeypatch)
    for n in range(7, 0, -1):
        o.clock[0] = NOW - n * DAY
        o.gw.usage.record(Call(app="calibre", family="coding", tier="fast", personal=False, selection="", first_pick="m",
                               provider="deepseek", model="m", ok=True, fallback=False, error="", latency_ms=5,
                               billed=(Billed("deepseek", "m", 1, 1, 20.0),)))
    o.clock[0] = NOW
    o.balance(70)
    assert o.round() == []
    o.balance(55)
    assert "about 2 days at the recent pace" in o.round()[0]


def test_a_warning_that_did_not_arrive_is_tried_again(monkeypatch):
    o = Owner(monkeypatch)
    o.balance(5)
    o.hook = 500
    assert o.round() == []
    o.hook = 200
    assert len(o.round()) == 1 and o.round() == []


def test_a_figure_that_could_not_be_read_warns_nobody_until_it_has_been_a_day(monkeypatch):
    o = Owner(monkeypatch)
    o.balance(50)
    o.round()
    o.sites.answers["api.deepseek.com/user/balance"] = 500
    assert o.round("DeepSeek") == []
    o.clock[0] += DAY
    assert "can't be read" in o.round("DeepSeek")[0] and o.round("DeepSeek") == []


def test_a_keys_limit(monkeypatch):
    o = Owner(monkeypatch)
    o.limit(90)
    assert o.round("limit") == [f"AJ-LLM: OpenRouter ({n} account) has $90.00 left of our key's $500.00 limit. It starts again each month. "
                                "Raise it if you need more." for n in ("first", "second")]
    assert o.round("limit") == []
    o.limit(20)
    assert len(o.round("limit")) == 2
    o.limit(500)
    assert o.round("limit") == []
    o.limit(80)
    assert len(o.round("limit")) == 2


def test_each_openrouter_account_is_read_with_its_own_management_key(monkeypatch):
    o = Owner(monkeypatch, extra=MANAGE)
    o.sites.answers["openrouter.ai/api/v1/credits"] = {"data": {"total_credits": 100, "total_usage": 97}}
    assert [t.split(" has")[0] for t in o.round("of credit left")] == ["AJ-LLM: OpenRouter (first account)", "AJ-LLM: OpenRouter (second account)"]
    assert {h["authorization"] for _, where, h, _ in o.sites.seen if where.endswith("/credits")} == {"Bearer manage-one", "Bearer manage-two"}


def test_the_first_message_says_what_is_watched_and_comes_once(monkeypatch):
    o = Owner(monkeypatch)
    [hello] = o.round("alerts are on")
    assert "before credit runs out at DeepSeek." in hello and "refuse a call: OpenAI, Anthropic." in hello
    assert "OpenRouter (first account) (needs OPENROUTER_MANAGEMENT_KEY), OpenRouter (second account) (needs OPENROUTER_MANAGEMENT_KEY_2)" in hello
    assert o.round("alerts are on") == [] and HOOK not in hello
    monkeypatch.setenv("OPENROUTER_MANAGEMENT_KEY", "x")
    assert len(o.round("alerts are on")) == 1


def test_an_account_that_turns_calls_down_over_credit_is_reported(monkeypatch):
    o = Owner(monkeypatch)
    company = o.gw._providers["openrouter"]
    company._turned_down(0, ProviderError(ErrorKind.RATE_LIMIT, "openrouter", "x"))
    assert o.round("turned a call down") == []
    company._turned_down(0, ProviderError(ErrorKind.TOO_COSTLY, "openrouter", "x"))
    [text] = o.round("turned a call down")
    assert text.startswith("AJ-LLM: OpenRouter (first account)") and o.round("turned a call down") == []


@pytest.mark.parametrize("value, low", [("", 10), ("25", 25), ("lots", 10), ("-1", 10), ("nan", 10)])
def test_the_amount_that_counts_as_low(value, low):
    assert BrainSettings.from_env({"AJ_LLM_LOW_CREDIT_USD": value}).low_credit == low
