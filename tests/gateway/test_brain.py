"""The brain's own work, the tool counts and the delay the Layer adds. Everything here is made up; nothing is called."""
import json
import random
import threading
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aj_llm_layer.client import LLMClient
from aj_llm_layer.gateway import CompletionRequest, ErrorKind, Gateway, Message, ProviderError, load_config
from aj_llm_layer.gateway import brain as brain_module
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway import practice, prices
from aj_llm_layer.gateway.brain import Brain, BrainSettings
from aj_llm_layer.gateway.health import MemoryStore, ProviderHealth, RedisStore
from aj_llm_layer.gateway.insight import overview
from aj_llm_layer.gateway.providers import RawCompletion
from aj_llm_layer.gateway.responses.service import ResponsesService
from aj_llm_layer.gateway.types import ToolCall, ToolDef, Usage

from .fakeredis_stub import FakeRedis

NOW = 1_798_000_000.0
KEYS = {"OPENAI_API_KEY": "o", "ANTHROPIC_API_KEY": "a"}


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


class Pupil:
    """A company whose models answer the brain's questions, rightly or not."""
    def __init__(self, name, good=True):
        self.name, self.good, self.fail, self.seen = name, good, None, []

    def complete(self, request, model):
        self.seen.append((model, request))
        if self.fail:
            raise ProviderError(self.fail, self.name, "scripted")
        return RawCompletion(text=ANSWERS.get(request.messages[-1].content, "ready") if self.good else "no idea",
                             finish_reason="stop", usage=Usage(input_tokens=200, output_tokens=100))


ANSWERS = {}


@pytest.fixture(autouse=True)
def answers(monkeypatch):
    ANSWERS.clear()
    real = practice.question

    def remembered(*args):
        q = real(*args)
        ANSWERS[q.prompt] = json.dumps(q.answer) if q.json_mode else str(q.answer)
        return q
    monkeypatch.setattr(practice, "question", remembered)


def nothing(request):
    return httpx.Response(404)


def setup(usd=0.5, *, store=None, env=None, alert="", handler=nothing):
    clock, pupils = Clock(), {n: Pupil(n) for n in ("openai", "anthropic")}
    config = load_config({**KEYS, **(env or {})})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    gw = Gateway(config, providers=pupils, retry_delay=0, wall_clock=clock, http_client=client,
                 health=ProviderHealth(store or MemoryStore(), spend_limits=config.spend_limits, clock=clock))
    return gw, pupils, Brain(gw, BrainSettings(usd, alert), client=client, rng=random.Random(3)), clock


def ask(**kw):
    kw.setdefault("messages", (Message(role="user", content="hello"),))
    return CompletionRequest(**{"tier": "standard", "task_family": "conversation", "data_class": "non_personal", **kw})


# ---- questions ------------------------------------------------------------------------

@pytest.mark.parametrize("family", practice.MAKERS)
@pytest.mark.parametrize("tier", practice.LEVEL)
def test_every_question_knows_its_answer(family, tier):
    rng = random.Random(1)
    seen = {practice.question(family, tier, rng).prompt for _ in range(200)}
    assert len(seen) > 190                                   # nothing to learn by heart
    for _ in range(200):
        q = practice.question(family, tier, rng)
        text = json.dumps(q.answer) if q.json_mode else str(q.answer)
        assert q.right(text) and not q.right("") and not q.right("I don't know") and not q.right("{}")
        assert len(q.prompt) < 3000


def test_the_coding_answer_is_what_python_prints(capsys):
    for seed in range(60):
        q = practice.question("coding", random.Random(seed).choice(list(practice.LEVEL)), random.Random(seed))
        exec(q.prompt.split("\n\n")[1], {})                   # our own program, in a test: never a model's
        assert int(capsys.readouterr().out) == q.answer


def test_a_race_has_one_order_and_the_right_place_is_asked_for():
    for seed in range(60):
        q = practice.question("reasoning", "smart", random.Random(seed))
        after = {}
        for line in q.prompt.split("race. ")[1].split(". "):
            w = line.rstrip(".").split()
            if "just" in w:
                a, b = (w[0], w[4]) if w[3] == "before" else (w[4], w[0])
                after[a] = b
        first = (set(after) - set(after.values())).pop()
        order = [first]
        while order[-1] in after:
            order.append(after[order[-1]])
        place = int(q.prompt.split("finished ")[-1].split()[0])
        assert order[-place] == q.answer


@pytest.mark.parametrize("text,right", [("42", True), ("**42**.", True), ("1 + 41 = 42", True), ("42.0", True),
                                        ("41", False), ("forty-two", False), ("42 or 43", False)])
