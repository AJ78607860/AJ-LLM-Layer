"""Calls that go wrong slowly, partly or at the wrong moment: time limits, cut-off streams, rate limits, full slots."""
import json
import os
import shutil
import subprocess
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from aj_llm_layer.api import app
from aj_llm_layer.gateway import (ErrorKind, Gateway, GatewayError, Message, ProviderError, SelectorSettings, ToolCall,
                                  ToolResult, load_config)
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway import router as gateway_router
from aj_llm_layer.gateway.evidence import EvidenceLedger
from aj_llm_layer.gateway.app_limits import AppLimits
from aj_llm_layer.gateway.health import Add, MemoryStore, ProviderHealth, Put, RedisStore, moved
from aj_llm_layer.gateway.providers import AnthropicProvider, OpenAIProvider, RawCompletion
from aj_llm_layer.gateway.providers.base import post_json
from aj_llm_layer.gateway.responses import ResponsesError, ResponsesService
from aj_llm_layer.gateway.selector import estimated_input_tokens
from aj_llm_layer.gateway.types import Usage

from .fakeredis_stub import FakeRedis
from .test_http_and_client import AJ_KEY, BODY, auth, setup  # noqa: F401
from .test_responses import build
from .test_router import BASE_ENV, Clock, Fake, req
from .test_tools_streaming import CASH


