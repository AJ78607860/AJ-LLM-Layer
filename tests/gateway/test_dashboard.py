"""The owner's dashboard: who may read it, what it works out, and that every view fills in. All data is made up."""
import json
import random
import re
import shutil
import subprocess
from importlib import resources
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aj_llm_layer.api import app
from aj_llm_layer.client import LLMClient
from aj_llm_layer.gateway import Gateway, load_config
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway.appkeys import parse_app_keys
from aj_llm_layer.gateway.health import Add
from aj_llm_layer.gateway.insight import overview
from aj_llm_layer.gateway.usage import DAY, Billed, Call, increments

from .dashboard_demo import ADMIN, APPS, KEYS, NOW, H, L, O, S, T, demo_env, demo_gateway
from .test_router import Fake

WEB = resources.files("aj_llm_layer.gateway").joinpath("web")
READS = ("/v1/admin/usage/overview", "/v1/admin/usage/daily", "/v1/admin/usage/calls",
         "/v1/admin/usage/live", "/v1/admin/usage/news", "/v1/admin/usage/owner")
APP_KEY = KEYS.split(",")[0].split(":")[1]


def bearer(key, **more):
    return {"Authorization": f"Bearer {key}", **more}


@pytest.fixture(scope="module")
def demo():
    return demo_gateway()


@pytest.fixture(scope="module")
def figures(demo):
    keys, skipped = parse_app_keys(demo_env()["AJ_LLM_GATEWAY_KEYS"])
    return json.loads(json.dumps(overview(demo, apps=list(keys), skipped=skipped)))


@pytest.fixture
def client(demo, monkeypatch):
    for k, v in demo_env().items():
        monkeypatch.setenv(k, v)
    gateway_http.set_gateway(demo)
    yield TestClient(app)
    gateway_http.set_gateway(None)


def fresh(env=None, now=NOW, seed=1):
    return Gateway(load_config({"OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "x", **(env or {})}),
                   providers={"openai": Fake("openai", []), "anthropic": Fake("anthropic", [])},
                   wall_clock=lambda: now, retry_delay=0, rng=random.Random(seed))


def add(gw, n=100, *, app="calibre", model=S, family="extraction", tier="standard", selection="proven", ok=True, personal=False,
        ago=0, tokens=(3000, 400), **kw):
    provider = gw.catalog.get(model).provider
    call = Call(app=app, family=family, tier=tier, personal=personal, selection=selection, first_pick=model, provider=provider,
                model=model, ok=ok, fallback=False, error="" if ok else "timeout", latency_ms=1000,
                billed=(Billed(provider, model, *tokens, gw.catalog.get(model).cost(*tokens)),) if ok else (), **kw)
    gw.usage.record(call)   # the first through the front door, the rest scaled
    at = gw.wall() - ago * DAY
    gw.usage.store.apply([Add(a.key, {k: v * (n - (not ago)) for k, v in a.amounts.items()}, a.ttl) for a in increments(call, at)])


def prove(gw, family, model, graded, right, ms=2000):
    key, store = f"ev:{family}:{model}", gw.health.store
    for field, value in (("calls", graded), ("graded", graded), ("correct", right),
                         ("cost", graded * gw.catalog.get(model).cost(3000, 400))):
        store.hincr(key, field, value)
    store.push_capped(f"lat:{family}:{model}", ms, 500)
    store.put(f"lastgrade:{family}:{model}", str(int(gw.wall())), DAY)


# -- who may read it --------------------------------------------------------------------
@pytest.mark.parametrize("path", READS)
def test_only_the_admin_key_opens_the_figures(client, monkeypatch, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers=bearer("x" * 40)).status_code == 401
    assert client.get(path, headers=bearer(APP_KEY)).status_code == 401      # an app's key is not the owner's
    ok = client.get(path, headers=bearer(ADMIN))
    assert ok.status_code == 200 and ok.headers["cache-control"] == "no-store"
    monkeypatch.setenv("AJ_LLM_ADMIN_KEY", "short")
    assert client.get(path, headers=bearer("short")).status_code == 503
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "false")
    assert client.get(path, headers=bearer(ADMIN)).status_code == 404


def test_the_dashboard_can_only_read(client):
    for path in READS:
        for method in ("post", "put", "patch", "delete"):
            assert getattr(client, method)(path, headers=bearer(ADMIN)).status_code == 405
    script = "".join(WEB.joinpath(f).read_text() for f in ("app.js", "view.js", "orb.js", "blocks.js"))
    assert re.findall(r"fetch\('([^'?]+)", script) == ["/v1/admin/usage/"]
    assert set(re.findall(r"'(\w+)\?", script)) >= {"calls", "overview"}
    assert script.count("fetch(") == 1 and "method:" not in script
    assert "XMLHttpRequest" not in script and "sendBeacon" not in script


def test_the_page_is_locked_down_and_holds_no_data(client, monkeypatch):
    r = client.get("/dashboard")
    policy = r.headers["content-security-policy"]
    assert r.status_code == 200 and "default-src 'none'" in policy and "unsafe" not in policy and "frame-ancestors 'none'" in policy
    html = r.text
    assert not re.search(r"""\sstyle=|\son\w+=|https?://(?!www\.w3\.org)|<script(?![^>]*\ssrc=)""", html)
    for name in re.findall(r"""(?:src|href)=["'](/dashboard/[^"']+)""", html) + re.findall(r"url\((/dashboard/.+?)\)", WEB.joinpath("app.css").read_text()):
        assert client.get(name).status_code == 200, name
    for name in re.findall(r"'([\w-]+\.svg)'", WEB.joinpath("view.js").read_text()):
        assert client.get(f"/dashboard/{name}").headers["content-type"] == "image/svg+xml"
    marks = re.search(r"const MARKS = '([^']+)'", WEB.joinpath("view.js").read_text()).group(1).split()
    assert {f"ai-{m}.svg" for m in marks} == {f.name for f in WEB.iterdir() if f.name.startswith("ai-")}
    assert set(marks) <= set(json.loads(WEB.joinpath("../providers.json").read_text())["providers"])
    for mark in marks:
        assert not re.search(r"<script|\son\w+=|href=", client.get(f"/dashboard/ai-{mark}.svg").text), mark
    assert "innerHTML" not in "".join(WEB.joinpath(f).read_text() for f in ("app.js", "view.js", "orb.js", "blocks.js"))
    for name in ("..%2Fhttp.py", "../http.py", "catalog.json", "nothing.js"):
        assert client.get(f"/dashboard/{name}").status_code == 404
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "false")
    assert client.get("/dashboard").status_code == 404


