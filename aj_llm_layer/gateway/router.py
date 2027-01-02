"""The execution gateway: one call in, the right model out, with fallback.

Selection modes (`AJ_LLM_SELECTION`):

* `routed` (default) — provider-agnostic. The selector (selector.py) shortlists
  every catalogued model that may take this request and orders them by evidence
  of correct answers and price; the gateway tries them in that order.
* `ordered` — legacy fixed provider order (`AJ_LLM_PROVIDER_ORDER`).

Whatever the mode, each attempt:
- skips providers that may not see this data, have no key, are benched for being
  out of credit / bad key, or are over their spend limit (health.py);
- gets what is left of the call's time budget, so no model is asked once the app has stopped waiting;
- retries once on timeouts/5xx, waits out a short "too many requests" when nobody else can answer, then falls back on anything another model could
  fix (out of credit, rate limit, bad key, outage, unknown model);
- returns bad requests and refusals straight away;
- records content-free evidence (outcome, latency, cost) per task family and model.

Logs carry only metadata. Never prompts, outputs or keys.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Callable, Iterator

import httpx

from .app_limits import TRIES, AppLimits, cost_of
from .catalog import Catalog, load_catalog
from .config import APP_FAMILIES, CORE_PROVIDERS, NOT_OPEN, ONLY_WHEN_NAMED, PURPOSE_FAMILIES, GatewayConfig, ProviderConfig, load_config
from .errors import FALLBACK_KINDS, MODEL_FAULTS, RETRY_KINDS, ErrorKind, GatewayError, ProviderError
from .evidence import COMPARED, HIGH_STAKES, EvidenceLedger
from .health import MemoryStore, ProviderHealth, build_store
from .insight import snapshot, standing
from .live import LiveCalls
from .market import Market
from .providers import AnthropicProvider, CompatibleProvider, OpenAIProvider, Provider, XAIProvider
from .reviews import Sample
from .selector import BACKUP, Candidate, Selector, SelectorSettings, estimated_input_tokens
from .providers.anthropic import with_room
from .providers.base import Delta
from .types import Attempt, CompletionRequest, CompletionResult, StreamEvent, ToolCall, Usage
from .understand import resolve
from .usage import ONLY_CHOICE, Billed, Call, UsageLedger, call_log_seconds

log = logging.getLogger("aj.llm_layer.gateway")

_FACTORIES = {"openai": OpenAIProvider, "anthropic": AnthropicProvider, "xai": XAIProvider}
_FALLBACK_SKIPS = ("skipped:cooling_down", "skipped:spend_limit_reached", "skipped:provider_failed")
# Seconds one call may take over all its attempts. Apps give up after 120 s (LLMClient), so an answer after that is
# paid for and thrown away. A call that allows a single attempt longer than this gets that long instead.
REQUEST_BUDGET = 110.0
LEAST_LEFT = 5.0        # with less than this left, another attempt isn't worth starting
MOST_WAIT = 8.0         # longest a call waits for a provider that said "too many requests"
TRIES_KEPT = 20         # tries kept with a call
_CHOSEN = frozenset({"proven", "untested", "explore", "compare", "proven_poor"})   # reasons that say the Layer had a choice
TOOL_CALLS_KEPT = 20_000   # tool calls whose model is remembered, so a tool conversation stays on it


@dataclass
class Run:
    """One call being answered: what the usage ledger needs to know once it ends."""
    app: str
    request: CompletionRequest
    candidates: list[Candidate]
    skipped: tuple[Attempt, ...]        # ruled out before anything was tried
    tier_asked: bool = False            # the app named the tier, rather than leaving it to the gateway
    billed: list[Billed] = field(default_factory=list)
    failed_checks: set[str] = field(default_factory=set)   # call ids already graded wrong
    counted: bool = False
    clock: Callable[[], float] = time.monotonic
    started: float | None = None
    waited: float = 0.0                 # seconds spent waiting for providers; the rest of a call is the Layer's own
    tools: tuple = ()                   # (name, definition) of each tool the app sent
    live: str = ""                      # its id on the Live page (live.py)
    held: float | None = None           # set aside against the app's weekly limit (app_limits.py); None: it has none
    worst: dict[tuple[str, str], float] = field(default_factory=dict)   # the most one try of each model can cost
    asking: tuple[str, str] = ("", "")  # the company and model answering now, for a call that ends without an outcome


class Gateway:
    def __init__(self, config: GatewayConfig | None = None, *,
                 providers: dict[str, Provider] | None = None,
                 http_client: httpx.Client | None = None,
                 health: ProviderHealth | None = None,
                 catalog: Catalog | None = None,
                 settings: SelectorSettings | None = None,
                 ledger: EvidenceLedger | None = None,
                 usage: UsageLedger | None = None,
                 retry_delay: float = 0.5,
                 sleep: Callable[[float], None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] | None = None,
                 rng=None):
        from_env = config is None
        self.config = config or load_config()
        wall = wall_clock or time.time
        store = build_store(dict(os.environ)) if from_env and health is None else None
        self.health = health or ProviderHealth(store or MemoryStore(),
                                               spend_limits=self.config.spend_limits, clock=wall)
        self._configs: dict[str, ProviderConfig] = {p.name: p for p in self.config.providers}
        # Core companies stay on the shelf without a key, so a missing one shows up as skipped.
        self.catalog = (catalog or load_catalog(None if from_env else {})).on_sale({*CORE_PROVIDERS, *self._configs})
        self.ledger = ledger or EvidenceLedger(self.health.store, catalog_version=self.catalog.version,
                                               clock=wall)
        self.usage = usage or UsageLedger(self.health.store, clock=wall,
                                            keep_calls=call_log_seconds(dict(os.environ) if from_env else {}))
        self.app_limits = AppLimits(self.config.app_weekly_limits, self.health.store, clock=wall)
        self.live = LiveCalls(clock=wall)
        self.ledger.on_grade = self._graded
        self.wall = wall
        self.brain_seen = wall()               # when the brain last started a round (brain.py); /readyz reads it
        self.sampling = False                  # the brain turns this on when it has money to compare reviews with
        self.sample: Sample | None = None      # the latest real review, until the brain's next round
        self._clock = clock
        self._retry_delay = retry_delay
        self._sleep = sleep or (time.sleep if retry_delay else lambda seconds: None)
        self._asked_by: OrderedDict[tuple[str, str], tuple[str, str]] = OrderedDict()   # (app, tool call) -> model
        self._asked_lock = threading.Lock()
        # No cap on connections here: http.py limits how many calls run at once, and a call waiting for a connection
        # would look like a provider that timed out.
        client = http_client or httpx.Client(limits=httpx.Limits(max_connections=None, max_keepalive_connections=40))
        self.market = Market(self.config, self.catalog, client, clock=wall)
        if providers is not None:
            self._providers = dict(providers)
        else:
            self._providers = {}
            for p in self.config.providers:
                if p.api_key and p.name in _FACTORIES:
                    kwargs = {"client": client}
                    if p.base_url:
                        kwargs["base_url"] = p.base_url
                    self._providers[p.name] = _FACTORIES[p.name](p.api_key, **kwargs)
                elif p.api_key and p.base_url:
                    self._providers[p.name] = CompatibleProvider(p.name, p.spec, p.api_key, base_url=p.base_url,
                                                                 client=client, spare_key=p.spare_key,
                                                                 spare_first=p.spare_first)
        self.selector = Selector(self.catalog, self.ledger, self.health, self._configs,
                                 set(self._providers),
                                 settings or SelectorSettings.from_env(None if from_env else {}),
                                 clock=wall, rng=rng)

    # -- candidate selection -------------------------------------------------
    def _candidates(self, request: CompletionRequest,
                    app: str = "unknown", open_to_proven: bool = True) -> tuple[list[Candidate], list[Attempt], dict]:
        if request.model is not None:
            name = request.providers[0].lower()
            reason = self._provider_gate(name, request) or self._closed(name, request.model, request)
            if reason:
                return [], [Attempt(provider=name, model=request.model, outcome=f"skipped:{reason}")], {}
            return [Candidate(name, request.model, "pinned")], [], {}
        if self.config.selection == "routed":
            return self.selector.shortlist(request, compare=request.model_pool == "all"
                                           and self.config.app_models.get(app.lower()) == "compare",
                                           open_to_proven=open_to_proven)
        return self._ordered(request)

    def _provider_gate(self, name: str, request: CompletionRequest) -> str | None:
        cfg = self._configs.get(name)
        if cfg is None:
            return self.config.missing.get(name, "provider_not_configured")
        refused = cfg.refuses(request, request.model)
        if refused:
            return refused
        if name not in self._providers:
            return "no_api_key"
        return self.health.blocked(name)

    def _closed(self, name: str, model: str, request: CompletionRequest) -> str | None:
        return NOT_OPEN if request.wants_open and not self.market.is_open(name, model) else None

    def _ordered(self, request: CompletionRequest):
        order = [p.name for p in self.config.providers]
        if request.providers:
            wanted = [p.lower() for p in request.providers]
            order = [p for p in wanted if p in order]
        usable, skipped = [], []
        for name in order:
            model = (self._configs[name].models.get(request.tier)
                     or self.catalog.default_for(name, request.tier) or "")
            reason = self._provider_gate(name, request) or (self._closed(name, model, request) if model else "no_model_for_tier")
            if reason == ONLY_WHEN_NAMED:
                continue
            if reason:
                skipped.append(Attempt(provider=name, model=model, outcome=f"skipped:{reason}"))
            else:
                usable.append(Candidate(name, model, "ordered"))
        return usable, skipped, {}

    # -- the app's own weekly limit ------------------------------------------
    def admit(self, run: Run, attempts: list[Attempt], started: float, *, chars: int | None = None,
              tokens_out: int | None = None) -> None:
        """Hold the most this call can cost against its app's weekly limit, or refuse it before anyone is asked."""
        if not self.app_limits.limited(run.app):
            return
        # Two characters to a token, twice the usual estimate: code and other scripts take more tokens than prose.
        tokens = Usage(input_tokens=(len(run.request.model_dump_json()) if chars is None else chars) // 2 + 1,
                       output_tokens=tokens_out or run.request.max_tokens)
        claude = tokens.model_copy(update={"output_tokens": with_room(tokens.output_tokens, None)[0]})
        for cand in list(run.candidates):
            cost = self._cost(cand.model, claude if cand.provider == "anthropic" else tokens, cand.provider)
            if cost is None:
                run.candidates.remove(cand)
                attempts.append(Attempt(provider=cand.provider, model=cand.model, outcome="skipped:no_price"))
            else:
                run.worst[cand.provider, cand.model] = cost
        hold = TRIES * max(run.worst.values(), default=0.0)
        if self.app_limits.hold(run.app, hold):
            run.held = hold
            return
        self._finish(run, tuple(attempts), ErrorKind.APP_LIMIT.value, None, started)
        raise GatewayError(ErrorKind.APP_LIMIT, tuple(attempts),
                           "this app has reached its weekly spending limit in the AJ LLM Layer")

    def ready(self, request: CompletionRequest, app: str, *,
              open_to_proven: bool = True) -> tuple[list[Candidate], list[Attempt], dict]:
        """`_candidates`, but if everyone who may answer is only pausing for a moment, wait and look again."""
        found = self._candidates(request, app, open_to_proven)
        if not found[0]:
            wait = self.retry_after(found[1])
            if wait is not None and wait <= MOST_WAIT:
                self._pause(wait)
                found = self._candidates(request, app, open_to_proven)
        return self._same_model(request, app, found[0]) + self._backups(request, *found[:2]), found[1], found[2]

    def _backups(self, request: CompletionRequest, first: list[Candidate], skipped: list[Attempt]) -> list[Candidate]:
        """Models to ask last on a private call, after every company the Layer picks from by itself has failed. A call
        that names a company or model, or asks for open models, gets no backup."""
        if request.model_pool != "private" or request.model or request.providers or request.wants_open \
                or not (first or any(a.outcome.startswith(_FALLBACK_SKIPS) for a in skipped)):
            return []
        names = tuple(n for n in self.config.backups if n in self._providers)
        if not names:
            return []
        found = self.selector.shortlist(request.model_copy(update={"providers": names}))[0]
        asked = {(c.provider, c.model) for c in first}
        return [replace(c, selection=BACKUP) for c in found if (c.provider, c.model) not in asked]

    def retry_after(self, attempts) -> float | None:
        """Seconds until the first of these providers that said "too many requests" may be asked again."""
        waits = [self.health.wait(name) for name in {a.provider for a in attempts
                                                      if a.outcome.endswith(ErrorKind.RATE_LIMIT.value)}]
        return min((w for w in waits if w is not None), default=None)

    def _pause(self, seconds: float) -> None:
        self._sleep(seconds * random.uniform(1.0, 1.25) + .05)     # spread out, so waiting calls don't return as one

    def wait_for(self, name: str, others: list[Candidate], left: float) -> float | None:
        """How long to wait before asking `name` again after "too many requests"; None to move on instead, because
        someone else can answer now or the wait is too long."""
        if any(c.provider != name and c.selection != BACKUP and not self.health.blocked(c.provider) for c in others):
            return None
        wait = self.health.wait(name)
        return None if wait is None or wait > MOST_WAIT or wait * 1.25 + LEAST_LEFT > left else wait

    # -- tool conversations stay on one model ---------------------------------------
    def _same_model(self, request: CompletionRequest, app: str, candidates: list[Candidate]) -> list[Candidate]:
        """When the app sends tool results back, the model that asked for the tools goes first, if it may still
        answer. Only it can use its own thinking, and a change of model midway loses the thread."""
        if not request.messages[-1].tool_results:
            return candidates
        asker = next((m for m in reversed(request.messages) if m.tool_calls), None)
        if asker is None:
            return candidates
        if asker.replay is not None:
            model = (asker.replay.provider, asker.replay.model)
        else:
            with self._asked_lock:
                model = next((self._asked_by[app, c.id] for c in asker.tool_calls if (app, c.id) in self._asked_by), None)
        first = [c for c in candidates if (c.provider, c.model) == model and c.selection not in ("resting", "proven_poor")]
        return first + [c for c in candidates if c not in first]

    def _note_tools(self, app: str, provider: str, model: str, calls: tuple[ToolCall, ...]) -> None:
        with self._asked_lock:
            for call in calls:
                self._asked_by.pop((app, call.id), None)
                self._asked_by[app, call.id] = (provider, model)
            while len(self._asked_by) > TOOL_CALLS_KEPT:
                self._asked_by.popitem(last=False)

    # -- execution -----------------------------------------------------------
    def resolve(self, request: CompletionRequest, app: str = "unknown") -> tuple[CompletionRequest, dict]:
        """Fill in task_family / tier the app left as "auto" by reading the question, and settle which models may
        answer: the app's own rule, narrowed to private or to open models if the call asks for that."""
        wants_open = request.wants_open
        request, understanding = resolve(request)
        family = PURPOSE_FAMILIES.get((app.lower(), request.purpose)) or APP_FAMILIES.get(app.lower())
        # A review of code about money is still a code review.
        if family and request.task_family not in (family, *(() if family in COMPARED else HIGH_STAKES)):
            request = request.model_copy(update={"task_family": family})
            understanding = {**understanding, "family_source": "app_rule"}
        pool = self.config.pool(app, request.model_pool)
        return request.model_copy(update={"model_pool": pool, "open_only": wants_open}), \
            {**understanding, "model_pool": "open" if wants_open else pool}

    def complete(self, request: CompletionRequest, *, app: str = "unknown") -> CompletionResult:
        started = self._clock()
        request, understanding = self.resolve(request, app)
        candidates, attempts, _ = self.ready(request, app)
        run = Run(app, request, candidates, tuple(attempts), understanding["tier_source"] == "app", clock=self._clock,
                  started=started, tools=tuple((t.name, (t.description, t.parameters)) for t in request.tools), live=self.now_live(app, request))
        with self._always_counted(run, attempts, started):
            self.admit(run, attempts, started)
            result = self._complete(run, attempts, understanding, started)
        if self.sampling and request.task_family in COMPARED and request.data_class == "non_personal" \
                and request.model is None and not request.tools and result.call_id not in run.failed_checks:
            self.sample = Sample(request, result)
        return result

    def _complete(self, run: Run, attempts: list[Attempt], understanding: dict, started: float) -> CompletionResult:
        app, request, candidates = run.app, run.request, run.candidates
        family = request.task_family
        last: ProviderError | None = None
        held: CompletionResult | None = None   # answer that failed an objective check
        spent: float | None = None             # every billed attempt in this call, not just the last
        escalate_above: str | None = None      # tier of that answer; only stronger tiers next
        tier_of = {m.id: m.tier for m in self.catalog.models}
        rank = {"fast": 0, "standard": 1, "smart": 2}
        rejected: set[str] = set()   # providers that answered 400: try a different provider, not their other models
        usual_only = False                     # an earned model's answer wouldn't do: ask only the app's usual companies now
        for place, cand in enumerate(candidates):
            name, model = cand.provider, cand.model
            if escalate_above is not None and rank.get(tier_of.get(model, ""), -1) <= rank[escalate_above]:
                continue
            if usual_only and cand.earned:
                continue
            if cand.selection == BACKUP and (held is not None or rejected or usual_only):
                break                     # a first choice did answer, or the request itself is wrong
            if name in rejected:
                attempts.append(Attempt(provider=name, model=model, outcome="skipped:bad_request"))
                continue
            blocked = self.health.blocked(name)
            if blocked:
                # The provider ran out of credit / failed auth on an earlier model in this call.
                attempts.append(Attempt(provider=name, model=model, outcome=f"skipped:{blocked}"))
                continue
            if self._left(request, started) < LEAST_LEFT:
                attempts.append(Attempt(provider=name, model=model, outcome="skipped:time_budget"))
                last = last or ProviderError(ErrorKind.TIMEOUT, name, "request time budget used up")
                break
            provider = self._providers[name]
            self.live.trying(run.live, name, self.label(name, model), attempts)
            run.asking = (name, model)
            for attempt_no in (1, 2, 3):
                t0 = self._clock()
                try:
                    raw = provider.complete(self._within(request, started), model)
                except ProviderError as exc:
                    run.waited += self._clock() - t0
                    elapsed = int((self._clock() - t0) * 1000)
                    attempts.append(Attempt(provider=name, model=model, outcome=exc.kind.value,
                                            latency_ms=elapsed, account=exc.account, refused=exc.refused))
                    last = exc
                    self.health.record_failure(name, exc.kind, exc.retry_after)
                    self.health.note(name, model, exc.kind)
                    if exc.kind in MODEL_FAULTS:
                        self.ledger.record_attempt(family, self.label(name, model), ok=False,
                                                   timeout=exc.kind is ErrorKind.TIMEOUT,
                                                   latency_ms=elapsed, cost_usd=None)
                    left = self._left(request, started)
                    if exc.kind in RETRY_KINDS and attempt_no == 1 and left > LEAST_LEFT + self._retry_delay:
                        self._sleep(self._retry_delay)
                        continue
                    if exc.kind is ErrorKind.RATE_LIMIT and attempt_no < 3 and escalate_above is None:
                        wait = self.wait_for(name, [c for c in candidates[place + 1:] if c.provider not in rejected
                                                    and not (usual_only and c.earned)], left)
                        if wait is not None:
                            self._pause(wait)
                            continue
                    break
                run.waited += self._clock() - t0
                elapsed = int((self._clock() - t0) * 1000)
                attempts.append(Attempt(provider=name, model=model, outcome="ok", latency_ms=elapsed,
                                        account=raw.account, refused=raw.refused))
                cost = self._cost(model, raw.usage, name) if raw.cost_usd is None else raw.cost_usd
                run.billed.append(Billed(name, self.label(name, model), raw.usage.input_tokens,
                                         raw.usage.output_tokens, cost))
                if cost is not None:
                    spent = (spent or 0.0) + cost
                self.health.record_success(name, cost)
                self.health.note(name, model, None)
                self.ledger.record_attempt(family, self.label(name, model), ok=True, timeout=False,
                                           latency_ms=elapsed, cost_usd=cost, usage=raw.usage)
                call_id = self.ledger.new_call(family=family, model=self.label(name, model), provider=name, app=app)
                self._note_tools(app, name, model, raw.tool_calls)
                as_json = _json_in(raw.text) if request.json_mode else None
                if as_json is not None:
                    raw = replace(raw, text=as_json)
                failed_check = (not raw.text.strip() and not raw.tool_calls) or (request.json_mode and as_json is None)
                if failed_check:
                    self.ledger.grade_call(call_id, False, app=app, new=True)  # objective check failed
                    run.failed_checks.add(call_id)
                fallback = any(a.outcome != "ok" and (not a.outcome.startswith("skipped:")
                                                      or a.outcome.startswith(_FALLBACK_SKIPS))
                               for a in attempts)
                result = CompletionResult(
                    text=raw.text, tool_calls=raw.tool_calls, replay=raw.replay,
                    provider=name, model=model, finish_reason=raw.finish_reason,
                    usage=raw.usage, cost_usd=None if spent is None else round(spent, 8),
                    latency_ms=int((self._clock() - started) * 1000),
                    fallback_used=fallback, attempts=tuple(attempts), call_id=call_id,
                    selection=cand.selection if escalate_above is None else "escalated",
                    task_family=family, tier=request.tier, understanding=understanding)
                if failed_check and model in tier_of:
                    # Empty or not the JSON asked for: try a stronger model, keep this as a last resort.
                    attempts[-1] = Attempt(provider=name, model=model, outcome="failed_check", latency_ms=elapsed,
                                           account=raw.account, refused=raw.refused)
                    held = held or result.model_copy(update={"attempts": tuple(attempts)})
                    if cand.earned:              # the usual companies' models of this tier may not have been asked yet
                        usual_only = self._usual_left(candidates[place + 1:])
                    else:
                        escalate_above = tier_of[model]
                    break
                self._finish(run, result.attempts, "ok", result, started)
                return result
            if last is not None and last.kind is ErrorKind.BAD_REQUEST and attempts and attempts[-1].provider == name \
                    and attempts[-1].outcome == ErrorKind.BAD_REQUEST.value:
                # A 400 is often a model-specific limit (an unsupported parameter or tool_choice): another provider
                # may well accept the same request, so move on rather than fail the user.
                rejected.add(name)
                continue
            if last is not None and last.kind not in FALLBACK_KINDS and escalate_above is None:
                if cand.earned and self._usual_left(candidates[place + 1:]):
                    usual_only = True
                    continue
                if held is not None:
                    continue           # all we have is an earned model's answer that won't do
                break  # refusal: another model won't help
        if held is not None:
            held = held.model_copy(update={"attempts": tuple(attempts),
                                           "cost_usd": None if spent is None else round(spent, 8)})
            self._finish(run, held.attempts, "ok", held, started)
            return held
        if last is not None:
            kind, message = last.kind, f"all providers failed (last: {last})"
        else:
            reasons = [self.health.bench_reason(a.provider) for a in attempts
                       if a.outcome.startswith("skipped:cooling_down")]
            if any(a.outcome == "skipped:spend_limit_reached" for a in attempts):
                reasons.append(ErrorKind.QUOTA)
            kind = next((k for k in reasons if k), ErrorKind.NOT_CONFIGURED)
            message = ("no provider is available for this request: "
                       + ", ".join(f"{a.provider}/{a.model} {a.outcome.removeprefix('skipped:')}"
                                   for a in attempts))
        self._finish(run, tuple(attempts), kind.value, None, started)
        raise GatewayError(kind, tuple(attempts), message, retry_after=self.retry_after(attempts))

    @staticmethod
    def _usual_left(others: list[Candidate]) -> bool:
        return any(not c.earned and c.selection != BACKUP for c in others)

    def _left(self, request: CompletionRequest, started: float) -> float:
        """Seconds left of this call's time budget."""
        return max(REQUEST_BUDGET, request.timeout_seconds) - (self._clock() - started)

    def _within(self, request: CompletionRequest, started: float) -> CompletionRequest:
        """The request with its timeout cut to the time that is left."""
        left = self._left(request, started)
        return request if request.timeout_seconds <= left else request.model_copy(update={"timeout_seconds": left})

    def _bill_part(self, run: Run, name: str, model: str, written: int) -> None:
        """An answer that stopped part way. Providers send the token counts at the end, so these are estimates (four
        characters to a token): close enough for spend and limits, where nothing at all was not."""
        tokens = Usage(input_tokens=estimated_input_tokens(run.request), output_tokens=(written + 3) // 4)
        cost = self._cost(model, tokens, name)
        run.billed.append(Billed(name, self.label(name, model), tokens.input_tokens, tokens.output_tokens, cost))
        self.health.add_spend(name, cost)

    def stream(self, request: CompletionRequest, *, app: str = "unknown") -> Iterator[StreamEvent]:
        """`complete`, streamed: text events as the model writes, tool calls once their arguments are whole, then
        one `done` event with the same CompletionResult `complete` returns (or one `error` event).

        Same selection, gates, retry and fallback as `complete`, with one difference: once any text has been sent
        to the caller, a failure ends the call with an `error` event instead of moving to another model, because
        the caller has already shown those words. Before the first word, everything falls back as usual.
        An empty answer is returned, not escalated: there is nothing to replace it with mid-stream."""
        started = self._clock()
        request, understanding = self.resolve(request, app)
        candidates, attempts, _ = self.ready(request, app)
        run = Run(app, request, candidates, tuple(attempts), understanding["tier_source"] == "app", clock=self._clock,
                  started=started, tools=tuple((t.name, (t.description, t.parameters)) for t in request.tools), live=self.now_live(app, request))
        with self._always_counted(run, attempts, started):
            try:
                self.admit(run, attempts, started)
            except GatewayError as exc:
                yield StreamEvent(type="error", error=exc.kind.value, attempts=exc.attempts, text=str(exc))
                return
            yield from self._stream(run, attempts, understanding, started)

    def _stream(self, run: Run, attempts: list[Attempt], understanding: dict, started: float) -> Iterator[StreamEvent]:
        app, request, candidates = run.app, run.request, run.candidates
        family = request.task_family
        last: ProviderError | None = None
        spent: float | None = None
        rejected: set[str] = set()
        usual_only = False
        for place, cand in enumerate(candidates):
            name, model = cand.provider, cand.model
            if usual_only and cand.earned:
                continue
            if cand.selection == BACKUP and (rejected or usual_only):
                break                     # the request itself is wrong
            if name in rejected:
                attempts.append(Attempt(provider=name, model=model, outcome="skipped:bad_request"))
                continue
            blocked = self.health.blocked(name)
            if blocked:
                attempts.append(Attempt(provider=name, model=model, outcome=f"skipped:{blocked}"))
                continue
            if self._left(request, started) < LEAST_LEFT:
                attempts.append(Attempt(provider=name, model=model, outcome="skipped:time_budget"))
                last = last or ProviderError(ErrorKind.TIMEOUT, name, "request time budget used up")
                break
            provider = self._providers[name]
            if not hasattr(provider, "stream"):
                attempts.append(Attempt(provider=name, model=model, outcome="skipped:no_streaming"))
                continue
            self.live.trying(run.live, name, self.label(name, model), attempts)
            run.asking = (name, model)
            for attempt_no in (1, 2, 3):
                t0 = self._clock()
                sent = False                  # has the caller seen any of this answer yet?
                began, written = False, 0     # has the provider started to answer (and to charge), and how much
                raw = None
                try:
                    for item in provider.stream(self._within(request, started), model):
                        began = True
                        if isinstance(item, Delta):
                            if item.kind == "text" and item.text:
                                sent = True
                                written += len(item.text)
                                yield StreamEvent(type="text", text=item.text)
                            elif item.kind == "thinking":
                                yield StreamEvent(type="thinking")
                        elif isinstance(item, ToolCall):
                            sent = True
                            written += len(json.dumps(item.arguments))
                            yield StreamEvent(type="tool_call", tool_call=item)
                        else:
                            raw = item
                    if raw is None:
                        raise ProviderError(ErrorKind.UNAVAILABLE, name, "stream ended early")
                except GeneratorExit:         # the app hung up: the provider still charges for what it wrote
                    self._bill_part(run, name, model, written)
                    raise
                except ProviderError as exc:
                    run.waited += self._clock() - t0
                    if began:
                        self._bill_part(run, name, model, written)
                    elapsed = int((self._clock() - t0) * 1000)
                    attempts.append(Attempt(provider=name, model=model, outcome=exc.kind.value, latency_ms=elapsed,
                                            account=exc.account, refused=exc.refused))
                    last = exc
                    self.health.record_failure(name, exc.kind, exc.retry_after)
                    self.health.note(name, model, exc.kind)
                    if exc.kind in MODEL_FAULTS:
                        self.ledger.record_attempt(family, self.label(name, model), ok=False,
                                                   timeout=exc.kind is ErrorKind.TIMEOUT,
                                                   latency_ms=elapsed, cost_usd=None)
                    if sent:
                        self._finish(run, tuple(attempts), exc.kind.value, None, started)
                        yield StreamEvent(type="error", error=exc.kind.value, attempts=tuple(attempts),
                                          text=f"the answer stopped part way ({exc})")
                        return
                    left = self._left(request, started)
                    if exc.kind in RETRY_KINDS and attempt_no == 1 and left > LEAST_LEFT + self._retry_delay:
                        self._sleep(self._retry_delay)
                        continue
                    if exc.kind is ErrorKind.RATE_LIMIT and attempt_no < 3:
                        wait = self.wait_for(name, [c for c in candidates[place + 1:] if c.provider not in rejected
                                                    and not (usual_only and c.earned)], left)
                        if wait is not None:
                            self._pause(wait)
                            continue
                    break
                run.waited += self._clock() - t0
                elapsed = int((self._clock() - t0) * 1000)
                attempts.append(Attempt(provider=name, model=model, outcome="ok", latency_ms=elapsed,
                                        account=raw.account, refused=raw.refused))
                cost = self._cost(model, raw.usage, name) if raw.cost_usd is None else raw.cost_usd
                run.billed.append(Billed(name, self.label(name, model), raw.usage.input_tokens,
                                         raw.usage.output_tokens, cost))
                if cost is not None:
                    spent = (spent or 0.0) + cost
                self.health.record_success(name, cost)
                self.health.note(name, model, None)
                self.ledger.record_attempt(family, self.label(name, model), ok=True, timeout=False,
                                           latency_ms=elapsed, cost_usd=cost, usage=raw.usage)
                call_id = self.ledger.new_call(family=family, model=self.label(name, model), provider=name, app=app)
                self._note_tools(app, name, model, raw.tool_calls)
                as_json = _json_in(raw.text) if request.json_mode else None
                if as_json is not None:
                    raw = replace(raw, text=as_json)
                if (not raw.text.strip() and not raw.tool_calls) or (request.json_mode and as_json is None):
                    self.ledger.grade_call(call_id, False, app=app, new=True)
                    run.failed_checks.add(call_id)
                fallback = any(a.outcome != "ok" and (not a.outcome.startswith("skipped:")
                                                      or a.outcome.startswith(_FALLBACK_SKIPS))
                               for a in attempts)
                result = CompletionResult(
                    text=raw.text, tool_calls=raw.tool_calls, replay=raw.replay, provider=name, model=model,
                    finish_reason=raw.finish_reason, usage=raw.usage,
                    cost_usd=None if spent is None else round(spent, 8),
                    latency_ms=int((self._clock() - started) * 1000), fallback_used=fallback,
                    attempts=tuple(attempts), call_id=call_id, selection=cand.selection,
                    task_family=family, tier=request.tier, understanding=understanding)
                self._finish(run, result.attempts, "ok", result, started)
                yield StreamEvent(type="done", result=result)
                return
            if last is not None and last.kind is ErrorKind.BAD_REQUEST and attempts and attempts[-1].provider == name \
                    and attempts[-1].outcome == ErrorKind.BAD_REQUEST.value:
                rejected.add(name)
                continue
            if last is not None and last.kind not in FALLBACK_KINDS:
                if cand.earned and self._usual_left(candidates[place + 1:]):
                    usual_only = True
                    continue
                break
        if last is not None:
            kind, message = last.kind, f"all providers failed (last: {last})"
        else:
            reasons = [self.health.bench_reason(a.provider) for a in attempts
                       if a.outcome.startswith("skipped:cooling_down")]
            if any(a.outcome == "skipped:spend_limit_reached" for a in attempts):
                reasons.append(ErrorKind.QUOTA)
            kind = next((k for k in reasons if k), ErrorKind.NOT_CONFIGURED)
            message = "no provider is available for this request"
        self._finish(run, tuple(attempts), kind.value, None, started)
        yield StreamEvent(type="error", error=kind.value, attempts=tuple(attempts), text=message)

    def feedback(self, call_id: str, correct: bool, *, app: str, by: str = "person") -> dict:
        """`by`: who decided, "person" or "check" (a program). Only a person's verdict can win a model high-stakes work."""
        call = self.ledger.grade_call(call_id, correct, app=app, by=by)
        log.info("llm_feedback app=%s family=%s model=%s correct=%s by=%s",
                 app, call["family"], call["model"], correct, by)
        return {"call_id": call_id, "model": call["model"], "task_family": call["family"],
                "recorded": True}

    def leaderboard(self, family: str | None = None) -> dict:
        families = [family] if family else (self.ledger.families() or ["conversation"])
        board = {}
        for fam in families:
            rows = [{"model": m.id, "provider": m.provider, "tier": m.tier,
                     "price_in_per_m": m.input, "price_out_per_m": m.output,
                     "price_verified": m.price_verified, **self.ledger.summary(fam, m.id)}
                    for m in self.catalog.models]
            # Models asked for by name have a record too, though no tier: the Layer doesn't pick them by itself.
            rows += [{"model": name, "provider": name.split("/")[0], "tier": None, "price_in_per_m": None,
                      "price_out_per_m": None, "price_verified": False, **self.ledger.summary(fam, name)}
                     for name in self.ledger.models(fam) if self.catalog.get(name) is None]
            rows.sort(key=lambda r: (-(r["accuracy_lower_bound"] or 0),
                                     r["cost_per_correct_usd"] if r["cost_per_correct_usd"] is not None else 1e9,
                                     r["model"]))
            board[fam] = rows
        return {"catalog_version": self.catalog.version, "families": board}

    def label(self, provider: str, model: str) -> str:
        """The name a model's record is kept under. Several companies sell the same open model, and they can differ
        in quality and price, so outside the catalogue the seller is part of the name."""
        entry = self.catalog.get(model)
        if provider in CORE_PROVIDERS or not provider or (entry and entry.provider == provider):
            return model
        return f"{provider}/{model}"

    def _cost(self, model: str, usage, provider: str | None = None) -> float | None:
        price = self.config.prices.get(model)  # explicit override wins
        if price:
            return round((usage.input_tokens * price[0] + usage.output_tokens * price[1]) / 1_000_000, 8)
        entry = self.catalog.get(model)
        if entry and provider in (None, entry.provider):
            return entry.cost(usage.input_tokens, usage.output_tokens, usage.cached_tokens, usage.stored_tokens)
        return self.market.cost(provider, model, usage.input_tokens, usage.output_tokens) if provider else None

    def use_catalog(self, catalog: Catalog) -> None:
        """Put a refreshed catalogue (new prices, models gone from sale) to use, between calls."""
        self.catalog = self.selector.catalog = self.market.catalog = catalog

    def status(self) -> dict:
        status = self.config.status()
        checks, _ = self.usage.brain_facts()
        for name, info in status.items():
            if name in checks:
                info["last_check"] = checks[name]
            info.update(self.health.status(name))
            info["models_on_sale"] = self.market.size(name)
            info["catalog_models"] = [m.id for m in self.catalog.models if m.provider == name]
        return status

    def now_live(self, app: str, request: CompletionRequest) -> str:
        return self.live.start(app=app, purpose=request.purpose, family=request.task_family)

    @contextmanager
    def _always_counted(self, run: Run, attempts: list[Attempt], started: float):
        """A call that ends without reaching `_finish` still counts: the app hung up mid-stream, or a bug."""
        try:
            yield
        except BaseException as exc:
            if not run.counted:
                self.count(run, attempts, error="stopped" if isinstance(exc, GeneratorExit) else "internal",
                           latency_ms=int((self._clock() - started) * 1000))
            raise

    def _finish(self, run: Run, attempts, outcome: str, result: CompletionResult | None, started: float) -> None:
        self._log(run.app, run.request, attempts, outcome, result)
        if result is None:
            self.count(run, attempts, error=outcome, latency_ms=int((self._clock() - started) * 1000))
        else:
            self.count(run, attempts, provider=result.provider, model=result.model, selection=result.selection,
                       fallback=result.fallback_used, latency_ms=result.latency_ms, call_id=result.call_id,
                       tools_used=tuple(c.name for c in result.tool_calls))

    def count(self, run: Run, attempts, *, latency_ms: int, provider: str = "", model: str = "", selection: str = "",
              fallback: bool = False, error: str = "", call_id: str = "", tools_used: tuple[str, ...] = ()) -> None:
        """Put one finished call in the usage ledger. Never raises."""
        run.counted = True
        if run.held is not None:
            held, run.held = run.held, None
            self.app_limits.settle(run.app, held, cost_of(run.billed, attempts, run.worst))
        own = None if run.started is None else max(0.0, (run.clock() - run.started - run.waited) * 1000)
        try:
            tried = [a for a in attempts if not a.outcome.startswith("skipped:")]
            if error in ("stopped", "internal") and run.asking[1]:
                provider, model = run.asking
            elif error and tried:
                provider, model = tried[-1].provider, tried[-1].model
            model = self.label(provider, model) if model else model
            self.live.end(run.live, provider=provider, model=model, error=error, fallback=fallback, latency_ms=latency_ms)
            if not selection and run.candidates:
                selection = run.candidates[0].selection
            request = run.request
            won = selection == "proven" and request.task_family in COMPARED      # against every tier, so a real choice
            if selection in _CHOSEN and not won and self._only_choice(request):
                selection = ONLY_CHOICE
            decision = {"family": request.task_family, "tier": request.tier, "asked": run.tier_asked,
                        "picked": "" if error else model,
                        "selection": selection, "candidates": [[c.model, c.selection] for c in run.candidates],
                        "skipped": [[a.model, a.outcome.removeprefix("skipped:")] for a in run.skipped]}
            self.usage.record(Call(
                app=run.app, family=request.task_family, tier=request.tier, personal=request.data_class != "non_personal",
                selection=selection, first_pick=run.candidates[0].model if run.candidates else "",
                provider=provider, model=model, ok=not error, fallback=fallback, error=error, latency_ms=latency_ms,
                billed=tuple(run.billed), correct=False if call_id in run.failed_checks else None, call_id=call_id,
                tries=self._tries(attempts), own_ms=None if own is None else round(own, 2), tools_sent=len(run.tools), tools_used=len(tools_used),
                data_class=request.data_class, purpose="" if request.purpose == "general" else request.purpose),
                decision if run.candidates and self.config.selection == "routed" else None)
            if run.tools and not error:
                self.usage.tools(run.app, run.tools, tools_used)
        except Exception as exc:  # noqa: BLE001 - counting must never cost anyone their answer
            log.warning("usage_not_recorded error=%s", type(exc).__name__)

    def _only_choice(self, request: CompletionRequest) -> bool:
        """Whether the app named companies that together sell one model of the tier it needs."""
        wanted = {p.lower() for p in request.providers or ()}
        return bool(wanted) and self.config.selection == "routed" \
            and sum(m.provider in wanted and m.tier == request.tier for m in self.catalog.models) == 1

    def _tries(self, attempts) -> tuple[dict, ...]:
        """Every model and account asked, in order, for the call log. Empty when one try, with nothing to add, was all."""
        out = []
        for a in attempts:
            if a.outcome.startswith("skipped:") and not a.outcome.startswith(_FALLBACK_SKIPS):
                continue                  # ruled out by the rules, not by trouble
            who = {"provider": a.provider, "model": self.label(a.provider, a.model) if a.model else ""}
            out += [{**who, "outcome": why, "account": account} for account, why in a.refused]
            out.append({**who, "outcome": a.outcome, **({"latency_ms": a.latency_ms} if a.latency_ms else {}),
                        **({"account": a.account} if a.account else {})})
        return tuple(out[:TRIES_KEPT]) if len(out) > 1 or any("account" in t for t in out) else ()

    def _graded(self, call_id: str, call: dict, correct: bool) -> None:
        """After every grade: count it for the app, and note it if the family's standings changed."""
        self.usage.graded(call_id, call, correct)
        self.learn(call["family"])

    def learn(self, family: str) -> None:
        """Compare a family's standings with the last ones and note what changed, with the evidence."""
        try:
            rows = standing(self, family)
            before, after = self.usage.standing(family), snapshot(rows)
            if before != after:
                self.usage.learned(family, before or after, after, {r["model"]: {
                    k: r[k] for k in ("graded", "self_tests", "accuracy_lower_bound", "cost_per_correct_usd")}
                    for r in rows})
        except Exception as exc:  # noqa: BLE001
            log.warning("standing_not_recorded error=%s", type(exc).__name__)

    @staticmethod
    def _log(app, request, attempts, outcome, result) -> None:
        trail = ",".join(f"{a.provider}/{a.model}:{a.outcome}" for a in attempts)
        if result is None:
            log.warning("llm_call app=%s purpose=%s family=%s tier=%s outcome=%s attempts=%s",
                        app, request.purpose, request.task_family, request.tier, outcome, trail)
        else:
            log.info("llm_call app=%s purpose=%s family=%s tier=%s outcome=ok provider=%s model=%s "
                     "selection=%s latency_ms=%d in_tokens=%d cached=%d stored=%d out_tokens=%d fallback=%s attempts=%s",
                     app, request.purpose, request.task_family, request.tier, result.provider,
                     result.model, result.selection, result.latency_ms, result.usage.input_tokens,
                     result.usage.cached_tokens, result.usage.stored_tokens, result.usage.output_tokens,
                     result.fallback_used, trail)


_FENCED = re.compile(r"\s*```[a-zA-Z]*\s*(.*?)\s*```\s*", re.S)


def _json_in(text: str) -> str | None:
    """The JSON in an answer, without the code fence some models put round it; None if it isn't JSON."""
    fenced = _FENCED.fullmatch(text)
    for body in (text, fenced and fenced.group(1)):
        try:
            json.loads(body or "")
            return body
        except ValueError:
            continue
    return None
