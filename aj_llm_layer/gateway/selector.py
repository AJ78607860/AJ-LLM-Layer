"""Provider-agnostic model selection: the right model for the task, cheapest that is proven correct.

For each request the selector builds a shortlist from the catalogue and orders it:

1. **Hard gates.** Drop models whose provider has no key, may not see this data
   (personal data → approved providers only), is benched for credit/auth problems
   or over its spend limit, or whose context/output limits are too small.
2. **Proven models first.** Models in the requested tier with enough graded
   evidence for this task family go through the routing engine
   (`aj_llm_layer.routing.engine`): it removes any model below the quality bar or
   reliability bar. The rest are ranked by the chosen strategy, by default
   `best_value`: the bill, the risk of a wrong answer and the wait, added up in
   dollars (value.py). `cost_efficient` is the lowest cost per *correct* answer.
3. **Untested next.** Models without enough evidence yet, cheapest first for what
   this call is likely to use. A small share of traffic (`AJ_LLM_EXPLORE_RATE`) tries an
   untested model first so evidence keeps growing. For an app that compares models
   (`AJ_LLM_APP_MODELS`) the least used model goes first, until each has had
   `min_samples` turns on real calls.
4. **Proven-poor last.** Models with enough evidence that they fall below the bar
   are only used when nothing better is available.
5. **Stronger tiers as backup.** If every model in the requested tier fails, the
   next tier up is tried (never a weaker one).

Code review (`COMPARED`) is different: the brain compares models on the same real reviews (reviews.py), and once a model of
the tier asked for has enough grades, every model with enough grades is ranked by `best_value`, weaker tiers included.

A model that keeps failing (health.py) goes to the very end until it has rested.

No provider is preferred by name. Order comes from evidence and price only. An app on private
models is offered the companies in `AJ_LLM_AUTO_PROVIDERS`, any its request names, and a model sold through a gateway
that guarantees hosts which keep nothing (OpenRouter) once it is proven for that kind of task (`_earned`).
"""
from __future__ import annotations

import hashlib
import os
import random
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby
from statistics import median
from typing import Callable

from ..routing.contracts import Authorization, Model, Price, Snapshot
from ..routing.eligibility import quality_lower
from ..routing.engine import route
from ..routing.policies import Policy
from ..routing.tasks import FAMILIES
from .catalog import TIER_RANK, Catalog, CatalogModel
from .config import NOT_OPEN, NOT_PRIVATE, ONLY_WHEN_NAMED, ProviderConfig
from .evidence import COMPARED, HIGH_STAKES, EvidenceLedger
from .health import ProviderHealth
from .types import Attempt, CompletionRequest
from .value import Forecast, cost_of_wrong, forecasts, full_cost, typical_ms

ALL_CAPABILITIES = frozenset().union(*FAMILIES.values())
STRATEGIES = ("best_value", "cost_efficient", "quality_first", "balanced", "latency_sensitive")
DEMOTE = {"QUALITY_BELOW_THRESHOLD", "RELIABILITY_BELOW_THRESHOLD", "LATENCY_LIMIT_EXCEEDED"}


BACKUP = "backup"      # asked only when every first choice has failed (router._backups)


@dataclass(frozen=True)
class Candidate:
    provider: str
    model: str
    selection: str  # proven | untested | compare | explore | resting | proven_poor | stronger_tier | pinned | ordered | backup
    earned: bool = False   # from a company this app gets only proven models of: if its answer won't do, the usual ones are asked


