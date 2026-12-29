"""The Live page's calls: what shows while one is being answered, how it ends, and that it never costs an answer."""
import json

import pytest

from aj_llm_layer.gateway import ErrorKind, Message
from aj_llm_layer.gateway.live import LOST, RECENT, LiveCalls
from aj_llm_layer.gateway.responses import ResponsesService

from .test_responses import build
from .test_router import Clock, Fake
from .test_tools_streaming import ask as ask_stream, gateway as stream_gateway
from .test_usage import SECRET, ask, gateway


def seen(gw):
    return gw.live.snapshot(gw.usage)


class Watching(Fake):
    """Looks at the Live page from inside the provider: the moment a model is answering."""
    def watch(self, gw):
        self.gw, self.saw = gw, []
        gw._providers[self.name] = self
        return self

    def complete(self, request, model):
        self.saw.append(seen(self.gw)["active"])
        return super().complete(request, model)


def test_a_call_shows_while_it_is_answered_and_then_as_done():
    gw, _, _ = gateway()
    first = Watching("openai", []).watch(gw)
    out = gw.complete(ask(purpose="invoice_coding"), app="calibre")
    [[now]] = first.saw
    assert (now["app"], now["purpose"], now["provider"], now["model"], now["tried"]) == \
        ("calibre", "invoice_coding", "openai", out.model, [])
    after = seen(gw)
    assert after["active"] == [] and after["busiest"] == [{"provider": "openai", "model": out.model, "calls": 1}]
    [done] = after["done"]
    assert done["id"] == now["id"] and done["ok"] and not done["error"] and done["model"] == out.model


def test_a_takeover_names_the_model_that_failed_and_why():
    gw, _, _ = gateway()
    Watching("openai", [ErrorKind.QUOTA]).watch(gw)
    second = Watching("anthropic", []).watch(gw)
    out = gw.complete(ask(), app="calibre")
    [[now]] = second.saw
    assert out.provider == now["provider"] == "anthropic"
    assert [t["outcome"] for t in now["tried"]] == ["quota"] and now["tried"][0]["model"] != now["model"]
    assert seen(gw)["done"][0]["fallback"] is True


def test_asking_the_same_model_again_is_not_a_takeover():
    gw, _, _ = gateway()
    first = Watching("openai", [ErrorKind.TIMEOUT]).watch(gw)
    gw.complete(ask(), app="calibre")
    assert [a["tried"] for [a] in first.saw] == [[], []]


def test_a_streamed_call_shows_and_hanging_up_ends_it_with_its_model():
    gw, _ = stream_gateway()
    events = gw.stream(ask_stream(), app="calibre")
    next(events)
    [now] = seen(gw)["active"]
    assert now["model"] == "gpt-test"
    events.close()
    after = seen(gw)
    assert after["active"] == [] and (after["done"][0]["error"], after["done"][0]["model"]) == ("stopped", "gpt-test")


def test_a_fault_of_ours_still_ends_the_call():
    gw, _, fakes = gateway()
    fakes["openai"].complete = lambda *a: 1 / 0
    with pytest.raises(ZeroDivisionError):
        gw.complete(ask(), app="calibre")
    after = seen(gw)
    assert after["active"] == [] and after["done"][0]["error"] == "internal" and after["done"][0]["model"]


def test_the_responses_endpoint_shows_too():
    gw, _ = build()
    ResponsesService(gw).respond({"input": "hello"}, app="aj_assistant", data_class="non_personal")
    after = seen(gw)
    assert after["active"] == [] and after["done"][0]["app"] == "aj_assistant" and after["done"][0]["ok"]


def test_nothing_that_was_said_is_shown():
    gw, _, _ = gateway()
    first = Watching("openai", []).watch(gw)
    gw.complete(ask(messages=(Message(role="user", content=SECRET),)), app="calibre")
    assert SECRET not in json.dumps([first.saw, seen(gw)])


def test_a_fault_in_the_live_page_never_costs_an_answer():
    gw, _, _ = gateway()
    gw.live._clock = lambda: 1 / 0
    assert gw.complete(ask(), app="calibre").text
    assert gw.usage.calls()[0]["ok"]


def test_old_calls_leave_and_a_lost_one_is_dropped():
    clock, (gw, _, _) = Clock(), gateway()
    live = LiveCalls(clock=clock)
    ended, lost = (live.start(app="a", purpose="general", family="writing") for _ in range(2))
    live.end(ended, provider="openai", model="m", error="", fallback=False, latency_ms=5)
    clock.now += RECENT + 1
    after = live.snapshot(gw.usage)
    assert after["done"] == after["busiest"] == [] and [c["id"] for c in after["active"]] == [lost]
    clock.now += LOST
    assert live.snapshot(gw.usage)["active"] == []


def test_a_restart_keeps_the_last_five_minutes_and_counts_nothing_twice():
    gw, clock, _ = gateway()
    for _ in range(3):
        gw.complete(ask(), app="calibre")
    clock.now += 10
    live = gw.live = LiveCalls(clock=clock)
    gw.complete(ask(), app="aj_assistant")
    for _ in range(2):
        after = live.snapshot(gw.usage)
        assert [c["app"] for c in after["done"]] == ["aj_assistant"] + ["calibre"] * 3
        assert after["busiest"][0]["calls"] == 4
