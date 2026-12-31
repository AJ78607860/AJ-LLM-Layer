"""Every model on the market: what each company sells, what it costs, and how it treats data.

Two sources, joined:

* `market.json`: a price list for every company in providers.json, rebuilt by scripts/build_market.py.
* Each company's own `/models` list, read with the owner's key when an app opens the supermarket. It is the
  authority on what is on sale today, so a model released this morning can be called by name this morning.

The models the Layer picks by itself are the few in catalog.json, which have a tier. Everything here can be asked
for by name: `providers: ["openrouter"], model: "z-ai/glm-5.4"`.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib import resources
from typing import Callable

import httpx

from .catalog import Catalog
from .config import CORE_PROVIDERS, PRIVATE_RATINGS, SPECS, SWITCHED_OFF, GatewayConfig

log = logging.getLogger("aj_llm_layer.gateway")
FRESH = 6 * 3600          # how long a company's own list is used before it is read again
RETRY = 300               # and how long after a failed read
LIST_TIMEOUT = 8.0
NOT_TEXT = re.compile(r"embed|lyria|robotics|tts|audio|image|veo|genie|guard|rerank|ocr|realtime|whisper|"
                      r"transcri|moderation|speech|video|diffusion|flux")


@dataclass(frozen=True)
class Listing:
    model: str
    input: float | None = None        # USD per million tokens; None: not known
    output: float | None = None
    context: int = 0
    steps: tuple = ()                 # (prompt tokens above which it applies, input, output), rising
    last_day: str = ""
    cached: float | None = None
    most_output: int = 0
    tools: bool = False
    score: float | None = None        # Artificial Analysis's intelligence index, where the list carries it
    released: float = 0.0             # when its seller first listed it (Unix time)
    private_host: bool | None = None  # a gateway's model: whether a host that keeps nothing sells it; None: not known
    open: bool = False                # its weights are published; a list that doesn't say counts as no

    def cost(self, tokens_in: int, tokens_out: int) -> float | None:
        price_in, price_out = self.input, self.output
        for above, step_in, step_out in self.steps:
            if tokens_in > above:
                price_in, price_out = step_in, step_out
        if price_in is None or price_out is None:
            return None
        return round((tokens_in * price_in + tokens_out * price_out) / 1_000_000, 8)


@lru_cache(maxsize=1)
def price_list() -> dict[str, dict[str, Listing]]:
    data = json.loads(resources.files("aj_llm_layer.gateway").joinpath("market.json").read_text(encoding="utf-8"))
    return as_listings(data["providers"])


def as_listings(providers: dict[str, list]) -> dict[str, dict[str, Listing]]:
    return {p: {r[0]: Listing(r[0], r[1], r[2], r[3], tuple(map(tuple, r[5])), r[6]) for r in rows}
            for p, rows in providers.items()}


def _per_million(value) -> float | None:
    try:
        price = float(value) * 1_000_000
    except (TypeError, ValueError):
        return None
    return round(price, 6) if price >= 0 else None        # OpenRouter writes -1 for "depends"


def _facts(row: dict) -> dict:
    """What a gateway's list says about a model beyond its price. Anything missing or misshapen is left out."""
    def number(*path):
        value = row
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None
    return {"most_output": int(number("top_provider", "max_completion_tokens") or 0),
            "tools": "tools" in (row.get("supported_parameters") or ()),
            "score": number("benchmarks", "artificial_analysis", "intelligence_index"), "released": number("created") or 0.0,
            "open": row.get("is_open_weight") is True}


