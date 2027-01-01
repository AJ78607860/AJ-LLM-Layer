"""Every company beyond the first three: who may be used by which app, the shared adapter, and the model list.
All data here is made up; nothing calls a real company."""
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aj_llm_layer.client import LLMClient
from aj_llm_layer.gateway import CompletionRequest, ErrorKind, Gateway, GatewayError, Message, ProviderError, load_config
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway.config import SPECS
from aj_llm_layer.gateway.market import price_list
from aj_llm_layer.gateway.providers import CompatibleProvider, Delta, RawCompletion
from aj_llm_layer.gateway.providers.compatible import Visible
from aj_llm_layer.gateway.types import Replay, ToolCall, ToolDef, ToolResult, Usage

KEYS = {"OPENAI_API_KEY": "sk-o", "ANTHROPIC_API_KEY": "sk-a", "OPENROUTER_API_KEY": "or-k", "DEEPSEEK_API_KEY": "ds-k",
        "DASHSCOPE_API_KEY": "qw-k", "META_API_KEY": "me-k", "AJ_LLM_OFF_PROVIDERS": "none"}
TOOL = ToolDef(name="lookup", parameters={"type": "object", "properties": {}})


class Fake:
    def __init__(self, name, fail=None, cost=None):
        self.name, self.fail, self.cost, self.calls, self.pools = name, fail, cost, [], []

    def complete(self, request, model):
        self.calls.append(model)
        self.pools.append(request.model_pool)
        if self.fail:
            raise ProviderError(self.fail, self.name, "scripted")
        return RawCompletion(text="ok", finish_reason="stop", usage=Usage(input_tokens=1000, output_tokens=1000),
                             cost_usd=self.cost)


def build(env=None, fail=(), **fakes):
    config = load_config({**KEYS, **(env or {})})
    all_fakes = {p.name: fakes.get(p.name) or Fake(p.name, ErrorKind.QUOTA if p.name in fail else None)
                 for p in config.providers}
    return Gateway(config, providers=all_fakes, retry_delay=0), all_fakes


def req(**kw):
    kw.setdefault("messages", (Message(role="user", content="hello there"),))
    kw.setdefault("tier", "standard")
    kw.setdefault("task_family", "conversation")
    kw.setdefault("data_class", "non_personal")
    return CompletionRequest(**kw)


def refused(gw, app, **kw):
    with pytest.raises(GatewayError) as exc:
        gw.complete(req(**kw), app=app)
    return [a.outcome for a in exc.value.attempts]


# ---- who may use what --------------------------------------------------------------

def test_a_company_loads_only_with_its_key_and_a_missing_one_says_why():
    config = load_config({**KEYS, "AZURE_API_KEY": "az"})
    assert {p.name for p in config.providers} == {"openai", "anthropic", "xai", "openrouter", "deepseek", "qwen", "meta"}
    assert config.missing["groq"] == "no_api_key" and config.missing["azure"] == "no_base_url"
    gw, _ = build()
    assert refused(gw, "quadrahelm", providers=("groq",), model="llama") == ["skipped:no_api_key"]


@pytest.mark.parametrize("app", ["calibre", "caliber", "an_app_nobody_listed"])
@pytest.mark.parametrize("asked", [None, "all", "private"])
def test_a_private_app_never_reaches_a_company_that_is_not_private(app, asked):
    gw, fakes = build(fail=("openai", "anthropic", "openrouter"))
    refused(gw, app, model_pool=asked)
    assert set(fakes["openrouter"].pools) == {"private"}               # the backup, on hosts that keep nothing
    for name in ("deepseek", "qwen", "meta"):
        assert fakes[name].calls == []
    assert refused(gw, app, model_pool=asked, providers=("deepseek",)) == ["skipped:not_private"] * 1
    assert refused(gw, app, model_pool=asked, providers=("deepseek",), model="deepseek-flash") == ["skipped:not_private"]


