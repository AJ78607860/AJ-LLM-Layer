"""Gateway configuration, read from environment variables only.

Secrets are never logged or returned. Anything missing makes that provider
unavailable (fail closed) rather than guessing.

Environment variables
---------------------
OPENAI_API_KEY / ANTHROPIC_API_KEY / XAI_API_KEY
                                        provider keys (or AJ_LLM_<PROVIDER>_API_KEY)
AJ_LLM_SELECTION                        "routed" (default: evidence + price decide, no provider
                                        preferred) or "ordered" (fixed AJ_LLM_PROVIDER_ORDER)
AJ_LLM_PROVIDER_ORDER                   providers to load (and their order in "ordered" mode)
AJ_LLM_<PROVIDER>_MODEL_<TIER>          "ordered" mode only: model per tier (default: cheapest
                                        catalogued model of that provider in the tier)
<PROVIDER KEY>_2                        a second account at such a company, e.g. OPENROUTER_API_KEY_2; used when the
                                        first is out of credit, at its limit or refused (not OpenAI, Anthropic, xAI)
<PROVIDER KEY>                          any company in providers.json, e.g. OPENROUTER_API_KEY; loaded once
                                        its key is set
AJ_LLM_CUSTOM_PROVIDERS                 optional JSON {"name": "https://host/v1"}: any other service with an
                                        OpenAI-compatible API; its key is AJ_LLM_<NAME>_API_KEY
AJ_LLM_APP_MODELS                       optional JSON {"calibre": "private", "quadrahelm": "compare"}: which
                                        models each app may use (see APP_MODELS below)
AJ_LLM_PRIVATE_PROVIDERS                providers the owner confirms as private, on top of those rated private
AJ_LLM_AUTO_PROVIDERS                   providers the Layer may pick by itself for an app on private models,
                                        default "openai,anthropic"; others need naming in the request, or an OpenRouter
                                        model proven for the task (AJ_LLM_OPEN_TO_PROVEN=off stops that)
AJ_LLM_OFF_PROVIDERS                    companies not used even with a key set, default "qwen,moonshot,zai" (their models
                                        come from OpenRouter); "none" to use every company with a key
AJ_LLM_SECOND_KEY_FIRST                 companies whose second key (<KEY>_2) is used first, with the first as its backup,
                                        default "openrouter"; "none" to use the first key first
AJ_LLM_BACKUP_PROVIDERS                 private providers used for a private call only once those have all failed,
                                        default "openrouter"; "none" for no backup
AJ_LLM_PERSONAL_DATA_PROVIDERS          providers approved for personal data, default "openai"
                                        (ADR-025). Add "anthropic" only after owner approval + DPA.
AJ_LLM_CODE_PROVIDERS                   providers approved for private source code (data_class "code").
                                        Default: the providers approved for personal data.
AJ_LLM_PRICES                           optional JSON {"model-id": [usd_in_per_million, usd_out_per_million]}
AJ_LLM_SPEND_LIMITS                     optional JSON {"openai": 20, "anthropic": 50} USD per month;
                                        provider is skipped once reached (needs AJ_LLM_PRICES)
OPENROUTER_MANAGEMENT_KEY / OPENROUTER_MANAGEMENT_KEY_2 / OPENAI_ADMIN_KEY / ANTHROPIC_ADMIN_KEY
                                        optional; only read the account's balance, limit and spend for the
                                        dashboard and alerts (balances.py). Never used for a call
AJ_LLM_APP_BUDGETS                      optional JSON {"aj_assistant": 300, "calibre": 420} USD per month
                                        for each app; only raises an alert on the dashboard, never
                                        blocks a call
AJ_LLM_APP_WEEKLY_LIMITS                {"quadrahelm":250} USD per week for each app;
                                        stops its calls (app_limits.py)
AJ_LLM_DAILY_ALERTS                     optional JSON {"caliber_qa": 20} USD a day before you are told; 0 switches one off
AJ_LLM_STATE_REDIS_URL                  optional; shares credit/health state across replicas
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from importlib import resources

log = logging.getLogger("aj.llm_layer.gateway.config")

TIERS = ("fast", "standard", "smart")
CORE_PROVIDERS = ("openai", "anthropic", "xai")
# Every company the Layer can call: address, key names, API differences and data-privacy rating.
SPECS: dict[str, dict] = json.loads(
    resources.files("aj_llm_layer.gateway").joinpath("providers.json").read_text(encoding="utf-8"))["providers"]
KNOWN_PROVIDERS = tuple(SPECS)
# Privacy ratings that count as private. "routed": a gateway that passes calls on, where the Layer demands
# hosts that keep nothing on every private call. "setting", "unclear" and "weak" don't count.
PRIVATE_RATINGS = frozenset({"private", "routed"})
# Picked by the Layer itself for an app on private models. Any other company is used by a request that names it in
# `providers`, or, at OpenRouter, for a model already proven at that kind of task (selector._earned; owner's choice, 1 Jan 2027). So adding
# a key never sends an app's traffic to an untested model.
AUTO_PROVIDERS = ("openai", "anthropic")
# Asked on a private call only when every company above has failed. It must be rated private, and the call's data must
# be approved for it as usual. Owner's choice, 31 Dec 2026.
BACKUP_PROVIDERS = ("openrouter",)
# Not called directly even with a key set: these accounts hold no credit, and OpenRouter sells the same models.
# Owner's choice, 31 Dec 2026.
OFF_PROVIDERS = ("qwen", "moonshot", "zai")
# The first account there is low on credit and kept refusing calls. Owner's choice, 31 Dec 2026.
SECOND_KEY_FIRST = ("openrouter",)
SWITCHED_OFF = "switched_off"
ONLY_WHEN_NAMED = "only_when_named"
NOT_PRIVATE = "not_private"
NOT_OPEN = "not_open"          # the call asked for published weights, and this model has none we know of
# Which models an app may use: "private" (only companies rated private), "all", or "compare" (all, taking turns
# until each model has enough calls to judge). An app not listed is on "private". Owner's choices, 28 Dec 2026.
APP_RULES = ("private", "all", "compare")
# `qa` is the name Quadrahelm's code review has its key under on staging.
APP_MODELS = {"quadrahelm": "compare", "quadrahelm_qa": "compare", "qa": "compare", "aj_assistant": "all"}
# Every call from these apps counts as one kind of task, whatever label it came with (AJ, 31 Dec 2026): Caliber is an
# accounting system. High-stakes work keeps its own label, because routing must never settle it on evidence (router.resolve).
APP_FAMILIES = {"calibre": "accounting", "caliber": "accounting", "caliber_qa": "accounting"}
# Except calls with these purposes. Caliber's tests use the same key as its code reviews, and they are accounting work.
PURPOSE_FAMILIES = {("caliber_qa", "caliber_pr_qa"): "code_review"}

# Dollars a day an app may spend before the owner is told. It never blocks a call. AJ_LLM_DAILY_ALERTS adds to these.
DAILY_ALERTS = {"caliber_qa": 20.0}

# Per-tier models now come from the catalogue (catalog.json); env overrides apply
# to "ordered" mode only.
DEFAULT_MODELS: dict[str, dict[str, str]] = {name: {} for name in CORE_PROVIDERS}


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    api_key: str = field(repr=False)
    models: dict[str, str]
    personal_data_approved: bool
    base_url: str | None = None
    code_approved: bool = False
    private: bool = True
    auto: bool | None = None            # None: whether AUTO_PROVIDERS lists it
    spec: dict = field(default_factory=dict)
    spare_key: str = field(default="", repr=False)      # a second account at the same company
    spare_first: bool = False                            # that second account is asked first

    def refuses(self, request, model: str | None = None) -> str | None:
        """Why this provider may not take the request whatever its state, or None. `request.model_pool` is the
        pool the gateway settled on (GatewayConfig.pool); None counts as private."""
        if request.model_pool != "all":
            auto = self.name in AUTO_PROVIDERS if self.auto is None else self.auto
            if not auto and self.name not in {p.lower() for p in request.providers or ()}:
                return ONLY_WHEN_NAMED
            if not self.private or (model and self.trains_on(model)):
                return NOT_PRIVATE
        if request.data_class == "personal" and not self.personal_data_approved:
            return "personal_data_not_approved"
        if request.data_class == "code" and not self.code_approved:
            return "code_not_approved"
        return None

    def trains_on(self, model: str) -> bool:
        """A model sold cheaply in return for training on what is sent, whatever the company's rating."""
        return any(fnmatch(model.lower(), pattern) for pattern in self.spec.get("weak_models", ()))


