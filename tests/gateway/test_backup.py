"""The backup for private calls: OpenRouter, only when OpenAI and Anthropic have both failed."""
import json

import httpx
import pytest

from aj_llm_layer.gateway import CompletionRequest, ErrorKind, Gateway, GatewayError, Message, ProviderError, load_config
from aj_llm_layer.gateway.providers import RawCompletion
from aj_llm_layer.gateway.types import Usage

KEYS = {"OPENAI_API_KEY": "a", "ANTHROPIC_API_KEY": "b", "OPENROUTER_API_KEY": "c", "DEEPSEEK_API_KEY": "d"}


class Fake:
    def __init__(self, name, fail=None, text="ok"):
        self.name, self.fail, self.text, self.calls = name, fail, text, []

    def complete(self, request, model):
        self.calls.append(model)
        if self.fail:
            raise ProviderError(self.fail, self.name, "scripted")
        return RawCompletion(text=self.text, finish_reason="stop", usage=Usage(input_tokens=5, output_tokens=5))

    def stream(self, request, model):
        yield self.complete(request, model)


def build(env=None, **fails):
    config = load_config({**KEYS, **(env or {})})
    fakes = {p.name: Fake(p.name, fails.get(p.name)) for p in config.providers if p.api_key}
    return Gateway(config, providers=fakes, retry_delay=0, sleep=lambda s: None), fakes


def ask(**kw):
    return CompletionRequest(**{"messages": (Message(role="user", content="hello there"),), "tier": "standard",
                                "task_family": "conversation", "data_class": "non_personal", **kw})


OUT = {"openai": ErrorKind.QUOTA, "anthropic": ErrorKind.QUOTA}


def test_it_answers_when_both_first_choices_are_out_of_credit_and_again_while_they_rest():
    gw, fakes = build(**OUT)
    for _ in range(2):
        got = gw.complete(ask(), app="calibre")
        assert (got.provider, got.selection, got.fallback_used) == ("openrouter", "backup", True)
    assert len(fakes["openai"].calls) == len(fakes["anthropic"].calls) == 1 and not fakes["deepseek"].calls
    done = list(gw.stream(ask(), app="calibre"))[-1]
    assert done.type == "done" and done.result.selection == "backup"


@pytest.mark.parametrize("ok", ["openai", "anthropic"])
def test_it_is_not_asked_while_one_first_choice_answers(ok):
    gw, fakes = build(**{k: v for k, v in OUT.items() if k != ok})
    for _ in range(4):
        assert gw.complete(ask(), app="calibre").provider == ok
    assert not fakes["openrouter"].calls


@pytest.mark.parametrize("changed", [{"data_class": "personal"}, {"data_class": "code"}, {"model_pool": "open"},
                                     {"providers": ("openai",)}, {"providers": ("openai",), "model": "gpt-6.1-terra"}])
def test_it_never_widens_what_a_call_may_reach(changed):
    gw, fakes = build(**OUT)
    with pytest.raises(GatewayError):
        gw.complete(ask(**changed), app="calibre")
    assert not fakes["openrouter"].calls


def test_a_wrong_request_or_a_weak_answer_does_not_reach_it():
    gw, fakes = build(openai=ErrorKind.BAD_REQUEST, anthropic=ErrorKind.BAD_REQUEST)
    with pytest.raises(GatewayError):
        gw.complete(ask(), app="calibre")
    assert list(gw.stream(ask(), app="calibre"))[-1].type == "error"
    gw, more = build()
    more["openai"].text = more["anthropic"].text = "not json"
    assert gw.complete(ask(json_mode=True), app="calibre").text == "not json"
    assert not fakes["openrouter"].calls and not more["openrouter"].calls


def test_a_short_rate_limit_is_waited_out_rather_than_sent_to_the_backup():
    gw, fakes = build()
    tries = []

    def busy(request, model):
        tries.append(model)
        if len(tries) <= 2:
            exc = ProviderError(ErrorKind.RATE_LIMIT, "openai", "busy")
            exc.retry_after = 1
            raise exc
        return RawCompletion(text="ok", finish_reason="stop", usage=Usage())
    fakes["openai"].complete = busy
    gw.health.record_failure("anthropic", ErrorKind.QUOTA)        # already resting, so only OpenAI is left
    assert gw.complete(ask(), app="calibre").provider == "openai" and not fakes["openrouter"].calls


def test_the_owner_can_switch_it_off():
    gw, fakes = build({"AJ_LLM_BACKUP_PROVIDERS": "none"}, **OUT)
    with pytest.raises(GatewayError):
        gw.complete(ask(), app="calibre")
    assert not fakes["openrouter"].calls


def test_openrouter_is_told_to_use_hosts_that_keep_nothing():
    sent = []

    def net(r):
        if "openrouter" in r.url.host:
            sent.append(json.loads(r.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
        return httpx.Response(429, json={"error": {"code": "insufficient_quota"}}) if "openai" in r.url.host else \
            httpx.Response(402, json={"error": {"type": "billing_error", "message": "x"}})
    gw = Gateway(load_config(KEYS), http_client=httpx.Client(transport=httpx.MockTransport(net)), retry_delay=0)
    assert gw.complete(ask(), app="calibre").provider == "openrouter"
    assert [b["provider"] for b in sent] == [{"zdr": True, "data_collection": "deny"}]