def test_a_private_app_can_name_a_private_company_and_the_owner_can_let_the_layer_pick_it():
    gw, fakes = build()
    assert gw.complete(req(providers=("qwen",), model="qwen4-max"), app="calibre").provider == "qwen"
    gw, fakes = build({"AJ_LLM_AUTO_PROVIDERS": "openai,anthropic,openrouter,deepseek"})
    assert gw.complete(req(), app="calibre").provider == "openrouter"  # the cheapest
    assert fakes["deepseek"].calls == []                               # listed, but not private


def test_an_app_on_all_models_reaches_every_company_and_a_call_can_narrow_it():
    gw, fakes = build()
    cheapest = min((m for m in gw.catalog.models if m.tier == "standard"), key=lambda m: m.cost(13, 1024))
    assert gw.complete(req(), app="aj_assistant").model == cheapest.id
    result = gw.complete(req(model_pool="private"), app="aj_assistant")
    assert result.provider in ("openai", "anthropic") and result.understanding["model_pool"] == "private"


def test_personal_data_and_code_keep_their_own_approvals_on_all_models():
    gw, fakes = build(fail=("openai",))
    for data_class in ("personal", "code"):
        refused(gw, "quadrahelm", data_class=data_class)
    assert fakes["openai"].calls and not any(f.calls for n, f in fakes.items() if n != "openai")


def test_the_owner_can_change_an_apps_rule_and_a_bad_setting_means_private():
    assert load_config({"AJ_LLM_APP_MODELS": '{"Calibre": "all"}'}).pool("calibre", None) == "all"
    assert load_config({}).pool("quadrahelm", None) == "all"
    for bad in ('{"quadrahelm": "evrything"}', "not json", "[]"):
        assert load_config({"AJ_LLM_APP_MODELS": bad}).pool("quadrahelm", "all") == "private"


def test_a_model_that_trains_on_prompts_is_never_private_even_once_its_company_is_confirmed():
    gw, _ = build({"AJ_LLM_PRIVATE_PROVIDERS": "meta"})
    ask = dict(providers=("meta",))
    assert gw.complete(req(**ask, model="muse-spark-1.3"), app="calibre").provider == "meta"
    assert refused(gw, "calibre", **ask, model="muse-spark-1.3-contributor") == ["skipped:not_private"]


def test_a_custom_company_is_not_private_and_needs_https():
    env = {"AJ_LLM_CUSTOM_PROVIDERS": '{"acme": "https://llm.acme.test/v1", "plain": "http://x", "openai": "https://evil"}',
           "AJ_LLM_ACME_API_KEY": "k"}
    config = load_config(env)
    acme = next(p for p in config.providers if p.name == "acme")
    assert acme.base_url == "https://llm.acme.test/v1" and not acme.private
    assert "plain" not in config.missing and next(p for p in config.providers if p.name == "openai").base_url is None


# ---- comparing models ----------------------------------------------------------------

def test_quadrahelm_gives_each_model_turns_until_it_can_be_judged():
    gw, _ = build()
    standard = {m.id for m in gw.catalog.models if m.tier == "standard"}
    picks = [gw.complete(req(), app="quadrahelm") for _ in range(len(standard) * 3)]
    assert {p.model for p in picks} == standard and {p.selection for p in picks} == {"compare"}
    assert all(sum(p.model == m for p in picks) == 3 for m in standard)


def test_turns_end_after_enough_calls_and_a_failing_model_cannot_hold_the_first_place():
    gw, fakes = build({"AJ_LLM_APP_MODELS": "{}"}, deepseek=Fake("deepseek", ErrorKind.BAD_REQUEST))
    gw.selector.settings = type(gw.selector.settings)(min_samples=2, explore_rate=0)
    n = sum(m.tier == "standard" for m in gw.catalog.models)
    seen = [gw.complete(req(), app="quadrahelm").selection for _ in range(n * 2 + 4)]
    assert len(fakes["deepseek"].calls) == 2 and "compare" not in seen[-4:]


# ---- cost and records ------------------------------------------------------------------

