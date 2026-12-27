"""xAI (Grok) is used only when a request names it, and private source code has its own approval list."""
import json

import httpx
import pytest

from aj_llm_layer.gateway import CompletionRequest, ErrorKind, Gateway, GatewayError, Message, ProviderError, load_config
from aj_llm_layer.gateway.providers import OpenAIProvider, RawCompletion, XAIProvider
from aj_llm_layer.gateway.responses.items import Conversation
from aj_llm_layer.gateway.responses.translate import can_serve
from aj_llm_layer.gateway.types import Usage

KEYS = {"OPENAI_API_KEY": "sk-o", "ANTHROPIC_API_KEY": "sk-a", "XAI_API_KEY": "xai-k"}
CODE = {"AJ_LLM_CODE_PROVIDERS": "openai,anthropic,xai"}


class Fake:
    def __init__(self, name, fail=None):
        self.name, self.fail, self.calls = name, fail, []

    def complete(self, request, model):
        self.calls.append(model)
        if self.fail:
            raise ProviderError(self.fail, self.name, "scripted")
        return RawCompletion(text="ok", finish_reason="stop", usage=Usage(input_tokens=10, output_tokens=5))


def build(env=None, fail=()):
    fakes = {n: Fake(n, ErrorKind.QUOTA if n in fail else None) for n in ("openai", "anthropic", "xai")}
    return Gateway(load_config({**KEYS, **(env or {})}), providers=fakes, retry_delay=0), fakes


def req(**kw):
    kw.setdefault("messages", (Message(role="user", content="review this function"),))
    kw.setdefault("tier", "standard")
    return CompletionRequest(**kw)


def refused(gw, **kw):
    with pytest.raises(GatewayError) as exc:
        gw.complete(req(**kw))
    return [a.outcome for a in exc.value.attempts]


# ---- who may see what ------------------------------------------------------

@pytest.mark.parametrize("mode", ["routed", "ordered"])
@pytest.mark.parametrize("data_class", ["non_personal", "personal", "code"])
def test_a_request_that_does_not_name_xai_never_reaches_it(mode, data_class):
    everyone = "openai,anthropic,xai"
    gw, fakes = build({"AJ_LLM_SELECTION": mode, "AJ_LLM_PERSONAL_DATA_PROVIDERS": everyone, **CODE},
                      fail=("openai", "anthropic"))
    refused(gw, data_class=data_class)
    assert fakes["xai"].calls == [] and fakes["openai"].calls and fakes["anthropic"].calls


@pytest.mark.parametrize("mode", ["routed", "ordered"])
def test_code_reaches_every_company_approved_for_code_when_named(mode):
    gw, _ = build({"AJ_LLM_SELECTION": mode, **CODE})
    for name in ("openai", "anthropic", "xai"):
        assert gw.complete(req(data_class="code", providers=(name,))).provider == name


@pytest.mark.parametrize("extra", [{}, {"model": "grok-4.7"}])
def test_approval_for_code_is_not_approval_for_personal_data(extra):
    gw, fakes = build(CODE)
    assert refused(gw, data_class="personal", providers=("xai",), **extra) == ["skipped:personal_data_not_approved"]
    assert fakes["xai"].calls == []


def test_without_the_setting_code_goes_only_where_personal_data_may_go():
    gw, fakes = build()
    assert refused(gw, data_class="code", providers=("anthropic",))[0] == "skipped:code_not_approved"
    assert refused(gw, data_class="code", providers=("xai",)) == ["skipped:code_not_approved"]
    assert gw.complete(req(data_class="code")).provider == "openai"
    assert fakes["anthropic"].calls == fakes["xai"].calls == []


def test_the_data_class_still_defaults_to_personal():
    assert req().data_class == "personal"


def test_the_responses_endpoint_never_uses_xai():
    assert can_serve("xai", [], Conversation(items=[])) == "no_responses_support"


def test_status_shows_what_each_company_is_approved_for():
    status = load_config({**KEYS, **CODE}).status()
    assert [status[n]["code_approved"] for n in ("openai", "anthropic", "xai")] == [True] * 3
    assert [status[n]["personal_data_approved"] for n in ("openai", "anthropic", "xai")] == [True, False, False]
    assert "xai-k" not in json.dumps(status)


# ---- the adapter -----------------------------------------------------------

def xai(handler):
    return XAIProvider("xai-k", client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_the_wire_format_and_reasoning_counted_as_output():
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers["authorization"], body=json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "fine"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 32, "completion_tokens": 9, "total_tokens": 135,
                      "completion_tokens_details": {"reasoning_tokens": 94}}})
    out = xai(handler).complete(req(effort="xhigh", max_tokens=50), "grok-4.7")
    assert out.text == "fine" and (out.usage.input_tokens, out.usage.output_tokens) == (32, 103)
    assert seen["url"] == "https://api.x.ai/v1/chat/completions" and seen["auth"] == "Bearer xai-k"
    assert seen["body"]["model"] == "grok-4.7" and seen["body"]["reasoning_effort"] == "xhigh"


