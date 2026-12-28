"""The News page: what the AI companies announced, which models are new, and how the public rankings compare them.

The brain's thread (brain.py) runs `refresh` once an hour, for one replica, and keeps the result in the store. The
dashboard only reads what is kept, so neither a call nor the page ever waits for another site. A site that fails leaves
its last figures in place, with their date.

* **Stories** come from the companies' own news feeds. Some have none, so those come from a volunteer-run copy
  (github.com/Olshansk/rss-feeds). A story is kept only if it links to that company's own site.
* **Models, prices and last days** come from OpenRouter's public list. Its price list from an hour ago is kept, so a change shows.
* **Rankings**: Artificial Analysis's indexes (as OpenRouter passes them on), OpenRouter's use figures, Arena's votes and
  Epoch AI's index. All four allow their figures to be shown with credit. LiveBench, the speech rankings and the other
  accounting tests don't clearly say so, so those are links only.

Everything read here was written by strangers. It is kept as short plain text, links must be https on a known site, and
no model ever reads it. The OpenRouter key goes to OpenRouter alone.
"""
from __future__ import annotations

import csv
import html
import io
import json
import logging
import re
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from typing import NamedTuple
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

from .health import Put
from .usage import DAY, clean, day_of, month_of

log = logging.getLogger("aj.llm_layer.gateway.news")
KEEP_DAYS = 30
KEEP = (KEEP_DAYS + 10) * DAY
MOST_STORIES = 300
MOST_BYTES = 6_000_000
PATIENCE = 30.0                 # seconds for one whole answer, however slowly it comes
COMPARED = 24
OPENROUTER = "https://openrouter.ai/api/v1"
ARENA = "https://datasets-server.huggingface.co/rows?dataset=lmarena-ai%2Fleaderboard-dataset&config={}&split=latest&offset=0&length=100"
BOARDS = {"votes": "text_style_control", "images": "text_to_image", "video": "text_to_video"}
EPOCH = "https://epoch.ai/data/benchmark_data.zip"
SITES = {"quality": ("Artificial Analysis", "Quality score, from 0 to 100", "https://artificialanalysis.ai/leaderboards/models"),
         "votes": ("Arena (LMArena)", "People’s blind votes", "https://arena.ai/leaderboard/text"),
         "tokens": ("OpenRouter", "What people actually use", "https://openrouter.ai/rankings"),
         "epoch": ("Epoch AI", "Many tests in one index", "https://epoch.ai/benchmarks"),
         "livebench": ("LiveBench", "New questions, so none are learned by heart", "https://livebench.ai/")}
ANALYSIS, ACCOUNTS = "https://artificialanalysis.ai/leaderboards/models", "https://artificialanalysis.ai/models/capabilities/finance-and-accounting"
SPEECH = "https://artificialanalysis.ai/text-to-speech/leaderboard"
VOTED = "https://arena.ai/leaderboard/"
# what each model is good at: OpenRouter's name for the index -> ours
AREAS = {"finance_and_accounting_index": "accounting", "coding_agent_index": "coding", "legal_index": "law",
         "healthcare_and_medical_index": "health", "engineering_index": "engineering"}
JOBS = {"language": ("Language", "Writing, reasoning and answering", "Artificial Analysis", ANALYSIS),
        "accounting": ("Accounting", "Finance and accounting work", "Artificial Analysis", ACCOUNTS),
        "coding": ("Coding", "Writing and fixing software", "Artificial Analysis", ANALYSIS),
        "images": ("Images", "Making pictures from words", "Arena votes", VOTED + "text-to-image"),
        "video": ("Video", "Making video from words", "Arena votes", VOTED + "text-to-video"),
        "speech": ("Speech", "Newest voices on sale, not ranked", "", SPEECH)}
TESTS = [{"name": "DualEntry", "what": "101 bookkeeping cases", "url": "https://www.dualentry.com/benchmark"},
         {"name": "Mercor AccountingBench", "what": "month-end close", "url": "https://www.mercor.com/apex/apex-accounting-leaderboard/"},
         {"name": "Vals AI", "what": "US tax research", "url": "https://www.vals.ai/content/best-ai-for-tax-and-accounting"}]
