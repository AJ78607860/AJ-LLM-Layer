"""Provider health and credit awareness: keep calls away from providers that can't pay.

Two layers of protection:

1. **Reactive (always on).** When a provider says it is out of credits (or its key
   is rejected), it is benched. A repeat failure benches it for longer:
   10 min → 30 min → 2 h → 6 h. One successful call clears it. A rate limit benches it for
   as long as the provider asks, or for 2 s → 5 s → 10 s → 20 s where it doesn't say.
2. **Proactive (optional).** `AJ_LLM_SPEND_LIMITS='{"openai": 20, "anthropic": 50}'`
   (USD per calendar month, UTC). Spend is counted from token usage × `AJ_LLM_PRICES`.
   Once a provider reaches its limit it is skipped *before* it runs dry, so users
   never see the failed call. Set the limit a little under the prepaid balance.

3. **Models that keep failing rest.** Three failures in a row (timeouts, outages, "no such model") and a model goes
   to the back of the queue for 10 min → 30 min → 2 h → 6 h. One success clears it.

State is shared across workers and replicas when `AJ_LLM_STATE_REDIS_URL` is set,
otherwise kept in memory. If Redis is unreachable the gateway keeps working on
in-memory state; health tracking must never be the thing that stops a reply. Nor may it slow one down: the live
service (`build_store`) reads what it remembers and lets a background thread talk to Redis. Writes Redis couldn't take
are kept, in order, and written once it is back, unless the service itself restarts first.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, NamedTuple, Protocol

from .errors import ErrorKind

log = logging.getLogger("aj.llm_layer.gateway.health")

QUOTA_BACKOFF = (600.0, 1800.0, 7200.0, 21600.0)
BACKOFF = {ErrorKind.QUOTA: QUOTA_BACKOFF, ErrorKind.AUTH: QUOTA_BACKOFF,
           ErrorKind.RATE_LIMIT: (2.0, 5.0, 10.0, 20.0)}
LONGEST_RATE_LIMIT = 120.0  # seconds, whatever the provider asks for
STRUGGLING = frozenset({ErrorKind.TIMEOUT, ErrorKind.UNAVAILABLE, ErrorKind.NOT_CONFIGURED})
FAILURES_IN_A_ROW = 3
REMEMBER = 5.0            # seconds a value read from Redis is used before it is read again
MAX_WAITING = 10_000      # writes waiting for a Redis that has stopped answering; more are dropped
MOST_HELD = 30_000        # writes kept while Redis is away, about two thousand calls'; more are dropped
TRY_AGAIN = 2.0           # seconds between tries to reach a Redis that is away
LONGEST_FLUSH = 1.0       # seconds a reader waits for writes still on their way to Redis
MOST_VALUES = 50_000      # single values (call records) held in memory; the oldest go first


@dataclass(frozen=True)
class Bench:
    kind: ErrorKind
    until: float
    strikes: int
    since: float


class Add(NamedTuple):
    """Add each amount to its field of the hash `key`, and keep the hash for `ttl` seconds from now."""
    key: str
    amounts: dict[str, float]
    ttl: int


class Put(NamedTuple):
    """Set one text field of the hash `key`. With `keep_first`, an existing value is left alone."""
    key: str
    field: str
    value: str
    ttl: int
    keep_first: bool = False


class Store(Protocol):
    def get_bench(self, provider: str) -> Bench | None: ...
    def set_bench(self, provider: str, bench: Bench) -> None: ...
    def clear_bench(self, provider: str) -> None: ...
    def add_spend(self, provider: str, month: str, usd: float) -> float: ...
    def get_spend(self, provider: str, month: str) -> float: ...
    # generic primitives used by the evidence ledger
    def hincr(self, key: str, field: str, amount: float) -> None: ...
    def hgetall(self, key: str) -> dict[str, float]: ...
    def push_capped(self, key: str, value: float, cap: int) -> None: ...
    def get_list(self, key: str) -> list[float]: ...
    def put(self, key: str, value: str, ttl: int) -> None: ...
    def fetch(self, key: str) -> str | None: ...
    def keys(self, prefix: str) -> list[str]: ...
    # used by the usage ledger (usage.py): many counters in one round trip, each key with its own lifetime
    def apply(self, adds: "list[Add]", sets: "list[Put]" = ()) -> None: ...
    def read_many(self, keys: list[str]) -> list[dict[str, str]]: ...
    def describe(self) -> dict: ...
    def later(self, job: Callable[[], None]) -> None: ...   # work no reply should wait for


class MemoryStore:
    def __init__(self):
        self._bench: dict[str, Bench] = {}
        self._spend: dict[tuple[str, str], float] = {}
        self._hashes: dict[str, dict[str, float]] = {}
        self._lists: dict[str, list[float]] = {}
        self._values: dict[str, tuple[str, float]] = {}    # value, when it expires
        self._values_swept = 0.0
        self._rows: dict[str, dict[str, float | str]] = {}
        self._expires: dict[str, float] = {}
        self._swept = 0.0
        self._lock = threading.Lock()

    def get_bench(self, provider):
        with self._lock:
            return self._bench.get(provider)

    def set_bench(self, provider, bench):
        with self._lock:
            self._bench[provider] = bench

    def clear_bench(self, provider):
        with self._lock:
            self._bench.pop(provider, None)

    def add_spend(self, provider, month, usd):
        with self._lock:
            key = (provider, month)
            self._spend[key] = self._spend.get(key, 0.0) + usd
            return self._spend[key]

    def get_spend(self, provider, month):
        with self._lock:
            return self._spend.get((provider, month), 0.0)

    def hincr(self, key, field, amount):
        with self._lock:
            h = self._hashes.setdefault(key, {})
            h[field] = h.get(field, 0.0) + amount

    def hgetall(self, key):
        with self._lock:
            return dict(self._hashes.get(key, {}))

    def push_capped(self, key, value, cap):
        with self._lock:
            items = self._lists.setdefault(key, [])
            items.insert(0, value)
            del items[cap:]

    def get_list(self, key):
        with self._lock:
            return list(self._lists.get(key, []))

    def put(self, key, value, ttl):
        with self._lock:
            now = time.time()
            self._values.pop(key, None)         # put again at the end, so the oldest stay first
            self._values[key] = (value, now + ttl)
            if now - self._values_swept > 3600:
                self._values_swept = now
                for old in [k for k, (_, until) in self._values.items() if until < now]:
                    del self._values[old]
            while len(self._values) > MOST_VALUES:
                del self._values[next(iter(self._values))]

    def fetch(self, key):
        with self._lock:
            value, until = self._values.get(key, (None, 0.0))
            return value if until >= time.time() else None

    def keys(self, prefix):
        with self._lock:
            return sorted(k for k in self._hashes if k.startswith(prefix))

    def apply(self, adds, sets=()):
        now = time.time()
        with self._lock:
            for key, amounts, ttl in adds:
                row = self._rows.setdefault(key, {})
                for field, amount in amounts.items():
                    row[field] = float(row.get(field, 0.0)) + amount
                self._expires[key] = now + ttl
            for key, field, value, ttl, keep_first in sets:
                row = self._rows.setdefault(key, {})
                if not (keep_first and field in row):
                    row[field] = value
                self._expires[key] = now + ttl
            if now - self._swept > 3600:  # memory has no expiry of its own
                self._swept = now
                for key in [k for k, until in self._expires.items() if until < now]:
                    self._rows.pop(key, None)
                    self._expires.pop(key, None)

    def read_many(self, keys):
        with self._lock:
            return [{f: str(v) for f, v in self._rows.get(k, {}).items()} for k in keys]

    def forget_rows(self):
        with self._lock:
            self._rows.clear()
            self._expires.clear()

    def describe(self):
        return {"kind": "memory", "ok": True}

    def later(self, job):
        job()


def _away(exc: Exception) -> bool:
    """Redis can't take writes just now, so the same one is worth trying later. Anything else would fail again. Told by
    name, because redis is only imported when it is used."""
    return isinstance(exc, OSError) or type(exc).__name__ in {
        "ConnectionError", "TimeoutError", "BusyLoadingError", "ReadOnlyError", "OutOfMemoryError", "MasterDownError"}


class RedisStore:
    """Shared state. Every operation falls back to a local MemoryStore on Redis errors.

    With `remember` above 0, a call doesn't wait for Redis: writes go to one background thread, in order, and the
    values routing needs are answered from memory and read again behind the scenes once they are that old. Another
    replica's news (a provider out of credit) is then seen up to a few seconds late; fallback covers the gap."""

    PREFIX = "aj-llm:gateway:"

    def __init__(self, client, *, environment: str = "default", remember: float = 0.0):
        self._r = client
        self._p = f"{self.PREFIX}{environment}:"
        self._local = MemoryStore()
        self._ok = True
        self._remember = remember
        self._memo: dict[str, tuple[object, float]] = {}
        self._memo_lock = threading.Lock()
        self._jobs: queue.Queue = queue.Queue(maxsize=MAX_WAITING)
        self._batch: dict[str, tuple[Callable, Callable]] | None = None    # values to read again together
        self._worker = None
        self._held: deque[Callable[[], object]] = deque()     # used by the background thread only
        self._try_at = 0.0
        self._dropped = 0
        if remember:
            self._worker = threading.Thread(target=self._work, name="aj-llm-store", daemon=True)
            self._worker.start()

    def _work(self):
        while True:
            try:
                job = self._jobs.get(timeout=TRY_AGAIN if self._held else None)
            except queue.Empty:
                self._catch_up()
                continue
            try:
                self._catch_up()
                job()
            except Exception as exc:  # noqa: BLE001 - one bad job must not stop the rest
                log.warning("health_store_job_failed error=%s", type(exc).__name__)
            finally:
                self._jobs.task_done()

    def _send(self, op, fallback) -> None:
        """One write, on the background thread. If Redis is away it waits its turn behind those already kept."""
        if not self._held:
            try:
                op()
                return
            except Exception as exc:  # noqa: BLE001 - an outage must not stop replies
                log.warning("health_store_unavailable error=%s", type(exc).__name__)
                if not _away(exc):
                    fallback()
                    return
                self._try_at = time.monotonic() + TRY_AGAIN
        fallback()
        if len(self._held) < MOST_HELD:
            self._held.append(op)
        else:
            self._dropped += 1

    def _catch_up(self) -> None:
        """Write what was kept while Redis was away, oldest first, stopping as soon as it is away again."""
        if not self._held or time.monotonic() < self._try_at:
            return
        done = 0
        while self._held:
            try:
                self._held[0]()
            except Exception as exc:  # noqa: BLE001
                if _away(exc):
                    self._try_at = time.monotonic() + TRY_AGAIN
                    break
                log.warning("health_store_write_refused error=%s", type(exc).__name__)
            self._held.popleft()
            done += 1
        if not self._held:
            self._local.forget_rows()         # Redis has them now, so another outage must not show them twice
            log.warning("health_store_back written=%d dropped=%d", done, self._dropped)
            self._dropped = 0

    def flush(self) -> None:
        """Wait until everything written so far has reached Redis, but never longer than LONGEST_FLUSH: a Redis that
        hangs must not hold up a grade or the dashboard."""
        if not self._remember or threading.current_thread() is self._worker:
            return
        ends = time.monotonic() + LONGEST_FLUSH
        for _ in range(2):              # twice: work handed to `later` may have written something itself
            reached = threading.Event()
            try:
                self._jobs.put_nowait(reached.set)
            except queue.Full:
                return
            if not reached.wait(max(0.0, ends - time.monotonic())):
                log.warning("health_store_slow waiting=%d", self._jobs.qsize())
                return

    def later(self, job):
        """Run `job` on the background thread, after everything written so far."""
        if not self._remember:
            job()
            return
        try:
            self._jobs.put_nowait(job)
        except queue.Full:
            log.warning("health_store_write_dropped")

    def _write(self, op, fallback=lambda: None):
        if not self._remember:
            self._safe(op, fallback)
            return
        with self._memo_lock:
            self._batch = None      # what is read again from now on must be read after this write
            try:
                self._jobs.put_nowait(lambda: self._send(op, fallback))
            except queue.Full:
                log.warning("health_store_write_dropped")

    def _read(self, key, ask, parse, fallback):
        """A value routing needs on every call: from memory, read again in the background once it is old. `ask` sends
        the command to a client or a pipeline, and `parse` reads what Redis answered."""
        if not self._remember:
            return self._safe(lambda: parse(ask(self._r)), fallback)
        now = time.monotonic()
        with self._memo_lock:
            known = self._memo.get(key)
            if known and now - known[1] >= self._remember:
                self._memo[key] = (known[0], now)       # one reload at a time
                self._read_again(key, ask, parse)
        if known is not None:
            return known[0]
        value = self._safe(lambda: parse(ask(self._r)), fallback) if not self._held else fallback()
        with self._memo_lock:
            self._memo[key] = (value, time.monotonic())
        return value

    def _read_again(self, key, ask, parse):
        """Add to the batch waiting its turn, with the memo lock held. The dashboard looks at every model for every kind
        of question: one trip to Redis for all of them, not hundreds that everything else has to queue behind."""
        if self._batch is None:
            batch: dict[str, tuple[Callable, Callable]] = {}
            try:
                self._jobs.put_nowait(lambda: self._reload(batch))
            except queue.Full:
                return
            self._batch = batch
        self._batch[key] = (ask, parse)

    def _reload(self, batch):
        with self._memo_lock:
            if self._batch is batch:
                self._batch = None
        if self._held:              # Redis doesn't know the latest yet: what is remembered here does
            return

        def op():
            pipe = self._r.pipeline(transaction=False)
            for ask, _ in batch.values():
                ask(pipe)
            return pipe.execute(raise_on_error=False)
        # On a failure what is known stays: this process's own counts alone would forget the history and the month's spend
        for (key, (_, parse)), raw in zip(batch.items(), self._safe(op, list)):
            if isinstance(raw, Exception):
                log.warning("health_store_unavailable error=%s", type(raw).__name__)
                continue
            value = self._safe(lambda: (parse(raw),), lambda: None)
            if value:
                with self._memo_lock:
                    self._memo[key] = (value[0], time.monotonic())

    def _update(self, key, change):
        """Apply this process's own write to what it remembers."""
        with self._memo_lock:
            if key in self._memo:
                value, at = self._memo[key]
                self._memo[key] = (change(value), at)

    def _safe(self, op, fallback):
        try:
            return op()
        except Exception as exc:  # redis outage must not stop replies
            log.warning("health_store_unavailable error=%s", type(exc).__name__)
            return fallback()

    def get_bench(self, provider):
        def parse(raw):
            if not raw:
                return None
            d = json.loads(raw)
            return Bench(ErrorKind(d["kind"]), float(d["until"]), int(d["strikes"]), float(d["since"]))
        return self._read("bench:" + provider, lambda r: r.get(self._p + "bench:" + provider), parse,
                          lambda: self._local.get_bench(provider))

    def set_bench(self, provider, bench):
        self._local.set_bench(provider, bench)
        payload = json.dumps({"kind": bench.kind.value, "until": bench.until,
                              "strikes": bench.strikes, "since": bench.since})
        # Keep the record (and its strike count) a day past expiry so repeats escalate.
        ttl = int(max(60, bench.until - time.time() + 86400))
        self._update("bench:" + provider, lambda _: bench)
        self._write(lambda: self._r.set(self._p + "bench:" + provider, payload, ex=ttl))

    def clear_bench(self, provider):
        self._local.clear_bench(provider)
        self._update("bench:" + provider, lambda _: None)
        self._write(lambda: self._r.delete(self._p + "bench:" + provider))

    def add_spend(self, provider, month, usd):
        key = f"{self._p}spend:{provider}:{month}"

        def op():
            pipe = self._r.pipeline(transaction=True)
            pipe.incrbyfloat(key, usd)
            pipe.expire(key, 40 * 86400)
            return float(pipe.execute()[0])
        local = self._local.add_spend(provider, month, usd)
        if not self._remember:
            return self._safe(op, lambda: local)
        total = self.get_spend(provider, month) + usd
        self._update(f"spend:{provider}:{month}", lambda spent: spent + usd)
        self._write(op)
        return total

    def get_spend(self, provider, month):
        key = f"spend:{provider}:{month}"
        return self._read(key, lambda r: r.get(self._p + key), lambda raw: float(raw) if raw else 0.0,
                          lambda: self._local.get_spend(provider, month))

    # Evidence keys live for 180 days of inactivity.
    _EVIDENCE_TTL = 180 * 86400

    def hincr(self, key, field, amount):
        self._local.hincr(key, field, amount)

        def op():
            pipe = self._r.pipeline(transaction=True)       # all or nothing: it may be tried again
            pipe.hincrbyfloat(self._p + key, field, amount)
            pipe.sadd(self._p + "index", key)
            pipe.expire(self._p + key, self._EVIDENCE_TTL)
            pipe.execute()
        self._update(key, lambda h: {**h, field: h.get(field, 0.0) + amount})
        self._write(op)

    def hgetall(self, key):
        def parse(raw):
            return {(k.decode() if isinstance(k, bytes) else k): float(v) for k, v in raw.items()}
        return dict(self._read(key, lambda r: r.hgetall(self._p + key), parse, lambda: self._local.hgetall(key)))

    def push_capped(self, key, value, cap):
        self._local.push_capped(key, value, cap)

        def op():
            pipe = self._r.pipeline(transaction=True)
            pipe.lpush(self._p + key, value)
            pipe.ltrim(self._p + key, 0, cap - 1)
            pipe.expire(self._p + key, self._EVIDENCE_TTL)
            pipe.execute()
        self._update(key, lambda items: [value, *items][:cap])
        self._write(op)

    def get_list(self, key):
        return self._read(key, lambda r: r.lrange(self._p + key, 0, -1), lambda raw: [float(v) for v in raw],
                          lambda: self._local.get_list(key))

    def put(self, key, value, ttl):
        self._local.put(key, value, ttl)
        self._update(key, lambda _: value)
        self._write(lambda: self._r.set(self._p + key, value, ex=ttl))

    def fetch(self, key):
        def ask(r):
            return r.get(self._p + key)

        def parse(raw):
            return raw.decode() if isinstance(raw, bytes) else raw
        if key.startswith(("lastgrade:", "lastcheck:")):
            return self._read(key, ask, parse, lambda: self._local.fetch(key))
        # A call id or a grade: what this process wrote is known here at once; anything else is asked of Redis.
        known = self._local.fetch(key) if self._remember else None
        if known is not None:
            return known
        return self._safe(lambda: parse(ask(self._r)), lambda: self._local.fetch(key))

    def keys(self, prefix):
        def op():
            members = self._r.smembers(self._p + "index")
            names = [m.decode() if isinstance(m, bytes) else m for m in members]
            return sorted(n for n in names if n.startswith(prefix))
        return self._safe(op, lambda: self._local.keys(prefix))

    def apply(self, adds, sets=()):
        def op():
            pipe = self._r.pipeline(transaction=True)
            for key, amounts, ttl in adds:
                for field, amount in amounts.items():
                    pipe.hincrbyfloat(self._p + key, field, amount)
                pipe.expire(self._p + key, ttl)
            for key, field, value, ttl, keep_first in sets:
                (pipe.hsetnx if keep_first else pipe.hset)(self._p + key, field, value)
                pipe.expire(self._p + key, ttl)
            pipe.execute()
            self._ok = True

        def fallback():
            self._ok = False
            self._local.apply(adds, sets)
        self._write(op, fallback)

    def read_many(self, keys):
        def text(v):
            return v.decode() if isinstance(v, bytes) else str(v)

        def op():
            pipe = self._r.pipeline(transaction=False)
            for key in keys:
                pipe.hgetall(self._p + key)
            rows = [{text(f): text(v) for f, v in row.items()} for row in pipe.execute()]
            self._ok = True
            return rows

        def fallback():
            self._ok = False
            return self._local.read_many(keys)
        self.flush()
        return self._safe(op, fallback) if keys else []

    def describe(self):
        """`ok` is whether the last usage read or write reached Redis."""
        return {"kind": "redis", "ok": self._ok, **({"waiting": n} if (n := len(self._held)) else {})}


