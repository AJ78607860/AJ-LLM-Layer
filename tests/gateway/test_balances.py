"""Balances, limits and spend by AI company: what is asked, with which key, and what is said when a figure is missing."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from aj_llm_layer.gateway import Gateway, balances, load_config
from aj_llm_layer.gateway.brain import Brain
from aj_llm_layer.gateway.brain_settings import BrainSettings
from aj_llm_layer.gateway.insight import overview

from .dashboard_demo import DAY, NOW, demo_gateway
from .test_dashboard import fill

CALLS = {"OPENAI_API_KEY": "sk-proj-abcdefgh-wxyz", "ANTHROPIC_API_KEY": "call-anthropic", "OPENROUTER_API_KEY": "call-openrouter",
         "DEEPSEEK_API_KEY": "call-deepseek", "MOONSHOT_API_KEY": "call-moonshot", "ZAI_API_KEY": "call-zai", "PORTKEY_API_KEY": "call-portkey",
         "AJ_LLM_OFF_PROVIDERS": "none"}
EXTRA = {"OPENROUTER_MANAGEMENT_KEY": "manage-openrouter", "OPENAI_ADMIN_KEY": "admin-openai", "ANTHROPIC_ADMIN_KEY": "admin-anthropic"}


class Companies:
    def __init__(self):
        self.seen, self.answers = [], {
            "openrouter.ai/api/v1/key": {"data": {"limit": 500, "limit_remaining": 38.25, "limit_reset": "monthly", "usage": 900, "usage_monthly": 461.75}},
            "openrouter.ai/api/v1/credits": {"data": {"total_credits": 1000, "total_usage": 787.6}},
            "api.openai.com/v1/organization/costs": {"has_more": False, "data": [
                {"results": [{"amount": {"value": 1.5, "currency": "usd"}}, {"amount": {"value": 2, "currency": "usd"}}]}, {"results": []}]},
            "api.openai.com/v1/organization/projects": {"data": [{"id": "proj_1"}]},
            "api.openai.com/v1/organization/projects/proj_1/api_keys": {"data": [
                {"redacted_value": "sk-proj-********wxyz", "spend_limit": {"threshold_amount": 40000, "currency": "USD", "interval": "month"}},
                {"redacted_value": "sk-proj-********aaaa", "spend_limit": {"threshold_amount": 100}}]},
            "api.openai.com/v1/organization/spend_limit": {"threshold_amount": 90000, "currency": "USD", "interval": "month"},
            "api.anthropic.com/v1/organizations/analytics/cost": {"has_more": False, "data_refreshed_at": "2026-12-17T12:00:00Z",
                                                                  "data": [{"cost": {"currency": "USD", "amount": "41280.000000"}}]},
            "api.deepseek.com/user/balance": {"is_available": True, "balance_infos": [
                {"currency": "CNY", "total_balance": "110.00"}, {"currency": "USD", "total_balance": "12.50"}]},
            "api.moonshot.ai/v1/users/me/balance": {"code": 0, "data": {"available_balance": 49.58894}},
            "api.portkey.ai/v1/analytics/graphs/cost": {"summary": {"total": 1234}}}

    def __call__(self, request):
        where = request.url.host + request.url.path
        self.seen.append((request.method, where, dict(request.headers), dict(request.url.params)))
        answer = self.answers.get(where, 404)
        return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, json=answer)


@pytest.fixture
def setup(monkeypatch):
    def make(extra=EXTRA, calls=CALLS):
        for name in EXTRA:
            monkeypatch.delenv(name, raising=False)
        for name, value in extra.items():
            monkeypatch.setenv(name, value)
        clock, sites = [NOW], Companies()
        gw = Gateway(load_config(calls), wall_clock=lambda: clock[0], retry_delay=0)
        client = httpx.Client(transport=httpx.MockTransport(sites))
        return gw, sites, client, clock
    return make


def test_a_second_account_has_its_own_figures(setup):
    gw, sites, client, _ = setup(calls={**CALLS, "OPENROUTER_API_KEY_2": "call-second"})
    balances.refresh(gw, client)
    row = balances.accounts(gw)["openrouter"]
    assert row["second"]["limit"]["amount"] == 500 and row["second"]["balance"] == {"state": "needs_key", "key": "OPENROUTER_MANAGEMENT_KEY_2"}
    assert {h["authorization"] for _, where, h, _ in sites.seen if where.endswith("/v1/key")} == {
        "Bearer call-openrouter", "Bearer call-second"}
    assert all("call-second" not in str(h) for _, where, h, _ in sites.seen if not where.startswith("openrouter.ai"))
    assert "second" not in balances.accounts(setup()[0])["openrouter"]


def test_each_keys_limit_is_logged_once_and_never_the_key(setup, monkeypatch, caplog):
    monkeypatch.setattr(balances, "_said", {})
    gw, _, client, _ = setup(calls={**CALLS, "OPENROUTER_API_KEY_2": "call-second"})
    with caplog.at_level("WARNING"):
        balances.refresh(gw, client), balances.refresh(gw, client)
    for account in (1, 2):
        assert caplog.text.count(f"key_limit company=openrouter account={account} limit=500 left=38.25 every=month of=key") == 1
    assert "call-openrouter" not in caplog.text and "call-second" not in caplog.text


def short(figure):
    return {k: v for k, v in figure.items() if k not in ("at", "error", "currency")}


def test_every_company_gives_what_it_shares(setup):
    gw, _, client, _ = setup()
    balances.refresh(gw, client)
    got = {c: {n: short(f) for n, f in row.items()} for c, row in balances.accounts(gw).items()}
    no = {"state": "not_shared"}
    assert got["openrouter"] == {"balance": {"state": "known", "amount": pytest.approx(212.4)},
                                 "limit": {"state": "known", "amount": 500, "left": 38.25, "every": "month", "of": "key"},
                                 "spend": {"state": "known", "amount": 461.75, "of": "key"}}
    assert got["openai"] == {"balance": no, "limit": {"state": "known", "amount": 400, "every": "month", "of": "key"},
                             "spend": {"state": "known", "amount": 3.5, "of": "account"}}
    assert got["anthropic"] == {"balance": no, "limit": no, "spend": {"state": "known", "amount": pytest.approx(412.8), "of": "account"}}
    assert got["deepseek"]["balance"] == {"state": "known", "amount": 12.5, "also": [{"amount": 110.0, "currency": "CNY"}]}
    assert got["moonshot"]["balance"]["amount"] == 49.58894 and got["portkey"]["spend"]["amount"] == 12.34
    assert got["zai"] == {"balance": no, "limit": no, "spend": no} and "xai" not in got


def test_each_key_goes_only_to_its_own_company_and_only_reads(setup, caplog):
    gw, sites, client, _ = setup()
    caplog.set_level(logging.DEBUG)
    balances.refresh(gw, client)
    owner = {"openrouter": "openrouter.ai", "openai": "api.openai.com", "anthropic": "api.anthropic.com", "deepseek": "api.deepseek.com",
             "moonshot": "api.moonshot.ai", "portkey": "api.portkey.ai"}
    keys = {**{v: owner[k.split("_")[0].lower()] for k, v in {**CALLS, **EXTRA}.items() if k not in ("ZAI_API_KEY", "AJ_LLM_OFF_PROVIDERS")}, "call-zai": None}
    for method, where, headers, params in sites.seen:
        assert method == "GET"
        for key, host in keys.items():
            assert key not in json.dumps(params)
            if key in json.dumps(headers):
                assert where.split("/")[0] == host
    shown = json.dumps(overview(gw, apps=[])) + json.dumps(gw.usage.store.read_many(["balances:now"])) + caplog.text
    assert not any(key in shown for key in keys)


def test_a_changed_address_never_receives_an_admin_key(setup):
    gw, sites, client, _ = setup(calls={**CALLS, "AJ_LLM_OPENAI_BASE_URL": "https://elsewhere.example/v1", "AJ_LLM_OPENROUTER_BASE_URL": "https://elsewhere.example/v1"})
    balances.refresh(gw, client)
    sent = [json.dumps(headers) for _, where, headers, _ in sites.seen if where.startswith("elsewhere")]
    assert sent and not any(key in s for key in EXTRA.values() for s in sent)


def test_without_the_extra_keys_it_says_which_one_is_missing(setup):
    gw, sites, client, _ = setup(extra={})
    balances.refresh(gw, client)
    got = balances.accounts(gw)
    assert got["openai"]["spend"] == {"state": "needs_key", "key": "OPENAI_ADMIN_KEY"} == got["openai"]["limit"]
    assert got["anthropic"]["spend"]["key"] == "ANTHROPIC_ADMIN_KEY" and got["openrouter"]["balance"]["key"] == "OPENROUTER_MANAGEMENT_KEY"
    assert got["openrouter"]["limit"]["state"] == "known"
    assert not any("openai" in where or "anthropic" in where or "credits" in where for _, where, *_ in sites.seen)


@pytest.mark.parametrize("answer, state", [(401, "refused"), (403, "refused"), (500, "failed"), ({"data": {}}, "failed"),
                                           ({"data": {"total_credits": None, "total_usage": 1}}, "failed"), ({"data": {"total_credits": "nan", "total_usage": 1}}, "failed")])
def test_a_missing_figure_is_never_zero(setup, answer, state):
    gw, sites, client, _ = setup()
    sites.answers["openrouter.ai/api/v1/credits"] = answer
    balances.refresh(gw, client)
    got = balances.accounts(gw)["openrouter"]
    assert got["balance"] == {"state": state} and got["limit"]["state"] == "known"


def test_a_failure_keeps_the_last_figure_with_its_time(setup):
    gw, sites, client, clock = setup()
    balances.refresh(gw, client)
    clock[0] += 600
    sites.answers = dict.fromkeys(sites.answers, 500)
    balances.refresh(gw, client)
    got = balances.accounts(gw)["openrouter"]["balance"]
    assert (got["state"], got["at"], got["error"]) == ("known", NOW, "failed") and got["amount"] == pytest.approx(212.4)
    clock[0] += 31 * DAY
    row = balances.accounts(gw)["openrouter"]
    assert row["spend"] == {"state": "failed"} and row["balance"]["state"] == "known"      # last month's spend isn't this month's


def test_limits_that_are_not_on_the_key(setup):
    gw, sites, client, _ = setup()
    key = sites.answers["openrouter.ai/api/v1/key"]["data"]
    key.update(limit=None, limit_remaining=None)
    sites.answers["api.openai.com/v1/organization/projects/proj_1/api_keys"] = {"data": []}
    balances.refresh(gw, client)
    got = balances.accounts(gw)
    assert got["openrouter"]["limit"]["state"] == "none"
    assert short(got["openai"]["limit"]) == {"state": "known", "amount": 900, "every": "month", "of": "account"}
    key["effective_budget"] = {"limit_usd": 50, "remaining_usd": 5, "reset_interval": "weekly"}
    sites.answers["api.openai.com/v1/organization/spend_limit"] = 404
    balances.refresh(gw, client)
    got = balances.accounts(gw)
    assert short(got["openrouter"]["limit"]) == {"state": "known", "amount": 50, "left": 5, "every": "week", "of": "account"}
    assert got["openai"]["limit"]["state"] == "none"


def test_a_figure_nobody_refreshes_is_marked_old(setup):
    gw, _, client, clock = setup()
    balances.refresh(gw, client)
    assert balances.accounts(gw)["openrouter"]["balance"]["error"] == ""
    clock[0] += 3600
    assert balances.accounts(gw)["openrouter"]["balance"]["error"] == "failed"


@pytest.mark.parametrize("period", [float("nan"), "\ud800", {}, "fortnightly"])
def test_an_unknown_period_is_not_kept(setup, period):
    gw, sites, client, _ = setup()
    d = sites.answers["openrouter.ai/api/v1/key"]["data"]
    with pytest.raises((KeyError, TypeError)):
        balances._openrouter_key(lambda url: {"data": {**d, "limit_reset": period}}, "", "")


def test_a_key_that_may_be_on_an_unread_page_never_gets_the_accounts_limit(setup):
    gw, sites, client, _ = setup()
    sites.answers["api.openai.com/v1/organization/projects/proj_1/api_keys"] = {"data": [], "has_more": True}
    balances.refresh(gw, client)
    assert balances.accounts(gw)["openai"]["limit"] == {"state": "failed"}


@pytest.mark.parametrize("redacted, same", [("sk-proj-****wxyz", True), ("sk-...wxyz", True), ("sk-proj-****wxya", False), ("sk-proj-****", False), ("", False), (None, False)])
def test_our_own_key_is_recognised(redacted, same):
    assert balances._same_key(redacted, CALLS["OPENAI_API_KEY"]) is same


def test_the_brain_reads_them_every_few_minutes_even_with_paid_work_off(setup):
    gw, sites, client, clock = setup()
    brain = Brain(gw, BrainSettings(usd_per_day=0), client=client)
    asked = lambda: sum(where.endswith("/credits") for _, where, *_ in sites.seen)  # noqa: E731
    brain.balances()
    brain.balances()
    assert asked() == 1
    clock[0] += 300
    brain.balances()
    assert asked() == 2


def test_the_budgets_page_shows_them(monkeypatch):
    for name in EXTRA:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "x")
    gw = demo_gateway(extra={k: v for k, v in CALLS.items() if k not in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")})
    page = fill(overview(gw, apps=[]))["budgets"]
    for words in ("$500.00 $38.25 left, this key, a month", "$461.75 this key", "$400.00 this key, a month", "$301.18 whole account",
                  "$18.02 and CNY 40.00", "−$1.50 not refreshed since 16:38", "Not available", "add ANTHROPIC_ADMIN_KEY, OPENROUTER_MANAGEMENT_KEY to"):
        assert words in page, words