def test_no_key_reaches_the_figures(client, monkeypatch):
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", KEYS + ",Zz9Xy8Wv7Ut6Sr5Qp4On3Ml2Kj1Ih0Gf9,treasury_bot:Ab3short")
    text = client.get(READS[0], headers=bearer(ADMIN)).text
    for secret in (ADMIN, "Zz9Xy8", "Ab3short", *(e.split(":")[1] for e in KEYS.split(","))):
        assert secret not in text
    skipped = json.loads(text)["keys"]["skipped"]
    assert [(e["entry"], e["app"]) for e in skipped] == [(7, None), (8, "treasury_bot")]


# -- sign-ins -----------------------------------------------------------------------------
def test_failed_sign_ins_go_to_the_app_that_says_its_name(monkeypatch):
    for k, v in demo_env().items():
        monkeypatch.setenv(k, v)
    gw = fresh()
    gateway_http.set_gateway(gw)
    try:
        c = TestClient(app)
        for headers in (bearer("w" * 40, **{"X-AJ-App": "calibre"}), bearer("w" * 40, **{"X-AJ-App": "treasury_bot"}),
                        bearer("w" * 40, **{"X-AJ-App": "not-an-app"}), bearer("w" * 40), {"X-AJ-App": "calibre"}, {}):
            assert c.get("/v1/status", headers=headers).status_code == 401
        assert gw.usage.failed_sign_ins(["2026-12-17"]) == {"calibre": 2, "treasury_bot": 1, "?": 2}
        assert c.get("/v1/status", headers=bearer(APP_KEY, **{"X-AJ-App": "calibre"})).status_code == 200  # the key decides
        o = c.get(READS[0], headers=bearer(ADMIN)).json()
        assert next(p for p in o["platforms"] if p["id"] == "calibre")["failed_sign_ins"] == 2
        assert o["keys"]["unmatched"] == {"count": 2, "last": NOW} and o["keys"]["skipped"][0]["failed_sign_ins"] == 1
    finally:
        gateway_http.set_gateway(None)


def test_the_client_sends_its_app_name():
    assert LLMClient("http://x", "k", app="calibre")._headers["X-AJ-App"] == "calibre"
    assert "X-AJ-App" not in LLMClient("http://x", "k")._headers


# -- platforms ----------------------------------------------------------------------------
def test_each_platform_adds_up(figures, demo):
    rows = {p["id"]: p for p in figures["platforms"]}
    assert set(rows) == set(APPS) and figures["platforms"][0]["id"] == "aj_assistant"   # busiest first
    for p in rows.values():
        assert sum(p["spend_days"]) == pytest.approx(p["spend_month"]) and len(p["spend_days"]) == 17
        assert p["spend_days"][-1] == pytest.approx(p["spend"])
        assert sum(m["calls"] for m in p["models"]) == pytest.approx(p["calls"], abs=2)
    assert sum(p["spend_month"] for p in rows.values()) == pytest.approx(figures["totals"]["spend_month"])
    c = rows["calibre"]
    assert c["p50_ms"] < c["p95_ms"] and c["quality"] == pytest.approx(.95, abs=.01) and c["trend"] > 0
    assert rows["quadrahelm"]["trouble"] == ["over_budget"] and rows["caliber_qa"]["trouble"] == ["errors"]
    s = rows["sandbox"]
    assert (s["calls"], s["last_call"], s["p95_ms"], s["quality"], s["cost_per_correct"], s["trend"]) == (0, None, None, None, None, None)


def test_quality_is_unknown_until_enough_is_graded():
    gw = fresh()
    add(gw, 100)
    from aj_llm_layer.gateway.usage import grade_increments
    for n in range(29):
        gw.usage.store.apply(grade_increments("calibre", "anthropic", S, "extraction", True, NOW))
    p = overview(gw, apps=["calibre"])["platforms"][0]
    assert p["graded"] == 29 and p["quality"] is None and p["cost_per_correct"] is None
    gw.usage.store.apply(grade_increments("calibre", "anthropic", S, "extraction", False, NOW))
    p = overview(gw, apps=["calibre"])["platforms"][0]
    assert p["quality"] == pytest.approx(29 / 30)
    assert p["cost_per_correct"] == pytest.approx(p["spend"] / 100 / (29 / 30))


def test_the_trend_waits_for_a_full_month_to_compare_with():
    gw = fresh(now=NOW - 20 * DAY)
    add(gw, 100)
    gw.wall = gw.usage._clock = gw.health._clock = lambda: NOW
    add(gw, 200)
    assert overview(gw, apps=["calibre"])["platforms"][0]["trend"] is None
    gw = fresh(now=NOW - 60 * DAY)
    add(gw, 1)
    gw.wall = gw.usage._clock = gw.health._clock = lambda: NOW
    add(gw, 100, ago=30)
    add(gw, 150)
    assert overview(gw, apps=["calibre"])["platforms"][0]["trend"] == pytest.approx(.5, abs=.02)


