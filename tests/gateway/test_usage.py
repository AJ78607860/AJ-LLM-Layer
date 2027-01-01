"""The per-platform usage ledger: what is counted, what is kept, and what never is. All data is made up."""
import json
import os
import subprocess
import tempfile
import time

import pytest

from aj_llm_layer.gateway import ErrorKind, Gateway, GatewayError, Message, load_config
from aj_llm_layer.gateway.appkeys import parse_app_keys
from aj_llm_layer.gateway.health import Add, MemoryStore, ProviderHealth, Put, RedisStore
from aj_llm_layer.gateway.providers import RawCompletion
from aj_llm_layer.gateway.providers.base import Delta
from aj_llm_layer.gateway.responses import ResponsesError, ResponsesService
from aj_llm_layer.gateway.types import Usage
from aj_llm_layer.gateway.usage import DAY, KEEP_TOTALS, UsageLedger, bucket, call_log_seconds, percentile

from .fakeredis_stub import FakeRedis
from .test_router import BASE_ENV, Clock, Fake, req

T0 = 1_797_525_600.0   # 17 Dec 2026, 16:40 UTC
TODAY = "2026-12-17"


def gateway(openai=(), anthropic=(), env=None, store=None):
    clock = Clock()
    clock.now = T0
    fakes = {"openai": Fake("openai", openai), "anthropic": Fake("anthropic", anthropic)}
    config = load_config({**BASE_ENV, **(env or {})})
    health = ProviderHealth(store or MemoryStore(), spend_limits=config.spend_limits, clock=clock)
    return Gateway(config, providers=fakes, retry_delay=0, clock=clock, wall_clock=clock, health=health), clock, fakes


def ask(**kw):
    kw.setdefault("data_class", "non_personal")
    kw.setdefault("task_family", "writing")
    return req(**kw)


def today(gw):
    return gw.usage.days([TODAY])[TODAY]


ROUTED = {"AJ_LLM_SELECTION": "routed"}


def test_an_answer_is_counted_for_its_app_model_and_family():
    gw, _, _ = gateway(env=ROUTED)
    out = gw.complete(ask(), app="ledgers_lab")
    row = today(gw)["ledgers_lab", out.provider, out.model]
    assert (row["calls"], row["in"], row["out"]) == (1, 1000, 500)
    assert row["cost"] == pytest.approx(out.cost_usd) and "failed" not in row and "fallback" not in row
    month = gw.usage.months(["2026-12"])["2026-12"]["ledgers_lab", out.provider, out.model, "writing"]
    assert month["calls"] == 1 and month["tier:standard"] == 1 and month["sel:untested"] == 1
    assert gw.usage.detail([TODAY])["ledgers_lab", "family"] == {"writing": 1}
    assert gw.usage.latest()["last"] == {"ledgers_lab": int(T0)}


def test_two_apps_are_kept_apart():
    gw, _, _ = gateway()
    for app in ("calibre", "calibre", "aj_assistant"):
        gw.complete(ask(), app=app)
    assert {k[0]: v["calls"] for k, v in today(gw).items()} == {"calibre": 2, "aj_assistant": 1}


def test_a_fallback_and_a_failure_say_so_and_why():
    gw, _, _ = gateway(openai=[ErrorKind.QUOTA])
    gw.complete(ask(), app="calibre")
    assert today(gw)["calibre", "anthropic", "claude-sonnet-5-5"]["fallback"] == 1
    gw, _, _ = gateway(openai=[ErrorKind.TIMEOUT] * 2, anthropic=[ErrorKind.RATE_LIMIT] * 3)
    with pytest.raises(GatewayError):
        gw.complete(ask(), app="calibre")
    row = today(gw)["calibre", "anthropic", "claude-sonnet-5-5"]
    assert row["failed"] == 1 and row["err:rate_limit"] == 1 and "cost" not in row
    call = gw.usage.calls()[0]
    assert call["ok"] is False and call["error"] == "rate_limit" and call["app"] == "calibre"


def test_a_call_nothing_could_take_is_counted_too():
    gw, _, _ = gateway(env={"AJ_LLM_PROVIDER_ORDER": "anthropic"})
    with pytest.raises(GatewayError):
        gw.complete(req(), app="calibre")   # personal data, and no approved provider
    assert today(gw)["calibre", "-", "-"]["err:not_configured"] == 1