@dataclass(frozen=True)
class SelectorSettings:
    strategy: str = "best_value"
    min_quality: float = 0.8
    min_samples: int = 30
    max_latency_ms: int = 120_000
    max_failure: float = 0.2
    max_evidence_age_days: int = 60
    explore_rate: float = 0.05
    wrong_usd: float = 0.05      # what a wrong answer costs you, for best_value
    second_usd: float = 0.0005   # what a second of waiting costs you, for best_value
    open_to_proven: bool = True  # may a proven OpenRouter model answer an app on private models?

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "SelectorSettings":
        env = dict(os.environ if env is None else env)

        def num(name, cast, default, lo, hi):
            try:
                value = cast(env.get(name, default))
            except (TypeError, ValueError):
                return default
            return default if not lo <= value <= hi else value
        strategy = (env.get("AJ_LLM_STRATEGY") or "best_value").strip()
        return cls(strategy=strategy if strategy in STRATEGIES else "best_value",
                   min_quality=num("AJ_LLM_MIN_QUALITY", float, 0.8, 0.0, 1.0),
                   min_samples=num("AJ_LLM_MIN_SAMPLES", int, 30, 1, 1_000_000),
                   max_latency_ms=num("AJ_LLM_MAX_LATENCY_MS", int, 120_000, 1, 3_600_000),
                   max_failure=num("AJ_LLM_MAX_FAILURE", float, 0.2, 0.0, 1.0),
                   max_evidence_age_days=num("AJ_LLM_MAX_EVIDENCE_AGE_DAYS", int, 60, 1, 365),
                   explore_rate=num("AJ_LLM_EXPLORE_RATE", float, 0.05, 0.0, 1.0),
                   wrong_usd=num("AJ_LLM_WRONG_ANSWER_USD", float, 0.05, 0.0, 1000.0),
                   second_usd=num("AJ_LLM_SECOND_USD", float, 0.0005, 0.0, 1000.0),
                   open_to_proven=(env.get("AJ_LLM_OPEN_TO_PROVEN") or "on").strip().lower() in ("on", "1", "true", "yes"))


def estimated_input_tokens(request: CompletionRequest) -> int:
    """Everything the model has to read: messages, tool results and calls, instructions and tool definitions."""
    chars = sum(m.chars() for m in request.messages) + len(request.system or "")
    chars += sum(len(t.name) + len(t.description) + len(str(t.parameters)) for t in request.tools)
    return max(chars, request.input_chars) // 4 + 8 * len(request.messages)


def _money(rate: float) -> Decimal:
    return Decimal(str(round(rate, 8)))


