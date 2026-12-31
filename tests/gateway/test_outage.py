"""Redis goes away for a while: nothing recorded meanwhile is lost, and nothing is counted twice."""
import time

import pytest

from aj_llm_layer.gateway import health
from aj_llm_layer.gateway.evidence import EvidenceLedger
from aj_llm_layer.gateway.health import Add, Put, RedisStore

from .fakeredis_stub import FakeRedis


class Flaky(FakeRedis):
    """Refuses everything while `away` is set."""
    away: Exception | None = None

    def pipeline(self, transaction=True):
        if self.away:
            raise self.away
        return super().pipeline(transaction)

    def get(self, key):
        if self.away:
            raise self.away
        return super().get(key)

    def set(self, key, value, ex=None):
        if self.away:
            raise self.away
        return super().set(key, value, ex)

    def hgetall(self, key):
        if self.away:
            raise self.away
        return super().hgetall(key)


@pytest.fixture
def redis(monkeypatch):
    monkeypatch.setattr(health, "TRY_AGAIN", .02)
    return Flaky()


def until(true, seconds=3.0):
    ends = time.monotonic() + seconds
    while not true() and time.monotonic() < ends:
        time.sleep(.01)
    assert true()


def test_what_happened_during_an_outage_is_written_when_redis_is_back(redis):
    store = RedisStore(redis, environment="t", remember=.01)
    ledger = EvidenceLedger(store, catalog_version="t")

    def call(cost):
        ledger.record_attempt("coding", "m", ok=True, timeout=False, latency_ms=100, cost_usd=cost)
        store.apply([Add("use:day:1", {"calls": 1.0}, 60)], [Put("use:log", str(cost), "row", 60)])
        store.add_spend("openai", "2026-12", cost)
    call(1.0)
    store.flush()
    redis.away = ConnectionError("gone")
    call(2.0)
    call(4.0)
    store.flush()
    assert store.describe()["ok"] is False and store.describe()["waiting"] > 0
    assert store.read_many(["use:day:1"])[0]["calls"] == "2.0"        # this process's own, while Redis is away
    redis.away = None
    until(lambda: "waiting" not in store.describe())                    # by itself, with no new call to prompt it
    assert store.read_many(["use:day:1", "use:log"]) == [{"calls": "3.0"}, {"1.0": "row", "2.0": "row", "4.0": "row"}]
    row = redis.hgetall("aj-llm:gateway:t:ev:coding:m")
    assert float(row[b"calls"]) == 3 and float(row[b"cost"]) == 7
    assert redis.data["aj-llm:gateway:t:spend:openai:2026-12"] == 7
    assert store.describe() == {"kind": "redis", "ok": True}


def test_a_write_redis_will_never_take_doesnt_hold_up_the_rest(redis):
    store = RedisStore(redis, remember=.01)
    redis.away = type("ResponseError", (Exception,), {})("wrong type")
    store.put("a", "1", 60)
    store.flush()
    redis.away = None
    store.put("b", "2", 60)
    store.flush()
    assert list(redis.data) == ["aj-llm:gateway:default:b"]


def test_only_so_much_is_kept(redis, monkeypatch):
    monkeypatch.setattr(health, "MOST_HELD", 3)
    store = RedisStore(redis, remember=.01)
    redis.away = TimeoutError()
    for i in range(9):
        store.put(str(i), "x", 60)
    store.flush()
    assert store.describe()["waiting"] == 3
    redis.away = None
    until(lambda: "waiting" not in store.describe())
    assert [k[-1] for k in redis.data] == ["0", "1", "2"]