# Arena names a maker its own way, and some models only by name
OWNERS = {"openai": "openai", "anthropic": "anthropic", "google": "gemini", "xai": "xai", "meta": "meta", "mistral": "mistral",
          "alibaba": "qwen", "deepseek": "deepseek", "minimax": "minimax", "tencent": "tencent", "nvidia": "nvidia", "amazon": "amazon_nova",
          "moonshot": "moonshot", "zai": "zai", "z.ai": "zai", "cohere": "cohere"}


class Feed(NamedTuple):
    company: str
    mark: str                    # the company's logo on the dashboard, "" for none
    source: str
    url: str
    hosts: tuple[str, ...]       # a story must link to one of these
    press: bool = False          # a newspaper: only stories that name a company or model we follow


_COPY = "https://raw.githubusercontent.com/Olshansk/rss-feeds/main/feeds/feed_{}.xml"
FEEDS = (
    Feed("OpenAI", "openai", "OpenAI", "https://openai.com/news/rss.xml", ("openai.com",)),
    Feed("Anthropic", "anthropic", "Anthropic", _COPY.format("anthropic_news"), ("anthropic.com", "claude.com")),
    Feed("Google", "gemini", "Google DeepMind", "https://deepmind.google/blog/rss.xml", ("deepmind.google", "blog.google")),
    Feed("Google", "gemini", "Google", "https://blog.google/innovation-and-ai/technology/ai/rss/", ("blog.google",)),
    Feed("Mistral", "mistral", "Mistral", _COPY.format("mistral"), ("mistral.ai",)),
    Feed("Meta", "meta", "Meta", _COPY.format("meta_ai"), ("ai.meta.com",)),
    Feed("xAI", "xai", "xAI", _COPY.format("xainews"), ("x.ai",)),
    Feed("Cohere", "cohere", "Cohere", _COPY.format("cohere"), ("cohere.com",)),
    Feed("TechCrunch", "", "TechCrunch", "https://techcrunch.com/category/artificial-intelligence/feed/", ("techcrunch.com",), True),
)
FOLLOWED = re.compile(r"\b(openai|chatgpt|gpt|codex|altman|anthropic|claude|gemini|deepmind|mistral|llama|meta ai|muse|grok|xai|"
                      r"deepseek|qwen|kimi|moonshot|cohere|nvidia|minimax|openrouter|hugging face)\b", re.I)
ADVERTS = re.compile(r"/customer-stories/|/customers/")
MAKERS = {"openai": ("openai", "OpenAI"), "anthropic": ("anthropic", "Anthropic"), "google": ("gemini", "Google"),
          "meta": ("meta", "Meta"), "meta-llama": ("meta", "Meta"), "mistralai": ("mistral", "Mistral"), "x-ai": ("xai", "xAI"),
          "deepseek": ("deepseek", "DeepSeek"), "qwen": ("qwen", "Qwen"), "moonshotai": ("moonshot", "Moonshot"),
          "z-ai": ("zai", "Z.ai"), "minimax": ("minimax", "MiniMax"), "cohere": ("cohere", "Cohere"),
          "amazon": ("amazon_nova", "Amazon"), "nvidia": ("nvidia", "NVIDIA"), "tencent": ("tencent", "Tencent"),
          "stepfun": ("stepfun", "StepFun"), "xiaomi": ("xiaomi", "Xiaomi"), "ai21": ("ai21", "AI21"),
          "perplexity": ("perplexity", "Perplexity"), "fireworks": ("fireworks", "Fireworks")}
MODEL_ID = re.compile(r"[\w.-]+/[\w.-]+")


# -- small tools ----------------------------------------------------------------------------------------------------
def plain(text, most: int) -> str:
    """Someone else's text as one short line: no markup, no control characters."""
    text = html.unescape(re.sub(r"<[^>]*>", " ", str(text or "")))
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= most else text[:most].rsplit(" ", 1)[0].rstrip(".,;:") + "…"