def web(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def gateway(openai, anthropic=None, env=None, **kw):
    clock = Clock()
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds
    fakes = {"openai": openai, "anthropic": anthropic or Fake("anthropic", [])}
    gw = Gateway(load_config({**BASE_ENV, **(env or {})}), providers=fakes, clock=clock, wall_clock=clock, sleep=sleep, **kw)
    return gw, clock, waits


def ask(**kw):
    return req(data_class="non_personal", **kw)


# ---- one time limit for the whole call -------------------------------------------------------------

def test_a_call_stops_trying_models_once_the_app_has_given_up():
    class Slow(Fake):
        def complete(self, request, model):
            self.calls.append(request.timeout_seconds)
            clock.now += request.timeout_seconds
            raise ProviderError(ErrorKind.TIMEOUT, self.name)
    slow, other = Slow("openai", []), Slow("anthropic", [])
    gw, clock, _ = gateway(slow, other)
    began = clock.now
    with pytest.raises(GatewayError) as failed:
        gw.complete(ask())
    assert failed.value.kind is ErrorKind.TIMEOUT
    assert clock.now - began <= gateway_router.REQUEST_BUDGET
    assert slow.calls[0] == 60 and slow.calls[1] < 60 and other.calls == []


def test_an_answer_that_drips_in_is_cut_off_at_the_timeout():
    def drip():
        for _ in range(100):
            time.sleep(.02)
            yield b" "
    client = web(lambda r: httpx.Response(200, content=drip()))
    t0 = time.monotonic()
    with pytest.raises(ProviderError) as failed:
        post_json(client, "openai", "https://x.test", headers={}, body={}, timeout=.1, classify=None)
    assert failed.value.kind is ErrorKind.TIMEOUT and time.monotonic() - t0 < 1


# ---- too many requests -----------------------------------------------------------------------------

def test_a_rate_limit_is_waited_out_when_nobody_else_may_answer():
    only = Fake("openai", [ErrorKind.RATE_LIMIT])
    gw, _, waits = gateway(only)
    assert gw.complete(req(data_class="personal")).provider == "openai"     # personal data: OpenAI alone is approved
    assert len(only.calls) == 2 and len(waits) == 1 and waits[0] < 3


def test_a_rate_limit_moves_on_at_once_when_someone_else_can_answer():
    gw, _, waits = gateway(Fake("openai", [ErrorKind.RATE_LIMIT]))
    assert gw.complete(ask()).provider == "anthropic" and waits == []


def test_the_next_call_waits_for_a_short_pause_and_a_long_one_says_when_to_return():
    gw, clock, waits = gateway(Fake("openai", []))
    gw.health.record_failure("openai", ErrorKind.RATE_LIMIT)
    assert gw.complete(req(data_class="personal")).provider == "openai" and len(waits) == 1
    gw.health.record_failure("openai", ErrorKind.RATE_LIMIT, retry_after=60)
    with pytest.raises(GatewayError) as failed:
        gw.complete(req(data_class="personal"))
    assert failed.value.kind is ErrorKind.RATE_LIMIT and round(failed.value.retry_after) == 60 and len(waits) == 1


@pytest.mark.parametrize("headers, seconds", [({"retry-after": "7"}, 7), ({"retry-after-ms": "1500"}, 1.5),
                                              ({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, None), ({}, None)])
def test_the_providers_own_wait_is_read(headers, seconds):
    provider = OpenAIProvider("k", client=web(lambda r: httpx.Response(429, json={}, headers=headers)))
    for call in (lambda: provider.complete(req(), "m"), lambda: list(provider.stream(req(), "m"))):
        with pytest.raises(ProviderError) as failed:
            call()
        assert failed.value.kind is ErrorKind.RATE_LIMIT and failed.value.retry_after == seconds


# ---- a model's record ------------------------------------------------------------------------------

def test_our_own_account_trouble_never_counts_against_a_model():
    for kind in (ErrorKind.QUOTA, ErrorKind.AUTH, ErrorKind.RATE_LIMIT, ErrorKind.TOO_COSTLY):
        gw, _, _ = gateway(Fake("openai", [kind]))
        gw.complete(ask(task_family="writing"))
        assert gw.ledger.summary("writing", "gpt-test")["calls"] == 0, kind
    gw, _, _ = gateway(Fake("openai", [ErrorKind.NOT_CONFIGURED]))
    gw.complete(ask(task_family="writing"))
    assert gw.ledger.summary("writing", "gpt-test")["failure_rate"] == 1


def test_an_old_outage_stops_counting():
    ledger = EvidenceLedger(MemoryStore(), catalog_version="t")
    ledger.grade("writing", "m", True)

    def tries(n, ok):
        for _ in range(n):
            ledger.record_attempt("writing", "m", ok=ok, timeout=False, latency_ms=1, cost_usd=None)
    tries(20, False)
    tries(20, True)
    assert ledger.evidence("writing", "m").failure_rate == .5
    tries(200, True)
    assert ledger.evidence("writing", "m").failure_rate == 0 == ledger.summary("writing", "m")["failure_rate"]


# ---- JSON ------------------------------------------------------------------------------------------

class Says(Fake):
    def __init__(self, name, text):
        super().__init__(name, [])
        self.text = text

    def complete(self, request, model):
        self.calls.append(model)
        return RawCompletion(text=self.text, finish_reason="stop", usage=Usage(input_tokens=1, output_tokens=1))


def test_json_in_a_code_fence_is_right_and_comes_back_without_the_fence():
    says = Says("openai", '```json\n{"a": 1}\n```\n')
    gw, _, _ = gateway(says)
    out = gw.complete(ask(json_mode=True, task_family="writing"))
    assert json.loads(out.text) == {"a": 1} and len(says.calls) == 1
    assert gw.ledger.summary("writing", "gpt-test")["graded"] == 0
    gw, _, _ = gateway(Says("openai", "```json\nnot json\n```"))
    gw.complete(ask(json_mode=True, task_family="writing"))
    assert gw.ledger.summary("writing", "gpt-test")["graded"] == 1


def test_openai_json_mode_always_says_the_word():
    provider = OpenAIProvider("k")
    plain = provider.body(req(system="be brief", json_mode=True), "m")["messages"]
    assert [m["role"] for m in plain] == ["system", "system", "user"] and "JSON" in plain[1]["content"]
    said = provider.body(req(system="Reply in JSON", json_mode=True), "m")["messages"]
    assert len(said) == 2


# ---- streams that stop early -----------------------------------------------------------------------

def sse(*events):
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)


CUT = [(OpenAIProvider, {"choices": [{"delta": {"content": "Half an"}}]}),
       (AnthropicProvider, {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Half an"}})]


@pytest.mark.parametrize("make, event", CUT)
def test_a_stream_that_is_cut_off_is_not_a_whole_answer(make, event):
    provider = make("k", client=web(lambda r: httpx.Response(200, content=sse(event))))
    seen = []
    with pytest.raises(ProviderError) as failed:
        for item in provider.stream(req(), "m"):
            seen.append(item)
    assert failed.value.kind is ErrorKind.UNAVAILABLE and [i.text for i in seen] == ["Half an"]


# ---- size and tool conversations -------------------------------------------------------------------

def tool_turn(call_id, content="42"):
    return (Message(role="user", content="cash?"),
            Message(role="assistant", tool_calls=(ToolCall(id=call_id, name="cash", arguments={}),)),
            Message(role="user", tool_results=(ToolResult(call_id=call_id, content=content),)))


def test_the_size_estimate_counts_tool_results_and_tool_definitions():
    small, big = ask(messages=tool_turn("a")), ask(messages=tool_turn("a", "x" * 300_000))
    assert estimated_input_tokens(big) - estimated_input_tokens(small) > 74_000
    assert estimated_input_tokens(ask(messages=tool_turn("a"), tools=(CASH,))) > estimated_input_tokens(small)


def test_a_tool_conversation_stays_on_the_model_that_asked():
    class Asks(Fake):
        def complete(self, request, model):
            self.calls.append(model)
            calls = () if request.messages[-1].tool_results else (ToolCall(id="t1", name="cash", arguments={}),)
            return RawCompletion(text="" if calls else "42", finish_reason="stop", tool_calls=calls, usage=Usage())
    for seed_first in range(12):        # equal prices are broken at random, so try many
        gw, _, _ = gateway(Asks("openai", []), Asks("anthropic", []), env={"AJ_LLM_SELECTION": "routed"},
                           settings=SelectorSettings(explore_rate=0))
        first = gw.complete(ask(tools=(CASH,)), app="a")
        then = gw.complete(ask(messages=tool_turn("t1"), tools=(CASH,)), app="a")
        assert (then.provider, then.model) == (first.provider, first.model)


# ---- /v1/responses refuses what it can't carry -----------------------------------------------------

@pytest.mark.parametrize("extra, param", [
    ({"tools": [{"type": "function"}]}, "tools[0].name"), ({"tools": ["x"]}, "tools"),
    ({"max_output_tokens": "many"}, "max_output_tokens"), ({"max_output_tokens": 0}, "max_output_tokens")])
def test_a_broken_field_is_named_not_a_crash(extra, param):
    gw, fakes = build()
    with pytest.raises(ResponsesError) as refused:
        ResponsesService(gw).respond({"input": "hi", **extra}, app="aj")
    assert refused.value.status == 400 and refused.value.param == param
    assert not fakes["openai"].sent and not fakes["anthropic"].sent


def test_a_very_long_chat_is_answered_or_refused_as_too_long():
    gw, fakes = build()
    long = [{"role": "user", "content": "a" * 250_000}, {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "b" * 250_000}]
    assert ResponsesService(gw).respond({"input": long}, app="aj")["output_text"]
    with pytest.raises(ResponsesError) as refused:
        ResponsesService(gw).respond({"input": "c" * 7_900_000}, app="aj")
    assert (refused.value.status, refused.value.code) == (400, "context_length_exceeded")


def test_responses_json_mode_says_the_word_in_the_input():
    gw, fakes = build()
    ResponsesService(gw).respond({"input": "hi", "text": {"format": {"type": "json_object"}}}, app="aj")
    path, body = fakes["openai"].sent[0]
    assert "JSON" in json.dumps(body["input"])


# ---- storage that hangs ----------------------------------------------------------------------------

def test_a_grade_does_not_wait_for_a_store_that_hangs():
    gate = threading.Event()

    class Hangs(FakeRedis):
        def __getattribute__(self, name):
            if name in ("hincrbyfloat", "lpush", "set", "pipeline", "get", "hgetall", "lrange") and not gate.is_set():
                time.sleep(.3)
            return super().__getattribute__(name)
    ledger = EvidenceLedger(RedisStore(Hangs(), environment="t", remember=60), catalog_version="t")
    told = []
    ledger.on_grade = lambda call_id, call, correct: told.append(correct)
    call_id = ledger.new_call(family="writing", model="m", provider="openai", app="a")
    for _ in range(20):
        ledger.record_attempt("writing", "m", ok=True, timeout=False, latency_ms=1, cost_usd=1.0)
    t0 = time.monotonic()
    ledger.grade_call(call_id, True, app="a")
    assert time.monotonic() - t0 < .6      # one read, never the 20 writes queued before it
    with pytest.raises(ValueError):
        ledger.grade_call(call_id, True, app="a")
    t0 = time.monotonic()
    ledger.store.read_many(["use:last"])
    assert time.monotonic() - t0 < 2
    gate.set()
    for _ in range(50):
        ledger.store.flush()
        if told:
            break
    assert told == [True]


def test_memory_forgets_values_when_they_expire(monkeypatch):
    store, now = MemoryStore(), time.time()
    store.put("call:1", "x", 10)
    assert store.fetch("call:1") == "x"
    monkeypatch.setattr(time, "time", lambda: now + 4000)
    assert store.fetch("call:1") is None
    store.put("call:2", "y", 10)
    assert list(store._values) == ["call:2"]


# ---- many slow calls -------------------------------------------------------------------------------

def test_slow_calls_leave_the_rest_of_the_service_free(setup, monkeypatch):  # noqa: F811
    monkeypatch.setattr(gateway_http, "MAX_CALLS", 45)
    monkeypatch.setattr(gateway_http, "_slots", None)
    release, inside = threading.Event(), threading.Semaphore(0)

    class Waits:
        def complete(self, request, *, app):
            inside.release()
            release.wait(20)
            raise GatewayError(ErrorKind.TIMEOUT, (), "slow")
    monkeypatch.setattr(gateway_http, "get_gateway", lambda: Waits())
    with TestClient(app) as client:
        calls = [threading.Thread(target=client.post, args=("/v1/complete",), kwargs={"json": BODY, "headers": auth(AJ_KEY)})
                 for _ in range(45)]
        try:
            for t in calls:
                t.start()
            for _ in calls:
                assert inside.acquire(timeout=10)
            t0 = time.monotonic()
            assert client.get("/healthz").status_code == 200
            full = client.post("/v1/complete", json=BODY, headers=auth(AJ_KEY))
            assert time.monotonic() - t0 < 2
            assert full.status_code == 503 and full.headers["retry-after"] == "5"
        finally:
            release.set()
            for t in calls:
                t.join(10)
    monkeypatch.setattr(gateway_http, "_slots", None)


def test_the_list_of_routes_is_not_public():
    assert TestClient(app).get("/openapi.json").status_code == 404


# ---- moving the history to another Redis -----------------------------------------------------------

@pytest.fixture
def two_redis(tmp_path):
    """Two real servers: the copy uses DUMP and RESTORE, which a stub can't stand in for."""
    server = os.environ.get("AJ_TEST_REDIS_SERVER") or shutil.which("redis-server")
    if not server:
        pytest.skip("no redis-server")
    import redis
    running, clients = [], []
    for name in ("old", "new"):
        where = tmp_path / f"{name}.sock"
        running.append(subprocess.Popen([server, "--port", "0", "--unixsocket", str(where), "--save", "", "--dir",
                                         str(tmp_path)], stdout=subprocess.DEVNULL))
        client = redis.Redis(unix_socket_path=str(where))
        for _ in range(100):
            try:
                client.ping()
                break
            except redis.ConnectionError:
                time.sleep(.05)
        clients.append(client)
    yield clients
    for process in running:
        process.kill()
        process.wait()


def test_the_history_moves_once_and_whole(two_redis):
    old, new = two_redis
    before = RedisStore(old, environment="staging")
    for n in range(450):
        before.put(f"call:{n}", "x", 1000)
    before.hincr("ev:writing:m", "calls", 7)
    before.push_capped("lat:writing:m", 12.0, 5)
    before.apply([Add("use:day:2026-12-30", {"a|calls": 3.0}, 5000)], [Put("use:last", "a", "9", 5000)])
    old.set("someone-else", "1")
    assert moved(old, new)
    after = RedisStore(new, environment="staging")
    assert after.hgetall("ev:writing:m") == {"calls": 7} and after.keys("ev:") == ["ev:writing:m"]
    assert after.get_list("lat:writing:m") == [12.0] and after.fetch("call:449") == "x"
    assert after.read_many(["use:day:2026-12-30", "use:last"]) == [{"a|calls": "3"}, {"a": "9"}]
    ours = RedisStore.PREFIX + "staging:"
    assert 0 < new.ttl(ours + "call:0") <= 1000 and 0 < new.ttl(ours + "use:last") <= 5000
    assert not new.exists("someone-else") and len(old.keys()) == len(new.keys())    # theirs stays, our marker is extra
    after.hincr("ev:writing:m", "calls", 1)
    assert moved(old, new) and after.hgetall("ev:writing:m") == {"calls": 8}        # a restart doesn't copy again


def test_production_can_start_from_what_staging_learned(two_redis):
    old, new = two_redis
    RedisStore(old, environment="staging").hincr("ev:accounting:m", "calls", 7)
    RedisStore(old, environment="other").hincr("ev:accounting:m", "calls", 99)
    assert moved(old, new, ("staging", "production"))
    after = RedisStore(new, environment="production")
    assert after.hgetall("ev:accounting:m") == {"calls": 7} and after.keys("ev:") == ["ev:accounting:m"]
    assert RedisStore(new, environment="staging").hgetall("ev:accounting:m") == {}
    assert RedisStore(old, environment="staging").hgetall("ev:accounting:m") == {"calls": 7}       # staging keeps its own


def test_a_copy_that_fails_keeps_the_old_store(two_redis):
    old, new = two_redis
    RedisStore(old, environment="staging").hincr("ev:writing:m", "calls", 7)
    new.config_set("maxmemory", "1")        # refuses every write, like a store that is full
    assert not moved(old, new)
    new.config_set("maxmemory", "0")
    assert moved(old, new) and RedisStore(new, environment="staging").hgetall("ev:writing:m") == {"calls": 7}


def test_production_takes_staging_learning_but_not_its_money_or_troubles(two_redis):
    old, new = two_redis
    staging, now = RedisStore(old, environment="staging"), time.time()
    staging.hincr("ev:accounting:m", "calls", 7)
    staging.put("judge:5:m", "8:0", 3600)
    AppLimits({"calibre": 100}, staging).settle("calibre", 0, 99)
    health = ProviderHealth(staging)
    health.record_failure("openai", ErrorKind.AUTH)
    health.add_spend("openai", 50)
    staging.apply([], [Put("credit:warned", "hello", "1", 3600), Put("use:calls:2026-12-30", "c", "{}", 3600)])
    assert moved(old, new, ("staging", "production"))
    after = RedisStore(new, environment="production")
    assert after.hgetall("ev:accounting:m") == {"calls": 7} and after.fetch("judge:5:m") == "8:0"
    assert AppLimits({"calibre": 100}, after).status("calibre")["left_usd"] == 100
    assert ProviderHealth(after, spend_limits={"openai": 40}).blocked("openai") is None
    assert len(list(new.scan_iter(match="*production:*"))) == 3      # those two and the index of names


def test_a_wrong_environment_name_copies_nothing_and_can_be_corrected(two_redis):
    old, new = two_redis
    RedisStore(old, environment="default").hincr("ev:writing:m", "calls", 7)
    assert not moved(old, new, ("staging", "production"))
    assert moved(old, new, ("default", "production"))
    assert RedisStore(new, environment="production").hgetall("ev:writing:m") == {"calls": 7}