def test_wrapping_is_forgiven_but_a_wrong_number_is_not(text, right):
    assert practice.Question("", 42).right(text) is right


def test_json_answers_must_match_exactly():
    q = practice.Question("", {"a": 1})
    assert q.right('```json\n{"a": 1}\n```') and not q.right('{"a": "1"}') and not q.right('{"a": 1, "b": 2}')


# ---- practice --------------------------------------------------------------------------

def test_the_brain_teaches_itself_and_routing_follows():
    gw, pupils, brain, clock = setup(usd=100)
    pupils["anthropic"].good = False
    for _ in range(700):
        clock.now += 300
        brain.practice()
    rows = {r["model"]: r for r in gw.leaderboard("mathematics")["families"]["mathematics"]}
    assert all(rows[m.id]["self_tests"] >= 30 for m in gw.catalog.models if m.provider in pupils)
    for tier in ("fast", "standard", "smart"):
        first = gw.selector.shortlist(ask(tier=tier, task_family="mathematics"))[0]
        assert (first[0].provider, first[0].selection) == ("openai", "proven")
        assert all(c.selection != "proven" for c in first if c.provider == "anthropic")
    assert gw.ledger.models("financial_analysis") == [] and gw.ledger.models("conversation") == []
    learned = gw.usage.latest()["learned"]
    assert {e["kind"] for e in learned} >= {"proven", "poor"} and all(e["self_tests"] >= 30 for e in learned)


def test_real_grades_replace_self_tests():
    gw, _, _, _ = setup()
    for _ in range(40):
        gw.ledger.practised("coding", "gpt-6.2-sol", True, latency_ms=900, cost_usd=.001)
    assert gw.ledger.summary("coding", "gpt-6.2-sol")["self_tests"] == 40
    for _ in range(30):
        gw.ledger.grade("coding", "gpt-6.2-sol", False)
    row = gw.ledger.summary("coding", "gpt-6.2-sol")
    assert (row["self_tests"], row["graded"], row["correct"]) == (0, 30, 0)


def test_work_the_platforms_really_send_is_practised_first():
    gw, pupils, brain, _ = setup(usd=100)
    gw.complete(ask(task_family="extraction"), app="ledgers_lab")
    brain.practice()
    assert gw.ledger.models("extraction") and not gw.ledger.models("mathematics")


def test_the_brain_stops_at_its_own_daily_limit():
    gw, pupils, brain, clock = setup(usd=.2)
    for _ in range(200):
        clock.now += 60
        brain.practice()
        if clock.now // 86400 != NOW // 86400:
            break
    assert 0 < gw.usage.brain_day()["cost"] <= .2
    assert sum(gw.health.store.get_spend(p, gw.health.month()) for p in pupils) == pytest.approx(gw.usage.brain_day()["cost"])


def test_zero_switches_paid_work_off():
    gw, pupils, brain, _ = setup(usd=0)
    brain.checks()
    brain.practice()
    assert not pupils["openai"].seen and not pupils["anthropic"].seen


def test_a_failed_question_says_nothing_about_quality_and_is_not_repeated_at_once():
    gw, pupils, brain, clock = setup(usd=100)
    pupils["openai"].fail = ErrorKind.BAD_REQUEST
    for _ in range(40):
        clock.now += 300
        brain.practice()
    tried = [(m, r.task_family) for m, r in pupils["openai"].seen if not r.system]     # not as a judge
    assert tried and len(tried) == len(set(tried))
    assert not any(m.startswith("gpt") for f in practice.MAKERS for m in gw.ledger.models(f))


def test_a_call_too_large_for_the_account_does_not_stop_the_company():
    gw, pupils, brain, clock = setup(usd=100)
    pupils["openai"].fail = ErrorKind.TOO_COSTLY
    for _ in range(40):
        clock.now += 300
        brain.practice()
        assert not gw.health.blocked("openai")
    tried = [(m, r.task_family) for m, r in pupils["openai"].seen if not r.system]     # not as a judge
    assert len(tried) > 1 and len(tried) == len(set(tried))


def test_too_much_at_once_is_tried_again_within_the_day():
    gw, pupils, brain, clock = setup(usd=100)
    pupils["openai"].fail = ErrorKind.RATE_LIMIT
    for _ in range(40):
        clock.now += 300
        brain.practice()
    tried = [(m, r.task_family) for m, r in pupils["openai"].seen if not r.system]     # not as a judge
    assert len(tried) > len(set(tried))


def test_blocked_companies_are_left_alone():
    gw, pupils, brain, _ = setup(usd=100, env={"AJ_LLM_SPEND_LIMITS": '{"openai": 0}'})
    brain.checks()
    brain.practice()
    assert not pupils["openai"].seen and pupils["anthropic"].seen