def key(name: str) -> str:
    """One spelling for a model, however a site writes it: 'Claude Opus 5.6 (Max)', 'anthropic/claude-opus-5.6'."""
    name = re.sub(r"\([^)]*\)", "", str(name)).split("/")[-1].split(":")[0]
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def number(value) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if 0 <= n < 1e18 else None


def usd(v: float) -> str:
    return f"${v:.2f}" if v >= .1 or not v else f"${v:.3g}"


def get(client: httpx.Client, url: str, *, bearer: str = "", most: int = MOST_BYTES) -> bytes | None:
    """One page, or None. Never follows a redirect, and gives up on one that is too big or too slow."""
    headers = {"User-Agent": "llm-news-reader/1.0", **({"Authorization": f"Bearer {bearer}"} if bearer else {})}
    until, body = time.monotonic() + PATIENCE, bytearray()
    try:
        with client.stream("GET", url, headers=headers, timeout=10, follow_redirects=False) as r:
            if r.status_code != 200:
                raise ValueError(f"status {r.status_code}")
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > most or time.monotonic() > until:
                    raise ValueError("too big or too slow")
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("news_source_failed site=%s error=%s", urlsplit(url).hostname, exc if isinstance(exc, ValueError) else type(exc).__name__)
        return None
    return bytes(body)


def parsed(body: bytes | None):
    try:
        return json.loads(body) if body else None
    except ValueError:
        return None


def rows_of(data, field: str) -> list[dict]:
    found = data.get(field) if isinstance(data, dict) else None
    return [r for r in found if isinstance(r, dict)] if isinstance(found, list) else []


def safely(read, *args, default=None):
    """What `read` makes of a site's answer, or the default if the site has changed its shape."""
    try:
        return read(*args)
    except (TypeError, ValueError, AttributeError, KeyError) as exc:
        log.warning("news_source_changed reader=%s error=%s", read.__name__, type(exc).__name__)
        return default


# -- stories ---------------------------------------------------------------------------------------------------------
def stories(feed: Feed, body: bytes, now: float) -> list[dict]:
    """The feed's stories from the last month."""
    if re.search(rb"<!(DOCTYPE|ENTITY)", body, re.I):        # no feed needs one, and it is how a file attacks a reader
        return []
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return []
    out = []
    for item in root.iter("item"):
        title, url = plain(item.findtext("title"), 200), (item.findtext("link") or "").strip()
        about = plain(item.findtext("description"), 500)
        try:
            at = parsedate_to_datetime(item.findtext("pubDate") or "").timestamp()
            link = urlsplit(url)
            host = link.hostname or ""
        except (TypeError, ValueError, OverflowError):
            continue
        known = any(host == h or host.endswith("." + h) for h in feed.hosts)
        if (not title or link.scheme != "https" or link.username or not known or len(url) > 500 or ADVERTS.search(link.path)
                or not now - KEEP_DAYS * DAY < at <= now + DAY or (feed.press and not FOLLOWED.search(f"{title} {about}"))):
            continue
        out.append({"id": url, "kind": "news", "at": int(min(at, now)), "mark": feed.mark, "company": feed.company, "title": title,
                    "url": url, "source": feed.source})
    return out