def test_a_failed_check_bills_the_model_that_was_paid_and_counts_one_call():
    gw, _, fakes = gateway(env=ROUTED)
    replies = iter(["not json", '{"ok": true}'])
    for f in fakes.values():
        f.complete = lambda request, model: RawCompletion(text=next(replies), finish_reason="stop",
                                                          usage=Usage(input_tokens=1000, output_tokens=500))
    out = gw.complete(ask(json_mode=True), app="calibre")
    rows = today(gw)
    assert sum(r.get("calls", 0) for r in rows.values()) == 1
    assert sum(r["cost"] for r in rows.values()) == pytest.approx(out.cost_usd) and len(rows) == 2
    wrong = next(r for (_, _, m), r in rows.items() if m != out.model)
    assert wrong["graded"] == 1 and "correct" not in wrong
    assert gw.usage.calls()[0]["selection"] == "escalated"


def test_streamed_calls_are_counted_and_so_is_hanging_up():
    class Streams(Fake):
        def stream(self, request, model):
            yield Delta(kind="text", text="one ")
            yield Delta(kind="text", text="two")
            yield RawCompletion(text="one two", finish_reason="stop", usage=Usage(input_tokens=10, output_tokens=5))
    gw, _, _ = gateway()
    gw._providers["openai"] = Streams("openai", [])
    assert [e.type for e in gw.stream(ask(), app="calibre")][-1] == "done"
    events = gw.stream(ask(), app="calibre")
    next(events)
    events.close()
    row = today(gw)["calibre", "openai", "gpt-test"]
    assert row["calls"] == 2 and row["stopped"] == 1 and row["in"] > 10 and row["out"] == 5 + 1   # the cut one is estimated
    stopped = [c for c in gw.usage.calls() if c["error"] == "stopped"]
    assert len(stopped) == 1 and sum(r.get("failed", 0) for r in today(gw).values()) == 0


def test_an_unexpected_fault_is_still_counted():
    gw, _, fakes = gateway()
    fakes["openai"].complete = lambda *a: 1 / 0
    with pytest.raises(ZeroDivisionError):
        gw.complete(ask(), app="calibre")
    assert sum(r.get("err:internal", 0) for r in today(gw).values()) == 1


def test_the_responses_endpoint_counts_answers_and_failures():
    class Posts:
        def __init__(self, fail=False):
            self.fail = fail

        def post(self, path, payload, timeout):
            if self.fail:
                from aj_llm_layer.gateway import ProviderError
                raise ProviderError(ErrorKind.QUOTA, "openai", "scripted")
            return {"output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}],
                    "usage": {"input_tokens": 20, "output_tokens": 4}, "status": "completed"}
    gw, _, _ = gateway(env={"AJ_LLM_PROVIDER_ORDER": "openai"})
    gw._providers = {"openai": Posts()}
    ResponsesService(gw).respond({"input": "hello there"}, app="aj_assistant", data_class="personal")
    gw._providers = {"openai": Posts(fail=True)}
    with pytest.raises(ResponsesError):
        ResponsesService(gw).respond({"input": "hello there"}, app="aj_assistant", data_class="personal")
    row = today(gw)["aj_assistant", "openai", "gpt-mini"]   # small talk goes to the fast tier
    assert (row["calls"], row["failed"], row["err:quota"], row["in"]) == (2, 1, 1, 20)
    gw.health.reset("openai")
    gw._providers = {"openai": None}   # a fault of ours
    with pytest.raises(AttributeError):
        ResponsesService(gw).respond({"input": "hello there"}, app="aj_assistant", data_class="personal")
    assert sum(r.get("err:internal", 0) for r in today(gw).values()) == 1


def test_a_grade_lands_on_the_day_of_the_call_and_on_its_row():
    gw, clock, _ = gateway()
    out = gw.complete(ask(), app="calibre")
    clock.now += 2 * DAY
    gw.feedback(out.call_id, True, app="calibre")
    row = today(gw)["calibre", out.provider, out.model]
    assert row["graded"] == 1 and row["correct"] == 1
    assert gw.usage.days(["2026-12-19"])["2026-12-19"] == {}
    assert gw.usage.calls()[0]["correct"] is True


def test_forced_calls_are_told_apart_from_chosen_ones():
    gw, _, _ = gateway(env=ROUTED)
    gw.complete(ask(model="gpt-6.2-sol", providers=("openai",)), app="ledgers_lab")
    gw.complete(ask(), app="calibre")
    assert gw.usage.detail([TODAY])["ledgers_lab", "sel"] == {"pinned": 1}
    month = gw.usage.months(["2026-12"])["2026-12"]
    assert not any(k[0] == "ledgers_lab" and v.get("picked") for k, v in month.items())   # not routing's choice
    assert sum(v.get("picked", 0) for v in month.values()) == 1
    assert set(gw.usage.latest()["decisions"]) == {"calibre"}