@dataclass(frozen=True)
class GatewayConfig:
    providers: tuple[ProviderConfig, ...]
    prices: dict[str, tuple[float, float]]
    spend_limits: dict[str, float] = field(default_factory=dict)
    selection: str = "routed"
    app_budgets: dict[str, float] = field(default_factory=dict)
    app_weekly_limits: dict[str, float] = field(default_factory=dict)
    daily_alerts: dict[str, float] = field(default_factory=lambda: dict(DAILY_ALERTS))
    app_models: dict[str, str] = field(default_factory=lambda: dict(APP_MODELS))
    missing: dict[str, str] = field(default_factory=dict)   # known companies not loaded, and why
    backups: tuple[str, ...] = BACKUP_PROVIDERS

    def pool(self, app: str, asked: str | None) -> str:
        """The models this call may use. The app's rule is the ceiling: a call can narrow it, never widen it."""
        allowed = self.app_models.get(app.lower(), "private") != "private"
        return "all" if allowed and asked != "private" else "private"

    def status(self) -> dict:
        """Content- and secret-free readiness summary."""
        return {p.name: {"key_configured": bool(p.api_key),
                         "ordered_mode_models": dict(p.models),
                         "private": p.private,
                         "personal_data_approved": p.personal_data_approved,
                         "code_approved": p.code_approved}
                for p in self.providers}