def test_streamed_reasoning_is_counted_too():
    chunks = [{"choices": [{"delta": {"content": "fi"}}]},
              {"choices": [{"delta": {"content": "ne"}, "finish_reason": "stop"}]},
              {"choices": [], "usage": {"prompt_tokens": 32, "completion_tokens": 9, "total_tokens": 135}}]
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    last = list(xai(lambda r: httpx.Response(200, text=body)).stream(req(), "grok-4.7"))[-1]
    assert last.text == "fine" and (last.usage.input_tokens, last.usage.output_tokens) == (32, 103)


def test_reasoning_already_inside_the_count_is_not_added_twice():
    assert XAIProvider.usage({"prompt_tokens": 10, "completion_tokens": 40, "total_tokens": 50}).output_tokens == 40
    assert XAIProvider.usage({"prompt_tokens": 10, "completion_tokens": 40}).output_tokens == 40


@pytest.mark.parametrize("status,payload,kind", [
    (403, {"code": "forbidden", "error": "Your team has used all available credits."}, ErrorKind.QUOTA),
    (429, {"error": {"message": "monthly spending limit reached"}}, ErrorKind.QUOTA),
    (429, {"error": "Too many requests"}, ErrorKind.RATE_LIMIT),
    (400, {"code": "invalid-argument", "error": "Incorrect API key provided"}, ErrorKind.AUTH),
    (403, {"error": "Forbidden"}, ErrorKind.AUTH),
    (404, {"error": "The model does not exist"}, ErrorKind.NOT_CONFIGURED),
    (400, {"error": "bad schema"}, ErrorKind.BAD_REQUEST),
    (503, {}, ErrorKind.UNAVAILABLE)])
def test_errors_are_classified_and_named_xai(status, payload, kind):
    with pytest.raises(ProviderError) as exc:
        xai(lambda r: httpx.Response(status, json=payload)).complete(req(), "grok-4.7")
    assert exc.value.kind is kind and exc.value.provider == "xai"


def test_openai_keeps_its_own_error_name_and_token_count():
    provider = OpenAIProvider("k", client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"nope": 1}))))
    with pytest.raises(ProviderError) as exc:
        provider.complete(req(), "m")
    assert exc.value.provider == "openai"
    assert OpenAIProvider.usage({"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 99}).output_tokens == 2


def test_the_long_prompt_price_starts_at_200k_tokens():
    model = build()[0].catalog.get("grok-4.7")
    assert model.cost(199_999, 0) == pytest.approx(199_999 * 2 / 1e6)
    assert model.cost(200_000, 1_000_000) == pytest.approx(0.8 + 12)


# ---- follow-ups from the independent review of pull request 36 ---------------

@pytest.mark.parametrize("error", ["Internal error", {"message": "Internal error"}])
def test_an_error_in_the_middle_of_a_stream_is_never_a_finished_answer(error):
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in (
        {"choices": [{"delta": {"content": "half an ans"}}]}, {"code": "internal", "error": error}))
    with pytest.raises(ProviderError) as exc:
        list(xai(lambda r: httpx.Response(200, text=body)).stream(req(), "grok-4.7"))
    assert exc.value.kind is ErrorKind.UNAVAILABLE


@pytest.mark.parametrize("content", [b"", b"{}", b'{"error": "Payment Required"}'])
def test_payment_required_is_always_out_of_credits(content):
    with pytest.raises(ProviderError) as exc:
        xai(lambda r: httpx.Response(402, content=content)).complete(req(), "grok-4.7")
    assert exc.value.kind is ErrorKind.QUOTA


@pytest.mark.parametrize("env", [{}, {"AJ_LLM_SELECTION": "ordered", "AJ_LLM_PROVIDER_ORDER": "xai,openai,anthropic"}])
def test_a_stream_that_does_not_name_xai_never_reaches_it(env):
    gw, fakes = build({**CODE, **env}, fail=("openai", "anthropic"))
    events = list(gw.stream(req(data_class="code")))
    assert events[-1].type == "error" and fakes["xai"].calls == []


@pytest.mark.parametrize("mode", ["routed", "ordered"])
def test_the_smoke_test_reaches_every_company(mode, monkeypatch, capsys):
    from aj_llm_layer.gateway import smoke
    gw, fakes = build({"AJ_LLM_SELECTION": mode})
    monkeypatch.setattr(smoke, "Gateway", lambda: gw)
    assert smoke.main([]) == 0, capsys.readouterr().out
    assert all(len(f.calls) == 1 for f in fakes.values())
