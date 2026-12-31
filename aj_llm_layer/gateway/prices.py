"""Prices that keep themselves up to date.

Once a day the running service reads LiteLLM's open price list (MIT licence, (c) Berri AI) and the companies' own
lists, then corrects the catalogue it routes with:

* a price nobody has checked by hand (`price_verified: false`) takes the new one;
* a hand-checked price stays, and the difference is reported;
* a change of more than four times either way is reported, never taken: it is more likely a mistake in the list;
* a model its gateway no longer sells comes off the shelf, and goes back on if it is sold again.

Only prices and names are read, nothing is sent, and a failed read changes nothing.
"""
from __future__ import annotations

import logging
import re
from dataclasses import replace

import httpx

from .catalog import Catalog
from .config import SPECS
from .market import as_listings

log = logging.getLogger("aj.llm_layer.gateway.prices")
SOURCE = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
BIGGEST_CHANGE = 4.0
STEP = re.compile(r"^input_cost_per_token_above_(\d+)k_tokens$")
NOT_CHAT = re.compile(r"embed|lyria|robotics|tts|audio|image|veo|genie|prompt-guard|llama-guard|safeguard|rerank|ocr|"
                      r"deep-research|realtime|live|container|whisper|-exp-\d{4}")
PREFIX = {"cohere_chat": "", "amazon_nova": "amazon-nova/"}


def usd(per_token) -> float | None:
    return None if per_token is None else round(float(per_token) * 1e6, 6)


def row(model: str, e: dict) -> list:
    """[id, USD in per million, USD out, context, most output, [[above tokens, in, out], ...], last day]"""
    tin, tout, steps = usd(e.get("input_cost_per_token")), usd(e.get("output_cost_per_token")), []
    for i, t in enumerate(e.get("tiered_pricing") or []):
        if "range" not in t:
            continue
        a, b = usd(t.get("input_cost_per_token")), usd(t.get("output_cost_per_token"))
        if i == 0:
            tin, tout = a, b
        else:
            steps.append([int(t["range"][0]), a, b])
    if not steps:
        for key in e:
            if m := STEP.match(key):
                out = e.get(key.replace("input", "output"))
                steps.append([int(m[1]) * 1000, usd(e[key]), usd(out) if out is not None else tout])
    steps = [x for x in steps if x[1] or x[2]]
    if not tin and not tout and not model.endswith(":free"):
        tin = tout = None        # the source writes 0 for "not known" as well as for free
    return [model, tin, tout, e.get("max_input_tokens") or 0, e.get("max_output_tokens") or 0, sorted(steps),
            e.get("deprecation_date") or ""]


def build(source: dict, today: str) -> dict:
    out: dict[str, list] = {}
    for name, spec in SPECS.items():
        market, rows = spec.get("market"), {}
        for key, e in source.items():
            if not market or e.get("litellm_provider") != market or e.get("mode") != "chat":
                continue
            ends = e.get("supported_endpoints")
            if ends and "/v1/chat/completions" not in ends or (e.get("deprecation_date") or "9") <= today:
                continue
            model = key.removeprefix(PREFIX.get(market, market + "/"))
            if NOT_CHAT.search(model.lower()) or key.startswith("ft:") or name == "perplexity" and not model.startswith("sonar"):
                continue
            rows[model] = row(model, e)
        out[name] = sorted(rows.values())
    return {"generated": today, "source": "LiteLLM model_prices_and_context_window (MIT licence, (c) Berri AI)", "providers": out}


def corrected(catalog: Catalog, market) -> tuple[Catalog, list[dict]]:
    """The catalogue at today's prices, and every difference found."""
    models, changes = [], []
    for m in catalog.models:
        if m.joined:                 # newcomers.py renews these, price and all
            models.append(m)
            continue
        own = SPECS.get(m.provider, {}).get("live_prices")
        listed = market.live(m.provider) if own else market.prices.get(m.provider, {})
        now = listed.get(m.id)
        if own and listed and now is None:
            changes.append({"model": m.id, "provider": m.provider, "change": "no_longer_sold", "used": True})
            continue
        if now and now.input and now.output and (abs(now.input / m.input - 1) > .01 or abs(now.output / m.output - 1) > .01):
            ratios = (now.input / m.input, now.output / m.output)
            use = (own or not m.price_verified) and all(1 / BIGGEST_CHANGE <= r <= BIGGEST_CHANGE for r in ratios)
            changes.append({"model": m.id, "provider": m.provider, "change": "price", "used": bool(use),
                            "was": [m.input, m.output], "now": [now.input, now.output]})
            if use:
                step = next((s for s in now.steps if s[0] == m.long_above), None)
                m = replace(m, input=now.input, output=now.output, cached=m.cached * ratios[0],
                            long_input=step[1] if step else m.long_input, long_output=step[2] if step else m.long_output)
        models.append(m)
    return Catalog(catalog.version, tuple(models)), changes


def refresh(gateway, client: httpx.Client, today: str) -> list[dict]:
    """Read today's prices and use them. Returns what changed."""
    try:
        response = client.get(SOURCE, timeout=60)
        source = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        source = None
    if isinstance(source, dict) and len(source) > 1000:       # a stub or an error page must not empty the list
        try:
            gateway.market.prices = as_listings(build(source, today)["providers"])
            gateway.market.priced_on = today
        except Exception as exc:  # noqa: BLE001 - the list changed shape: keep yesterday's
            log.warning("price_list_unreadable error=%s", type(exc).__name__)
    else:
        log.warning("price_list_unavailable")
    gateway.market.refresh()
    off = gateway.market.off_sale
    back = [m for i, m in off.items() if i in gateway.market.live(m.provider)]
    before = Catalog(gateway.catalog.version, (*(m for m in gateway.catalog.models if m.id not in {b.id for b in back}), *back))
    catalog, changes = corrected(before, gateway.market)
    for m in back:
        del off[m.id]
        changes.append({"model": m.id, "provider": m.provider, "change": "back_on_sale", "used": True})
    gone = {c["model"] for c in changes if c["change"] == "no_longer_sold"}
    off.update({m.id: m for m in before.models if m.id in gone})
    if any(c["used"] for c in changes):
        gateway.use_catalog(catalog)
    for c in changes:
        log.warning("price_check model=%s change=%s used=%s", c["model"], c["change"], c["used"])
    return changes