def _csv(value: str | None, default: str) -> list[str]:
    raw = value if value is not None and value.strip() else default
    return [item.strip().lower() for item in raw.split(",") if item.strip()]


def load_config(env: dict[str, str] | None = None) -> GatewayConfig:
    env = dict(os.environ if env is None else env)
    specs = {**SPECS, **_custom(env.get("AJ_LLM_CUSTOM_PROVIDERS"))}
    order = [p for p in _csv(env.get("AJ_LLM_PROVIDER_ORDER"), ",".join(specs)) if p in specs]
    order = list(dict.fromkeys(order))  # de-duplicate, keep order
    personal = set(_csv(env.get("AJ_LLM_PERSONAL_DATA_PROVIDERS"), "openai"))
    code = set(_csv(env.get("AJ_LLM_CODE_PROVIDERS"), ",".join(personal)))
    confirmed = set(_csv(env.get("AJ_LLM_PRIVATE_PROVIDERS"), ""))
    auto = set(_csv(env.get("AJ_LLM_AUTO_PROVIDERS"), ",".join(AUTO_PROVIDERS)))
    off = set(_csv(env.get("AJ_LLM_OFF_PROVIDERS"), ",".join(OFF_PROVIDERS)))
    second_first = set(_csv(env.get("AJ_LLM_SECOND_KEY_FIRST"), ",".join(SECOND_KEY_FIRST)))
    providers, missing = [], {}
    for name in order:
        if name in off:
            missing[name] = SWITCHED_OFF
            continue
        spec, upper = specs[name], name.upper()
        names = (f"AJ_LLM_{upper}_API_KEY", *spec["keys"])
        key = next((v for k in names if (v := (env.get(k) or "").strip())), "")
        spare = ""
        if name not in CORE_PROVIDERS:
            spare = next((v for k in names if (v := (env.get(k + "_2") or "").strip())), "")
            key, spare = key or spare, spare if key and spare != key else ""
        base_url = (env.get(f"AJ_LLM_{upper}_BASE_URL") or "").strip() or None
        if name not in CORE_PROVIDERS:
            base_url = base_url or spec["base_url"]
            if not key or not base_url:
                missing[name] = "no_api_key" if not key else "no_base_url"
                continue
        models = dict(DEFAULT_MODELS.get(name, {}))
        for tier in TIERS:
            override = (env.get(f"AJ_LLM_{upper}_MODEL_{tier.upper()}") or "").strip()
            if override:
                models[tier] = override
        providers.append(ProviderConfig(
            name=name, api_key=key, models=models,
            personal_data_approved=name in personal, code_approved=name in code, base_url=base_url,
            private=spec["privacy"] in PRIVATE_RATINGS or name in confirmed, auto=name in auto, spec=spec, spare_key=spare,
            spare_first=name in second_first))
    return GatewayConfig(providers=tuple(providers), prices=_prices(env.get("AJ_LLM_PRICES")),
                         spend_limits=_limits(env.get("AJ_LLM_SPEND_LIMITS")),
                         app_budgets=_budgets(env.get("AJ_LLM_APP_BUDGETS")),
                         app_weekly_limits=_weekly(env.get("AJ_LLM_APP_WEEKLY_LIMITS")),
                         daily_alerts=_daily(env.get("AJ_LLM_DAILY_ALERTS")),
                         app_models=_app_models(env.get("AJ_LLM_APP_MODELS")), missing=missing,
                         backups=tuple(_csv(env.get("AJ_LLM_BACKUP_PROVIDERS"), ",".join(BACKUP_PROVIDERS))),
                         selection="ordered" if (env.get("AJ_LLM_SELECTION") or "").strip().lower()
                         == "ordered" else "routed")