def test_replicas_share_the_work():
    store = MemoryStore()
    a, b = setup(store=store), setup(store=store)
    a[2].checks()
    b[2].checks()
    a[2].practice()
    b[2].practice()
    assert a[1]["openai"].seen and not b[1]["openai"].seen and not b[1]["anthropic"].seen


# ---- hourly checks, alerts and the loop ------------------------------------------------------

def test_an_hourly_check_finds_an_empty_balance_and_a_top_up():
    gw, pupils, brain, clock = setup()
    pupils["openai"].fail = ErrorKind.QUOTA
    brain.checks()
    assert gw.health.blocked("openai") == "cooling_down:quota" and gw.health.blocked("anthropic") is None
    assert gw.status()["openai"]["last_check"]["error"] == "quota"
    pupils["openai"].fail = None
    brain.checks()
    assert len(pupils["openai"].seen) == 1                  # once an hour
    clock.now += 3600
    brain.checks()
    assert gw.health.blocked("openai") is None and gw.status()["openai"]["last_check"]["error"] == ""


def test_a_check_logs_which_companies_answered(caplog):
    gw, pupils, brain, _ = setup()
    pupils["openai"].fail = ErrorKind.QUOTA
    with caplog.at_level("WARNING"):
        brain.checks()
    assert "company_answered provider=anthropic" in caplog.text and "company_answered provider=openai" not in caplog.text


def test_every_model_is_asked_one_word_a_week_and_one_that_fails_again_next_day(caplog):
    gw, pupils, brain, clock = setup()
    ours = {m.id for m in gw.catalog.models if m.provider in pupils}
    bad, answer = "claude-opus-5-5", pupils["anthropic"].complete

    def complete(request, model):
        if model == bad:
            raise ProviderError(ErrorKind.NOT_CONFIGURED, "anthropic", "x")
        return answer(request, model)
    pupils["anthropic"].complete = complete
    with caplog.at_level("WARNING"):
        brain.checks()
    said = [r.getMessage() for r in caplog.records]
    assert {m for m in ours if any(f"company_answered provider={p} model={m} " in x for x in said for p in pupils)} == ours - {bad}
    assert sum("model_check_failed" in x and bad in x for x in said) == 1

    def asked():
        caplog.clear()
        with caplog.at_level("WARNING"):
            brain.checks()
        return [r.getMessage() for r in caplog.records]
    clock.now += 3600
    assert len([x for x in asked() if "company_answered" in x]) == len(pupils)        # only the hourly check
    clock.now += 86400
    gw.ledger.store.put(f"greeted:anthropic:{bad}", "", -1)      # a store's expiry runs on real time: the day is over
    pupils["anthropic"].complete = answer
    assert any(bad in x and "company_answered" in x for x in asked())
    assert gw.usage.brain_day()["cost"] < .01


def test_the_weekly_word_may_go_to_a_host_that_private_calls_avoid():
    gw, pupils, brain, _ = setup()
    asked, answer = [], pupils["openai"].complete
    pupils["openai"].complete = lambda request, model: asked.append(request) or answer(request, model)
    brain.checks()
    assert asked[-1].model_pool == "all" and asked[-1].data_class == "non_personal"


def test_each_alert_is_sent_once_and_holds_no_words(monkeypatch):
    sent = []

    def hook(request):
        sent.append(json.loads(request.content)["text"])
        return httpx.Response(200)
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", "calibre:" + "k" * 40)
    gw, pupils, brain, clock = setup(alert="https://hooks.example/x", handler=hook,
                                     env={"AJ_LLM_APP_BUDGETS": '{"calibre": 0.001}'})
    brain.alerts()
    assert len(sent) == 1 and "alerts are on" in sent.pop()
    gw.complete(ask(messages=(Message(role="user", content="SECRET"),)), app="calibre")
    pupils["openai"].fail = ErrorKind.QUOTA
    brain.checks()
    brain.alerts()
    brain.alerts()
    text = "\n".join(sent)
    assert len(sent) == len(set(sent)) == 3 and "SECRET" not in text
    assert "openai is out of credit" in text and "calibre has used 80%" in text and "calibre has used 100%" in text


@pytest.mark.parametrize("env,want", [({}, (.5, "")), ({"AJ_LLM_BRAIN_USD_PER_DAY": "0"}, (0, "")),
                                      ({"AJ_LLM_BRAIN_USD_PER_DAY": "lots"}, (0, "")),
                                      ({"AJ_LLM_BRAIN_USD_PER_DAY": "nan"}, (0, "")),
                                      ({"AJ_LLM_ALERT_URL": "http://plain.example"}, (.5, ""))])
