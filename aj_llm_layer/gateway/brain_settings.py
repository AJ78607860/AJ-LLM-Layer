"""What the owner sets for the brain's own work (brain.py)."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

log = logging.getLogger("aj.llm_layer.gateway.brain")


@dataclass(frozen=True)
class BrainSettings:
    usd_per_day: float = 0.5
    alert_url: str = ""
    low_credit: float = 10.0         # dollars left at a company that count as low

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "BrainSettings":
        env = dict(os.environ if env is None else env)
        try:
            usd = float(env.get("AJ_LLM_BRAIN_USD_PER_DAY") or 0.5)
        except ValueError:
            usd = -1.0
        if not 0 <= usd <= 100:
            log.warning("AJ_LLM_BRAIN_USD_PER_DAY must be 0 to 100: checks and practice are off")
            usd = 0.0
        url = (env.get("AJ_LLM_ALERT_URL") or "").strip()
        if url and not url.startswith("https://"):
            log.warning("AJ_LLM_ALERT_URL must start with https:// : alerts are off")
            url = ""
        try:
            low = float(env.get("AJ_LLM_LOW_CREDIT_USD") or 10)
        except ValueError:
            low = -1.0
        if not 0 < low <= 100_000:
            log.warning("AJ_LLM_LOW_CREDIT_USD must be a sum in dollars above 0: using 10")
            low = 10.0
        return cls(usd, url, low)
