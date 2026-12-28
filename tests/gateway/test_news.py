"""The News page: what is read, what is refused, and that nothing waits for it. All data is made up."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from aj_llm_layer.api import app
from aj_llm_layer.gateway import Gateway, load_config, news
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway.brain import Brain, BrainSettings
from aj_llm_layer.gateway.health import ProviderHealth, RedisStore
from aj_llm_layer.gateway.usage import DAY, Call, day_of

from .dashboard_demo import ADMIN, NOW, demo_env, demo_gateway
from .fakeredis_stub import FakeRedis
from .news_demo import KEY, Sites, board, epoch_zip, feed
from .test_dashboard import WEB, bearer, fill


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def setup(key=KEY, store=None):
    clock = Clock()
    sites = Sites(clock)
    client = httpx.Client(transport=httpx.MockTransport(sites))
    env = {"OPENAI_API_KEY": "o", "ANTHROPIC_API_KEY": "a", **({"OPENROUTER_API_KEY": key} if key else {})}
    health = ProviderHealth(store, clock=clock) if store else None
    return Gateway(load_config(env), wall_clock=clock, http_client=client, health=health), sites, client, clock


def read(gw):
    return json.loads(json.dumps(news.page(gw)))


def by(rows, key, value):
    return next(r for r in rows if r[key] == value)


# -- what is shown --------------------------------------------------------------------------
def test_stories_and_new_models_come_newest_first_with_their_links():
    gw, _, client, _ = setup()
    news.refresh(gw, client)
    page = read(gw)
    assert [i["title"] for i in page["items"]] == ["OpenAI and a made-up startup", "Anthropic made-up news", "Gemini Made Up",
                                                   "OpenAI made-up story", "Claude Opus 5.5", "GPT-6.2 Sol"]
    assert all(i["url"].startswith("https://") and i["source"] for i in page["items"])
    assert by(page["items"], "title", "Gemini Made Up")["kind"] == "model"


def test_each_models_figures_are_put_together_from_every_site():
    gw, _, client, _ = setup()
    news.refresh(gw, client)
    page = read(gw)
    opus = by(page["compare"], "id", "anthropic/claude-opus-5.5")
    assert (opus["price"], opus["quality"], opus["accounting"], opus["votes"], opus["first_ms"]) == ([4, 20], 70, 72, 1501.4, 1800)
    assert opus["tokens"] == pytest.approx(4.9e12, rel=1e-6) and opus["use"] == "picks"
    assert opus["good"] == {"place": 1, "areas": ["accounting", "law"]}
    assert by(page["compare"], "id", "google/gemini-made-up")["good"] == {"place": 2, "areas": ["accounting", "law"]}
    assert by(page["compare"], "id", "deepseek/made-up-flash")["use"] == "ready"
    assert page["days"] == {"price": day_of(NOW), "quality": day_of(NOW), "first": day_of(NOW), "votes": day_of(NOW - 4 * DAY),
                            "tokens": day_of(NOW - DAY)}
    assert page["models_total"] == 6                      # the ":free" copies are the same models


def test_the_best_for_each_job_and_who_leads():
    gw, _, client, _ = setup()
    news.refresh(gw, client)
    page = read(gw)
    top = {j["id"]: [(t["title"], t["value"]) for t in j["top"]] for j in page["jobs"]}
    assert list(top) == ["language", "accounting", "coding", "images", "video", "speech"]
    assert top["accounting"] == [("Claude Opus 5.5", 72), ("Gemini Made Up", 66), ("GPT-6.2 Sol", 61)]
    assert top["coding"][0] == ("GPT-6.2 Sol", 65) and top["images"][0] == ("Made-up Image 1", 1428.4) and len(top["images"]) == 3
    assert top["speech"] == [("Voice 1", None), ("Voice 2", None), ("Voice 3", None)]
    lead = {s["id"]: (s["leader"], s["value"]) for s in page["sites"]}
    assert lead["quality"] == ("Claude Opus 5.5", 70) and lead["votes"] == ("GPT-6.2 Sol", 1540.2)
    assert lead["tokens"][0] == "Made-up Flash" and lead["epoch"] == ("Made-up Ada", 177.2) and lead["livebench"] == ("", None)
    assert by(page["sites"], "id", "votes")["mark"] == "gemini"      # the maker the ranking names


def test_a_price_change_is_a_story_and_the_first_look_is_not():
    gw, sites, client, clock = setup()
    news.refresh(gw, client)
    assert not [i for i in read(gw)["items"] if i["kind"] == "price"]
    clock.now += 3600
    sites.prices = {"openai/gpt-6.2-sol": (1.6, 8), "anthropic/claude-opus-5.5": (4, 25), "example-lab/made-up-1": (9, 9)}
    news.refresh(gw, client)
    news.refresh(gw, client)
    assert {i["title"] for i in read(gw)["items"] if i["kind"] == "price"} == {
        "GPT-6.2 Sol now costs 20% less", "Claude Opus 5.5 now costs $4.00 in and $25.00 out, from $4.00 and $20.00"}


def test_a_retiring_model_says_if_it_is_in_use():
    gw, _, client, _ = setup()
    news.refresh(gw, client)
    rows = read(gw)["retiring"]
    assert [(r["title"], r["day"], r["use"], r["apps"]) for r in rows] == [
        ("Made-up 1", day_of(NOW + 6 * DAY), "", []), ("GPT-6.1 Terra", day_of(NOW + 20 * DAY), "picks", [])]
    gw.usage.record(Call(app="calibre", family="other", tier="fast", personal=False, selection="pinned", first_pick="", provider="openrouter",
                         model="example-lab/made-up-1", ok=True, fallback=False, error="", latency_ms=5))
    assert read(gw)["retiring"][0]["apps"] == ["calibre"]


def test_redis_keeps_the_same_page():
    kept = RedisStore(FakeRedis())
    pages = []
    for store in (None, kept):
        gw, _, client, _ = setup(store=store)
        news.refresh(gw, client)
        if store and hasattr(store, "flush"):
            store.flush()
        pages.append(read(gw))
    assert pages[0]["items"] and pages[0] == pages[1]


# -- when a site fails ------------------------------------------------------------------------
def test_a_site_that_fails_keeps_its_last_figures_and_their_date():
    gw, sites, client, clock = setup()
    news.refresh(gw, client)
    before = read(gw)
    clock.now += DAY
    sites.down = {"*"}
    assert news.refresh(gw, client) == 0
    after = read(gw)
    assert after["days"] == before["days"] and after["compare"] == before["compare"] and after["jobs"] == before["jobs"]
    assert [s["day"] for s in after["sites"]] == [s["day"] for s in before["sites"]]


@pytest.mark.parametrize("host", ["openrouter.ai", "datasets-server.huggingface.co", "epoch.ai", "openai.com", "raw.githubusercontent.com"])
def test_one_site_down_from_the_start_leaves_the_rest(host):
    gw, sites, client, _ = setup()
    sites.down = {host}
    assert news.refresh(gw, client) > 0
    page = read(gw)
    assert page["items"] and (page["compare"] or host == "openrouter.ai")


def test_without_an_openrouter_key_only_use_and_speed_are_missing():
    gw, sites, client, _ = setup(key="")
    news.refresh(gw, client)
    page = read(gw)
    assert page["compare"] and all(r["tokens"] is None and not r.get("first_ms") for r in page["compare"])
    assert not [r for r in sites.seen if "authorization" in r.headers]
    assert by(page["compare"], "id", "deepseek/made-up-flash")["use"] == "no key"


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b"null", b'{"data": 5}', b'{"data": [5, {"id": "a/b"}]}', b'{"rows": [{"row": null}, 4]}',
                                  b'{"data": [{"id": "a/b", "architecture": 5, "endpoints": 5}], "rows": [{"row": {"category": "overall", "rating": 5, "model_name": 7}}]}'])
def test_nonsense_from_any_site_is_ignored(body):
    gw, sites, client, _ = setup()
    sites.replace = {"openrouter.ai": body, "huggingface": body, "epoch.ai": body, "rss": body, "feed": body}
    news.refresh(gw, client)
    read(gw)


def test_epochs_file_is_read_by_its_column_names():
    assert news.epoch(epoch_zip("model_version,eci", ("a-1,10", "a-2,30", "a-3,"))) == ("a-2", 30)
    assert news.epoch(epoch_zip("benchmark,difficulty")) is None and news.epoch(b"PK") is None and news.epoch(None) is None


# -- strangers' text ---------------------------------------------------------------------------
def test_only_plain_text_and_the_companys_own_links_are_kept():
    now = NOW
    anthropic = by([f._asdict() for f in news.FEEDS], "company", "Anthropic")
    source = news.Feed(**anthropic)
    good = "https://www.anthropic.com/news/x"
    kept = news.stories(source, feed([("&lt;b&gt;Hi&lt;/b&gt; &amp;amp; bye", good, "", now)]), now)
    assert [s["title"] for s in kept] == ["Hi & bye"]
    for bad in ("http://www.anthropic.com/x", "javascript:alert(1)", "https://anthropic.com.evil.example/x", "https://evil.example/anthropic.com",
                "https://anthropic.com@evil.example/", "https://notanthropic.com/", "https://[bad", ""):
        assert news.stories(source, feed([("Hi", bad, "", now)]), now) == [], bad
    assert news.stories(source, b'<!DOCTYPE x [<!ENTITY a "b">]>' + feed([("Hi", good, "", now)]), now) == []
    assert news.stories(source, b"<rss><channel><item>", now) == []


def test_a_huge_or_moved_page_is_refused():
    def client(response):
        return httpx.Client(transport=httpx.MockTransport(lambda r: response))
    assert news.get(client(httpx.Response(200, content=b"x" * 2000)), "https://openai.com/a", most=1000) is None
    assert news.get(client(httpx.Response(302, headers={"location": "https://evil.example"})), "https://openai.com/a") is None


def test_the_openrouter_key_goes_to_openrouter_alone():
    gw, sites, client, _ = setup()
    news.refresh(gw, client)
    signed = {r.url.host for r in sites.seen if KEY in str(r.headers.get("authorization"))}
    assert signed == {"openrouter.ai"} and not [r for r in sites.seen if KEY in str(r.url)]
    assert KEY not in json.dumps(news.page(gw))


# -- it never gets in the way ----------------------------------------------------------------------
def test_the_brain_reads_once_an_hour_and_a_failure_stops_nothing(monkeypatch):
    gw, sites, client, clock = setup()
    brain = Brain(gw, BrainSettings(usd_per_day=0), client=client)
    brain.news()
    first = len(sites.seen)
    brain.news()
    assert first and len(sites.seen) == first
    clock.now += 3600
    brain.news()
    later = sites.seen[first:]
    assert later and not [r for r in later if r.url.host == "epoch.ai"]      # the big file once a day
    monkeypatch.setattr(news, "refresh", lambda *a, **k: 1 / 0)
    clock.now += 3600
    brain.round()


def test_opening_the_page_fetches_nothing_and_needs_the_admin_key(monkeypatch):
    gw, sites, client, _ = setup()
    news.refresh(gw, client)
    sites.seen.clear()
    for k, v in demo_env().items():
        monkeypatch.setenv(k, v)
    gateway_http.set_gateway(gw)
    try:
        web = TestClient(app)
        r = web.get("/v1/admin/usage/news", headers=bearer(ADMIN))
        assert r.status_code == 200 and r.json()["items"] and r.headers["cache-control"] == "no-store" and not sites.seen
        assert web.get("/v1/admin/usage/news").status_code == 401
    finally:
        gateway_http.set_gateway(None)


# -- the page ------------------------------------------------------------------------------------
def shown(gw):
    from aj_llm_layer.gateway.insight import overview
    return fill({**json.loads(json.dumps(overview(demo_gateway(), apps=["calibre"]))), "news": read(gw)})


def test_the_page_shows_every_part_of_the_approved_design():
    gw, _, client, _ = setup()
    news.refresh(gw, client)
    pages = shown(gw)
    words = pages["news"]
    order = [words.index(h) for h in ("Compare models", "Best for each job", "Who leads now", "What’s new")]
    assert order == sorted(order) and "Retiring soon" in words
    for tab in ("Best quality", "Best for accounting", "Most votes", "Cheapest", "Most used", "Fastest", "Newest",
                "Everything", "New models", "Company news", "Price changes"):
        assert tab in words, tab
    for name in ("Artificial Analysis", "Arena (LMArena)", "OpenRouter", "Epoch AI", "LiveBench", "1st in accounting and law", "118T", "1.8 s",
                 "GPT-6.1 Terra is in use here, so a replacement is needed."):
        assert name in words, name
    assert "DualEntry (101 bookkeeping cases)" in pages["news/accounting"]
    assert "new stories" in pages["platforms"] and "sample" not in words.lower()


def test_the_page_fills_in_before_anything_was_read():
    gw, *_ = setup()
    words = shown(gw)["news"]
    assert "No model figures yet" in words and "Nothing here yet" in words and "Not read yet" in words and "None are listed" in words


def test_every_link_opens_in_a_new_tab_safely():
    html = WEB.joinpath("index.html").read_text()
    links = [a for a in html.split("<a ")[1:] if 'href="{{' in a.split(">")[0]]
    assert len(links) > 10 and all('target="_blank" rel="noopener noreferrer"' in a.split(">")[0] for a in links)


def test_a_board_without_an_overall_ranking_is_ignored():
    rows = board([("A", 5)], NOW)
    rows["rows"][0]["row"]["category"] = "chat"
    assert news.arena(rows) == {}