def test_cost_is_what_the_company_reports_or_its_own_price_and_never_another_sellers():
    gw, _ = build(openrouter=Fake("openrouter", cost=0.0123))
    call = lambda p, m: gw.complete(req(providers=(p,), model=m), app="quadrahelm")
    assert call("openrouter", "some/new-model").cost_usd == 0.0123
    assert call("deepseek", "deepseek-flash").cost_usd == pytest.approx(0.0015)
    assert call("qwen", "deepseek-flash").cost_usd is None
    assert call("deepseek", "no-such-model").cost_usd is None


def test_the_same_open_model_at_two_sellers_keeps_two_records():
    gw, _ = build()
    for provider in ("qwen", "deepseek"):
        gw.complete(req(providers=(provider,), model="open-7b"), app="quadrahelm")
    assert gw.ledger.turns("conversation", "qwen/open-7b") == gw.ledger.turns("conversation", "deepseek/open-7b") == 1
    assert {c["model"] for c in gw.usage.calls()} == {"qwen/open-7b", "deepseek/open-7b"}


# ---- the shared adapter ----------------------------------------------------------------

def adapter(name, handler, **spec):
    return CompatibleProvider(name, {**SPECS.get(name, {}), **spec}, "key-1", base_url="https://host.test/v1",
                              client=httpx.Client(transport=httpx.MockTransport(handler)))


def body(name, model="m", **kw):
    return adapter(name, lambda r: None).body(req(**kw), model)


def answer(message, finish="stop", **usage):
    return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": finish}], "usage": usage})


def sse(*chunks, done=True):
    text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + ("data: [DONE]\n\n" if done else "")
    return lambda r: httpx.Response(200, text=text)


def delta(finish=None, **d):
    return {"choices": [{"delta": d, "finish_reason": finish}]}


def test_openrouter_is_told_to_use_only_hosts_that_keep_nothing_unless_the_call_is_open():
    private = {"zdr": True, "data_collection": "deny"}
    assert body("openrouter")["provider"] == private
    assert body("openrouter", model_pool="private")["provider"] == private
    assert body("openrouter", model_pool="all", data_class="code")["provider"] == private
    assert "provider" not in body("openrouter", model_pool="all")
    assert "provider" not in body("deepseek")


@pytest.mark.parametrize("app,sent", [("calibre", True), ("quadrahelm", False)])
def test_the_apps_rule_reaches_openrouter(app, sent):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return answer({"content": "hi"})
    gw = Gateway(load_config(KEYS), http_client=httpx.Client(transport=httpx.MockTransport(handler)), retry_delay=0)
    gw.complete(req(providers=("openrouter",), model="x/y", model_pool="all"), app=app)
    assert ("provider" in seen[0]) is sent


def test_differences_between_companies():
    ask = dict(max_tokens=9, temperature=0.5, effort="medium", json_mode=True)
    deepseek, kimi, sonar = (body(n, **ask) for n in ("deepseek", "moonshot", "perplexity"))
    assert deepseek["max_tokens"] == 9 and deepseek["reasoning_effort"] == "high" and deepseek["temperature"] == 0.5
    assert kimi["max_completion_tokens"] == 9 and "temperature" not in kimi
    assert "reasoning_effort" not in sonar and "response_format" not in sonar
    assert all("valid JSON" in b["messages"][0]["content"] for b in (deepseek, kimi, sonar))
    assert adapter("portkey", lambda r: None)._headers("key-1") == {"x-portkey-api-key": "key-1"}


def test_every_company_is_described_completely():
    for name, spec in SPECS.items():
        assert spec["privacy"] in ("private", "routed", "setting", "unclear", "weak"), name
        assert spec["base_url"] is None and spec["base_url_example"] or spec["base_url"].startswith("https://"), name
        assert spec["keys"] and spec["privacy_note"], name
        if spec["privacy"] in ("private", "routed", "setting"):
            assert spec["privacy_source"].startswith("https://") and spec["privacy_checked"], name
        body(name, effort="max", temperature=1, tools=(TOOL,))