class Market:
    def __init__(self, config: GatewayConfig, catalog: Catalog, client: httpx.Client, *,
                 clock: Callable[[], float] = time.time):
        self._configs = {p.name: p for p in config.providers}
        self._missing = config.missing
        self.catalog = catalog
        self._client = client
        self._clock = clock
        self.prices = price_list()        # replaced each day by prices.py
        self.priced_on = ""               # the day that last worked
        self.off_sale: dict = {}          # catalogue models taken off the shelf because their seller stopped listing them
        self._live: dict[str, dict[str, Listing]] = {}
        self._due: dict[str, float] = {}
        self._lock = threading.Lock()

    # -- companies' own lists --------------------------------------------------------
    def fetch(self, name: str) -> dict[str, Listing] | None:
        """One company's own list, or None if it can't be read."""
        cfg = self._configs[name]
        rows = self._read(cfg, "/models")
        if rows is None:
            return None
        path = cfg.spec.get("private_hosts_path")
        hosts = self._read(cfg, path) if path else None
        keeps_nothing = None if hosts is None else {str(h.get("model_id")) for h in hosts if isinstance(h, dict)}
        known, out = self.prices.get(name, {}), {}
        for row in rows:
            model = str(row.get("id") or "").removeprefix("models/") if isinstance(row, dict) else ""
            if not model or NOT_TEXT.search(model.lower()) or model.endswith(":batch"):
                continue
            kinds = (row.get("architecture") or {}).get("output_modalities")
            if kinds and "text" not in kinds:
                continue
            listing = known.get(model) or Listing(model)
            if cfg.spec.get("live_prices"):
                price, context = row.get("pricing") or {}, row.get("context_length")
                listing = Listing(model, _per_million(price.get("prompt")), _per_million(price.get("completion")),
                                  context if isinstance(context, int) else listing.context,
                                  cached=_per_million(price.get("input_cache_read")), **_facts(row))
            if keeps_nothing is not None:
                listing = replace(listing, private_host=model in keeps_nothing)
            out[model] = listing
        return out or None

    def _read(self, cfg, path: str) -> list | None:
        header = cfg.spec.get("auth_header")
        headers = {header: cfg.api_key} if header else {"Authorization": f"Bearer {cfg.api_key}"}
        try:
            response = self._client.get(cfg.base_url.rstrip("/") + path, headers=headers, timeout=LIST_TIMEOUT)
            rows = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None
        rows = rows.get("data") if isinstance(rows, dict) else rows      # some send a bare list
        return rows if isinstance(rows, list) else None

    def refresh(self) -> None:
        """Read the lists that are due, all at once."""
        now = self._clock()
        with self._lock:     # one caller reads; the rest use what is there
            due = [n for n, c in self._configs.items()
                   if n not in CORE_PROVIDERS and c.api_key and c.base_url and self._due.get(n, 0) <= now]
            self._due.update({n: now + RETRY for n in due})
        if not due:
            return
        with ThreadPoolExecutor(max_workers=min(16, len(due))) as pool:
            for name, found in zip(due, pool.map(self.fetch, due)):
                log.info("company_list_read provider=%s models=%s", name, len(found) if found else "failed")
                if found:
                    self._live[name] = found
                    self._due[name] = now + FRESH

    def live(self, name: str) -> dict[str, Listing]:
        """A company's own list as last read; empty if it hasn't been."""
        return self._live.get(name, {})

    def is_open(self, name: str, model: str) -> bool:
        """Whether a model's weights are published, by the catalogue or the company's own list. Not known means no."""
        listed = self.live(name).get(model)
        return bool(listed and listed.open) or any(m.open for m in self.catalog.models if (m.provider, m.id) == (name, model))

    # -- reading -----------------------------------------------------------------------
    def listings(self, name: str) -> dict[str, Listing]:
        shelf = {m.id: Listing(m.id, m.input, m.output, m.context_limit,
                               ((m.long_above, m.long_input, m.long_output),) if m.long_above else ())
                 for m in self.catalog.models if m.provider == name}
        rows = {**(self._live.get(name) or self.prices.get(name, {}))}
        rows.update({i: replace(row, private_host=rows[i].private_host if i in rows else None) for i, row in shelf.items()})
        return rows

    def size(self, name: str) -> int:
        return len(self.listings(name))

    def cost(self, name: str, model: str, tokens_in: int, tokens_out: int) -> float | None:
        for rows in (self._live.get(name, {}), self.prices.get(name, {})):
            if model in rows and (cost := rows[model].cost(tokens_in, tokens_out)) is not None:
                return cost
        return None

    def companies(self) -> dict[str, dict]:
        out = {}
        for name in dict.fromkeys((*SPECS, *self._configs)):
            if self._missing.get(name) == SWITCHED_OFF:
                continue
            cfg = self._configs.get(name)
            spec = cfg.spec if cfg and cfg.spec else SPECS.get(name, {})
            state = self._missing.get(name) or ("ready" if cfg and cfg.api_key else "no_api_key")
            out[name] = {
                "label": spec.get("label", name), "kind": spec.get("kind", "host"), "state": state,
                "key_setting": next(iter(spec.get("keys") or ()), f"AJ_LLM_{name.upper()}_API_KEY"),
                "private": cfg.private if cfg else spec.get("privacy") in PRIVATE_RATINGS,
                "privacy": {"rating": spec.get("privacy", "unclear"), "why": spec.get("privacy_note", ""),
                            "source": spec.get("privacy_source", ""), "checked": spec.get("privacy_checked", ""),
                            "keeps_data": spec.get("retention", ""), "runs_in": spec.get("where", "")},
                "approved_for": ["non_personal", *(["code"] if cfg and cfg.code_approved else []),
                                 *(["personal"] if cfg and cfg.personal_data_approved else [])]}
        return out

    def search(self, pool: str, *, search: str = "", provider: str = "", ready: bool = False,
               max_input_price: float | None = None, sort: str = "name", limit: int = 100, offset: int = 0,
               no_key: bool = False, picked: bool = False) -> dict:
        """The models a call on this pool may name. `pool` is already settled by the app's rule. `no_key` keeps only
        what still needs a key, `picked` only what the Layer picks by itself."""
        self.refresh()
        words, tiers = search.lower().split(), {(m.provider, m.id): m.tier for m in self.catalog.models}
        today = time.strftime("%Y-%m-%d", time.gmtime(self._clock()))
        companies, rows = {}, []
        for name, company in self.companies().items():
            if (pool != "all" and not company["private"]) or (provider and name != provider) \
                    or (ready and company["state"] != "ready") or (no_key and company["state"] == "ready"):
                continue
            cfg, sold = self._configs.get(name), 0
            for item in self.listings(name).values():
                weak = item.private_host is False or bool(cfg and cfg.trains_on(item.model))
                if (item.last_day and item.last_day <= today) or (weak and pool != "all"):
                    continue
                sold += 1
                if not all(w in f"{item.model} {name} {company['label']}".lower() for w in words) or (
                        max_input_price is not None and (item.input is None or item.input > max_input_price)) or (
                        picked and (name, item.model) not in tiers):
                    continue
                rows.append({"model": item.model, "provider": name, "private": company["private"] and not weak,
                             "ready": company["state"] == "ready", "input_per_m": item.input,
                             "output_per_m": item.output, "context": item.context or None,
                             "tier": tiers.get((name, item.model))})
            companies[name] = {**company, "models": sold, "live": name in self._live}
        rows.sort(key={
            "price": lambda r: (r["input_per_m"] is None, r["input_per_m"] or 0, r["output_per_m"] or 0, r["model"]),
            "ready": lambda r: (not r["ready"], r["provider"] != "openrouter", r["provider"], not r["tier"], r["model"].lower()),
        }.get(sort, lambda r: (r["model"].lower(), r["provider"])))
        return {"pool": pool, "total": len(rows), "models": rows[offset:offset + limit], "providers": companies}