# -- models ------------------------------------------------------------------------------------------------------------
def models(data, now: float) -> dict[str, dict]:
    """OpenRouter's list, as id -> what the page needs."""
    out = {}
    for m in rows_of(data, "data"):
        if not MODEL_ID.fullmatch(mid := str(m.get("id") or "")) or mid.startswith("openrouter/"):
            continue                                        # ":free" and ":batch" are the same model again
        kinds, price = m.get("architecture") or {}, m.get("pricing") or {}
        rates = [number(price.get(k)) for k in ("prompt", "completion")]
        scores = (m.get("benchmarks") or {}).get("artificial_analysis") or {}
        mark, company = MAKERS.get(mid.split("/")[0], ("", ""))
        ends = str(m.get("expiration_date") or "")[:10]
        out[mid] = {
            "id": mid, "slug": str(m.get("canonical_slug") or mid), "title": plain(str(m.get("name") or mid).split(": ", 1)[-1], 80), "mark": mark,
            "company": company or plain(str(m.get("name") or mid).split(":")[0], 40), "url": f"https://openrouter.ai/{mid}",
            "at": int(min(number(m.get("created")) or 0, now)),
            "limited": "ccess is limited" in str(m.get("description")),
            "writes": [str(k) for k in kinds.get("output_modalities") or []][:6], "ends": ends if re.fullmatch(r"\d{4}-\d\d-\d\d", ends) else "",
            "price": [round(r * 1e6, 4) for r in rates] if all(rates) else None, "quality": number(scores.get("intelligence_index")),
            **{name: number(scores.get(field)) for field, name in AREAS.items()}}
    for m in out.values():                                  # its best place in any area, and every area where it holds it
        places = {a: 1 + sum((o[a] or 0) > m[a] for o in out.values()) for a in AREAS.values() if m[a]}
        best = min(places.values(), default=0)
        m["good"] = {"place": best, "areas": [a for a, p in places.items() if p == best]} if places else None
    return out


def new_models(found: dict[str, dict], now: float) -> list[dict]:
    return [{**{k: m[k] for k in ("id", "at", "mark", "company", "title", "url")},
             "kind": "model", "source": "OpenRouter"} for m in found.values() if m["at"] > now - KEEP_DAYS * DAY]


def new_prices(before: dict[str, list], found: dict[str, dict], watched: set[str], now: float) -> list[dict]:
    """Price changes since the last look, for the models worth knowing about: ranked ones and those the brain picks from."""
    out = []
    for mid, m in found.items():
        was, is_now = before.get(mid), m["price"]
        if not was or not is_now or not (m["quality"] or key(mid) in watched) or all(abs(b / a - 1) < .01 for a, b in zip(was, is_now)):
            continue
        change = [b / a - 1 for a, b in zip(was, is_now)]
        even = abs(change[0] - change[1]) < .02
        title = (f"{m['title']} now costs {abs(change[0]):.0%} {'less' if change[0] < 0 else 'more'}" if even else
                 f"{m['title']} now costs {usd(is_now[0])} in and {usd(is_now[1])} out, from {usd(was[0])} and {usd(was[1])}")
        out.append({"id": f"price:{mid}:{day_of(now)}", "kind": "price", "at": int(now), "mark": m["mark"], "company": m["company"], "title": title,
                    "url": m["url"], "source": "OpenRouter"})
    return out


# -- rankings -------------------------------------------------------------------------------------------------------------
def short(name: str) -> str:
    """A ranking's name for a model, without its setting: 'Gemini 4 Carbon (High)'."""
    return plain(re.sub(r"\s*\([^)]*\)", "", str(name)), 60)


def arena(data) -> dict:
    """One Arena leaderboard: {model: best score}, its top three, and the day it was published. {} if it can't be read."""
    rows = [r.get("row") for r in rows_of(data, "rows")]
    rows = [r for r in rows if isinstance(r, dict) and r.get("category") == "overall" and number(r.get("rating")) and r.get("model_name")]
    if not rows:
        return {}
    scores: dict[str, float] = {}
    top = []
    for r in sorted(rows, key=lambda r: -number(r["rating"])):
        k = key(r["model_name"])
        if k not in scores:
            scores[k] = number(r["rating"])
            top.append({"title": short(r["model_name"]), "mark": OWNERS.get(str(r.get("organization") or "").lower().removesuffix("-ai"), ""),
                        "value": scores[k]})
    return {"scores": scores, "top": top[:3], "day": str(rows[0].get("leaderboard_publish_date") or "")[:10]}