def test_a_platform_whose_key_was_removed_still_shows_its_spend():
    gw = fresh()
    add(gw, 10, app="old_app")
    p = {p["id"]: p for p in overview(gw, apps=["calibre"])["platforms"]}
    assert p["old_app"]["key"] == "removed" and p["old_app"]["spend_month"] > 0 and p["calibre"]["key"] == "active"


# -- the brain ----------------------------------------------------------------------------
def test_the_leaderboard_uses_the_routing_bar(figures):
    rows = {r["model"]: r for r in figures["families"]["extraction"]}
    assert figures["families"]["extraction"][0]["model"] == H
    assert rows[H]["state"] == rows[S]["state"] == "proven" and rows[T]["state"] == "poor" and rows[O]["state"] == "learning"
    assert rows["gpt-6.2-astra"]["accuracy_lower_bound"] is None and rows["gpt-6.2-astra"]["cost_per_correct_usd"] is None
    assert sum(r["picked_share"] for r in rows.values()) == pytest.approx(1)
    assert {"graded", "latency_p95_ms", "failure_rate"} <= set(rows[H])


def test_the_leaderboard_agrees_with_what_routing_does():
    from .test_usage import ask
    gw = fresh()
    prove(gw, "writing", S, 200, 190)
    prove(gw, "writing", L, 200, 100)
    gw.selector.settings = type(gw.selector.settings)(explore_rate=0)
    states = {r["model"]: r["state"] for r in overview(gw, apps=[])["families"]["writing"]}
    chosen = {c.model: c.selection for c in gw.selector.shortlist(ask())[0]}
    assert (states[S], chosen[S]) == ("proven", "proven") and (states[L], chosen[L]) == ("poor", "proven_poor")


@pytest.mark.parametrize("seed", range(12))
def test_what_the_brain_learns_is_noted_once(seed):
    """Two equally priced models are tried at random, so either can prove itself first. One may then overtake."""
    from .test_usage import ask
    gw = fresh(seed=seed)
    for _ in range(80):
        out = gw.complete(ask(), app="ledgers_lab")
        gw.feedback(out.call_id, True, app="ledgers_lab")
    events = overview(gw, apps=["ledgers_lab"])["learned"]["events"]
    proven = [e for e in events if e["kind"] == "proven"]
    assert proven and all(e["kind"] in ("proven", "best") and e["family"] == "writing" for e in events)
    assert len({(e["kind"], e["model"]) for e in events}) == len(events)
    assert sum(1 for e in proven if e.get("best")) == 1   # only the first to pass became best value by passing
    assert all(e["over"] in {x["model"] for x in proven} for e in events if e["kind"] == "best")


def test_forced_and_chosen_calls_are_split(figures):
    how = figures["how"]
    assert how["chosen"] + how["trying"] + how["forced"] == pytest.approx(figures["totals"]["calls"], abs=5)
    assert how["forced_by"][0]["app"] == "ledgers_lab" and how["forced_by"][0]["model"] == S
    gw = fresh({"AJ_LLM_SELECTION": "ordered"})
    add(gw, 10, selection="ordered")
    assert overview(gw, apps=["calibre"])["how"]["fixed_order"] == 10


def test_one_real_decision_is_explained():
    from .test_usage import ask
    gw = fresh()
    prove(gw, "writing", S, 200, 190)
    gw.selector.settings = type(gw.selector.settings)(explore_rate=0)
    gw.complete(ask(), app="ledgers_lab")
    d = overview(gw, apps=["ledgers_lab"])["decision"]
    why = {m["model"]: m["why"] for m in d["models"]}
    assert d["app"] == "ledgers_lab" and why[S] == "picked:proven" and why[L] == "untested"
    assert why[O] == "stronger_tier" and why[H] == "weaker_tier:fast"


# -- savings --------------------------------------------------------------------------------
def test_a_saving_comes_with_its_evidence_and_the_sums_are_right():
    gw = fresh()
    add(gw, 1000)
    prove(gw, "extraction", S, 200, 190)
    prove(gw, "extraction", H, 200, 188)
    o = overview(gw, apps=["calibre"])
    f = o["findings"][0]
    now, after = 1000 * gw.catalog.get(S).cost(3000, 400), 1000 * gw.catalog.get(H).cost(3000, 400)
    assert (f["app"], f["family"], f["model"], f["suggested"]) == ("calibre", "extraction", S, H)
    assert f["saving"] == pytest.approx(now - after) and f["rows"][0]["cost"] == pytest.approx(now)
    assert f["less"] == pytest.approx(1 - (after / .94) / (now / .95))
    assert all(r["graded"] >= 30 and r["accuracy_lower_bound"] >= .8 for r in f["rows"])
    # recording began today, so a full month is 31 of these days; but never scaled as if a day were shorter than a day
    assert o["month"]["to_full_month"] == 31 and o["plan"]["saving"] == pytest.approx(f["saving"] * 31)
    assert o["plan"]["month_after"] == pytest.approx(o["plan"]["month_now"] - o["plan"]["saving"])


@pytest.mark.parametrize("setup, reason", [
    (lambda gw: prove(gw, "extraction", H, 12, 12), "learning"),
    (lambda gw: prove(gw, "extraction", H, 200, 120), "below_bar"),
    (lambda gw: (prove(gw, "extraction", H, 4000, 3400), prove(gw, "extraction", S, 3800, 3790)), "lower_quality")])
