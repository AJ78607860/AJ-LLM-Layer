"""Rebuild aj_llm_layer/gateway/market.json, the price list for every model the Layer's providers sell.

    pip download --no-deps litellm -d /tmp/x && unzip -o /tmp/x/litellm-*.whl -d /tmp/x
    python scripts/build_market.py /tmp/x/litellm/model_prices_and_context_window_backup.json

The source is LiteLLM's open price list (MIT licence, (c) Berri AI). It is a snapshot: a provider's own page is
the authority, and models chosen automatically come from catalog.json instead. Only text models are kept.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path

GATEWAY = Path(__file__).resolve().parents[1] / "aj_llm_layer" / "gateway"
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
    specs = json.loads((GATEWAY / "providers.json").read_text(encoding="utf-8"))["providers"]
    out: dict[str, list] = {}
    for name, spec in specs.items():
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


if __name__ == "__main__":
    data = build(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")), date.today().isoformat())
    lines = ",\n".join(f' "{p}": [\n' + ",\n".join("  " + json.dumps(r, separators=(",", ":")) for r in rows) + "]"
                       for p, rows in data["providers"].items())
    (GATEWAY / "market.json").write_text(
        f'{{"generated": "{data["generated"]}", "source": {json.dumps(data["source"])}, "providers": {{\n{lines}}}}}\n',
        encoding="utf-8")
    print({p: len(r) for p, r in data["providers"].items()}, sum(map(len, data["providers"].values())))