def weekly_use(data) -> tuple[dict[str, float], str]:
    """(OpenRouter's name for a model -> tokens in the week, the last day counted)"""
    use: dict[str, float] = {}
    days = set()
    for r in rows_of(data, "data"):
        slug, n = str(r.get("model_permaslug") or "").split(":")[0], number(r.get("total_tokens"))
        if n and slug and slug != "other":
            use[slug] = use.get(slug, 0) + n
            days.add(str(r.get("date") or "")[:10])
    return use, max(days, default="")


def epoch(body: bytes | None) -> tuple[str, float] | None:
    """The model that leads Epoch's index, and its score."""
    try:
        with zipfile.ZipFile(io.BytesIO(body or b"")) as z:
            for f in z.infolist():
                if not re.search(r"(^|[/_-])(eci|epoch_capabilities_index)\b.*\.csv$", f.filename, re.I) or f.file_size > MOST_BYTES:
                    continue
                rows = list(csv.DictReader(io.TextIOWrapper(z.open(f), "utf-8", errors="replace")))
                columns = list(rows[0]) if rows else []
                called = {str(c).strip().lower().replace("_", " "): c for c in columns}
                score = next((called[w] for w in ("eci score", "eci", "score") if w in called), None)
                name = next((called[w] for w in ("display name", "model name", "model", "model version") if w in called), None)
                ranked = [(number(r[score]), plain(r[name], 60)) for r in rows if number(r[score]) and r[name]] if score and name else []
                if ranked:
                    return max(ranked)[1], max(ranked)[0]
    except (zipfile.BadZipFile, OSError, ValueError, csv.Error, RuntimeError, NotImplementedError):
        pass
    return None


def first_word(data) -> int | None:
    """Milliseconds to the first word at the model's fastest host, typical over the last half hour."""
    hosts = ((data or {}).get("data") or {}).get("endpoints") if isinstance(data, dict) else None
    times = [number((h.get("latency_last_30m") or {}).get("p50")) for h in hosts or [] if isinstance(h, dict)]
    return round(min((t for t in times if t), default=0)) or None


def compared(found: dict[str, dict], votes: dict[str, float], use: dict[str, float]) -> list[dict]:
    """The models worth comparing: the best on each ranking, filled up with the next best on quality."""
    rows = [{**{k: m[k] for k in ("id", "title", "mark", "url", "at", "price", "quality", "accounting", "good", "limited")}, "votes": votes.get(key(m["id"])) or votes.get(key(m["title"])),
             "tokens": use.get(m["slug"])} for m in found.values() if m["price"] and "text" in m["writes"]]

    def top(field, n):
        return [r["id"] for r in sorted((r for r in rows if r[field]), key=lambda r: -r[field])[:n]]
    chosen = list(dict.fromkeys([*top("quality", 10), *top("accounting", 10), *top("votes", 5), *top("tokens", 5), *top("quality", COMPARED)]))[:COMPARED]
    return [r for r in rows if r["id"] in chosen]


