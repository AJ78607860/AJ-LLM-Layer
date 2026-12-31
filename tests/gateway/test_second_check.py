"""Faults found in the second full check of the Layer. Everything here is made up; nothing is called."""
import json
import time

import httpx
import pytest

from aj_llm_layer.gateway import ErrorKind, Message, balances, judging, prices
from aj_llm_layer.gateway.brain import HOUR
from aj_llm_layer.gateway.health import RedisStore
from aj_llm_layer.gateway.live import LiveCalls
from aj_llm_layer.gateway.market import Listing
from aj_llm_layer.gateway.providers.compatible import CompatibleProvider
from aj_llm_layer.gateway.providers.openai import OpenAIProvider
from aj_llm_layer.gateway.providers.xai import XAIProvider
from aj_llm_layer.gateway.responses import ResponsesService
from aj_llm_layer.gateway.types import Usage
from aj_llm_layer.gateway.understand import understand
from aj_llm_layer.gateway.value import forecasts

from .fakeredis_stub import FakeRedis
from .test_balances import setup as balance_setup  # noqa: F401
from .test_brain import nothing, setup, source
from .test_responses import build
from .test_tools_streaming import ask as ask_stream, gateway as stream_gateway
from .test_usage import ask, gateway


class Hiccup(FakeRedis):
    down = False

    def __getattribute__(self, name):
        if name in ("get", "hgetall", "lrange") and object.__getattribute__(self, "down"):
            raise ConnectionError("gone")
        return object.__getattribute__(self, name)


def test_a_store_that_stops_answering_does_not_wipe_what_is_known():
    redis = Hiccup()
    old = RedisStore(redis)
    old.hincr("ev:coding:m", "graded", 200)
    old.add_spend("openai", "2026-12", 49.0)
    store = RedisStore(redis, remember=.02)
    assert store.hgetall("ev:coding:m") == {"graded": 200} and store.get_spend("openai", "2026-12") == 49
    redis.down = True
    for _ in range(3):
        time.sleep(.03)
        store.hgetall("ev:coding:m"), store.get_spend("openai", "2026-12")
        store.flush()
    assert store.hgetall("ev:coding:m") == {"graded": 200} and store.get_spend("openai", "2026-12") == 49
    assert store.hgetall("ev:coding:never-read") == {}


@pytest.mark.parametrize("text,maths", [
    ("What do you mean by that?", False), ("What does photosynthesis mean?", False), ("That was a mean comment", False),
    ("What is the mean of 3, 5 and 9?", True), ("Give me the mean and median", True), ("the arithmetic mean", True)])
def test_the_word_mean_is_not_always_a_sum(text, maths):
    assert (understand([Message(role="user", content=text)]).task_family == "mathematics") is maths


def test_the_live_page_reads_minutes_of_the_call_log_not_a_month():
    gw, clock, _ = gateway()
    gw.complete(ask(), app="calibre")
    clock.now += 10
    live, read, real = LiveCalls(clock=clock), [], gw.usage.store.read_many
    gw.usage.store.read_many = lambda keys: read.extend(keys) or real(keys)
    assert len(live.snapshot(gw.usage)["done"]) == 1
    assert len(read) <= 2


def test_a_refused_balance_is_logged_once_until_it_changes(balance_setup, caplog):  # noqa: F811
    gw, sites, client, _ = balance_setup()
    said = lambda: sum("company=portkey" in r.getMessage() for r in caplog.records)  # noqa: E731
    sites.answers["api.portkey.ai/v1/analytics/graphs/cost"] = 403
    for _ in range(3):
        balances.refresh(gw, client)
    assert said() == 1
    sites.answers["api.portkey.ai/v1/analytics/graphs/cost"] = 500
    balances.refresh(gw, client)
    assert said() == 2


def test_a_failed_price_read_is_tried_again_within_the_day():
    up, asked = [False], []

    def site(request):
        if "litellm" not in str(request.url):
            return httpx.Response(404)
        asked.append(1)
        return httpx.Response(200, json=source(gpt_6__1_terra=(1.5, 6))) if up[0] else httpx.Response(503)
    gw, _, brain, clock = setup(handler=site)
    brain.prices()
    brain.prices()
    assert len(asked) == 1 and gw.usage.brain_facts()[1] is None           # nor does the page say prices were read
    up[0] = True
    clock.now += HOUR
    brain.prices()
    assert gw.catalog.get("gpt-6.1-terra").input == 1.5 and gw.usage.brain_facts()[1]
    clock.now += HOUR
    brain.prices()
    assert len(asked) == 2