@pytest.mark.parametrize("name,status,payload,kind", [
    ("deepseek", 402, {"error": {"message": "Insufficient Balance"}}, ErrorKind.QUOTA),
    ("zai", 429, {"error": {"code": "1113", "message": "x"}}, ErrorKind.QUOTA),
    ("qwen", 400, {"error": {"code": "Arrearage", "message": "x"}}, ErrorKind.QUOTA),
    ("moonshot", 429, {"error": {"type": "exceeded_current_quota_error"}}, ErrorKind.QUOTA),
    ("gemini", 429, [{"error": {"code": 429, "message": "You exceeded your current quota, check billing"}}],
     ErrorKind.RATE_LIMIT),
    ("gemini", 400, [{"error": {"message": "API key not valid"}}], ErrorKind.AUTH),
    ("qwen", 403, {"error": {"code": "AllocationQuota.FreeTierOnly", "message": "x"}}, ErrorKind.QUOTA),
    ("qwen", 403, {"error": {"code": "AccessDenied.Unpurchased", "message": "Access to model denied."}}, ErrorKind.AUTH),
    ("qwen", 403, {"error": {"code": "Model.AccessDenied", "message": "Model access denied."}}, ErrorKind.NOT_CONFIGURED),
    ("qwen", 400, {"error": {"message": "max_tokens is too large for your credit card question"}}, ErrorKind.BAD_REQUEST),
    ("openrouter", 402, {"error": {"code": 402, "message": "card", "metadata": {
        "limit_source": "openrouter_in_flight_budget", "reason": "in_flight_budget_exhausted"}}}, ErrorKind.RATE_LIMIT),
    ("openrouter", 402, {"error": {"code": 402, "message": "card", "metadata": {
        "limit_source": "openrouter_credits", "reason": "weight_exceeds_budget"}}}, ErrorKind.TOO_COSTLY),
    ("openrouter", 402, {"error": {"code": 402, "message": "This request requires more credits, or fewer max_tokens"}},
     ErrorKind.TOO_COSTLY),
    ("openrouter", 402, {"error": {"code": 402, "metadata": {"limit_source": "openrouter_credits"}}}, ErrorKind.QUOTA),
    ("openrouter", 402, {"error": {"code": 402, "metadata": {"limit_source": "openrouter_key_limit"}}}, ErrorKind.QUOTA),
    ("openrouter", 400, {"error": {"message": "foo/bar is not a valid model ID"}}, ErrorKind.NOT_CONFIGURED),
    ("openrouter", 404, {"error": {"message": "No endpoints found matching your data policy"}}, ErrorKind.NOT_CONFIGURED),
    ("openrouter", 403, {"error": {"message": "Input was flagged by moderation"}}, ErrorKind.REFUSED),
    ("openrouter", 403, {"error": {"message": "not in your region"}}, ErrorKind.NOT_CONFIGURED),
    ("openrouter", 200, {"error": {"code": 429, "message": "slow down"}}, ErrorKind.RATE_LIMIT),
    ("groq", 403, {"error": {"message": "Forbidden"}}, ErrorKind.AUTH),
    ("groq", 503, {}, ErrorKind.UNAVAILABLE)])
def test_errors_are_classified_and_the_companys_words_are_never_passed_on(name, status, payload, kind):
    for run in (lambda p: p.complete(req(), "m"), lambda p: list(p.stream(req(), "m"))):
        if status == 200 and run is not None:
            handler = lambda r: httpx.Response(200, text=f"data: {json.dumps(payload)}\n\n") \
                if json.loads(r.content).get("stream") else httpx.Response(200, json=payload)
        else:
            handler = lambda r: httpx.Response(status, json=payload)
        with pytest.raises(ProviderError) as exc:
            run(adapter(name, handler))
        assert exc.value.kind is kind and exc.value.provider == name
        assert "flagged" not in str(exc.value) and "card" not in str(exc.value)