# -- once an hour ----------------------------------------------------------------------------------------------------------
def refresh(gateway, client: httpx.Client, *, daily: bool = True) -> int:
    """Read every site at once and keep what is new. Returns how many stories were added."""
    now, store = gateway.wall(), gateway.usage.store
    today = day_of(now)
    openrouter = next((p for p in gateway.config.providers if p.name == "openrouter"), None)
    bearer = openrouter.api_key if openrouter else ""
    kept = {k: json.loads(v) for k, v in store.read_many(["news:now"])[0].items()}
    week = f"{OPENROUTER}/datasets/rankings-daily?start_date={day_of(now - 7 * DAY)}&end_date={day_of(now - DAY)}"
    with ThreadPoolExecutor(max_workers=8) as pool:
        feeds = [(f, pool.submit(get, client, f.url)) for f in FEEDS]
        listed = pool.submit(get, client, f"{OPENROUTER}/models")
        voices = pool.submit(get, client, f"{OPENROUTER}/models?output_modalities=speech")
        boards = {name: pool.submit(get, client, ARENA.format(config)) for name, config in BOARDS.items()}
        used = pool.submit(get, client, week, bearer=bearer) if bearer else None
        index = pool.submit(get, client, EPOCH, most=20_000_000) if daily or "epoch" not in kept else None
        fresh = [s for f, job in feeds if (body := job.result()) for s in safely(stories, f, body, now, default=[])]
        found = safely(models, parsed(listed.result()), now, default={})
        puts, facts = [], {}
        if found:
            watched = {key(m.id) for m in gateway.catalog.models}
            fresh += new_models(found, now) + new_prices(kept.get("prices") or {}, found, watched, now)
            facts["prices"] = {mid: m["price"] for mid, m in found.items() if m["price"]}
            facts["retiring"] = sorted(({"id": m["id"], "title": m["title"], "mark": m["mark"], "url": m["url"], "day": m["ends"]}
                                        for m in found.values() if m["ends"] >= today), key=lambda r: (r["day"], r["title"]))
            facts["total"] = sum(m["writes"] == ["text"] for m in found.values())
        for name, job in boards.items():
            if board := safely(arena, parsed(job.result())):
                facts[name] = board
        if spoken := safely(models, parsed(voices.result()), now):
            facts["speech"] = {"top": [{k: m[k] for k in ("title", "mark", "url")}
                                       for m in sorted(spoken.values(), key=lambda m: (-m["at"], m["id"]))[:3]], "day": today}
        use, day = safely(weekly_use, parsed(used.result()), default=({}, "")) if used else ({}, "")
        if use:
            facts["tokens"] = {"use": use, "day": day}
        if index and (best := epoch(index.result())):
            facts["epoch"] = {"leader": best[0], "value": best[1], "day": today}
        latest = {**kept, **facts}
        if found:
            rows = compared(found, (latest.get("votes") or {}).get("scores", {}), (latest.get("tokens") or {}).get("use", {}))
            if bearer:
                timed = [(r, pool.submit(get, client, f"{OPENROUTER}/models/{r['id']}/endpoints", bearer=bearer)) for r in rows]
                for r, job in timed:
                    r["first_ms"] = safely(first_word, parsed(job.result()))
                if any(r["first_ms"] for r in rows):
                    facts["timed"] = today
                else:                                       # none could be read: the last ones, still under their own date
                    old = {r["id"]: r.get("first_ms") for r in kept.get("compare") or ()}
                    for r in rows:
                        r["first_ms"] = old.get(r["id"])
            facts["compare"], facts["listed"] = rows, today
            by_slug = {m["slug"]: m for m in found.values()}
            facts["leaders"] = {}
            for job, field in (("language", "quality"), ("accounting", "accounting"), ("coding", "coding")):
                if ranked := sorted((m for m in found.values() if m[field]), key=lambda m: (-m[field], m["title"]))[:3]:
                    facts[job] = {"top": [{"title": m["title"], "mark": m["mark"], "url": m["url"], "value": m[field]} for m in ranked], "day": today}
            if best := facts.get("language"):
                facts["leaders"]["quality"] = {"leader": best["top"][0]["title"], **best["top"][0], "day": today}
            if use := (latest.get("tokens") or {}).get("use"):
                slug = max(use, key=use.get)
                m = by_slug.get(slug) or {"title": plain(slug.split("/")[-1], 60), "mark": MAKERS.get(slug.split("/")[0], ("",))[0]}
                facts["leaders"]["tokens"] = {"leader": m["title"], "mark": m["mark"], "value": use[slug], "day": latest["tokens"]["day"]}
    days = [day_of(now - n * DAY) for n in range(KEEP_DAYS + 1)]
    have = {i for row in store.read_many([f"news:day:{d}" for d in days]) for i in row}
    added = {s["id"]: s for s in fresh if s["id"] not in have}
    for s in added.values():       # one that is days old when first read isn't news to the owner
        s["found"] = int(now) if now - s["at"] < 2 * DAY else s["at"]
        puts.append(Put(f"news:day:{day_of(s['at'])}", s["id"], json.dumps(s, ensure_ascii=False), KEEP, True))
    puts += [Put("news:now", k, json.dumps(v, ensure_ascii=False), KEEP) for k, v in {**facts, "read": int(now)}.items()]
    store.apply([], puts)
    return len(added)


