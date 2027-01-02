"""Evidence ledger: which model actually gives correct answers, per kind of task.

Two kinds of evidence, kept per (task family, model):

* **Measured automatically on every call:** attempts, the model's failures and timeouts (last 200 tries; never
  our own credit, key or rate limit trouble),
  latency (last 500 calls, for p95) and real cost.
* **Graded correctness:** how many answers were checked and how many were right.
  Grades come from `POST /v1/feedback` (an app's validator, a user's thumbs up or
  down, or an evaluation run) and from objective checks the Layer can do itself
  (an answer that was asked to be JSON but isn't valid JSON is graded wrong).

The routing engine turns this into a quality lower bound (Wilson 95%) and a cost
per *correct* answer, so a model must earn its place with evidence, not claims.
No prompts or answers are stored: only counts, timings and costs.
"""
from __future__ import annotations

import json
import secrets
import time
from decimal import Decimal
from math import ceil
from typing import Callable, NamedTuple

from ..routing.contracts import Evidence
from ..routing.eligibility import quality_lower, wilson_lower
from .health import Store

LATENCY_WINDOW = 500
CALL_TTL = 35 * 86400   # how long a call can still be graded: work approved at month end is decided weeks after the answer
ENOUGH_REAL = 30     # graded real calls after which self-tests (practice.py) stop counting
CHECKS_KEPT = 200    # latest programs' verdicts kept for each model on high-stakes work
CHECKS_BAR = .8      # never stricter than this for checks alone: 30 perfect ones only prove 88%
PRACTICE_KEPT = 60   # latest self-test results kept for each model and kind of task, so old behaviour fades
OK, FAILED, TIMED_OUT = 0.0, 1.0, 2.0    # how a try ended, in the `tries:` list
ENOUGH_TRIES = 30    # tries after which the latest alone say how reliable a model is, not its whole history
RECENT = 200         # with more grades than this, only the latest count: a model that gets worse is noticed

# High-stakes work, where a wrong answer can cost someone their savings. The routing engine moves such work on evidence only
# past this bar (routing/engine.py), and self-tests never count towards it. A model that does badly is held back at the
# ordinary bar, self-tests included.
HIGH_STAKES = frozenset({"financial_analysis"})
HIGH_BAR = {"samples": 500, "quality": .95, "failure": .02}


# Work where models are compared on the same real requests (reviews.py), and what a wrong answer costs there, in dollars. The
# best of them wins whatever tier the app asked for: no fixed bar, because even the best reviewer misses things. A missed bug
# costs far more than the review did.
COMPARED = {"code_review": 2.0}


def grades_kept(family: str) -> int:
    return HIGH_BAR["samples"] if family in HIGH_STAKES else RECENT


# Self-tests of these kinds of work are kept under a new name, so marks given before a fault in the marking was fixed
# no longer count. Writing (31 Dec 2026): "six days" was marked wrong where the task said 6 days, then so were courtesies, twice.
# Code reviews (2 Jan 2027): other work was compared as reviews, and a review that missed one bug of several scored nothing.
_MARKED_AGAIN = {"writing": "practice4", "code_review": "practice2"}


def tests_name(family: str) -> str:
    return _MARKED_AGAIN.get(family, "practice")


class Tokens(NamedTuple):
    """What a model used and cost on the answered calls whose price is known."""
    calls: int
    input: float
    output: float
    cost: float


def _p95(samples: list[float]) -> int:
    if not samples:
        return 1
    ordered = sorted(samples)
    return max(1, int(ordered[min(len(ordered) - 1, ceil(0.95 * len(ordered)) - 1)]))


