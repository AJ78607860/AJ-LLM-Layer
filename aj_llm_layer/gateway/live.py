"""The calls being answered this moment, and those that ended in the last five minutes, for the dashboard's Live page.

Kept in this process's memory only: a call costs a few dictionary writes, and nothing goes to Redis. A gateway that runs
as several processes shows, on each, only its own calls. It holds labels: which app, what for, which model, how it went.
Never a prompt, an answer, a key, or where the call came from.

Nothing here may cost anyone their answer, so every method a call goes through swallows its own faults.
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import Counter, deque
from itertools import count
from typing import Callable, Sequence

from .types import Attempt
from .usage import UsageLedger, clean

log = logging.getLogger("aj.llm_layer.gateway")

RECENT = 300            # seconds a finished call stays
MOST_DONE = 5_000       # finished calls held
SENT = 40               # finished calls in one answer
LOST = 900              # seconds after which a call that never reported its end is dropped
BUSIEST = 3
_ROW = ("id", "app", "purpose", "family", "provider", "model", "ok", "fallback", "error", "latency_ms", "at")


class LiveCalls:
    def __init__(self, *, clock: Callable[[], float] = time.time):
        self._clock, self._lock = clock, threading.Lock()
        self._began = clock()
        self._mark, self._next = secrets.token_hex(4), count(1)   # ids stay unique for a page left open across a deploy
        self._active: dict[str, dict] = {}
        self._done: deque[dict] = deque(maxlen=MOST_DONE)         # oldest first
        self._seeded = False

    # -- what a call reports ---------------------------------------------------
    def start(self, *, app: str, purpose: str, family: str) -> str:
        try:
            with self._lock:
                call = f"{self._mark}-{next(self._next)}"
                self._active[call] = {"id": call, "app": clean(app), "purpose": "" if purpose == "general" else purpose,
                                      "family": family, "provider": "", "model": "", "since": self._clock(), "tried": []}
                return call
        except Exception as exc:  # noqa: BLE001
            self._failed(exc)
            return ""

    def trying(self, call: str, provider: str, model: str, attempts: Sequence[Attempt]) -> None:
        """This model is about to be asked. If another was asked before it, note how that one ended."""
        try:
            with self._lock:
                row = self._active.get(call)
                if row is None or (row["provider"], row["model"]) == (provider, model):
                    return
                if row["model"]:
                    ended = next((a.outcome for a in reversed(attempts) if not a.outcome.startswith("skipped:")), "")
                    row["tried"].append({"model": row["model"], "outcome": ended})
                row["provider"], row["model"] = provider, model
        except Exception as exc:  # noqa: BLE001
            self._failed(exc)

    def end(self, call: str, *, provider: str, model: str, error: str, fallback: bool, latency_ms: int) -> None:
        try:
            with self._lock:
                row = self._active.pop(call, None)
                if row is None:
                    return
                if not model:   # it ended while a model was still answering
                    provider, model = row["provider"], row["model"]
                self._done.append({**{k: row[k] for k in ("id", "app", "purpose", "family")}, "provider": provider,
                                   "model": model, "ok": not error, "fallback": fallback, "error": error,
                                   "latency_ms": latency_ms, "at": self._clock()})
        except Exception as exc:  # noqa: BLE001
            self._failed(exc)

    # -- what the page reads ---------------------------------------------------
    def snapshot(self, usage: UsageLedger) -> dict:
        self._seed(usage)
        with self._lock:
            now = self._clock()
            for call in [c for c, row in self._active.items() if now - row["since"] > LOST]:
                del self._active[call]
            while self._done and now - self._done[0]["at"] > RECENT:
                self._done.popleft()
            active = [{**row, "tried": list(row["tried"])} for row in self._active.values()]
            done = list(self._done)
        busiest = Counter((r["provider"], r["model"]) for r in done if r["model"]).most_common(BUSIEST)
        return {"now": now, "active": active, "done": done[:-SENT - 1:-1],
                "busiest": [{"provider": p, "model": m, "calls": n} for (p, m), n in busiest]}

    def _seed(self, usage: UsageLedger) -> None:
        """Once, on the first look: calls that ended just before this process started, from the call log, so a deploy
        doesn't empty the page."""
        with self._lock:
            if self._seeded:
                return
            self._seeded = True
        if self._clock() - self._began > RECENT:
            return
        try:
            found = usage.find(since=self._clock() - RECENT, limit=MOST_DONE)["calls"]     # not the whole log: it can be a month
            rows = [r for r in found if self._clock() - RECENT < r["at"] < self._began]
            before = [{**{k: r.get(k) for k in _ROW}, "purpose": r.get("purpose") or ""} for r in rows]   # newest first
            with self._lock:
                self._done.extendleft(before[:MOST_DONE - len(self._done)])
        except Exception as exc:  # noqa: BLE001 - the page still works, it only starts empty
            self._failed(exc)

    @staticmethod
    def _failed(exc: Exception) -> None:
        log.warning("live_not_recorded error=%s", type(exc).__name__)
