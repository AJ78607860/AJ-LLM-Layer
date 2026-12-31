"""A weekly spending limit for an app that really stops its calls (`AJ_LLM_APP_WEEKLY_LIMITS`).

`AJ_LLM_APP_BUDGETS` only raises an alert. This one refuses: before a call, the most it could cost is held against
the app's week. If what is spent, what other calls hold and this hold don't fit, no company is asked and the app gets
`app_limit`. When the call ends, the hold gives way to what it cost.

* The hold is two tries of the dearest model the call may use, at its full output limit. A call for one named model
  makes at most two billed tries. A routed call that goes through several models can end a little over the limit.
* A try that timed out counts at its full price: the company may have charged for it and never said so.
* A model without a known price can't be held against a limit, so an app with a limit can't use it.
* A week runs from Monday 00:00 UTC. What is spent is kept in the shared store; holds are this process's own, so with
  several replicas each one's running calls are unknown to the others.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from .errors import ErrorKind

log = logging.getLogger("aj.llm_layer.gateway.app_limits")

TRIES = 2


class AppLimits:
    def __init__(self, limits: dict[str, float], store, *, clock: Callable[[], float] = time.time):
        self.limits = {app.lower(): usd for app, usd in limits.items()}
        self.store = store
        self._clock = clock
        self._held: dict[str, float] = {}
        self._seen: dict[tuple[str, str], float] = {}     # the most the store has said, in case it answers late
        self._lock = threading.Lock()

    def limited(self, app: str) -> bool:
        return app.lower() in self.limits

    def _spent(self, app: str, week: str) -> float:
        total = max(self.store.get_spend(f"app:{app}", week), self._seen.get((app, week), 0.0))
        self._seen[app, week] = total
        return total

    def _week(self) -> str:
        return time.strftime("%G-W%V", time.gmtime(self._clock()))

    def hold(self, app: str, usd: float) -> bool:
        """Set `usd` aside for a call that is about to start. False: it doesn't fit."""
        app = app.lower()
        with self._lock:
            held = self._held.get(app, 0.0)
            if self._spent(app, self._week()) + held + usd > self.limits[app]:
                return False
            self._held[app] = held + usd
            return True

    def settle(self, app: str, held: float, spent: float) -> None:
        """The call is over: give back what was set aside and count what it cost."""
        app, week = app.lower(), self._week()
        with self._lock:
            self._held[app] = max(0.0, self._held.get(app, 0.0) - held)
            if spent > 0:
                before = self._spent(app, week)
                self._seen = {k: v for k, v in self._seen.items() if k[1] == week}
                self._seen[app, week] = max(before + spent, self.store.add_spend(f"app:{app}", week, spent))

    def status(self, app: str) -> dict:
        app, week = app.lower(), self._week()
        limit = self.limits.get(app)
        if limit is None:
            return {"week": week, "weekly_limit_usd": None}
        with self._lock:
            spent, held = self._spent(app, week), self._held.get(app, 0.0)
        return {"week": week, "weekly_limit_usd": limit, "spent_usd": round(spent, 6), "held_usd": round(held, 6),
                "left_usd": round(max(0.0, limit - spent - held), 6)}


def cost_of(billed, attempts, worst: dict[tuple[str, str], float]) -> float:
    """What a finished call counts for: every paid answer, and the full price of each try that timed out."""
    dearest = max(worst.values(), default=0.0)
    return (sum(dearest if b.cost_usd is None else b.cost_usd for b in billed)
            + sum(worst.get((a.provider, a.model), dearest) for a in attempts if a.outcome == ErrorKind.TIMEOUT.value))