SECRET = "SECRET-prompt-text"


def test_no_prompt_answer_or_free_text_is_ever_stored():
    store = MemoryStore()
    gw, _, _ = gateway(store=store, anthropic=[ErrorKind.BAD_REQUEST], env=ROUTED)
    request = ask(messages=(Message(role="user", content=SECRET),), system=SECRET, purpose="secret_purpose")
    out = gw.complete(request, app="calibre")
    gw.feedback(out.call_id, True, app="calibre")
    kept = json.dumps([store._rows, store._values, store._hashes], default=str)
    assert "from openai" not in kept and "from anthropic" not in kept   # what the fakes answer
    assert SECRET not in kept
    assert set(gw.usage.calls()[0]) - {"tries"} == {"id", "app", "family", "tier", "personal", "selection", "first_pick", "provider",
                                        "model", "ok", "fallback", "error", "latency_ms", "correct", "at", "tokens_in",
                                        "tokens_out", "cost_usd", "own_ms", "tools_sent", "tools_used", "purpose", "data_class"}
    assert gw.usage.calls()[0]["purpose"] == "secret_purpose"     # a label of a-z, 0-9 and _, for the owner's call log


def test_a_broken_store_never_stops_an_answer():
    class Broken(MemoryStore):
        def apply(self, *a):
            raise RuntimeError("down")

        def read_many(self, keys):
            raise RuntimeError("down")
    gw, _, _ = gateway(store=Broken())
    out = gw.complete(ask(), app="calibre")
    assert out.text and gw.feedback(out.call_id, True, app="calibre")["recorded"]


def test_failed_sign_ins_are_written_at_most_once_a_second():
    writes = []

    class Counting(MemoryStore):
        def apply(self, adds, sets=()):
            writes.append(adds)
            super().apply(adds, sets)
    clock = Clock()
    clock.now = T0
    ledger = UsageLedger(Counting(), clock=clock)
    for _ in range(500):
        ledger.sign_in_failed("calibre")
    ledger.sign_in_failed(None)
    assert len(writes) == 1
    assert ledger.failed_sign_ins([TODAY]) == {"calibre": 500, "?": 1}


def test_totals_are_kept_for_over_13_months_and_calls_for_30_days():
    assert KEEP_TOTALS >= 397 * DAY
    client = FakeRedis()
    kept = {}
    client.expire = lambda key, seconds: kept.__setitem__(key.split(":", 3)[3], seconds)
    gw, _, _ = gateway(store=RedisStore(client, environment="test"))
    gw.complete(ask(), app="calibre")
    assert kept[f"use:day:{TODAY}"] == kept["use:month:2026-12"] == KEEP_TOTALS
    assert kept[f"use:calls:{TODAY}"] == 30 * DAY


def test_calls_older_than_30_days_are_not_returned():
    gw, clock, _ = gateway()
    gw.complete(ask(), app="calibre")
    assert len(gw.usage.calls()) == 1 and gw.usage.calls(app="other") == []
    clock.now += 30 * DAY + 1
    assert gw.usage.calls() == []


@pytest.mark.parametrize("setting, days", [("", 30), ("7", 7), ("400", 400), ("0", 30), ("401", 30), ("soon", 30)])
def test_the_owner_can_choose_how_long_calls_are_kept(setting, days):
    assert call_log_seconds({"AJ_LLM_CALL_LOG_DAYS": setting}) == days * DAY


def test_redis_and_memory_agree_and_an_outage_is_reported():
    client = FakeRedis()
    for store in (MemoryStore(), RedisStore(client)):
        store.apply([Add("k", {"a": 1.5}, 60), Add("k", {"a": 1.0, "b": 2.0}, 60)],
                    [Put("t", "x", "first", 60, True), Put("t", "x", "second", 60, True), Put("t", "y", "v", 60)])
        assert [{f: float(v) for f, v in store.read_many(["k"])[0].items()}] == [{"a": 2.5, "b": 2.0}]
        assert store.read_many(["t", "none"]) == [{"x": "first", "y": "v"}, {}]
    client.pipeline = lambda **k: 1 / 0
    store.apply([Add("k", {"a": 1.0}, 60)])
    assert store.describe() == {"kind": "redis", "ok": False}