class Selector:
    def __init__(self, catalog: Catalog, ledger: EvidenceLedger, health: ProviderHealth,
                 providers: dict[str, ProviderConfig], available: set[str],
                 settings: SelectorSettings, *, clock: Callable[[], float],
                 rng: random.Random | None = None):
        self.catalog = catalog
        self.ledger = ledger
        self.health = health
        self.providers = providers
        self.available = available  # providers with a client (i.e. an API key)
        self.settings = settings
        self._clock = clock
        self._rng = rng or random.Random()

    # -- gates -------------------------------------------------------------------
    def _gate(self, m: CatalogModel, request: CompletionRequest, input_tokens: int) -> str | None:
        cfg = self.providers.get(m.provider)
        if cfg is None:
            return "provider_not_configured"
        refused = cfg.refuses(request, m.id)
        if refused:
            return refused
        if not m.private_host and not (request.model_pool == "all" and request.data_class == "non_personal"):
            return NOT_PRIVATE
        if request.wants_open and not m.open:
            return NOT_OPEN
        if m.provider not in self.available:
            return "no_api_key"
        blocked = self.health.blocked(m.provider)
        if blocked:
            return blocked
        if input_tokens + request.max_tokens > m.context_limit:
            return "context_limit"
        if request.max_tokens > m.output_limit:
            return "output_limit"
        return None

    def _earned(self, m: CatalogModel, request: CompletionRequest, input_tokens: int) -> bool:
        """May this model answer an app on private models if it turns out to be proven? Its company isn't one the Layer picks
        from by itself, so it must be sold through a gateway that can be told to use only hosts that keep nothing
        (`routing_privacy`), and every other rule holds: private, approved for this data. A company called directly, such as
        xAI, keeps calls for a while, so it stays out. Two kinds of call stay out too, because the brain's tests say nothing about them: those with tools, and reviews (COMPARED), which
        have no quality bar to pass."""
        if not self.settings.open_to_proven or not self.providers[m.provider].spec.get("routing_privacy") or m.tier != request.tier or request.task_family in COMPARED \
                or request.tools or any(x.tool_calls or x.tool_results for x in request.messages):
            return False
        return self.ledger.known_privately(request.task_family, m.id, self.settings.min_samples) \
            and self._gate(m, request.model_copy(update={"providers": (m.provider,)}), input_tokens) is None \
            and not self.health.resting(m.provider, m.id)

    def allowed(self, request: CompletionRequest) -> list[CatalogModel]:
        """Every awake model that may see this request, whatever its tier."""
        wanted = {p.lower() for p in request.providers} if request.providers else None
        tokens = estimated_input_tokens(request)
        return [m for m in self.catalog.models if (wanted is None or m.provider in wanted)
                and not self._gate(m, request, tokens) and not self.health.resting(m.provider, m.id)]

    # -- main ----------------------------------------------------------------------
    def shortlist(self, request: CompletionRequest, *, compare: bool = False,
                  open_to_proven: bool = True) -> tuple[list[Candidate], list[Attempt], dict]:
        from .understand import resolve
        request, _ = resolve(request)
        input_tokens = estimated_input_tokens(request)
        skipped: list[Attempt] = []
        wanted = {p.lower() for p in request.providers} if request.providers else None
        pool: list[CatalogModel] = []
        tired: list[CatalogModel] = []
        earned: list[CatalogModel] = []      # other companies': only what is proven of these is used
        weaker: list[CatalogModel] = []      # may only win on evidence, never stand in untested
        compared = request.task_family in COMPARED and (request.strategy or self.settings.strategy) == "best_value"
        for m in self.catalog.models:
            if wanted is not None and m.provider not in wanted:
                continue
            if TIER_RANK[m.tier] < TIER_RANK[request.tier]:
                if compared and not self._gate(m, request, input_tokens) and not self.health.resting(m.provider, m.id):
                    weaker.append(m)
                continue
            reason = self._gate(m, request, input_tokens)
            if reason == ONLY_WHEN_NAMED and open_to_proven and self._earned(m, request, input_tokens):
                earned.append(m)
            elif reason == ONLY_WHEN_NAMED or (reason in (NOT_PRIVATE, NOT_OPEN) and wanted is None):
                continue                  # not on offer for this request, so not worth reporting as skipped
            elif reason:
                skipped.append(Attempt(provider=m.provider, model=m.id, outcome=f"skipped:{reason}"))
            else:
                (tired if self.health.resting(m.provider, m.id) else pool).append(m)

        likely = forecasts(self.ledger, request.task_family, (*pool, *tired, *weaker, *earned), input_tokens=input_tokens,
                           max_tokens=request.max_tokens)

        def price(m: CatalogModel) -> float:
            return likely[m.id].usd

        # Equal prices are broken at random, never by name: sorting by name quietly favoured one provider
        # (first live call, 26 Nov: claude-sonnet-5-5 always beat the equally priced gpt-6.2-sol).
        tie = {m.id: self._rng.random() for m in (*pool, *weaker, *earned)}

        same_tier = [m for m in pool if m.tier == request.tier]
        proven, demoted, decision_info = self._rank_with_engine([*same_tier, *earned], request, input_tokens, likely, tie,
                                                                {m.id for m in earned})
        demoted = [i for i in demoted if i not in {m.id for m in earned}]
        if compared and (best := self._compared(same_tier, weaker, request.task_family, likely, tie)):
            proven, demoted = best, [i for i in demoted if i not in best]
        untested = sorted((m for m in same_tier if m.id not in proven and m.id not in demoted),
                          key=lambda m: (price(m), tie[m.id]))
        by_id = {m.id: m for m in (*pool, *weaker, *earned)}
        ordered: list[Candidate] = [Candidate(by_id[i].provider, i, "proven", by_id[i] in earned) for i in proven]
        turns = {}
        if compare:
            used = {m.id: self.ledger.turns(request.task_family, m.id) for m in same_tier if m.id not in demoted}
            turns = {i: n for i, n in used.items() if n < self.settings.min_samples}
        if turns:
            pick = min((m for m in same_tier if m.id in turns), key=lambda m: (turns[m.id], price(m), tie[m.id]))
            self.ledger.take_turn(request.task_family, pick.id)
            ordered = [Candidate(pick.provider, pick.id, "compare"), *(c for c in ordered if c.model != pick.id)]
            untested = [m for m in untested if m.id != pick.id]
        elif untested and proven and request.task_family not in HIGH_STAKES and self._rng.random() < self.settings.explore_rate:
            pick = min(untested, key=lambda m: (self._graded(request.task_family, m.id), price(m)))
            ordered.insert(0, Candidate(pick.provider, pick.id, "explore"))
            untested = [m for m in untested if m.id != pick.id]
        ordered += [Candidate(m.provider, m.id, "untested") for m in untested]
        ordered += [Candidate(by_id[i].provider, i, "proven_poor") for i in demoted]
        higher = sorted((m for m in pool if m.tier != request.tier),
                        key=lambda m: (TIER_RANK[m.tier], price(m), tie[m.id]))
        ordered += [Candidate(m.provider, m.id, "stronger_tier") for m in higher]
        ordered += [Candidate(m.provider, m.id, "resting")
                    for m in sorted(tired, key=lambda m: (TIER_RANK[m.tier], price(m)))]
        return ordered, skipped, decision_info

    def _graded(self, family: str, model_id: str) -> int:
        ev = self.ledger.evidence(family, model_id)
        return ev.samples if ev else 0

    def _compared(self, asked: list[CatalogModel], weaker: list[CatalogModel], family: str,
                  likely: dict[str, Forecast], tie: dict[str, float]) -> list[str]:
        """Every model with enough grades, best value first. Empty until one of the tier asked for has them too, so a
        weaker model never wins for want of a rival."""
        s, now, known = self.settings, self._clock(), {}
        for m in (*asked, *weaker):
            e = self.ledger.evidence(family, m.id)
            if e and e.samples >= s.min_samples and now - e.observed_at <= s.max_evidence_age_days * 86400 \
                    and e.failure_rate + e.timeout_rate <= s.max_failure and e.latency_p95_ms <= s.max_latency_ms:
                known[m.id] = e
        if not any(m.id in known for m in asked):
            return []
        ms, wrong = typical_ms(self.ledger, family, known), cost_of_wrong(family, s.wrong_usd)
        return sorted(known, key=lambda i: (full_cost(likely[i].usd, known[i].successes, known[i].samples, ms.get(i, 0.0),
                                                      wrong_usd=wrong, second_usd=s.second_usd), tie[i]))

    def _rank_with_engine(self, models: list[CatalogModel], request: CompletionRequest,
                          input_tokens: int, likely: dict[str, Forecast], tie: dict[str, float],
                          earned: set[str] = frozenset()) -> tuple[list[str], list[str], dict]:
        if not models:
            return [], [], {"status": "NO_CANDIDATES"}
        now = int(self._clock())
        s = self.settings
        strategy = request.strategy or s.strategy
        engine_strategy = "cost_efficient" if strategy == "best_value" else strategy   # the engine sets the bar
        # Every model in reach has passed the owner's rules, so high-stakes work may be won here, past the engine's own bar.
        careful = request.task_family in HIGH_STAKES
        engine_models = []
        for m in models:
            engine_models.append(Model(
                id=m.id, provider=m.provider, version=self.catalog.version, approved=True,
                provider_approved=True, enabled=True, capabilities=ALL_CAPABILITIES,
                modalities=frozenset({"text"}), context_limit=m.context_limit,
                output_limit=m.output_limit, regions=frozenset({"global"}),
                residencies=frozenset({"global"}), model_class="restricted" if careful else "standard",
                price=Price(version=self.catalog.version, expires_at=now + 86400, currency="USD",
                            # What this model really bills and writes. The engine counts the most the call
                            # allows, so the rate is spread over that.
                            input_per_million=_money(likely[m.id].input_rate),
                            output_per_million=_money(likely[m.id].output_rate * likely[m.id].output_tokens
                                                      / request.max_tokens),
                            cached_per_million=_money(m.cached)),
                evidence=self.ledger.evidence(request.task_family, m.id)))
        registry = Snapshot(version=self.catalog.version, expires_at=now + 86400,
                            models=tuple(engine_models))
        auth = Authorization(
            tenant_ref=hashlib.sha256(b"aj-llm-layer-gateway").hexdigest(), version="gateway-v1",
            expires_at=now + 86400, region="global", residency="global",
            privacy_class="personal" if request.data_class == "personal" else "non_personal",
            allowed_models=frozenset(m.id for m in models),
            allowed_strategies=frozenset({engine_strategy}), budget_remaining=Decimal("1000"),
            currency="USD", privacy_available=True, budget_available=True, feature_enabled=True,
            restricted_approved=careful)
        policy = Policy(version="gateway-v1", strategy=engine_strategy, approved=True, enabled=True,
                        min_quality=s.min_quality, min_samples=s.min_samples,
                        max_evidence_age=s.max_evidence_age_days * 86400,
                        max_latency_ms=s.max_latency_ms, max_failure=s.max_failure, retries=1)
        task = {"families": (request.task_family,), "input_tokens": input_tokens,
                "output_tokens": request.max_tokens, "structured": request.json_mode,
                "criticality": "normal"}
        decision = route(task, registry, auth, policy, now=now, correlation_id="gateway")
        if strategy == "best_value":
            evidence = {m.id: m.evidence for m in engine_models}
            ms = typical_ms(self.ledger, request.task_family, [r.model_id for r in decision.eligible])
            if not ms and any(r.model_id in earned for r in decision.eligible):
                # Real calls and self-tests don't compare fairly, but a slow newcomer must not win for want of a comparison.
                ms = {i: median(t) for i in evidence if (t := self.ledger.latencies(request.task_family, i, practice=False)
                                                       or self.ledger.latencies(request.task_family, i, practice=True))}

            def order(r):
                e = evidence[r.model_id]
                return full_cost(float(r.expected_cost), e.successes, e.samples, ms.get(r.model_id, 0.0),
                                 wrong_usd=s.wrong_usd, second_usd=s.second_usd), tie[r.model_id]
            proven = [r.model_id for r in sorted(decision.eligible, key=order)]
        else:   # the engine breaks a dead heat by name, which would favour one company
            heats = groupby(decision.eligible, key=lambda r: (r.expected_cost, r.cost_per_success, r.latency_p95_ms,
                                                              r.quality_lower))
            proven = [r.model_id for _, heat in heats for r in sorted(heat, key=lambda r: tie[r.model_id])]
        demoted = [mid for mid, reasons in decision.excluded.items()
                   if "INSUFFICIENT_EVIDENCE" not in reasons and DEMOTE & set(reasons)]
        if careful:       # five hundred grades to be trusted, but no more than the usual few to be held back
            demoted = [m.id for m in engine_models if m.id not in proven and (e := m.evidence)
                       and e.samples >= s.min_samples and now - e.observed_at <= policy.max_evidence_age
                       and (quality_lower(m) < s.min_quality or e.failure_rate + e.timeout_rate > s.max_failure)]
            failed = [m.id for m in models if self.ledger.fails_checks(
                request.task_family, m.id, min_samples=s.min_samples, min_quality=s.min_quality, max_age=policy.max_evidence_age)]
            proven, demoted = [i for i in proven if i not in failed], demoted + [i for i in failed if i not in demoted]
        info = {"status": decision.status, "strategy": strategy,
                "excluded": {k: list(v) for k, v in decision.excluded.items()}}
        return proven, demoted, info