def test_a_cheaper_model_is_not_suggested_without_proof(setup, reason):
    gw = fresh()
    gw.catalog = type(gw.catalog)(gw.catalog.version, tuple(m for m in gw.catalog.models if m.id != T))
    add(gw, 1000)
    prove(gw, "extraction", S, 200, 190)
    setup(gw)
    o = overview(gw, apps=["calibre"])
    assert o["findings"] == [] and o["not_suggested"][0]["reason"] == reason


def test_personal_data_never_gets_an_unapproved_suggestion():
    gw = fresh()
    add(gw, 1000, model=L, personal=True)
    prove(gw, "extraction", L, 200, 190)
    prove(gw, "extraction", H, 200, 190)
    o = overview(gw, apps=["calibre"])
    assert o["findings"] == [] and o["not_suggested"][0]["reason"] == "personal_data"


def test_a_company_the_app_must_name_itself_is_never_suggested():
    gw = fresh()
    add(gw, 1000)
    prove(gw, "extraction", S, 200, 190)
    prove(gw, "extraction", "grok-4.7", 200, 190)   # cheaper and just as good, but never the Layer's own idea
    o = overview(gw, apps=["calibre"])
    assert "grok-4.7" not in {f["suggested"] for f in o["findings"]} | {r.get("other") for r in o["not_suggested"]}


def test_too_few_calls_or_unproven_work_gives_no_finding():
    gw = fresh()
    add(gw, 20)
    prove(gw, "extraction", S, 200, 190)
    prove(gw, "extraction", H, 200, 190)
    assert overview(gw, apps=["calibre"])["findings"] == []
    gw = fresh()
    add(gw, 1000)
    prove(gw, "extraction", H, 200, 190)
    assert overview(gw, apps=["calibre"])["not_suggested"][0]["reason"] == "current_unproven"


def test_high_stakes_work_is_not_moved_on_the_usual_evidence():
    gw = fresh()
    add(gw, 1000, family="financial_analysis")
    prove(gw, "financial_analysis", S, 200, 195)
    prove(gw, "financial_analysis", H, 200, 195)
    o = overview(gw, apps=["calibre"])
    assert o["findings"] == [] and o["not_suggested"][0]["restricted"] is True
    assert "High-stakes work moves only to a model that people have marked right" in fill(o)["efficiency"]


def test_the_plan_merges_one_change_and_adds_controls(figures):
    steps = figures["plan"]["steps"]
    moves = [(s["app"], s["family"], s["suggested"]) for s in steps if s["kind"] == "move"]
    assert ("calibre", "extraction", H) in moves and len(moves) == len(set(moves))
    assert {"kind": "set_budget", "app": "ledgers_lab", "saving": None} in steps
    assert figures["plan"]["saving"] == pytest.approx(sum(s["saving"] or 0 for s in steps))


# -- budgets and alerts ------------------------------------------------------------------------
def test_alerts_name_the_day_a_budget_was_passed(figures):
    q = [a for a in figures["alerts"] if a["id"] == "quadrahelm"]
    assert [a["level"] for a in q] == [1.0, .8] and q[0]["date"] > q[1]["date"]
    days = next(p for p in figures["platforms"] if p["id"] == "quadrahelm")["spend_days"]
    day = int(q[0]["date"][-2:])
    assert sum(days[:day]) >= 180 > sum(days[:day - 1])


def test_a_budget_only_alerts():
    from .test_usage import ask
    gw = fresh({"AJ_LLM_APP_BUDGETS": '{"calibre": 0.000001}'})
    for _ in range(3):
        assert gw.complete(ask(), app="calibre").text
    o = overview(gw, apps=["calibre"])
    assert o["platforms"][0]["trouble"] == ["over_budget"] and o["attention"][0]["kind"] == "over_budget"


def test_provider_trouble_and_lost_history_need_a_look():
    from aj_llm_layer.gateway import ErrorKind
    gw = fresh({"AJ_LLM_SPEND_LIMITS": '{"openai": 1}'})
    gw.health.record_failure("anthropic", ErrorKind.QUOTA)
    gw.health.record_success("openai", 2.0)
    kinds = {i["kind"] for i in overview(gw, apps=[])["attention"]}
    assert kinds == {"provider_quota", "provider_limit", "storage_memory"}


def test_spend_covers_13_months(figures, client):
    assert len(figures["spend_by_month"]) == 13 and figures["spend_by_month"][-1]["month"] == "2026-12"
    r = client.get("/v1/admin/usage/daily?days=397&app=calibre", headers=bearer(ADMIN)).json()
    assert len({row["date"] for row in r["rows"]}) == 200 and {row["app"] for row in r["rows"]} == {"calibre"}
    this = sum(row["cost_usd"] for row in r["rows"] if row["date"].startswith("2026-12"))
    assert this == pytest.approx(next(p for p in figures["platforms"] if p["id"] == "calibre")["spend_month"], rel=1e-4)
    assert client.get("/v1/admin/usage/daily?days=398", headers=bearer(ADMIN)).status_code == 422


def test_the_calls_endpoint_lists_calls_without_their_words(monkeypatch):
    from .test_usage import SECRET, ask
    from aj_llm_layer.gateway import Message
    for k, v in demo_env().items():
        monkeypatch.setenv(k, v)
    gw = fresh()
    gateway_http.set_gateway(gw)
    try:
        gw.complete(ask(messages=(Message(role="user", content=SECRET),)), app="calibre")
        r = TestClient(app).get("/v1/admin/usage/calls?app=calibre", headers=bearer(ADMIN))
        assert SECRET not in r.text and r.json()["calls"][0]["tokens_in"] == 1000
    finally:
        gateway_http.set_gateway(None)