class ProviderHealth:
    def __init__(self, store: Store | None = None, *, spend_limits: dict[str, float] | None = None,
                 clock: Callable[[], float] = time.time):
        self.store = store or MemoryStore()
        self.spend_limits = dict(spend_limits or {})
        self._clock = clock
        self._failing: dict[str, int] = {}       # company -> failures in a row over all its models, this process's own

    def month(self) -> str:
        return time.strftime("%Y-%m", time.gmtime(self._clock()))

    # -- bench ---------------------------------------------------------------
    def blocked(self, provider: str) -> str | None:
        """Why this provider must be skipped right now, or None if it's usable."""
        bench = self.store.get_bench(provider)
        if bench and bench.until > self._clock():
            return f"cooling_down:{bench.kind.value}"
        limit = self.spend_limits.get(provider)
        if limit is not None and self.store.get_spend(provider, self.month()) >= limit:
            return "spend_limit_reached"
        return None

    def answering(self, provider: str) -> bool:
        """Whether a call to this company would likely be answered, for /readyz. Stricter than `blocked`: an empty
        balance or a refused key counts until the company has answered again, because a rest that ran out cures
        neither. So do failures in a row, whichever of its models they were."""
        bench = self.store.get_bench(provider)
        return not (self.blocked(provider) or bench and bench.kind in (ErrorKind.QUOTA, ErrorKind.AUTH)
                    or self._failing.get(provider, 0) >= FAILURES_IN_A_ROW)

    def bench_reason(self, provider: str) -> ErrorKind | None:
        bench = self.store.get_bench(provider)
        if bench and bench.until > self._clock():
            return bench.kind
        return None

    def wait(self, provider: str) -> float | None:
        """Seconds until a provider that said "too many requests" may be asked again; None if that isn't why."""
        bench = self.store.get_bench(provider)
        if bench is None or bench.kind is not ErrorKind.RATE_LIMIT:
            return None
        return max(0.0, bench.until - self._clock())

    def record_failure(self, provider: str, kind: ErrorKind, retry_after: float | None = None) -> None:
        schedule = BACKOFF.get(kind)
        if not schedule:
            return
        now = self._clock()
        previous = self.store.get_bench(provider)
        strikes = previous.strikes + 1 if previous and previous.kind == kind else 1
        if kind is ErrorKind.RATE_LIMIT and previous and previous.kind == kind and previous.until > now:
            strikes = previous.strikes      # calls already on their way when the first was refused: one strike
        seconds = schedule[min(strikes, len(schedule)) - 1]
        if kind is ErrorKind.RATE_LIMIT and retry_after is not None:
            seconds = min(max(retry_after, 1.0), LONGEST_RATE_LIMIT)
        since = previous.since if previous and previous.kind == kind else now
        self.store.set_bench(provider, Bench(kind, now + seconds, strikes, since))
        if kind in (ErrorKind.QUOTA, ErrorKind.AUTH):
            log.warning("provider_benched provider=%s reason=%s strikes=%d seconds=%d",
                        provider, kind.value, strikes, seconds)

    def record_success(self, provider: str, cost_usd: float | None) -> None:
        if self.store.get_bench(provider) is not None:
            self.store.clear_bench(provider)
        self.add_spend(provider, cost_usd)

    def add_spend(self, provider: str, cost_usd: float | None) -> None:
        if cost_usd:
            total = self.store.add_spend(provider, self.month(), cost_usd)
            limit = self.spend_limits.get(provider)
            if limit is not None and total >= limit:
                log.warning("provider_spend_limit_reached provider=%s month=%s", provider, self.month())

    def reset(self, provider: str) -> None:
        """Owner action after topping up credits or fixing a key."""
        self._failing.pop(provider, None)
        self.store.clear_bench(provider)

    # -- models that keep failing ----------------------------------------------
    def resting(self, provider: str, model: str) -> bool:
        rest = self.store.get_bench(f"model:{provider}/{model}")
        return rest is not None and rest.until > self._clock()

    def note(self, provider: str, model: str, failure: ErrorKind | None) -> None:
        """One try of one model: `failure` is None when it answered."""
        name = f"model:{provider}/{model}"
        before = self.store.get_bench(name)
        if failure is None:
            self._failing.pop(provider, None)
            if before is not None:
                self.store.clear_bench(name)
        elif failure in STRUGGLING:
            if failure is not ErrorKind.NOT_CONFIGURED:      # one model that is gone says nothing about the company
                self._failing[provider] = self._failing.get(provider, 0) + 1
            now, strikes = self._clock(), (before.strikes if before else 0) + 1
            over = strikes - FAILURES_IN_A_ROW
            seconds = QUOTA_BACKOFF[min(over, len(QUOTA_BACKOFF) - 1)] if over >= 0 else 0
            self.store.set_bench(name, Bench(failure, now + seconds, strikes, before.since if before else now))
            if seconds:
                log.warning("model_resting model=%s/%s reason=%s failures=%d seconds=%d",
                            provider, model, failure.value, strikes, seconds)

    def status(self, provider: str) -> dict:
        now = self._clock()
        bench = self.store.get_bench(provider)
        active = bench is not None and bench.until > now
        out = {"available": self.blocked(provider) is None,
               "benched": {"reason": bench.kind.value, "strikes": bench.strikes,
                           "seconds_left": round(bench.until - now),
                           "since_unix": int(bench.since)} if active else None,
               "spend_this_month_usd": round(self.store.get_spend(provider, self.month()), 4)}
        if provider in self.spend_limits:
            out["spend_limit_usd"] = self.spend_limits[provider]
        return out