def test_the_log_says_why_a_company_refused_in_its_own_labels_only(caplog):
    error = {"code": 402, "message": "Add credit at https://pay.test for sk-secret", "type": "sk-secret or a sentence",
             "metadata": {"limit_source": "openrouter_credits", "reason": "weight_exceeds_budget"}}
    with pytest.raises(ProviderError):
        adapter("openrouter", lambda r: httpx.Response(402, json={"error": error})).complete(req(), "m")
    line = next(m for m in caplog.messages if m.startswith("provider_refused"))
    assert "code=402 type=other source=openrouter_credits reason=weight_exceeds_budget" in line
    assert "secret" not in caplog.text and "pay.test" not in caplog.text


@pytest.mark.parametrize("code,logged", [
    ("AccessDenied.Unpurchased", "AccessDenied.Unpurchased"), ("AllocationQuota.FreeTierOnly", "AllocationQuota.FreeTierOnly"),
    ("sk-a1b2c3", "other"), ("sk_live.4eC39Hq", "other"), ("Access denied.", "other"), ("a.b.c.d", "other"), ("x" * 41, "other")])
def test_a_dotted_code_is_logged_and_anything_like_a_key_or_a_sentence_is_not(caplog, code, logged):
    with pytest.raises(ProviderError):
        adapter("qwen", lambda r: httpx.Response(403, json={"error": {"code": code, "message": "x"}})).complete(req(), "m")
    assert f" code={logged} " in next(m for m in caplog.messages if m.startswith("provider_refused"))


def test_reasoning_left_in_the_text_is_hidden_and_counted():
    out = adapter("groq", lambda r: answer({"content": "<think>hmm</think>\n\nFour."}, prompt_tokens=10,
                                           completion_tokens=5, total_tokens=40)).complete(req(), "m")
    assert out.text == "Four." and out.usage.output_tokens == 30


@pytest.mark.parametrize("size", [1, 3, 7, 100])
@pytest.mark.parametrize("text,shown", [("<think>a < b</think>\n\nYes", "Yes"), ("<b>bold</b>", "<b>bold</b>"),
                                        ("Use <think> tags", "Use <think> tags"), ("<think>cut off", ""), ("<th", "<th"),
                                        ("  hi", "  hi")])
def test_hiding_reasoning_does_not_depend_on_how_the_text_is_cut(text, shown, size):
    v = Visible()
    assert "".join(v.feed(text[i:i + size]) for i in range(0, len(text), size)) + v.end() == shown


def test_a_stream_with_reasoning_tools_and_usage():
    out = list(adapter("moonshot", sse(
        delta(role="assistant", content=""), delta(reasoning_content="let me "), delta(reasoning_content="see"),
        delta(content="Look"), delta(content="ing"),
        delta(tool_calls=[{"index": 0, "id": "c1", "function": {"name": "lookup", "arguments": '{"a"'}}]),
        delta(tool_calls=[{"index": 0, "function": {"arguments": ":1}"}}]),
        {"choices": [{"delta": {}, "finish_reason": "tool_calls", "usage": {"prompt_tokens": 7, "completion_tokens": 3}}]},
    )).stream(req(tools=(TOOL,)), "kimi"))
    assert [d.kind for d in out if isinstance(d, Delta)] == ["thinking", "text", "text"]
    done = out[-1]
    assert done.text == "Looking" and done.finish_reason == "tool_calls" and done.usage.input_tokens == 7
    assert done.tool_calls == (ToolCall(id="c1", name="lookup", arguments={"a": 1}),) and out[-2] == done.tool_calls[0]
    assert done.replay.content[0]["reasoning_content"] == "let me see"


def test_a_stream_that_just_stops_is_a_failure():
    with pytest.raises(ProviderError) as exc:
        list(adapter("groq", sse(delta(content="half an ans"), done=False)).stream(req(), "m"))
    assert exc.value.kind is ErrorKind.UNAVAILABLE