def test_a_call_says_what_it_was_for_and_where_it_came_from(monkeypatch):
    for k, v in demo_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "true")
    gateway_http.set_gateway(fresh())
    try:
        web = TestClient(app)
        body = {"purpose": "invoice_coding", "task_family": "writing", "data_class": "non_personal",
                "messages": [{"role": "user", "content": "hello"}]}
        headers = bearer(APP_KEY, **{"X-AJ-Source": "billing worker\tv2" + "x" * 200, "User-Agent": "robot/1",
                                     "X-Forwarded-For": "203.0.113.9, 10.0.0.1"})
        assert web.post("/v1/complete", json=body, headers=headers).status_code == 200
        assert web.post("/v1/complete", json={**body, "purpose": "general"},
                        headers=bearer(APP_KEY, **{"X-Forwarded-For": "<b>not an address"})).status_code == 200
        answer = web.get("/v1/admin/usage/calls", headers=bearer(ADMIN)).json()
        rows = {c["purpose"]: c for c in answer["calls"]}
        assert answer["days"] == 30
        assert rows["invoice_coding"]["source"].startswith("billing workerv2x") and len(rows["invoice_coding"]["source"]) == 120
        assert (rows["invoice_coding"]["client"], rows["invoice_coding"]["address"]) == ("robot/1", "203.0.113.9")
        assert rows[""]["source"] == rows[""]["address"] == ""
    finally:
        gateway_http.set_gateway(None)


@pytest.mark.parametrize("notes, shown", [('{"calibre": "The accounts app"}', "The accounts app"), ("not json", ""), ("[1]", ""), ("", "")])
def test_the_owners_note_about_a_key_is_shown(monkeypatch, notes, shown):
    monkeypatch.setenv("AJ_LLM_KEY_NOTES", notes)
    gw = fresh()
    add(gw, 1)
    assert overview(gw, apps=["calibre"], skipped=[])["platforms"][0]["note"] == shown


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_every_model_on_sale_shows_its_makers_mark():
    from aj_llm_layer.gateway.catalog import load_catalog
    ids = sorted({m.id for m in load_catalog(None).models})
    script = WEB.joinpath("view.js").read_text() + ";console.log(JSON.stringify(process.argv.slice(1).map((m) => [m, makerOf(m)])))"
    found = dict(json.loads(subprocess.run(["node", "-e", script, *ids], capture_output=True, text=True, check=True).stdout))
    direct = {m.id: m.provider for m in load_catalog(None).models if m.provider != "openrouter"}
    assert all(found.values()) and {m: found[m] for m in direct} == direct
    assert found["meta/muse-spark-1.3"] == "meta" and found["amazon/nova-2-lite-v1"] == "amazon_nova"


# -- the page fills in -----------------------------------------------------------------------------
def fill(data):
    node = shutil.which("node")
    if not node:
        pytest.skip("needs node to run the page's own script")
    out = subprocess.run([node, str(Path(__file__).with_name("view_check.js")), str(WEB)], input=json.dumps(data),
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout)
    assert result["bad"] == []
    return result["shown"]


def test_every_view_fills_in(figures):
    shown = fill(figures)
    assert "Quadrahelm is over budget" in shown["platforms"] and "3 things need a look" in shown["platforms"]
    assert "treasury_bot" in shown["keys"] and "The key is shorter than 32 characters" in shown["keys"] and "14" in shown["keys"]
    assert "Caliber’s extraction calls" in shown["efficiency"] and "isn’t proven worse" in shown["efficiency"]
    assert "doesn’t prove they are equal" in shown["efficiency"] and "same quality" not in shown["efficiency"]
    assert "Ledgers Lab names its own model" in shown["choose"] and "Picked: passes" in shown["choose"]
    assert "Best value" in shown["brain"] and "went over its $180 budget" in shown["budgets"]
    for name in ("AJ Assistant", "Caliber", "Caliber QA", "Ledgers Lab", "Quadrahelm"):
        assert name in shown["compare"]


def test_it_is_calm_when_nothing_is_wrong():
    gw = demo_gateway(calm=True)
    shown = fill(overview(gw, apps=list(APPS)))
    assert "All quiet" in shown["platforms"] and "nothing needs you" in shown["platforms"]
    assert "Needs a look" not in shown["platforms"] and "No alerts this month" in shown["budgets"]


def test_a_brand_new_gateway_fills_in_too():
    shown = fill(overview(fresh(), apps=["calibre"]))
    assert "History isn’t being kept" in shown["platforms"] and "never made a call" in shown["platform/calibre"]
    fill(overview(fresh(), apps=[]))


def test_odd_app_names_are_shown_as_text():
    gw = fresh()
    odd = 'x"><img src=x onerror=alert(1)>|y'
    add(gw, 40, app=odd, ok=False)
    fill(overview(gw, apps=[odd]))


def test_a_call_over_http_reaches_the_dashboard(monkeypatch):
    for k, v in demo_env().items():
        monkeypatch.setenv(k, v)
    gw = fresh()
    gateway_http.set_gateway(gw)
    try:
        c = TestClient(app)
        body = {"messages": [{"role": "user", "content": "hi"}], "data_class": "non_personal", "task_family": "writing"}
        reply = c.post("/v1/complete", json=body, headers=bearer(APP_KEY)).json()
        assert c.post("/v1/feedback", json={"call_id": reply["call_id"], "correct": True}, headers=bearer(APP_KEY)).status_code == 200
        o = c.get(READS[0], headers=bearer(ADMIN)).json()
        p = next(p for p in o["platforms"] if p["id"] == "aj_assistant")
        assert (p["calls"], p["graded"], p["last_call"]) == (1, 1, NOW) and p["spend"] == pytest.approx(reply["cost_usd"])
        assert p["models"][0]["model"] == reply["model"] and o["how"]["trying"] == 1
    finally:
        gateway_http.set_gateway(None)