def test_a_bad_setting_never_spends_or_sends(env, want):
    s = BrainSettings.from_env(env)
    assert (s.usd_per_day, s.alert_url) == want


def test_one_broken_job_does_not_stop_the_others(monkeypatch):
    gw, pupils, brain, _ = setup()
    monkeypatch.setattr(prices, "refresh", lambda *a: 1 / 0)
    brain.round()
    assert pupils["openai"].seen


def test_the_thread_starts_with_the_service_and_stops_with_it(monkeypatch):
    rounds = threading.Event()
    monkeypatch.setattr(brain_module, "FIRST", .01)
    monkeypatch.setattr(Brain, "round", lambda self: rounds.set())
    gw, *_ = setup()
    stop = brain_module.start(lambda: gw)
    assert rounds.wait(2)
    stop.set()
    for _ in range(100):
        if not any(t.name == "aj-llm-brain" for t in threading.enumerate()):
            return
        time.sleep(.02)
    raise AssertionError("still running")


# ---- prices ------------------------------------------------------------------------------------

def source(**models):
    rows = {f"filler-{i}": {"litellm_provider": "x", "mode": "chat"} for i in range(1100)}
    for name, (tin, tout) in models.items():
        rows[name.replace("_", "-").replace("--", ".")] = {
            "litellm_provider": "openai", "mode": "chat", "input_cost_per_token": tin / 1e6, "output_cost_per_token": tout / 1e6}
    return rows


def test_a_price_corrects_itself_but_a_checked_or_absurd_one_does_not():
    listed = source(gpt_6__1_terra=(1.5, 6), gpt_6__2_sol=(200, 900))
    gw, *_ = setup(handler=lambda r: httpx.Response(200, json=listed) if "litellm" in str(r.url) else httpx.Response(404))
    before = gw.catalog.get("gpt-6.2-sol")
    changes = prices.refresh(gw, gw.market._client, "2026-12-28")
    assert (gw.catalog.get("gpt-6.1-terra").input, gw.catalog.get("gpt-6.1-terra").output) == (1.5, 6)
    assert gw.selector.catalog is gw.catalog
    assert gw.catalog.get("gpt-6.2-sol") == before
    assert {c["model"]: c["used"] for c in changes} == {"gpt-6.1-terra": True, "gpt-6.2-sol": False}


def test_an_unreadable_price_list_changes_nothing():
    gw, *_ = setup(handler=lambda r: httpx.Response(200, json={"oops": 1}))
    before, listed = gw.catalog, gw.market.prices
    prices.refresh(gw, httpx.Client(transport=httpx.MockTransport(nothing)), "2026-12-28")
    assert gw.catalog is before and gw.market.prices is listed


# ---- models that keep failing --------------------------------------------------------------------

def test_three_failures_in_a_row_rest_a_model_and_one_answer_wakes_it():
    gw, _, _, clock = setup()
    top = gw.selector.shortlist(ask())[0][0]
    for _ in range(3):
        assert not gw.health.resting(top.provider, top.model)
        gw.health.note(top.provider, top.model, ErrorKind.TIMEOUT)
    order = gw.selector.shortlist(ask())[0]
    assert order[-1].model == top.model and order[-1].selection == "resting"
    clock.now += 601
    assert not gw.health.resting(top.provider, top.model)
    gw.health.note(top.provider, top.model, None)
    gw.health.note(top.provider, top.model, ErrorKind.TIMEOUT)
    assert not gw.health.resting(top.provider, top.model)


# ---- nothing waits for storage --------------------------------------------------------------------

class SlowRedis(FakeRedis):
    slow = 0.0

    def __getattribute__(self, name):
        if name in ("get", "set", "hgetall", "hincrbyfloat", "lpush", "lrange", "incrbyfloat", "pipeline"):
            time.sleep(type(self).slow)
        return super().__getattribute__(name)


def test_a_call_does_not_wait_for_a_slow_store_and_nothing_is_lost(monkeypatch):
    store = RedisStore(SlowRedis(), environment="t", remember=60)
    gw, *_ = setup(store=store)
    gw.complete(ask(), app="ledgers_lab")                           # the first call reads the evidence once
    monkeypatch.setattr(SlowRedis, "slow", .02)
    t0 = time.perf_counter()
    gw.complete(ask(), app="ledgers_lab")
    assert time.perf_counter() - t0 < .1                        # over 20 operations at 20 ms each
    monkeypatch.setattr(SlowRedis, "slow", 0.0)
    store.flush()
    fresh = RedisStore(store._r, environment="t")
    assert sum(fresh.hgetall(k)["calls"] for k in fresh.keys("ev:conversation:")) == 2


