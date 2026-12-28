"""Rebuild aj_llm_layer/gateway/market.json, the price list the Layer starts with.

    curl -O https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json
    python scripts/build_market.py model_prices_and_context_window.json

The running service reads the same list again every day (aj_llm_layer/gateway/prices.py), so this is only needed now
and then. The source is LiteLLM's open price list (MIT licence, (c) Berri AI; see THIRD_PARTY.txt).
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aj_llm_layer.gateway.prices import build  # noqa: E402

GATEWAY = Path(__file__).resolve().parents[1] / "aj_llm_layer" / "gateway"

if __name__ == "__main__":
    data = build(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")), date.today().isoformat())
    lines = ",\n".join(f' "{p}": [\n' + ",\n".join("  " + json.dumps(r, separators=(",", ":")) for r in rows) + "]"
                       for p, rows in data["providers"].items())
    (GATEWAY / "market.json").write_text(
        f'{{"generated": "{data["generated"]}", "source": {json.dumps(data["source"])}, "providers": {{\n{lines}}}}}\n',
        encoding="utf-8")
    print({p: len(r) for p, r in data["providers"].items()}, sum(map(len, data["providers"].values())))
