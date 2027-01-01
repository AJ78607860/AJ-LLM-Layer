"""`model_pool: "open"`: only models whose weights are published, and never a closed one in their place."""
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aj_llm_layer.gateway import ErrorKind, Gateway, GatewayError, load_config
from aj_llm_layer.gateway import http as gateway_http

from .test_newcomers import GOOD, renew, row, shop
from .test_supermarket import build, refused, req


def open_ids(gw):
    return {m.id for m in gw.catalog.models if m.open}


@pytest.mark.parametrize("app", ["quadrahelm", "aj_assistant"])
@pytest.mark.parametrize("tier", ["fast", "standard", "smart"])
def test_only_open_models_are_offered_and_the_reply_says_so(app, tier):
    gw, fakes = build()
    request, understanding = gw.resolve(req(tier=tier, model_pool="open"), app)
    offered = {c.model for c in gw._candidates(request, app)[0]}
    assert offered and offered <= open_ids(gw) and understanding["model_pool"] == "open"
    result = gw.complete(req(tier=tier, model_pool="open"), app=app)
    assert result.model in open_ids(gw) and result.understanding["model_pool"] == "open"


def test_it_never_falls_back_to_a_closed_model():
    gw, fakes = build(fail=("openrouter", "deepseek"))
    with pytest.raises(GatewayError):
        gw.complete(req(model_pool="open"), app="quadrahelm")
    assert fakes["openrouter"].calls and not any(fakes[n].calls for n in ("openai", "anthropic", "qwen", "meta"))
    assert {m for f in fakes.values() for m in f.calls} <= open_ids(gw)


def test_streaming_keeps_to_it_too():
    gw, _ = build()
    request, _ = gw.resolve(req(model_pool="open"), "quadrahelm")
    seen = []
    gw._candidates = lambda r, app, *_: seen.append(r.wants_open) or ([], [], {})
    list(gw.stream(request, app="quadrahelm"))          # settling a settled request changes nothing
    assert seen == [True]


def test_with_no_open_model_the_call_fails_as_no_provider():
    gw = Gateway(load_config({"OPENAI_API_KEY": "sk-o", "ANTHROPIC_API_KEY": "sk-a"}), retry_delay=0,
                 http_client=httpx.Client(transport=httpx.MockTransport(lambda r: pytest.fail("called a company"))))
    with pytest.raises(GatewayError) as exc:
        gw.complete(req(model_pool="open"), app="quadrahelm")
    assert exc.value.kind is ErrorKind.NOT_CONFIGURED


def test_it_only_narrows_the_apps_rule_and_the_data_approvals():
    gw, fakes = build()
    refused(gw, "calibre", model_pool="open")
    assert refused(gw, "calibre", model_pool="open", providers=("deepseek",), model="deepseek-v4-pro") == ["skipped:not_private"]
    for data_class in ("personal", "code"):
        refused(gw, "quadrahelm", model_pool="open", data_class=data_class)
    assert not any(f.calls for f in fakes.values())
    assert gw.complete(req(model_pool="open", providers=("openrouter",)), app="calibre").model in open_ids(gw)
    assert fakes["openrouter"].pools == ["private"]      # so OpenRouter is still told to use hosts that keep nothing


def test_a_named_model_must_be_known_to_be_open():
    gw, _ = build()
    named = dict(model_pool="open", providers=("openrouter",))
    assert gw.complete(req(**named, model="stepfun/step-5"), app="quadrahelm").model == "stepfun/step-5"
    for model in ("meta/muse-spark-1.3", "nobody/heard-of-it"):
        assert refused(gw, "quadrahelm", **named, model=model) == ["skipped:not_open"]
    assert refused(gw, "quadrahelm", model_pool="open", providers=("openai",), model="gpt-6.2-sol") == ["skipped:not_open"]


def test_openrouters_own_list_says_what_is_open():
    rows = [row("maker/quick-1", .1, .5, 25, is_open_weight=True), row("maker/solid-1", 1, 5, 40, is_open_weight=False),
            row("maker/genius-1", 4, 20, 60, is_open_weight="yes"), GOOD[3], row("maker/no-score", 1, 5, None, is_open_weight=True)]
    gw, state = shop(rows)
    renew(gw, state)
    assert {m.id for m in gw.catalog.models if m.joined and m.open} == {"maker/quick-1"}
    assert gw.market.is_open("openrouter", "maker/no-score") and not gw.market.is_open("openrouter", "maker/genius-1")


def test_ordered_mode_keeps_to_it():
    gw, fakes = build({"AJ_LLM_SELECTION": "ordered"})
    assert gw.config.selection == "ordered"
    try:
        model = gw.complete(req(model_pool="open"), app="quadrahelm").model
    except GatewayError:
        model = None
    assert model is None or model in open_ids(gw)
    assert not fakes["openai"].calls and not fakes["anthropic"].calls


def test_the_web_entry_takes_open_and_still_reads_anything_else_as_private(monkeypatch):
    asked = []

    class Service:
        def respond(self, body, *, app, data_class, model_pool):
            asked.append(model_pool)
            return {}
    app = FastAPI()
    app.include_router(gateway_http.router)
    app.dependency_overrides[gateway_http.caller] = lambda: "quadrahelm"
    monkeypatch.setattr(gateway_http, "get_responses", lambda: Service())
    monkeypatch.setattr(gateway_http, "get_gateway", lambda: build()[0])
    client = TestClient(app)
    for value in ("open", "opensource"):
        assert client.post("/v1/responses", json={}, headers={"X-AJ-Model-Pool": value}).status_code == 200
    assert asked == ["open", "private"]
    send = {"messages": [{"role": "user", "content": "hello there"}], "data_class": "non_personal"}
    reply = client.post("/v1/complete", json={**send, "model_pool": "open"})
    assert reply.status_code == 200 and reply.json()["understanding"]["model_pool"] == "open"
    assert client.post("/v1/complete", json={**send, "model_pool": "opensource"}).status_code == 422