def test_the_words_match_the_approved_screens(figures):
    """What was signed off on the boards, word for word, wherever the figures allow it."""
    shown = fill(figures)
    for view, words in {
        "platforms": ["One key entry was skipped", "treasury_bot: key too short.", "Mostly rate limits."],
        "models": [f"{figures['totals']['calls']:,} calls today", "most used first", "Not used today"],
        "choose": ["Trying an untested model", "How the brain keeps learning.", "Caliber, extraction, standard tier, 16:40",
                   "Picked: passes, and costs least per right answer", "Passes, but costs slightly more and is slower",
                   "Backup only: a stronger, dearer tier", "Not considered: Caliber asked for standard, not fast"],
        "brain": ["of calls try an untested model", "fell below the 80% bar and moved to last resort", "and became best value"],
        "efficiency": ["Move Caliber’s extraction to the fast tier", "clears the same 80% bar and answers in less than half the time",
                       "clears the same bar at half the price", "Stop Ledgers Lab forcing one model",
                       "Looked at, not suggested"],
        "compare": ["trend is against last month"],
        "keys": ["so this app can’t sign in. The other six keep working."],
        "budgets": ["Quadrahelm passed 80% of its budget."],
    }.items():
        for w in words:
            assert w in shown[view], (view, w)


def test_long_lists_are_kept_short_until_asked_for(figures):
    shown = fill(figures)
    assert len(figures["findings"]) > 2 and shown["efficiency"].count("less, this month so far") == 2
    assert shown["efficiency/all"].count("less, this month so far") == len(figures["findings"])
    assert "Show all" in shown["choose"] and "gpt-6.2-astra" not in shown["choose"]
    assert "gpt-6.2-astra" in shown["choose/all"] and "Show fewer" in shown["choose/all"]


def test_the_decision_says_who_chose_the_tier():
    from .test_usage import ask
    gw = fresh()
    gw.complete(ask(tier="standard"), app="calibre")
    assert overview(gw, apps=["calibre"])["decision"]["asked"] is True
    gw = fresh()
    gw.complete(ask(tier="auto"), app="calibre")
    assert overview(gw, apps=["calibre"])["decision"]["asked"] is False


def test_a_key_from_a_skipped_entry_names_its_app_without_the_header(monkeypatch):
    spaced = "made up key with spaces in it, no comma".replace(",", "") + "x" * 10
    for k, v in {**demo_env(), "AJ_LLM_GATEWAY_KEYS": KEYS + f",treasury_bot:too-short,spare_app:{spaced},{'q' * 40}"}.items():
        monkeypatch.setenv(k, v)
    gw = fresh()
    gateway_http.set_gateway(gw)
    try:
        c = TestClient(app)
        for key in ("too-short", spaced, "q" * 40, "w" * 40, ""):   # the last three can't be tied to an app
            assert c.get("/v1/status", headers=bearer(key)).status_code == 401
        assert gw.usage.failed_sign_ins(["2026-12-17"]) == {"treasury_bot": 1, "spare_app": 1, "?": 3}
    finally:
        gateway_http.set_gateway(None)


def test_the_centre_is_limited_by_the_windows_height():
    """Sized by width alone, the ring ran off the bottom of a big screen. Browser checks aren't in CI; this is."""
    css = WEB.joinpath("app.css").read_text()
    rule = re.search(r"\.stage \.orb\{([^}]*)\}", css)
    assert rule and "100vh" in rule[1] and "min(100%" in rule[1]


@pytest.mark.parametrize("host", ["ajllm.example.com", "gateway.example.net"])
def test_login_opens_the_dashboard_on_any_domain(client, monkeypatch, host):
    at = {"Host": host}
    login, dashboard = client.get("/login", headers=at), client.get("/dashboard", headers=at)
    assert login.status_code == 200 and login.content == dashboard.content
    assert login.headers["content-security-policy"] == dashboard.headers["content-security-policy"]
    front = client.get("/", headers=at, follow_redirects=False)
    assert front.status_code == 302 and front.headers["location"] == "/login"
    assert client.get(READS[0], headers=at).status_code == 401
    assert client.get(READS[0], headers={**at, **bearer(ADMIN)}).status_code == 200
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "false")
    assert client.get("/login").status_code == client.get("/").status_code == 404


# -- periods, company status and finding a call -------------------------------------------------------
def test_a_period_changes_the_figures_but_not_budgets_or_alerts():
    gw = demo_gateway()
    today, week, month = (overview(gw, apps=list(APPS), period=p) for p in ("today", "week", "month"))
    assert today["totals"]["calls"] < week["totals"]["calls"] < month["totals"]["calls"]
    assert month["totals"]["spend"] == pytest.approx(month["totals"]["spend_month"])
    for o in (today, week, month):
        for part in ("platforms", "models"):   # the made-up counts aren't whole numbers, so each row can round down
            assert sum(x["calls"] for x in o[part]) == pytest.approx(o["totals"]["calls"], abs=3)
        assert sum(p["spend"] for p in o["providers"]) == pytest.approx(o["totals"]["spend"])
        fill(o)
        for same in ("attention", "alerts", "findings", "plan", "spend_by_month"):
            assert o[same] == today[same]
    assert "calls in 7 days" in fill(week)["compare"] and "calls this month" in fill(month)["compare"]


