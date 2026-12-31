"""Values the dashboard looks at are read again in one trip to Redis, so nothing queues behind hundreds of reads."""
import time

from aj_llm_layer.gateway.health import RedisStore
from .fakeredis_stub import FakeRedis

P = "aj-llm:gateway:default:"


class Counting(FakeRedis):
    """Counts trips to Redis, and holds them up while `busy` is set."""
    trips = 0
    busy = 0.0

    def hgetall(self, key):
        if key.endswith("broken"):
            raise ValueError("wrong type")
        return super().hgetall(key)

    def pipeline(self, transaction=True):
        self.trips += 1
        time.sleep(self.busy)
        return super().pipeline(transaction)


def grown_old(redis, *names):
    store = RedisStore(redis, remember=.05)
    for name in names:
        store.hgetall(name)
    time.sleep(.06)
    return store


def test_old_values_are_read_again_in_one_trip():
    redis, names = Counting(), [f"ev:{i}" for i in range(300)]
    for name in names:
        redis.hincrbyfloat(P + name, "calls", 1)
    store = grown_old(redis, *names)
    for name in names:
        redis.hincrbyfloat(P + name, "calls", 1)            # another copy of the Layer
    redis.trips = 0
    assert all(store.hgetall(n) == {"calls": 1.0} for n in names)       # answered from memory at once
    store.flush()
    assert redis.trips <= 3                                 # a few if the thread starts before the last is asked for
    assert all(store.hgetall(n) == {"calls": 2.0} for n in names)


def test_a_write_is_never_forgotten_by_a_read_that_came_before_it():
    redis = Counting()
    store = grown_old(redis, "a", "b")
    redis.busy = .02
    store.push_capped("other", 1.0, 5)                      # keeps the thread busy
    store.hgetall("a")                                      # opens a batch
    store.hincr("b", "calls", 1)
    store._memo["b"] = (store._memo["b"][0], 0.0)           # old again, after the write
    assert store.hgetall("b") == {"calls": 1.0}
    store.flush()
    assert store.hgetall("b") == {"calls": 1.0}


def test_one_unreadable_value_doesnt_spoil_the_others():
    redis = Counting()
    store = grown_old(redis, "a", "broken", "c")
    redis.hincrbyfloat(P + "c", "calls", 4)
    for name in ("a", "broken", "c"):
        store.hgetall(name)
    store.flush()
    assert store.hgetall("c") == {"calls": 4.0} and store.hgetall("broken") == {}