def test_a_tool_turn_goes_back_whole_to_the_same_model_and_rebuilt_to_another():
    raw = {"content": None, "reasoning_content": "why", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"},
         "extra_content": {"google": {"thought_signature": "sig"}}}]}
    first = adapter("deepseek", lambda r: answer(raw, "tool_calls")).complete(req(tools=(TOOL,)), "m")
    turn = dict(tools=(TOOL,), messages=(
        Message(role="user", content="q"),
        Message(role="assistant", tool_calls=first.tool_calls, replay=first.replay),
        Message(role="user", tool_results=(ToolResult(call_id="c1", content="42"),))))
    same = body("deepseek", **turn)["messages"]
    assert same[1] == {"role": "assistant", **raw} and same[2] == {"role": "tool", "tool_call_id": "c1", "content": "42"}
    assert body("deepseek", model="other", **turn)["messages"][1]["reasoning_content"] == " "
    google = body("gemini", **turn)["messages"][1]
    assert "reasoning_content" not in google
    assert google["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "skip_thought_signature_validator"


def test_a_tool_call_cut_off_at_the_limit_is_dropped_and_not_replayed():
    out = adapter("groq", lambda r: answer({"tool_calls": [
        {"id": "c", "function": {"name": "lookup", "arguments": '{"a'}}]}, "length")).complete(req(tools=(TOOL,)), "m")
    assert out.tool_calls == () and out.replay is None and out.finish_reason == "max_tokens"


def test_openrouter_cost_includes_what_the_owners_own_key_is_billed():
    ask = lambda **u: adapter("openrouter", lambda r: answer({"content": "x"}, **u)).complete(req(), "m").cost_usd
    assert ask(cost=0.002) == 0.002 and ask() is None
    assert ask(cost=0.001, is_byok=True, cost_details={"upstream_inference_cost": 0.02}) == pytest.approx(0.021)
    assert adapter("groq", lambda r: answer({"content": "x"}, cost=9)).complete(req(), "m").cost_usd is None


# ---- the list ------------------------------------------------------------------------------

LIVE = {"data": [{"id": "new/model-1", "context_length": 5000, "pricing": {"prompt": "0.000001", "completion": "0.000004"}},
                 {"id": "openrouter/auto", "pricing": {"prompt": "-1", "completion": "-1"}},
                 {"id": "keeps/prompts-1"}, {"id": "new/model-1:batch"}, {"id": "some/text-embedding"},
                 {"id": "some/painter", "architecture": {"output_modalities": ["image"]}}]}


@pytest.fixture
def shop(monkeypatch):
    asked = []

    def handler(request):
        asked.append(str(request.url))
        if request.url.path.endswith("/endpoints/zdr"):
            return httpx.Response(200, json={"data": [{"model_id": "new/model-1"}]})
        if request.url.host == "openrouter.ai":
            return httpx.Response(200, json=LIVE)
        return httpx.Response(500)
    gw = Gateway(load_config(KEYS), http_client=httpx.Client(transport=httpx.MockTransport(handler)), retry_delay=0)
    gw.asked = asked
    names = {"calibre": "c" * 40, "quadrahelm": "q" * 40}
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "true")
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", ",".join(f"{a}:{k}" for a, k in names.items()))
    gateway_http.set_gateway(gw)
    app = FastAPI()
    app.include_router(gateway_http.router)
    http = TestClient(app)
    yield gw, {a: LLMClient("", k, client=http) for a, k in names.items()}, http
    gateway_http.set_gateway(None)


def test_a_private_app_sees_only_private_models_whatever_it_asks_for(shop):
    _, apps, http = shop
    for pool in (None, "all", "private"):
        got = apps["calibre"].supermarket(pool=pool, limit=1000)
        assert got["pool"] == "private" and got["models"] and all(m["private"] for m in got["models"])
        assert not {"deepseek", "meta", "moonshot"} & set(got["providers"])
    everything = apps["quadrahelm"].supermarket(limit=1)
    assert everything["pool"] == "all" and everything["total"] > got["total"] and len(everything["models"]) == 1
    assert set(everything["providers"]) == set(SPECS)
    assert http.get("/v1/supermarket").status_code == 401


