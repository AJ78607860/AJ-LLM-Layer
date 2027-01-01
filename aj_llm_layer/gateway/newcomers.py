"""New models the Layer picks from without anyone editing catalog.json.

Once a day, after prices are read, every model on OpenRouter's list is held to one rule. Those that pass join the shelf
the brain picks from; one that stops passing, or is no longer sold, leaves it. The owner chose this on 28 Dec 2026.

A model joins when it has all of these:
* a price, tool use, and a first listing within the last year;
* a published score (Artificial Analysis's intelligence index, which OpenRouter's list carries) at or above its tier's;
* no copy already on the shelf from a company we have a key for, and no variant suffix such as `:free`.

Its tier comes from its price, so it competes with models that cost about the same. Joining only lets a model be tried:
it has to earn its place on evidence like any other. Privacy rules and data approvals are untouched, a model no
zero-retention host sells is kept from private calls, and an app on private models gets a newcomer only once it is proven
(selector.py).
"""
from __future__ import annotations

import logging
from dataclasses import replace

from .catalog import Catalog, CatalogModel

log = logging.getLogger("aj.llm_layer.gateway.newcomers")
SELLER = "openrouter"
YEAR = 365 * 86400
TIERS = (("fast", 1.5, 20), ("standard", 10.0, 30), ("smart", float("inf"), 45))   # tier, dearest output price, lowest score
MOST = 40                    # each one costs about 30 trial calls for each kind of task, so the shelf has an end
OUTPUT = 8192                # where the list doesn't say how much a model may write


def bare(model: str) -> str:
    """A model's name without its seller, however it is spelt: `anthropic/claude-opus-5.5` is `claude-opus-5-5`."""
    return model.split("/")[-1].lower().replace(".", "-")


def tier_of(item) -> str | None:
    """The tier a model would join, or None if it doesn't pass."""
    if ":" in item.model or not item.tools or item.score is None or not item.input or not item.output or not item.context:
        return None
    tier, _, lowest = next(t for t in TIERS if item.output <= t[1])
    return tier if item.score >= lowest else None


def shelved(catalog: Catalog, listed: dict, now: float, disabled: set[str] = frozenset(),
            keyed: set[str] | None = None) -> tuple[Catalog, list[dict]]:
    """The catalogue with today's newcomers, and what joined or left. An empty list, such as a failed read, changes nothing.
    `keyed`: the companies we have a key for. A model we could only buy from a company without one doesn't count as ours,
    or its entry would keep OpenRouter's copy out (Grok, until 1 Jan 2027)."""
    if not listed:
        return catalog, []
    ours = [m for m in catalog.models if not m.joined]
    before, known = {m.id: m for m in catalog.models if m.joined}, {bare(m.id) for m in ours if keyed is None or m.provider in keyed}
    good = [(item, tier) for item in listed.values() if item.model not in disabled and bare(item.model) not in known
            and now - item.released <= YEAR and (tier := tier_of(item))]
    good.sort(key=lambda x: (-x[0].score, x[0].output, x[0].model))
    joined = [CatalogModel(id=i.model, provider=SELLER, tier=tier, input=i.input, output=i.output,
                           cached=i.input if i.cached is None else i.cached, context_limit=i.context,
                           output_limit=i.most_output or min(OUTPUT, i.context), joined=True,
                           private_host=i.private_host is True, open=i.open) for i, tier in good[:MOST]]
    if {m.id: m for m in joined} == before:
        return catalog, []
    after = {m.id for m in joined}
    changes = [{"model": m.id, "provider": SELLER, "change": "joined", "used": True} for m in joined if m.id not in before]
    changes += [{"model": i, "provider": SELLER, "change": "left", "used": True} for i in before if i not in after]
    return replace(catalog, models=(*ours, *joined)), changes


def refresh(gateway, disabled: set[str]) -> list[dict]:
    if SELLER not in gateway.selector.available:
        return []
    catalog, changes = shelved(gateway.catalog, gateway.market.live(SELLER), gateway.wall(), disabled, gateway.selector.available)
    if catalog is not gateway.catalog:
        gateway.use_catalog(catalog)
        log.warning("newcomers shelf=%s joined=%s left=%s", sum(m.joined for m in catalog.models),
                    sum(c["change"] == "joined" for c in changes), sum(c["change"] == "left" for c in changes))
    return changes
