"""What a call on each model is likely to cost, in full: the bill, the risk of a wrong answer, and the wait.

Routing used to compare list prices and assume every model writes as much as the call allows. Models differ: one thinks
at length before a short answer, another is billed below its list price. So the forecast starts from what each model
really used and really cost on real calls of the same kind of work, and falls back to the list price until there is some.

`best_value` then puts quality, cost and speed on one scale, dollars:

    the bill  +  chance of a wrong answer x what a wrong answer costs  +  seconds waited x what a second costs

The two prices are the owner's (`AJ_LLM_WRONG_ANSWER_USD`, `AJ_LLM_SECOND_USD`). Only models that already passed the
quality and reliability bars are compared this way, so a low price can never buy a bad model a place.
"""
from __future__ import annotations

from statistics import median
from typing import Iterable, NamedTuple

from .catalog import CatalogModel
from .evidence import COMPARED, EvidenceLedger

STEADY = 10          # calls after which a model's own habits outweigh the typical model's; also the fewest to time it by
USUAL_INPUT = 1000   # tokens, for a comparison that isn't about one call and has no history to go by


class Forecast(NamedTuple):
    input_rate: float      # dollars per million tokens, at what this model really bills
    output_rate: float
    output_tokens: float   # what it is likely to write, thinking included
    usd: float             # one attempt at this call


def forecasts(ledger: EvidenceLedger, family: str, models: Iterable[CatalogModel], *, input_tokens: int | None = None,
              max_tokens: int | None = None) -> dict[str, Forecast]:
    """Leave out both token counts for the usual call of this family, as real traffic has been."""
    models = list(models)
    used = {m.id: ledger.tokens(family, m.id) for m in models}
    calls = sum(u.calls for u in used.values())
    usual_out = sum(u.output for u in used.values()) / calls if calls >= STEADY else None
    if input_tokens is None:
        input_tokens = round(sum(u.input for u in used.values()) / calls) if calls >= STEADY else USUAL_INPUT
    written = min(usual_out or max_tokens or USUAL_INPUT, max_tokens or float("inf"))
    out = {}
    for m in models:
        u, wordy, bills = used[m.id], 1.0, 1.0
        if usual_out:
            wordy = (u.output + STEADY * usual_out) / (u.calls + STEADY) / usual_out
        if u.calls >= STEADY:
            rate_in, rate_out = m.rates(u.input / u.calls)
            listed = (u.input * rate_in + u.output * rate_out) / 1e6
            bills = u.cost / listed if listed else 1.0
        rate_in, rate_out = (r * bills for r in m.rates(input_tokens))
        tokens = min(written * wordy, max_tokens or float("inf"))
        out[m.id] = Forecast(rate_in, rate_out, tokens, (input_tokens * rate_in + tokens * rate_out) / 1e6)
    return out


def typical_ms(ledger: EvidenceLedger, family: str, models: Iterable[str]) -> dict[str, float]:
    """Each model's middling answer time, or nothing at all if they can't be compared fairly. Self-tests are shorter than
    real work, so one model's real calls are never held against another's self-tests."""
    models = list(models)
    for practice in (False, True):
        times = {m: ledger.latencies(family, m, practice=practice) for m in models}
        if times and all(len(t) >= STEADY for t in times.values()):
            return {m: median(t) for m, t in times.items()}
    return {}


def cost_of_wrong(family: str, usual: float) -> float:
    return max(usual, COMPARED.get(family, 0.0))


def likely_right(correct: int, graded: int) -> float:
    """The middle of the 95% range, so 30 out of 30 counts as about 94%, not as certain."""
    return (correct + 2) / (graded + 4)


def full_cost(usd: float, correct: int, graded: int, ms: float, *, wrong_usd: float, second_usd: float) -> float:
    return usd + (1 - likely_right(correct, graded)) * wrong_usd + ms / 1000 * second_usd