# -- for the page ------------------------------------------------------------------------------------------------------------
def page(gateway) -> dict:
    """Everything the News page shows, from what is kept. Nothing is fetched."""
    now, store = gateway.wall(), gateway.usage.store
    kept, *days = store.read_many(["news:now", *(f"news:day:{day_of(now - n * DAY)}" for n in range(KEEP_DAYS + 1))])
    now_kept = {k: json.loads(v) for k, v in kept.items()}
    picks = {key(m.id) for m in gateway.catalog.models if m.provider in gateway.selector.available}
    ready = "openrouter" in gateway.selector.available
    apps: dict[str, set[str]] = {}
    month = month_of(now)
    for (app, _, model, _), row in gateway.usage.months([month])[month].items():
        if row.get("calls"):
            apps.setdefault(key(model), set()).add(clean(app))

    def can(m: dict) -> str:
        return "picks" if key(m["id"]) in picks else "no key" if not ready else "limited" if m["limited"] else "ready"

    items, titles = [], set()
    for s in sorted((json.loads(v) for row in days for v in row.values()), key=lambda s: (-s["at"], s["id"])):
        if (s["kind"], key(s["title"])) in titles:            # the same story on two of a company's sites
            continue
        titles.add((s["kind"], key(s["title"])))
        items.append(s)
    leaders = {**now_kept.get("leaders", {}), **({"epoch": now_kept["epoch"]} if "epoch" in now_kept else {})}
    if board := now_kept.get("votes"):
        leaders["votes"] = {**board["top"][0], "leader": board["top"][0]["title"], "day": board["day"]}
    jobs = [{"id": k, "name": name, "what": what, "source": source, "url": url, "day": (now_kept.get(k) or {}).get("day", ""),
             "top": [{"url": url, "value": None, **t} for t in (now_kept.get(k) or {}).get("top", ())]}
            for k, (name, what, source, url) in JOBS.items()]
    marks = {key(r["title"]): r["mark"] for r in now_kept.get("compare", ())}

    def mark(name: str) -> str:
        return marks.get(key(name)) or next((m for start, m in (("gpt", "openai"), ("claude", "anthropic"), ("gemini", "gemini"), ("grok", "xai"),
                                                                 ("muse", "meta")) if key(name).startswith(start)), "")
    sites = []
    for k, (name, what, url) in SITES.items():
        top = leaders.get(k) or {}
        sites.append({"id": k, "name": name, "what": what, "url": url, "leader": top.get("leader", ""), "value": top.get("value"),
                      "day": top.get("day", ""), "mark": top.get("mark") or mark(top.get("leader", ""))})
    today = day_of(now)
    return {"generated_at": int(now), "read_at": now_kept.get("read"), "items": items[:MOST_STORIES], "sites": sites,
            "jobs": jobs, "tests": TESTS, "links": {"price": "https://openrouter.ai/models", "quality": ANALYSIS, "accounting": ACCOUNTS,
                                                    "votes": SITES["votes"][2], "tokens": SITES["tokens"][2]},
            "retiring": [{**r, "use": "picks" if key(r["id"]) in picks else "", "apps": sorted(apps.get(key(r["id"]), ()))}
                         for r in now_kept.get("retiring", ()) if r["day"] >= today],
            "compare": [{**r, "use": can(r)} for r in now_kept.get("compare", ())], "models_total": now_kept.get("total"),
            "days": {"price": now_kept.get("listed", ""), "quality": now_kept.get("listed", ""), "first": now_kept.get("timed", ""), "votes": (now_kept.get("votes") or {}).get("day", ""),
                     "tokens": (now_kept.get("tokens") or {}).get("day", "")}}