def checked(gw, monkeypatch, **errors):
    checks = {name: {"at": gw.wall() - 1200, "model": "m", "error": e, "latency_ms": None if e else 800} for name, e in errors.items()}
    monkeypatch.setattr(gw.usage, "brain_facts", lambda: (checks, {}))
    return overview(gw, apps=list(APPS))


def test_a_company_that_fails_its_check_is_never_all_quiet(monkeypatch):
    gw = demo_gateway(calm=True)
    o = checked(gw, monkeypatch, openai="", anthropic="quota")
    assert {p["id"]: p["state"] for p in o["providers"] if p["key_configured"]} == {"openai": "working", "anthropic": "failing"}
    shown = fill(o)
    assert "All quiet" not in shown["platforms"] and "Anthropic is out of credit" in shown["platforms"] and "1 of 2 OK" in shown["platforms"]
    assert "No credit, or its own limit reached" in shown["companies"]
    o = checked(gw, monkeypatch, openai="auth", anthropic="timeout")
    assert [i["kind"] for i in o["attention"]] == ["provider_auth", "provider_down"]
    home = fill(o)["platforms"]
    assert "Two AI companies aren’t working" in home and "OpenAI: key refused." in home and "Anthropic: not answering." in home


def test_an_old_check_says_nothing_about_now(monkeypatch):
    gw = demo_gateway(calm=True)
    monkeypatch.setattr(gw.usage, "brain_facts", lambda: ({"openai": {"at": gw.wall() - 5 * 3600, "model": "m", "error": "quota", "latency_ms": None}}, {}))
    o = overview(gw, apps=list(APPS))
    assert next(p for p in o["providers"] if p["id"] == "openai")["state"] == "unchecked" and o["attention"] == []


def test_the_home_screen_shows_spend_by_model_until_something_is_proven(figures):
    assert "Best value by task" in fill(figures)["platforms"]
    gw = fresh()
    add(gw, 40)
    shown = fill(overview(gw, apps=["calibre"]))["platforms"]
    assert "Spend by model" in shown and "Best value by task" not in shown and "Not proven yet" not in shown


def test_calls_can_be_searched_and_filtered(client):
    def ask(**params):
        r = client.get("/v1/admin/usage/calls", params=params, headers=bearer(ADMIN))
        assert r.status_code == 200, r.text
        return r.json()
    everything = ask(period="month", limit=10000)
    rows = everything["calls"]
    assert everything["matched"] == len(rows) and everything["cost"] == pytest.approx(sum(r["cost_usd"] or 0 for r in rows))
    if rows:
        r = rows[0]
        assert all(x["model"] == r["model"] for x in ask(period="month", model=r["model"])["calls"])
        assert r["id"] in {x["id"] for x in ask(period="month", q=r["family"].replace("_", " ").upper(), limit=10000)["calls"]}
        assert ask(period="month", limit=1)["matched"] == len(rows)
    assert ask(period="month", q="no such thing")["matched"] == 0
    assert all(not x["ok"] for x in ask(period="month", result="failed")["calls"])
    assert all(x["cost_usd"] >= 1 for x in ask(period="month", min_cost=1)["calls"])
    for bad in ({"period": "year"}, {"limit": 10001}, {"result": "maybe"}, {"min_cost": -1}):
        assert client.get("/v1/admin/usage/calls", params=bad, headers=bearer(ADMIN)).status_code == 422


# -- the approved look ---------------------------------------------------------------------------------
def test_a_company_whose_models_we_do_not_list_is_named_and_not_counted(monkeypatch):
    """A Portkey key alone drew a tile with no name, and "4 of 8 OK" when nothing had been checked."""
    gw = demo_gateway(calm=True, extra={"PORTKEY_API_KEY": "made-up"})
    o = checked(gw, monkeypatch, openai="", anthropic="")
    assert next(p for p in o["providers"] if p["id"] == "portkey")["state"] == "no_models"
    shown = fill(o)
    assert "Portkey" in shown["platforms"] and "2 of 2 OK" in shown["platforms"] and "Not used" in shown["companies"]


def test_the_logo_opens_the_home_screen_from_every_page():
    page = WEB.joinpath("index.html").read_text()
    logo = re.search(r"<button[^>]*class=\"home1\"[^>]*>(.*?)</button>", page, re.S)
    assert 'data-click="goHome"' in logo[0] and logo[1].count('alt="Ledgers Lab"') == 2
    assert page.index(logo[0]) < page.index('class="dock"') and "goHome: go.platforms" in WEB.joinpath("view.js").read_text()


def test_the_ring_never_takes_its_colour_from_who_spends_most():
    """One platform with 95% of the spend turned the whole ring its own colour. The two largest slices are violet
    and blue whoever they belong to."""
    js = WEB.joinpath("orb.js").read_text()
    assert "dark: ['#8878FF', '#5B93FF'" in js and "(self.light ? RING.light : RING.dark)[j % 9]" in js


def test_a_deploy_never_leaves_old_scripts_with_a_new_page(client):
    page = client.get("/dashboard").text
    build = re.search(r'<meta name="build" content="([0-9a-f]{12})">', page)[1]
    linked = re.findall(r'(?:src|href)="(/dashboard/[a-z]+\.(?:css|js)[^"]*)"', page)
    assert len(linked) == 6 and all(link.endswith("?v=" + build) for link in linked)
    assert all(client.get(link).status_code == 200 for link in linked)
    assert client.get(READS[0], headers=bearer(ADMIN)).json()["build"] == build


