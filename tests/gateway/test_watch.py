"""Whether the Layer can answer, one copy watching another, and the record of what was done with the owner's key."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from aj_llm_layer.api import app
from aj_llm_layer.gateway import ErrorKind
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway import watch
from aj_llm_layer.gateway.health import RedisStore

from .fakeredis_stub import FakeRedis
from .test_brain import setup

KEY, ADMIN = "k" * 40, "a" * 40


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "true")
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", f"calibre:{KEY}")
    monkeypatch.setenv("AJ_LLM_ADMIN_KEY", ADMIN)
    gw, _, brain, clock = setup(store=RedisStore(FakeRedis()))
    gateway_http.set_gateway(gw)
    yield TestClient(app), gw, brain, clock
    gateway_http.set_gateway(None)


def parts(client):
    r = client.get("/readyz")
    return r.status_code, r.json()["status"], {k for k, v in r.json()["parts"].items() if v != "ok"}


def test_ready_says_which_part_is_down_and_nothing_else(live, monkeypatch):
    client, gw, brain, clock = live
    assert parts(client) == (200, "ready", set())
    clock.now += gateway_http.BRAIN_LATE + 1
    assert parts(client) == (200, "degraded", {"brain"})
    brain.round()
    assert parts(client) == (200, "ready", set())
    gw.health.record_failure("openai", ErrorKind.QUOTA)
    assert parts(client)[0] == 200                          # Anthropic can still answer
    gw.health.record_failure("anthropic", ErrorKind.AUTH)
    assert parts(client) == (503, "not_ready", {"companies"})
    gw.health.reset("openai")
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", "calibre:short")
    assert parts(client) == (503, "not_ready", {"keys"})
    assert "openai" not in client.get("/readyz").text and "calibre" not in client.get("/readyz").text
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "false")
    assert client.get("/readyz").status_code == 404
    assert client.get("/healthz").status_code == 200


def test_an_outage_lasts_until_a_company_has_answered_again(live):
    client, gw, brain, clock = live
    for name in ("openai", "anthropic"):
        gw.health.record_failure(name, ErrorKind.QUOTA)
    clock.now += 700                        # the rest is over, but nobody has paid
    assert parts(client)[0] == 503
    gw.health.record_success("openai", 0.0)
    gw.health.record_success("anthropic", 0.0)
    assert parts(client)[1] == "ready"
    for name in ("openai", "anthropic"):    # down, on whichever model is tried
        for model in ("a", "b", "c"):
            gw.health.note(name, model, ErrorKind.UNAVAILABLE)
    assert parts(client)[0] == 503
    gw.health.note("anthropic", "c", None)
    assert parts(client)[0] == 200


def test_personal_calls_have_a_part_of_their_own(live):
    client, gw, *_ = live
    approved = {p.name for p in gw.config.providers if p.personal_data_approved}
    assert approved and approved != {"openai", "anthropic"}
    for name in approved:
        gw.health.record_failure(name, ErrorKind.QUOTA)
    assert parts(client) == (200, "degraded", {"personal"})


def test_history_kept_only_in_memory_is_not_ready_for_production(live):
    client, *_ = live
    gw, *_ = setup()
    gateway_http.set_gateway(gw)
    assert parts(client) == (200, "degraded", {"history"})


class Other:
    """Another copy of the Layer, and the owner's Slack."""
    def __init__(self):
        self.answer, self.sent, self.deliver = {"status": "ready", "parts": {}}, [], True

    def __call__(self, request):
        if request.url.host == "hooks.example":
            if self.deliver:
                self.sent.append(json.loads(request.content)["text"])
            return httpx.Response(200 if self.deliver else 500)
        assert str(request.url) == "https://prod.example/readyz" and "authorization" not in request.headers
        if self.answer is None:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json=self.answer) if isinstance(self.answer, dict) else httpx.Response(502, text=self.answer)


@pytest.fixture
def other():
    o = Other()
    return o, watch.Watch(["https://prod.example"], "https://hooks.example/secret",
                          httpx.Client(transport=httpx.MockTransport(o)))


def test_an_outage_is_told_once_and_so_is_its_end(other):
    o, w = other
    w.round()
    o.answer = None
    w.round()
    assert not o.sent                       # one bad answer is often the network
    for _ in range(3):
        w.round()
    assert len(o.sent) == 1 and "prod.example isn't answering" in o.sent[0] and "secret" not in o.sent[0]
    o.answer = {"status": "ready", "parts": {}}
    w.round()
    w.round()
    assert len(o.sent) == 2 and "working again" in o.sent[1]


@pytest.mark.parametrize("answer, words", [
    ({"status": "degraded", "parts": {"keys": "ok", "companies": "ok", "history": "down", "brain": "ok"}},
     "can answer calls, but the history store is away."),
    ({"status": "not_ready", "parts": {"keys": "ok", "companies": "down", "history": "ok", "brain": "ok"}},
     "can't answer calls: no AI company can take a call."),
    ("<html>Bad gateway", "HTTP 502"), ({"detail": "not found"}, "not as AJ-LLM should")])
def test_what_is_wrong_is_said_in_words(other, answer, words):
    o, w = other
    o.answer = answer
    w.round(), w.round()
    assert len(o.sent) == 1 and words in o.sent[0]


def test_an_alert_that_was_not_delivered_is_sent_later(other):
    o, w = other
    o.answer, o.deliver = None, False
    w.round(), w.round()
    o.deliver = True
    w.round()
    assert len(o.sent) == 1


def test_only_https_addresses_are_watched():
    env = {"AJ_LLM_WATCH_URLS": "https://a.example/x, http://b.example,https://u:p@c.example,nonsense,https://d.example:abc,https://a.example"}
    assert watch.addresses(env) == ["https://a.example"] and watch.addresses({}) == []


def test_every_use_of_the_owners_key_is_on_record(live):
    client, gw, _, clock = live
    admin, wrong = {"Authorization": f"Bearer {ADMIN}"}, {"Authorization": f"Bearer {KEY}"}
    for _ in range(5):                      # the page asks again every minute
        client.get("/v1/admin/usage/overview", headers=admin)
        client.get("/v1/admin/usage/overview", headers={**wrong, "CF-Connecting-IP": "203.0.113.9"})
    client.get("/v1/admin/usage/overview")
    for _ in range(2):
        assert client.post("/v1/admin/providers/openai/reset", headers=admin).status_code == 200
    rows = client.get("/v1/admin/usage/owner", headers=admin).json()["rows"]
    seen = sorted((r["action"], r["detail"]) for r in rows)
    assert seen == [("refused", "GET /v1/admin/usage/overview"), ("used", "GET /v1/admin/usage/overview"),
                    ("used", "GET /v1/admin/usage/owner"),
                    *[("used", "POST /v1/admin/providers/{provider}/reset openai")] * 2]
    assert next(r for r in rows if r["action"] == "refused")["address"] == "203.0.113.9"
    assert KEY not in json.dumps(rows) and ADMIN not in json.dumps(rows)
    clock.now += 3600
    client.get("/v1/admin/usage/overview", headers=admin)
    assert sum(r["detail"] == "GET /v1/admin/usage/overview" and r["action"] == "used" for r in gw.usage.owner_log(
        ["2026-12"])) == 2


def test_a_flood_of_wrong_keys_cannot_fill_the_store(live):
    client, gw, *_ = live
    for n in range(300):
        client.get("/v1/admin/usage/overview", headers={"Authorization": "Bearer x", "CF-Connecting-IP": f"10.0.{n // 250}.{n % 250}"})
    assert len(gw.usage.owner_log(["2026-12"])) == 200