class EvidenceLedger:
    def __init__(self, store: Store, *, catalog_version: str, clock: Callable[[], float] = time.time):
        self.store = store
        self.catalog_version = catalog_version
        self._clock = clock
        self.on_grade: Callable[[str, dict, bool], None] | None = None   # told about every graded call

    @staticmethod
    def _key(family: str, model: str) -> str:
        return f"ev:{family}:{model}"

    # -- automatic measurement -------------------------------------------------
    def record_attempt(self, family: str, model: str, *, ok: bool, timeout: bool,
                       latency_ms: int, cost_usd: float | None, usage=None) -> None:
        """`usage` is the answer's token counts (types.Usage). With them, value.py can forecast the next call's cost."""
        key = self._key(family, model)
        self.store.hincr(key, "calls", 1)
        self.store.push_capped(f"tries:{family}:{model}", OK if ok else TIMED_OUT if timeout else FAILED, RECENT)
        if not ok:
            self.store.hincr(key, "timeouts" if timeout else "failures", 1)
        else:
            self.store.push_capped(f"lat:{family}:{model}", float(latency_ms), LATENCY_WINDOW)
        if cost_usd:
            self.store.hincr(key, "cost", cost_usd)
        if ok and usage is not None and cost_usd is not None:
            for field, amount in (("priced", 1), ("priced_cost", cost_usd), ("tokens_in", usage.input_tokens),
                                  ("tokens_out", usage.output_tokens)):
                self.store.hincr(key, field, amount)

    def new_call(self, *, family: str, model: str, provider: str, app: str) -> str:
        call_id = "call_" + secrets.token_hex(12)
        self.store.put(f"call:{call_id}", json.dumps(
            {"family": family, "model": model, "provider": provider, "app": app,
             "at": self._clock()}), CALL_TTL)
        return call_id

    # -- grading ---------------------------------------------------------------
    def grade(self, family: str, model: str, correct: bool) -> None:
        key = self._key(family, model)
        self.store.hincr(key, "graded", 1)
        if correct:
            self.store.hincr(key, "correct", 1)
        self.store.push_capped(f"recent:{family}:{model}", float(correct), grades_kept(family))
        self.store.put(f"lastgrade:{family}:{model}", str(int(self._clock())), 180 * 86400)

    def checked(self, family: str, model: str, correct: bool) -> None:
        """A program's verdict on high-stakes work, kept apart from people's marks and from self-tests. It never helps a
        model past HIGH_BAR and never makes old marks look fresh. Enough bad ones hold a model back (fails_checks)."""
        self.store.push_capped(f"checks:{family}:{model}", float(correct), CHECKS_KEPT)
        self.store.put(f"lastcheck:{family}:{model}", str(int(self._clock())), 180 * 86400)

    def fails_checks(self, family: str, model: str, *, min_samples: int, min_quality: float, max_age: float) -> bool:
        """Do programs' verdicts alone show this model is bad at high-stakes work, however good its marks from people?"""
        if family not in HIGH_STAKES:
            return False
        checks = self.store.get_list(f"checks:{family}:{model}")
        if len(checks) < min(min_samples, CHECKS_KEPT):
            return False
        if self._clock() - float(self.store.fetch(f"lastcheck:{family}:{model}") or 0) > max_age:
            return False
        return wilson_lower(int(sum(checks)), len(checks)) < min(min_quality, CHECKS_BAR)

    def grade_call(self, call_id: str, correct: bool, *, app: str, new: bool = False, by: str = "person") -> dict:
        """Grade a previous call once. Only the app that made the call may grade it. `new`: the call was made a moment
        ago, so nobody can have graded it and there is nothing to ask the store. `by`: "person"; anything
        else is a program's verdict. They differ only for high-stakes work."""
        raw = self.store.fetch(f"call:{call_id}")
        if raw is None:
            raise KeyError("unknown or expired call")
        call = json.loads(raw)
        if call.get("app") != app:
            raise PermissionError("call belongs to another app")
        if not new and self.store.fetch(f"graded:{call_id}") is not None:
            raise ValueError("call already graded")
        self.store.put(f"graded:{call_id}", "1", CALL_TTL)
        if by != "person" and call["family"] in HIGH_STAKES:
            self.checked(call["family"], call["model"], correct)
        else:
            self.grade(call["family"], call["model"], correct)
        if self.on_grade:       # counted behind the scenes: a failed check happens while an app waits for its answer
            self.store.later(lambda: self.on_grade(call_id, call, correct))
        return call

    def practised(self, family: str, model: str, correct: float, *, latency_ms: int, cost_usd: float | None,
                  private: bool = False) -> None:
        """A self-test result. Kept apart from real calls, which replace it as they are graded. `correct` can be a share,
        such as the part of the bugs a review found. `private`: it was asked at a
        host that keeps nothing, where a private app's call would go."""
        key, tests = self._key(family, model), tests_name(family)
        if private:
            self.store.hincr(key, "private_tests", 1)
        self.store.hincr(key, tests, 1)
        if cost_usd:
            self.store.hincr(key, tests + "_cost", cost_usd)
        self.store.push_capped(f"{tests}:{family}:{model}", float(correct), PRACTICE_KEPT)
        self.store.push_capped(f"practice_tries:{family}:{model}", OK, PRACTICE_KEPT)
        self.store.push_capped(f"practice_lat:{family}:{model}", float(latency_ms), PRACTICE_KEPT)
        self.store.put(f"lastgrade:{family}:{model}", str(int(self._clock())), 180 * 86400)

    def practice_failed(self, family: str, model: str, *, timeout: bool) -> None:
        """A self-test the model never answered. Not a wrong answer, but it counts against its reliability."""
        self.store.push_capped(f"practice_tries:{family}:{model}", TIMED_OUT if timeout else FAILED, PRACTICE_KEPT)

    def known_privately(self, family: str, model: str, enough: int) -> bool:
        """Has it been tried enough as a private app would get it? Tests before 1 Jan 2027 went to any host."""
        h = self.store.hgetall(self._key(family, model))
        return h.get("private_tests", 0) >= enough or h.get("graded", 0) >= max(enough, ENOUGH_REAL)

    # -- read side -------------------------------------------------------------
    def tokens(self, family: str, model: str) -> Tokens:
        h = self.store.hgetall(self._key(family, model))
        return Tokens(int(h.get("priced", 0)), h.get("tokens_in", 0.0), h.get("tokens_out", 0.0), h.get("priced_cost", 0.0))

    def latencies(self, family: str, model: str, *, practice: bool) -> list[float]:
        return self.store.get_list(f"{'practice_lat' if practice else 'lat'}:{family}:{model}")

    def _results(self, family: str, model: str, h: dict) -> tuple[int, int, int]:
        """(graded, correct, how many of those were self-tests)"""
        graded, correct = int(h.get("graded", 0)), int(h.get("correct", 0))
        kept = grades_kept(family)
        if graded > kept:
            recent = self.store.get_list(f"recent:{family}:{model}")
            if len(recent) >= kept:
                return len(recent), int(sum(recent)), 0
        if graded >= ENOUGH_REAL or not h.get(tests_name(family)):
            return graded, correct, 0
        tests = self.store.get_list(f"{tests_name(family)}:{family}:{model}")
        return graded + len(tests), correct + round(sum(tests)), len(tests)

    def _reliability(self, family: str, model: str, h: dict) -> tuple[float, float]:
        """(failure rate, timeout rate) of the latest tries, so an old outage stops counting. Until there are enough real
        ones, self-tests count as tries too, so one bad minute doesn't decide for a model with few real calls."""
        tries = self.store.get_list(f"tries:{family}:{model}")
        if len(tries) >= ENOUGH_TRIES:
            return tries.count(FAILED) / len(tries), tries.count(TIMED_OUT) / len(tries)
        tests = self.store.get_list(f"practice_tries:{family}:{model}")
        # Tests answered before tries were kept (1 Jan 2027) count as answered.
        answered = max(tests.count(OK), min(int(h.get(tests_name(family), 0)), PRACTICE_KEPT))
        calls = max(int(h.get("calls", 0)) + answered + tests.count(FAILED) + tests.count(TIMED_OUT), 1)
        return min(1.0, (h.get("failures", 0) + tests.count(FAILED)) / calls), \
            min(1.0, (h.get("timeouts", 0) + tests.count(TIMED_OUT)) / calls)

    def _latency(self, family: str, model: str, h: dict) -> list[float]:
        return self.store.get_list(f"lat:{family}:{model}" if h.get("calls") else f"practice_lat:{family}:{model}")

    def evidence(self, family: str, model: str) -> Evidence | None:
        h = self.store.hgetall(self._key(family, model))
        graded, correct, _ = self._results(family, model, h)
        if graded == 0:
            return None
        failures, timeouts = self._reliability(family, model, h)
        return Evidence(
            version=f"ledger-{family}", model_version=self.catalog_version,
            families=frozenset({family}), source="independent", samples=graded,
            successes=min(correct, graded),
            observed_at=int(self.store.fetch(f"lastgrade:{family}:{model}") or 0),
            latency_p95_ms=_p95(self._latency(family, model, h)),
            failure_rate=failures,
            timeout_rate=timeouts,
            measured_cost=Decimal(str(round(h.get("cost", 0.0), 8))), currency="USD")

    def turns(self, family: str, model: str) -> int:
        """Times this model has been tried or given a turn. Turns count by themselves, so a model that rejects
        every request can't stay first in line."""
        h = self.store.hgetall(self._key(family, model))
        return int(max(h.get("calls", 0), h.get("turns", 0)))

    def take_turn(self, family: str, model: str) -> None:
        self.store.hincr(self._key(family, model), "turns", 1)

    def summary(self, family: str, model: str) -> dict:
        h = self.store.hgetall(self._key(family, model))
        graded, correct, tests = self._results(family, model, h)
        calls = int(h.get("calls", 0))
        ev = self.evidence(family, model)
        cost, priced = h.get("cost", 0.0), calls
        if tests:
            cost, priced = cost + h.get(tests_name(family) + "_cost", 0.0), calls + int(h.get(tests_name(family), 0))
        checks = self.store.get_list(f"checks:{family}:{model}") if family in HIGH_STAKES else []
        return {"calls": calls, "graded": graded, "self_tests": tests, "correct": correct,
                "checks": len(checks), "checks_right": int(sum(checks)),      # programs' verdicts, not part of `graded`
                "accuracy": round(correct / graded, 4) if graded else None,
                "accuracy_lower_bound": round(quality_lower(_as_model(ev)), 4) if ev else None,
                "failure_rate": round(sum(self._reliability(family, model, h)), 4) if calls or tests else None,
                "latency_p95_ms": _p95(self._latency(family, model, h)) if priced else None,
                "cost_usd": round(h.get("cost", 0.0), 6),
                "cost_per_correct_usd": round(cost * (graded / priced) / correct, 6)
                if correct and priced else None}

    def models(self, family: str) -> list[str]:
        prefix = f"ev:{family}:"
        return sorted(k[len(prefix):] for k in self.store.keys(prefix))

    def families(self) -> list[str]:
        return sorted({k.split(":")[1] for k in self.store.keys("ev:")})


class _EvidenceOnly:
    def __init__(self, evidence):
        self.evidence = evidence


def _as_model(evidence: Evidence):
    return _EvidenceOnly(evidence)
