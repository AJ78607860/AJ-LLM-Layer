"""Made-up answers from the sites the News page reads, in the shape each one really uses. No figure or story is real."""
from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timezone
from email.utils import format_datetime

import httpx

from aj_llm_layer.gateway.usage import DAY, day_of

KEY = "made-up-openrouter-key"
# id, name, days old, dollars per million in and out, quality, accounting, coding, law, votes, trillion tokens a week, first word ms, last day in
MODELS = (("anthropic/claude-opus-5.5", "Anthropic: Claude Opus 5.5", 3, 4, 20, 70, 72, 60, 64, 1501.4, 4.9, 1800, None),
          ("openai/gpt-6.2-sol", "OpenAI: GPT-6.2 Sol", 9, 2, 10, 66, 61, 65, 62, 1540.2, 2.1, 1200, None),
          ("openai/gpt-6.1-terra", "OpenAI: GPT-6.1 Terra", 50, .5, 4, 50, 52, 49, 48, None, None, 700, 20),
          ("google/gemini-made-up", "Google: Gemini Made Up", 1, 1.5, 7.5, 58, 66, 55, 63, 1490.0, None, 800, None),
          ("deepseek/made-up-flash", "DeepSeek: Made-up Flash", 90, .09, .3, 40, 47, 44, 41, None, 118.2, 900, None),
          ("example-lab/made-up-1", "Example Lab: Made-up 1", 200, 1, 2, None, None, None, None, None, None, 500, 6))


def models(now: float, prices: dict | None = None) -> list[dict]:
    out = []
    for mid, name, old, i, o, quality, accounts, code, law, _, _, _, ends in MODELS:
        i, o = (prices or {}).get(mid, (i, o))
        row = {"id": mid, "canonical_slug": mid + "-20261201", "name": name, "created": now - old * DAY, "description": "A made-up model.",
               "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
               "pricing": {"prompt": str(i / 1e6), "completion": str(o / 1e6)}, "expiration_date": day_of(now + ends * DAY) if ends else None}
        if quality:
            row["benchmarks"] = {"design_arena": [], "artificial_analysis": {
                "intelligence_index": quality, "finance_and_accounting_index": accounts, "coding_agent_index": code, "legal_index": law,
                "healthcare_and_medical_index": None}}
        out += [row, {**row, "id": mid + ":free"}]
    return out


def feed(items) -> bytes:
    rows = "".join(f"<item><title>{t}</title><link>{u}</link><description>{d}</description><pubDate>"
                   f"{format_datetime(datetime.fromtimestamp(at, timezone.utc))}</pubDate></item>" for t, u, d, at in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{rows}</channel></rss>'.encode()


def board(names, now, organization="google") -> dict:
    return {"rows": [{"row": {"model_name": n, "organization": organization, "rating": r, "category": "overall",
                              "leaderboard_publish_date": day_of(now - 4 * DAY)}} for n, r in names]}


def epoch_zip(header="Display name,ECI Score", rows=("Made-up Ada,177.2", "Made-up Bob,150")) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("benchmark_metadata.csv", "benchmark,score\nx,999\n")
        z.writestr("epoch_capabilities_index/eci_scores.csv", "\n".join([header, *rows]))
    return out.getvalue()


class Sites:
    """Answers like the real sites. `down` names hosts that fail, `prices` changes what OpenRouter charges."""
    def __init__(self, clock):
        self.clock, self.down, self.prices, self.seen, self.replace = clock, set(), {}, [], {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        url, host, now = request.url, request.url.host, self.clock()
        if host in self.down or "*" in self.down:
            return httpx.Response(503)
        for part, body in self.replace.items():
            if part in str(url):
                return httpx.Response(200, content=body)
        if host == "openrouter.ai":
            signed = request.headers.get("authorization") == f"Bearer {KEY}"
            if url.path.endswith("/rankings-daily"):
                if not signed:
                    return httpx.Response(401)
                return httpx.Response(200, json={"data": [
                    {"date": day_of(now - n * DAY), "model_permaslug": slug, "total_tokens": str(int(t * 1e12 / 7))}
                    for n in range(1, 8) for slug, t in [*((m[0] + "-20261201", m[10]) for m in MODELS if m[10]), ("other", 900)]]})
            if url.path.endswith("/endpoints"):
                ms = next((m[11] for m in MODELS if f"/{m[0]}/" in url.path), None) if signed else None
                return httpx.Response(200, json={"data": {"endpoints": [
                    {"latency_last_30m": {"p50": ms, "p99": 9000} if ms else None}, {"latency_last_30m": {"p50": 60000} if ms else None}]}})
            if url.params.get("output_modalities") == "speech":
                return httpx.Response(200, json={"data": [
                    {"id": f"example-lab/voice-{n}", "name": f"Example Lab: Voice {n}", "created": now - n * DAY,
                     "architecture": {"output_modalities": ["speech"]}, "pricing": {}} for n in range(1, 6)]})
            return httpx.Response(200, json={"data": models(now, self.prices)})
        if host == "datasets-server.huggingface.co":
            return httpx.Response(200, json=board({
                "text_style_control": [(m[1].split(": ")[1] + s, m[9] - less) for m in MODELS if m[9] for s, less in ((" (High)", 0), (" (Low)", 30))],
                "text_to_image": [("Made-up Image 1", 1428.4), ("Made-up Image 2", 1415), ("Made-up Image 3", 1399), ("Made-up Image 4", 1300)],
                "text_to_video": [("Made-up Video 1", 1516), ("Made-up Video 2", 1513)]}[url.params["config"]], now))
        if host == "epoch.ai":
            return httpx.Response(200, content=epoch_zip())
        h = 3600
        return httpx.Response(200, content={
            "openai.com": feed([("OpenAI made-up story", "https://openai.com/index/made-up", "About it", now - 30 * h),
                                ("A customer story", "https://openai.com/business/customer-stories/x", "", now - h),
                                ("An old story", "https://openai.com/index/old", "", now - 40 * DAY)]),
            "techcrunch.com": feed([("OpenAI and a made-up startup", "https://techcrunch.com/made-up", "", now - 2 * h),
                                    ("A story about bicycles", "https://techcrunch.com/bicycles", "No models here", now - h)]),
            "raw.githubusercontent.com": feed([("Anthropic made-up news", "https://www.anthropic.com/news/made-up", "", now - 5 * h),
                                               ("A planted link", "https://evil.example/anthropic.com", "", now - h)]) if "anthropic" in url.path else feed([]),
        }.get(host, feed([])))


def fill(gateway, sites: Sites | None = None) -> None:
    from aj_llm_layer.gateway import news
    news.refresh(gateway, httpx.Client(transport=httpx.MockTransport(sites or Sites(gateway.wall))))
