"""An app's weekly limit stops its calls before any company is asked."""
import pytest
from fastapi.testclient import TestClient

from aj_llm_layer.api import app as api
from aj_llm_layer.gateway import ErrorKind, GatewayError, load_config
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway.responses import ResponsesService
from aj_llm_layer.gateway.responses.service import ResponsesError

from .test_responses import build
from .test_router import Clock, make, req

WEEK = 7 * 86400
# The fake answers with 1,000 tokens in and 500 out: $0.02 at this price. The most one try can cost is 1,000 output
# tokens plus a little input: just over $0.02.
PRICES = '{"gpt-test": [10, 20], "claude-sonnet-5-5": [10, 20]}'


def limited(usd, **kw):
    return make({"AJ_LLM_APP_WEEKLY_LIMITS": '{"Quadrahelm": %s}' % usd, "AJ_LLM_PRICES": PRICES,
                 **kw.pop("env", {})}, **kw)


def ask(gw, app="quadrahelm", **kw):
    kw = {"data_class": "non_personal", "max_tokens": 1000, "providers": ("openai",), "model": "gpt-test", **kw}
    return gw.complete(req(**kw), app=app)


def refused(gw, **kw):
    with pytest.raises(GatewayError) as caught:
        ask(gw, **kw)
    assert caught.value.kind is ErrorKind.APP_LIMIT


def test_calls_stop_before_the_limit_is_passed_and_no_company_is_asked():
    gw, fakes = limited(0.1)
    done = 0
    while done < 20:
        try:
            ask(gw)
        except GatewayError as exc:
            assert exc.kind is ErrorKind.APP_LIMIT
            break
        done += 1
    assert done == 3 and len(fakes["openai"].calls) == 3      # a fourth could have cost $0.044, with $0.04 left
    left = gw.app_limits.status("quadrahelm")
    assert left["spent_usd"] == pytest.approx(0.06) and left["held_usd"] == 0


def test_only_the_app_with_a_limit_is_stopped():
    gw, _ = limited(0)
    refused(gw)
    assert ask(gw, app="calibre").text
    assert gw.app_limits.status("calibre")["weekly_limit_usd"] is None


def test_a_new_week_starts_from_zero():
    clock = Clock()
    gw, _ = limited(0.05, clock=clock)
    ask(gw)
    refused(gw)
    clock.now += WEEK
    assert ask(gw).text


def test_calls_that_run_at_once_count_against_each_other():
    gw, fakes = limited(0.05)
    seen = []
    answer = fakes["openai"].complete

    def slow(request, model):
        refused(gw)                         # a second call while this one still runs
        seen.append(gw.app_limits.status("quadrahelm")["held_usd"])
        return answer(request, model)
    fakes["openai"].complete = slow
    ask(gw)
    assert seen[0] > 0.04 and gw.app_limits.status("quadrahelm")["held_usd"] == 0


def test_a_try_that_timed_out_counts_at_its_full_price():
    gw, _ = limited(1, openai=[ErrorKind.TIMEOUT, ErrorKind.TIMEOUT])
    with pytest.raises(GatewayError):
        ask(gw)
    status = gw.app_limits.status("quadrahelm")
    assert status["spent_usd"] > 0.04 and status["held_usd"] == 0


def test_a_failure_that_costs_nothing_gives_the_hold_back():
    gw, _ = limited(1, openai=[ErrorKind.QUOTA])
    with pytest.raises(GatewayError):
        ask(gw)
    assert gw.app_limits.status("quadrahelm")["left_usd"] == 1


def test_a_model_without_a_price_is_not_used():
    gw, fakes = limited(100)
    with pytest.raises(GatewayError) as caught:
        ask(gw, model="gpt-unheard-of")
    assert fakes["openai"].calls == [] and "no_price" in str(caught.value)


def test_a_stream_over_the_limit_ends_with_an_error_event():
    gw, _ = limited(0)
    events = list(gw.stream(req(data_class="non_personal"), app="quadrahelm"))
    assert [(e.type, e.error) for e in events] == [("error", "app_limit")]


def test_the_responses_endpoint_is_stopped_too():
    gw, fakes = build({"AJ_LLM_APP_WEEKLY_LIMITS": '{"quadrahelm": 0}'})
    with pytest.raises(ResponsesError) as caught:
        ResponsesService(gw).respond({"input": "hi"}, app="quadrahelm", data_class="non_personal")
    assert caught.value.status == 429 and caught.value.code == "app_limit"
    assert not fakes["openai"].sent and not fakes["anthropic"].sent
    assert ResponsesService(gw).respond({"input": "hi"}, app="other", data_class="non_personal")["output_text"]


def test_responses_spend_counts():
    gw, _ = build({"AJ_LLM_APP_WEEKLY_LIMITS": '{"quadrahelm": 100}'})
    ResponsesService(gw).respond({"input": "hi"}, app="quadrahelm", data_class="non_personal")
    status = gw.app_limits.status("quadrahelm")
    assert status["spent_usd"] > 0 and status["held_usd"] == 0


def test_a_streamed_response_is_stopped_before_it_begins_and_a_closed_one_keeps_no_hold():
    body = {"input": "hi"}
    gw, fakes = build({"AJ_LLM_APP_WEEKLY_LIMITS": '{"quadrahelm": 0}'})
    with pytest.raises(ResponsesError) as caught:
        next(ResponsesService(gw).stream(body, app="quadrahelm", data_class="non_personal"))
    assert caught.value.code == "app_limit" and not fakes["openai"].sent and not fakes["anthropic"].sent
    gw, _ = build({"AJ_LLM_APP_WEEKLY_LIMITS": '{"quadrahelm": 100}'})
    stream = ResponsesService(gw).stream(body, app="quadrahelm", data_class="non_personal")
    next(stream)
    stream.close()                                     # the app hung up
    assert gw.app_limits.status("quadrahelm")["held_usd"] == 0


@pytest.mark.parametrize("raw, limits", [
    (None, {}), ('{"A": 5}', {"a": 5.0}), ("not json", {}), ("[1]", {}),
    ('{"a": "lots", "b": -1, "c": true, "d": 2}', {"a": 0.0, "b": 0.0, "c": 0.0, "d": 2.0})])
def test_an_amount_that_cannot_be_read_stops_that_app(raw, limits):
    assert load_config({"AJ_LLM_APP_WEEKLY_LIMITS": raw} if raw else {}).app_weekly_limits == limits


def test_over_http(monkeypatch):
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "true")
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", "quadrahelm:" + "q" * 40)
    gw, _ = limited(0)
    gateway_http.set_gateway(gw)
    try:
        client, headers = TestClient(api), {"Authorization": "Bearer " + "q" * 40}
        body = {"messages": [{"role": "user", "content": "hi"}], "data_class": "non_personal"}
        reply = client.post("/v1/complete", json=body, headers=headers)
        assert reply.status_code == 402 and reply.json()["error"] == "app_limit"
        assert client.get("/v1/limit", headers=headers).json()["weekly_limit_usd"] == 0
        assert client.get("/v1/limit").status_code == 401
    finally:
        gateway_http.set_gateway(None)