MOVED = "aj-llm:gateway-moved"       # set in the new Redis once everything has been copied
# What another environment may start from: which models are good at what. Everything else stays
# behind: spend or limits, a company's refused key or empty balance, the call record, or which alerts were sent.
LEARNING = ("index", "ev:", "tries:", "lat:", "recent:", "lastgrade:", "practice", "judge:", "use:standing", "use:learned")


def moved(old, new, rename: tuple[str, str] | None = None) -> bool:
    """Copy everything the gateway keeps from one Redis to another, once. True: use the new one from now on.
    With `rename` (from, to), only what the first environment has learned is copied (LEARNING), and it becomes
    the second's. Nothing to copy is a failure: the name is most likely wrong.

    The old one is only read, never changed, so it stays as a backup. If anything goes wrong before the copy is
    complete the answer is False and the old one stays in use; the next start begins again from the top."""
    try:
        if new.exists(MOVED):
            return True
    except Exception as exc:  # noqa: BLE001 - it may hold the history already, so going back would split it in two
        log.warning("history_move_unknown error=%s; using the new store", type(exc).__name__)
        return True
    try:
        ours, theirs = (f"{RedisStore.PREFIX}{name}:" if name else RedisStore.PREFIX for name in rename or ("", ""))
        keys, copied = list(old.scan_iter(match=ours + "*", count=500)), 0
        if rename:
            keys = [k for k in keys if (k.decode() if isinstance(k, bytes) else k)[len(ours):].startswith(LEARNING)]
            if not keys:
                raise RuntimeError("nothing was learned under that name")
        for start in range(0, len(keys), 200):
            some = keys[start:start + 200]
            read = old.pipeline(transaction=False)
            for key in some:
                read.dump(key)
                read.pttl(key)
            found = read.execute()
            write = new.pipeline(transaction=False)
            for key, value, ttl in zip(some, found[::2], found[1::2]):
                if value is not None and ttl != 0:              # None: it expired since the scan
                    name = key.decode() if isinstance(key, bytes) else key
                    write.restore(theirs + name[len(ours):], max(ttl, 0), value, replace=True)
                    copied += 1
            write.execute()
        if copied < len(keys) * .9:
            raise RuntimeError("too many keys missing")
        new.set(MOVED, int(time.time()))
        log.warning("history_moved keys=%d", copied)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("history_not_moved error=%s; still using the old store", type(exc).__name__)
        return False


def build_store(env: dict[str, str]) -> Store:
    url = (env.get("AJ_LLM_STATE_REDIS_URL") or "").strip()
    if not url:
        return MemoryStore()
    try:
        import redis
        here = (env.get("AJ_ENVIRONMENT") or "default").strip().lower()
        source = (env.get("AJ_LLM_STATE_FROM_ENVIRONMENT") or "").strip().lower()
        target = (env.get("AJ_LLM_STATE_REDIS_MOVE_TO") or "").strip()
        if target and target != url and moved(redis.Redis.from_url(url, socket_timeout=10, socket_connect_timeout=5),
                                              redis.Redis.from_url(target, socket_timeout=10, socket_connect_timeout=5),
                                              (source, here) if source and source != here else None):
            url = target
        client = redis.Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5)
        return RedisStore(client, environment=here,
                          remember=REMEMBER)
    except Exception as exc:
        log.warning("health_store_unavailable error=%s; using memory", type(exc).__name__)
        return MemoryStore()