def test_live_lists_are_used_priced_and_not_read_again_at_once(shop):
    gw, apps, _ = shop
    find = lambda: apps["quadrahelm"].supermarket(provider="openrouter", ready=True)["models"]
    rows = {m["model"]: m for m in find()}
    assert rows["new/model-1"]["input_per_m"] == 1 and rows["new/model-1"]["output_per_m"] == 4
    assert rows["openrouter/auto"]["input_per_m"] is None and not {"some/text-embedding", "some/painter", "new/model-1:batch"} & set(rows)
    assert rows["new/model-1"]["private"] and not rows["keeps/prompts-1"]["private"]
    private = {m["model"] for m in apps["calibre"].supermarket(provider="openrouter")["models"]}
    assert "new/model-1" in private and "keeps/prompts-1" not in private
    n = len(gw.asked)
    find()
    assert len(gw.asked) == n
    assert gw.market.cost("openrouter", "new/model-1", 1_000_000, 0) == 1
    assert gw.market.size("deepseek") > 0          # its list failed, so the price list stands in


def test_filters(shop):
    _, apps, _ = shop
    look = apps["quadrahelm"].supermarket
    assert all("glm" in m["model"].lower() for m in look(search="glm")["models"])
    cheap = look(max_input_price=0.2, sort="price", ready=True)["models"]
    assert cheap == sorted(cheap, key=lambda m: m["input_per_m"]) and all(m["ready"] for m in cheap)
    groq = look(provider="groq")["providers"]["groq"]
    assert groq["state"] == "no_api_key" and groq["key_setting"] == "GROQ_API_KEY" and groq["privacy"]["source"]
    assert "key-1" not in json.dumps(look()) and "ds-k" not in json.dumps(look())


def test_the_price_list_is_sound_and_long_prompts_cost_their_own_price():
    rows = price_list()
    assert set(rows) == set(SPECS) and sum(map(len, rows.values())) > 1500
    for models in rows.values():
        for r in models.values():
            assert (r.input is None or 0 <= r.input < 1000) and list(r.steps) == sorted(r.steps)
    qwen = rows["qwen"]["qwen3.7-plus"]
    assert qwen.cost(1_000, 0) == pytest.approx(0.0004) and qwen.cost(300_000, 0) == pytest.approx(0.36)


def test_the_responses_endpoint_takes_the_users_choice(shop):
    gw, _, http = shop
    seen = []
    gw._candidates = lambda request, app, *_: seen.append(request.model_pool) or ([], [], {})
    for header, pool in ((None, "all"), ("private", "private"), ("all", "all"), ("nonsense", "private")):
        http.post("/v1/responses", json={"input": "hi"}, headers={
            "Authorization": "Bearer " + "q" * 40, **({"X-AJ-Model-Pool": header} if header else {})})
        assert seen.pop() == pool


def test_the_owner_sees_every_model_openrouter_first(shop, monkeypatch):
    gw, _, http = shop
    monkeypatch.setenv("AJ_LLM_ADMIN_KEY", "a" * 40)
    from aj_llm_layer.gateway import dashboard
    http.app.include_router(dashboard.router)
    look = lambda **q: http.get("/v1/admin/usage/market", params=q, headers={"Authorization": "Bearer " + "a" * 40}).json()
    assert http.get("/v1/admin/usage/market").status_code == 401
    everything = look(limit=2000)
    rows, sellers = everything["models"], everything["sellers"]
    assert rows[0]["provider"] == "openrouter" and sellers["openrouter"]["live"] and not sellers["deepseek"]["live"]
    assert sum(s["models"] for s in sellers.values()) == everything["total"]
    ready = [r["ready"] for r in rows]
    assert ready == sorted(ready, reverse=True)
    sold = [r for r in rows if r["provider"] == "openrouter"]
    assert "new/model-1" in {r["model"] for r in sold} and len(sold) == sellers["openrouter"]["models"]
    assert all(not r["ready"] for r in look(status="no_key")["models"])
    picked = look(status="picked", limit=2000)
    assert picked["total"] == everything["picked"] == len(picked["models"]) and all(r["tier"] and r["ready"] for r in picked["models"])
    assert all(r["private"] for r in look(private=True)["models"])
    assert "key-1" not in json.dumps(everything) and "ds-k" not in json.dumps(everything)