# ---- tools and delay ---------------------------------------------------------------------------------

def tool(name, **kw):
    return ToolDef(name=name, description="SECRET words", **kw)


class ToolUser(Pupil):
    def complete(self, request, model):
        time.sleep(.03)
        return RawCompletion(text="", finish_reason="tool_calls", usage=Usage(input_tokens=1000, output_tokens=10),
                             tool_calls=(ToolCall(id="1", name="find", arguments={"q": "SECRET question"}),))


def tool_gateway(calls=40):
    gw, *_ = setup()
    gw._providers.update({n: ToolUser(n) for n in ("openai", "anthropic")})
    for _ in range(calls):
        gw.complete(ask(tools=(tool("find"), tool("never"), tool("also_never"))), app="quadrahelm")
    return gw


def test_tools_sent_and_never_used_are_counted_without_their_words():
    gw = tool_gateway()
    o = overview(gw, apps=["quadrahelm", "calibre"])
    p = {x["id"]: x for x in o["platforms"]}
    t = p["quadrahelm"]["tools"]
    assert (t["calls"], t["per_call"], t["different"], t["unused"]) == (40, 3, 3, ["also_never", "never"])
    assert 0 < t["unused_tokens_per_call"] < t["tokens_per_call"] and p["calibre"]["tools"] is None
    step = next(s for s in o["plan"]["steps"] if s["kind"] == "drop_tools")
    assert (step["app"], step["unused"], step["different"], step["saving"]) == ("quadrahelm", 2, 3, None)
    store = gw.health.store
    assert "SECRET" not in json.dumps([store._rows, store._values, store._hashes], default=str)


def test_a_few_calls_are_not_enough_to_call_a_tool_unused():
    gw = tool_gateway(calls=5)
    assert overview(gw, apps=["quadrahelm"])["platforms"][0]["tools"]["unused"] == []


def test_the_layer_passes_a_platforms_tools_on_untouched_and_adds_none():
    gw, pupils, _, _ = setup()
    sent = (tool("find"), tool("never"))
    gw.complete(ask(tools=sent), app="quadrahelm")
    gw.complete(ask(), app="quadrahelm")
    seen = [r for p in pupils.values() for _, r in p.seen]
    assert sorted(len(r.tools) for r in seen) == [0, 2] and max(seen, key=lambda r: len(r.tools)).tools == sent


def test_the_layers_own_delay_leaves_out_the_wait_for_the_provider():
    row = tool_gateway(calls=10).usage.calls()[0]
    assert row["latency_ms"] >= 30 and row["own_ms"] < 15 and (row["tools_sent"], row["tools_used"]) == (3, 1)


def test_responses_calls_count_their_tools_too():
    gw, *_ = setup()

    class Api:
        def post(self, path, payload, timeout):
            return {"id": "r", "status": "completed", "usage": {"input_tokens": 5, "output_tokens": 5}, "output": [
                {"type": "web_search_call", "id": "w", "status": "completed"},
                {"type": "function_call", "id": "f", "call_id": "c", "name": "find", "arguments": "{}"}]}
    gw._providers = {"openai": Api()}
    gw.selector.available = {"openai"}
    body = {"model": "gpt-6.2-sol", "input": "hi", "tools": [
        {"type": "web_search_preview"}, {"type": "function", "name": "find", "parameters": {}},
        {"type": "function", "name": "never", "parameters": {}}]}
    ResponsesService(gw).respond(body, app="aj_assistant", data_class="non_personal")
    used = gw.usage.tool_use([time.strftime("%Y-%m-%d", time.gmtime(NOW))])["aj_assistant"]
    assert {n: int(r.get("used", 0)) for n, r in used.items()} == {"*": 0, "web_search": 1, "find": 1, "never": 0}


def test_a_platform_can_read_its_own_review_and_no_one_elses(monkeypatch):
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "true")
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", f"quadrahelm:{'q' * 40},calibre:{'c' * 40}")
    gateway_http.set_gateway(tool_gateway())
    api = FastAPI()
    api.include_router(gateway_http.router)
    http = TestClient(api)
    try:
        assert http.get("/v1/tools/review").status_code == 401
        mine = LLMClient("http://testserver", "q" * 40, client=http).tool_review()
        assert mine["unused"] == ["also_never", "never"] and mine["tools"]["find"]["used"] == 40
        assert LLMClient("http://testserver", "c" * 40, client=http).tool_review()["tools"] == {}
    finally:
        gateway_http.set_gateway(None)