def test_real_redis_keeps_the_ledger():
    executable = os.getenv("AJ_TEST_REDIS_SERVER")
    if not executable:
        pytest.skip("set AJ_TEST_REDIS_SERVER to run against a real, disposable Redis")
    redis = pytest.importorskip("redis")
    with tempfile.TemporaryDirectory(prefix="aju-", dir="/tmp") as folder:
        sock = folder + "/r.sock"
        proc = subprocess.Popen([executable, "--port", "0", "--unixsocket", sock, "--dir", folder, "--save", ""],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            client = redis.Redis(unix_socket_path=sock)
            for _ in range(200):
                try:
                    if client.ping():
                        break
                except redis.RedisError:
                    time.sleep(.01)
            gw, _, _ = gateway(store=RedisStore(client, environment="test"))
            out = gw.complete(ask(), app="calibre")
            gw.feedback(out.call_id, True, app="calibre")
            other, _, _ = gateway(store=RedisStore(client, environment="test"))   # another worker, or after a restart
            row = today(other)["calibre", out.provider, out.model]
            assert row["calls"] == 1 and row["correct"] == 1 and other.usage.calls()[0]["correct"] is True
            assert client.ttl(f"aj-llm:gateway:test:use:day:{TODAY}") > 397 * DAY
        finally:
            proc.terminate()
            proc.wait(timeout=5)


def test_percentiles_from_buckets_are_close_to_the_real_ones():
    times = [200 + 13 * i for i in range(1000)]
    buckets = {}
    for t in times:
        buckets[bucket(t)] = buckets.get(bucket(t), 0) + 1
    for q in (.5, .95):
        assert percentile(buckets, q) == pytest.approx(sorted(times)[int(q * 1000)], rel=.07)
    assert percentile({}, .5) is None and bucket(10 ** 9) == bucket(10 ** 10)


# -- keys ------------------------------------------------------------------------------
GOOD = "k" * 40
RANDOM = "q7Zp2Lx9Vb4Nc8Rt1Wm5Ks3Hd6Jf0Gy2Ta"     # made up, shaped like a real key


@pytest.mark.parametrize("entry, app, why", [
    ("treasury_bot:short", "treasury_bot", "shorter than 32"), (f"app:{'é' * 40}", "app", "plain ASCII"),
    (f"app:{'k' * 20} {'k' * 20}", "app", "space or line break"), (f"good:{GOOD}", "good", "listed twice"),
    (RANDOM, None, "no `app:`"), (f"{RANDOM}:", None, "swapped"), (f":{RANDOM}", None, "no `app:`"),
    (f"{RANDOM}:calibre", None, "swapped"), (f"{RANDOM}:{RANDOM}", None, "swapped"),
    (f"{RANDOM[:20]}:calibre", None, "shorter than 32"), ("9f3a1c7be2d4:x", None, "shorter than 32")])
def test_a_skipped_entry_says_why_and_never_shows_a_key(entry, app, why):
    keys, skipped = parse_app_keys(f"good:{GOOD},{entry}")
    assert keys == {"good": GOOD} and len(skipped) == 1
    assert skipped[0].entry == 2 and skipped[0].app == app and why in skipped[0].why
    assert entry[:12] not in repr(skipped) or app
    assert RANDOM[:12] not in repr(skipped)


def test_app_budgets_ignore_only_what_is_wrong():
    env = {"AJ_LLM_APP_BUDGETS": '{"calibre": 420, "bad": "lots", "zero": 0, "yes": true, "sandbox": 5.5}'}
    assert load_config(env).app_budgets == {"calibre": 420.0, "sandbox": 5.5}
    assert load_config({"AJ_LLM_APP_BUDGETS": "not json"}).app_budgets == {}
    assert load_config({"AJ_LLM_APP_BUDGETS": "[1]"}).app_budgets == {}


def test_finding_calls_keeps_to_the_days_and_filters_asked_for():
    gw, _, _ = gateway()
    for app, purpose in (("calibre", "invoice_coding"), ("calibre", "bank_match"), ("quadrahelm", "invoice_coding")):
        gw.complete(ask(purpose=purpose), app=app)
    find = lambda **k: gw.usage.find(since=0, **k)
    assert find()["matched"] == 3 and find(app="calibre")["matched"] == 2 and find(limit=1)["matched"] == 3
    assert find(text="Invoice coding")["matched"] == 2 and find(text="calibre invoice")["matched"] == 1 and find(text="bank-match")["matched"] == 1
    assert find(answered=False)["matched"] == 0 and find(min_cost=99)["matched"] == 0
    assert find()["cost"] == pytest.approx(sum(c["cost_usd"] or 0 for c in find()["calls"]))
    assert gw.usage.find(since=T0 + 1)["matched"] == 0