def test_a_model_missing_from_one_list_comes_back_with_the_next(monkeypatch):
    gw, *_ = setup(env={"OPENROUTER_API_KEY": "r"})
    sold = {m.id: Listing(m.id, m.input, m.output) for m in gw.catalog.models if m.provider == "openrouter"}
    gone = next(iter(sold))
    client, listed = httpx.Client(transport=httpx.MockTransport(nothing)), {k: v for k, v in sold.items() if k != gone}
    monkeypatch.setattr(gw.market, "refresh", lambda: None)
    gw.market._live["openrouter"] = listed
    prices.refresh(gw, client, "2026-12-30")
    assert gw.catalog.get(gone) is None
    gw.market._live["openrouter"] = sold
    changes = prices.refresh(gw, client, "2026-12-31")
    assert gw.catalog.get(gone) and [c["change"] for c in changes if c["model"] == gone] == ["back_on_sale"]
    assert len({m.id for m in gw.catalog.models}) == len(gw.catalog.models)


def test_self_tests_leave_money_for_the_hourly_checks():
    gw, companies, brain, clock = setup(usd=.05)
    for _ in range(200):
        clock.now += 60
        brain.practice()
        gw.usage.store.apply([], [])
    while brain.spare() > 0:                                   # the rest of what self-tests may use
        gw.usage.brain_spent("practice", brain.spare() + 1e-9)
    assert brain._next(brain.spare()) is None
    before = {n: len(p.seen) for n, p in companies.items()}
    clock.now += HOUR
    brain.checks()
    assert all(len(p.seen) == before[n] + 1 for n, p in companies.items())


def test_an_alert_that_was_not_delivered_is_sent_later():
    up, got = [False], []

    def hook(request):
        if up[0]:
            got.append(json.loads(request.content)["text"])
        return httpx.Response(200 if up[0] else 500)
    gw, _, brain, _ = setup(alert="https://hook.example/x", handler=hook)
    gw.health.record_failure("openai", ErrorKind.QUOTA)
    brain.alerts()
    up[0] = True
    for _ in range(3):
        brain.alerts()
    assert len([t for t in got if "out of credit" in t]) == 1


def test_a_number_written_as_a_word_is_still_the_right_number():
    t = judging.Task("", (), facts=("4821", "6"))
    assert t.passes_checks("Order 4821 will be six days late") and not t.passes_checks("Order 4821 will be sixty days late")


def test_a_forecast_never_passes_the_calls_own_limit():
    gw, *_ = setup()
    brief, wordy = gw.catalog.get("claude-sonnet-5-5"), gw.catalog.get("gpt-6.2-sol")
    for m, out in ((brief, 100), (wordy, 3000)):
        for _ in range(40):
            gw.ledger.record_attempt("coding", m.id, ok=True, timeout=False, latency_ms=1, cost_usd=.01,
                                     usage=Usage(input_tokens=100, output_tokens=out))
    found = forecasts(gw.ledger, "coding", [brief, wordy], input_tokens=100, max_tokens=500)
    assert found[wordy.id].output_tokens == 500 and found[brief.id].output_tokens < 500


@pytest.mark.parametrize("usage", [
    lambda: OpenAIProvider.usage({"prompt_tokens": 10_000, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 9000}}),
    lambda: XAIProvider.usage({"prompt_tokens": 10_000, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 9000}}),
    lambda: CompatibleProvider("deepseek", {}, "k", base_url="https://x").usage(
        {"prompt_tokens": 10_000, "completion_tokens": 1, "prompt_cache_hit_tokens": 9000})])
def test_text_a_company_had_just_read_is_counted_at_its_lower_price(usage):
    gw, *_ = setup()
    used, m = usage(), gw.catalog.get("gpt-6.2-sol")
    assert used.cached_tokens == 9000 and "cached_tokens" not in used.model_dump()      # older apps refuse new fields
    assert gw._cost(m.id, used, "openai") == pytest.approx((1000 * m.input + 9000 * m.cached + m.output) / 1e6)


def test_a_call_stopped_part_way_names_its_model_in_the_log():
    gw, _ = stream_gateway()
    events = gw.stream(ask_stream(), app="calibre")
    next(events)
    events.close()
    [row] = gw.usage.calls()
    assert (row["error"], row["provider"], row["model"]) == ("stopped", "openai", "gpt-test")


def test_responses_json_comes_back_without_a_code_fence():
    gw, fakes = build(openai=["text"])
    real = fakes["openai"].post

    def fenced(*a, **kw):
        out = real(*a, **kw)
        next(i for i in out["output"] if i["type"] == "message")["content"][0]["text"] = '```json\n{"a": 1}\n```'
        return out
    fakes["openai"].post = fenced
    asked = {"model": "x", "input": "Reply in JSON"}
    assert ResponsesService(gw).respond({**asked, "text": {"format": {"type": "json_object"}}}, app="aj")["output_text"] == '{"a": 1}'