def _app_models(raw: str | None) -> dict[str, str]:
    """The built-in rules with the owner's on top. A value that isn't a rule means private: the safe reading."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {}      # unreadable: every app on private models, rather than guess which were meant
    return {**APP_MODELS, **{str(app).strip().lower(): rule if rule in APP_RULES else "private"
                             for app, rule in data.items()}}


def _custom(raw: str | None) -> dict[str, dict]:
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    out = {}
    for name, url in (data.items() if isinstance(data, dict) else ()):
        name = str(name).strip().lower()
        if re.fullmatch(r"[a-z][a-z0-9_]{1,39}", name) and name not in SPECS and str(url).startswith("https://"):
            out[name] = {"label": name, "kind": "host", "base_url": str(url).strip(), "keys": [], "privacy": "unclear",
                         "privacy_note": "Added by the owner. Terms not checked."}
    return out


def _limits(raw: str | None) -> dict[str, float]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(k).lower(): float(v) for k, v in data.items() if float(v) >= 0}
    except (ValueError, TypeError, AttributeError):
        return {}


def _budgets(raw: str | None) -> dict[str, float]:
    """App budgets. One bad entry is ignored; the others still count."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    out = {}
    for app, usd in (data.items() if isinstance(data, dict) else ()):
        if isinstance(usd, (int, float)) and not isinstance(usd, bool) and 0 < usd < float("inf"):
            out[str(app).strip()] = float(usd)
    return out


def _weekly(raw: str | None) -> dict[str, float]:
    """Weekly limits that stop an app. An app whose amount can't be read gets 0, so it stops rather than runs free. If
    the whole setting can't be read, no app can be named: that is logged, and `/v1/limit` tells each app it has none."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        log.error("AJ_LLM_APP_WEEKLY_LIMITS can't be read: no app has a weekly limit")
        return {}
    out = {}
    for app, usd in data.items():
        good = isinstance(usd, (int, float)) and not isinstance(usd, bool) and 0 <= usd < float("inf")
        if not good:
            log.error("AJ_LLM_APP_WEEKLY_LIMITS: the amount for %s can't be read, so its calls are stopped", app)
        out[str(app).strip().lower()] = float(usd) if good else 0.0
    return out


def _daily(raw: str | None) -> dict[str, float]:
    """The built-in daily amounts with the owner's on top. 0 switches one off."""
    try:
        off = {str(app).strip() for app, usd in json.loads(raw or "{}").items() if usd == 0}
    except (ValueError, AttributeError):
        off = set()
    return {app: usd for app, usd in {**DAILY_ALERTS, **_budgets(raw)}.items() if app not in off}


def _prices(raw: str | None) -> dict[str, tuple[float, float]]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(k): (float(v[0]), float(v[1])) for k, v in data.items()}
    except (ValueError, TypeError, IndexError, AttributeError):
        return {}  # bad price table → costs reported as unknown, never wrong