def test_a_broken_request_is_logged_by_app_and_field_without_its_words(client, caplog):
    sent = {"task": "SECRET words", "made_up_SECRET": 1}
    r = client.post("/v1/complete", json=sent, headers=bearer(APP_KEY))
    line = next(x.getMessage() for x in caplog.records if "llm_request_invalid" in x.getMessage())
    assert r.status_code == 422 and "app=" + KEYS.split(":")[0] in line and "other" in line and "SECRET" not in line


def test_the_models_page_lists_every_model_and_says_which_company_is_failing(client, monkeypatch):
    gw = demo_gateway(calm=True)
    o = checked(gw, monkeypatch, openai="", anthropic="quota")
    monkeypatch.setattr(gateway_http.get_gateway().market, "refresh", lambda: None)
    o["shelf"] = client.get("/v1/admin/usage/market?limit=2000", headers=bearer(ADMIN)).json()
    page = fill(o)["models"]
    assert f"{len(o['shelf']['models']):,} models" in page and "Needs a key" in page and "No credit" in page
    assert "Yes, fast" in page and "No, by name" in page and "Reading each company" not in page


# -- the health bar ------------------------------------------------------------------------------------
LIGHTS = ("Gateway", "AI companies", "Platforms", "Budgets", "Keys", "History")


def light(data, name, view="platforms"):
    """What one light on the bar says, read from the page as it is filled in."""
    out = subprocess.run([shutil.which("node") or pytest.skip("needs node"), "-e", """
        const vm = require('vm'), fs = require('fs'), [web, name, stale] = process.argv.slice(1), f = () => {};
        vm.runInThisContext(fs.readFileSync(web + '/view.js', 'utf8') + ';globalThis.viewModel = viewModel');
        const ui = { view: 'platforms', app: '', family: '', light: false, stale: !!stale, filters: {}, shelfFor: {}, newsUi: {}, go: f, unread: f, isUnread: f };
        const h = viewModel(JSON.parse(fs.readFileSync(0, 'utf8')), ui).health, p = h.parts.find((x) => x.name === name);
        console.log(JSON.stringify([p.level, p.says, h.cls.split(' ')[1], h.text]));""", str(WEB), name, "1" if view == "stale" else ""],
        input=json.dumps(data), capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_health_bar_is_on_every_page(figures):
    for view, words in fill(figures).items():
        assert all(name in words for name in LIGHTS) and "24 hours" in words, view


def test_each_light_says_what_is_wrong(figures):
    assert light(figures, "Platforms")[:3] == ["warn", "1 platform with more errors", "warn"]
    assert light(figures, "Budgets")[:2] == ["warn", "1 platform over budget"]
    assert light(figures, "Keys")[:2] == ["warn", "1 entry skipped"]
    assert light(figures, "Gateway")[:2] == ["good", "Answering"]
    calm = overview(demo_gateway(calm=True), apps=list(APPS))
    assert light(calm, "Platforms") == ["good", "Getting answers", "good", "All quiet"]


def test_a_gateway_that_cannot_be_reached_turns_the_bar_red_and_hides_old_news(figures):
    assert light(figures, "Gateway", "stale") == ["bad", "Can’t be reached", "bad", "Can’t reach the gateway"]
    assert light(figures, "Platforms", "stale")[:2] == ["none", "Not known just now"]


def test_the_ai_companies_light(monkeypatch):
    gw = fresh()
    assert light(overview(gw, apps=["calibre"]), "AI companies")[:2] == ["none", "Not checked yet"]
    checked(gw, monkeypatch, openai="", anthropic="auth")
    assert light(overview(gw, apps=["calibre"]), "AI companies")[:2] == ["warn", "1 of 2 working"]
    checked(gw, monkeypatch, openai="timeout", anthropic="auth")
    assert light(overview(gw, apps=["calibre"]), "AI companies")[:3] == ["bad", "0 of 2 working", "bad"]


def test_a_platform_with_no_answers_turns_the_bar_red():
    gw = fresh()
    add(gw, 5, ok=False)
    assert light(overview(gw, apps=["calibre"]), "Platforms")[:3] == ["bad", "1 platform getting no answers", "bad"]


@pytest.mark.parametrize("ok, bad, state", [(0, 0, "none"), (1, 0, "good"), (100, 2, "good"), (100, 3, "good"), (50, 3, "warn"),
                                            (0, 1, "warn"), (3, 3, "bad"), (0, 4, "bad")])
def test_an_hour_is_judged_by_its_failures(ok, bad, state):
    gw = fresh()
    for n, good in ((ok, True), (bad, False)):
        if n:
            add(gw, n, ok=good)
    hours = overview(gw, apps=["calibre"])["hours"]
    assert len(hours) == 24 and hours[-1] == {"at": NOW - NOW % 3600, "answered": ok, "failed": bad, "state": state}
    assert {h["state"] for h in hours[:-1]} == {"none"}


def test_the_24_hours_reach_into_yesterday_and_leave_out_calls_the_app_stopped():
    gw = fresh()
    call = dict(app="calibre", family="writing", tier="fast", personal=False, selection="proven", first_pick=H, provider="anthropic",
                model=H, fallback=False, latency_ms=900)
    hour = NOW - NOW % 3600
    for at, ok, error in ((hour - 23 * 3600, True, ""), (hour - 23 * 3600 - 1, True, ""), (hour, False, "stopped")):
        gw.usage.store.apply(increments(Call(**call, ok=ok, error=error), at))
    hours = overview(gw, apps=["calibre"])["hours"]
    assert hours[0]["answered"] == 1 and sum(h["answered"] + h["failed"] for h in hours) == 1
