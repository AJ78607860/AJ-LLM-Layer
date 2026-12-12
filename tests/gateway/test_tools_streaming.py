"""Native tool calling, thinking effort and streaming: contracts, provider wire formats and the gateway."""
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aj_llm_layer.client import LLMClient
from aj_llm_layer.gateway import (CompletionRequest, ErrorKind, Gateway, Message, ProviderError, Replay, ToolCall,
                                  ToolDef, ToolResult, load_config)
from aj_llm_layer.gateway import http as gw_http
from aj_llm_layer.gateway.providers import AnthropicProvider, Delta, OpenAIProvider, RawCompletion
from aj_llm_layer.gateway.types import Usage

CASH = ToolDef(name="cash", description="Cash by bank account",
               parameters={"type": "object", "properties": {"company": {"type": "string"}}, "required": ["company"]})


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def loop_messages():
    """A user question, the model's tool call (with its replayed thinking), and the tool result."""
    replay = Replay(provider="anthropic", model="claude-opus-5-5", content=(
        {"type": "thinking", "thinking": "", "signature": "sig-1"},
        {"type": "tool_use", "id": "tu_1", "name": "cash", "input": {"company": "HASH"}}))
    return (Message(role="user", content="What is Hashwell's cash?"),
            Message(role="assistant", tool_calls=(ToolCall(id="tu_1", name="cash", arguments={"company": "HASH"}),),
                    replay=replay),
            Message(role="user", tool_results=(ToolResult(call_id="tu_1", content='{"cash": 1284560}'),)))


# ---- contracts ---------------------------------------------------------------------------------------------

def test_message_needs_some_content_and_tool_parts_sit_on_the_right_role():
    with pytest.raises(ValidationError):
        Message(role="user", content="")
    with pytest.raises(ValidationError):
        Message(role="user", content="x", tool_calls=(ToolCall(id="a", name="cash"),))
    with pytest.raises(ValidationError):
        Message(role="assistant", tool_results=(ToolResult(call_id="a"),))


def test_tool_result_must_answer_an_earlier_call_and_tools_exclude_json_mode():
    with pytest.raises(ValidationError):
        CompletionRequest(messages=(Message(role="user", tool_results=(ToolResult(call_id="nope"),)),))
    with pytest.raises(ValidationError):
        CompletionRequest(messages=(Message(role="user", content="hi"),), tools=(CASH,), json_mode=True)
    with pytest.raises(ValidationError):
        CompletionRequest(messages=(Message(role="user", content="hi"),), tools=(CASH, CASH))
    with pytest.raises(ValidationError):
        ToolDef(name="bad", parameters={"type": "string"})
    ok = CompletionRequest(messages=loop_messages(), tools=(CASH,), effort="high")
    assert ok.effort == "high"


# ---- Anthropic -----------------------------------------------------------------------------------------------

def test_anthropic_tools_effort_and_replayed_thinking_on_the_wire():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"content": [
            {"type": "thinking", "thinking": "", "signature": "sig-2"},
            {"type": "text", "text": "Hashwell holds 1,284,560 in cash."}],
            "stop_reason": "end_turn", "usage": {"input_tokens": 50, "output_tokens": 9}})

    out = AnthropicProvider("k", client=client(handler)).complete(
        CompletionRequest(messages=loop_messages(), tools=(CASH,), effort="high"), "claude-opus-5-5")
    body = seen["body"]
    assert body["tools"] == [{"name": "cash", "description": "Cash by bank account", "input_schema": CASH.parameters}]
    assert "tool_choice" not in body                      # auto is the default; forced choice 400s on current models
    assert body["output_config"] == {"effort": "high"}
    assert "thinking" not in body and "temperature" not in body
    # the assistant turn goes back exactly as the model wrote it, thinking signature included
    assert body["messages"][1] == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "sig-1"},
        {"type": "tool_use", "id": "tu_1", "name": "cash", "input": {"company": "HASH"}}]}
    assert body["messages"][2] == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "tu_1", "content": '{"cash": 1284560}'}]}
    assert out.text.startswith("Hashwell holds") and out.finish_reason == "stop" and not out.tool_calls
    assert out.replay.content[0]["signature"] == "sig-2"


def test_anthropic_tool_use_reply_and_rebuilt_turn_without_replay():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"content": [
            {"type": "text", "text": "Looking that up."},
            {"type": "tool_use", "id": "tu_9", "name": "cash", "input": {"company": "HALC"}}],
            "stop_reason": "tool_use", "usage": {}})

    msgs = (Message(role="user", content="cash?"),
            Message(role="assistant", content="Checking.", tool_calls=(ToolCall(id="t1", name="cash"),)),
            Message(role="user", content="also Halcyon", tool_results=(ToolResult(call_id="t1", content="", is_error=True),)))
    out = AnthropicProvider("k", client=client(handler)).complete(
        CompletionRequest(messages=msgs, tools=(CASH,), tool_choice="none"), "claude-sonnet-5-5")
    body = seen["body"]
    assert body["tool_choice"] == {"type": "none"}
    assert body["messages"][1]["content"] == [{"type": "text", "text": "Checking."},
                                              {"type": "tool_use", "id": "t1", "name": "cash", "input": {}}]
    assert body["messages"][2]["content"][0] == {"type": "tool_result", "tool_use_id": "t1", "content": "(empty)",
                                                 "is_error": True}
    assert body["messages"][2]["content"][1] == {"type": "text", "text": "also Halcyon"}
    assert out.finish_reason == "tool_calls"
    assert out.tool_calls == (ToolCall(id="tu_9", name="cash", arguments={"company": "HALC"}),)
    assert out.replay is not None and out.replay.content[1]["type"] == "tool_use"


def sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


ANTHROPIC_STREAM = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 40, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig-s"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Let me "}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "check."}},
    {"type": "content_block_stop", "index": 1},
    {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "tu_s", "name": "cash", "input": {}}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"comp'}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": 'any": "HASH"}'}},
    {"type": "content_block_stop", "index": 2},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 30}},
    {"type": "message_stop"},
]


def test_anthropic_stream_text_thinking_and_tool_call():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=sse(ANTHROPIC_STREAM), headers={"content-type": "text/event-stream"})

    items = list(AnthropicProvider("k", client=client(handler)).stream(
        CompletionRequest(messages=(Message(role="user", content="cash?"),), tools=(CASH,)), "claude-opus-5-5"))
    assert seen["body"]["stream"] is True
    assert items[0] == Delta("thinking")
    assert [i.text for i in items if isinstance(i, Delta) and i.kind == "text"] == ["Let me ", "check."]
    calls = [i for i in items if isinstance(i, ToolCall)]
    assert calls == [ToolCall(id="tu_s", name="cash", arguments={"company": "HASH"})]
    raw = items[-1]
    assert isinstance(raw, RawCompletion) and raw.text == "Let me check." and raw.finish_reason == "tool_calls"
    assert (raw.usage.input_tokens, raw.usage.output_tokens) == (40, 30)
    assert raw.replay.content[0] == {"type": "thinking", "thinking": "", "signature": "sig-s"}
    assert raw.replay.content[2]["input"] == {"company": "HASH"}


def test_anthropic_stream_drops_a_tool_call_cut_off_at_the_token_limit():
    events = ANTHROPIC_STREAM[:10] + [{"type": "content_block_stop", "index": 2},
                                      {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {}}]
    items = list(AnthropicProvider("k", client=client(
        lambda r: httpx.Response(200, content=sse(events)))).stream(
        CompletionRequest(messages=(Message(role="user", content="cash?"),), tools=(CASH,)), "m"))
    assert not [i for i in items if isinstance(i, ToolCall)]
    raw = items[-1]
    assert raw.finish_reason == "max_tokens" and not raw.tool_calls
    assert all(b["type"] != "tool_use" for b in raw.replay.content)


def test_anthropic_stream_error_event_and_http_error_are_classified():
    over = [{"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}]
    with pytest.raises(ProviderError) as exc:
        list(AnthropicProvider("k", client=client(lambda r: httpx.Response(200, content=sse(over)))).stream(
            CompletionRequest(messages=(Message(role="user", content="hi"),)), "m"))
    assert exc.value.kind is ErrorKind.UNAVAILABLE
    with pytest.raises(ProviderError) as exc:
        list(AnthropicProvider("k", client=client(lambda r: httpx.Response(
            400, json={"error": {"type": "billing_error", "message": "Your credit balance is too low"}}))).stream(
            CompletionRequest(messages=(Message(role="user", content="hi"),)), "m"))
    assert exc.value.kind is ErrorKind.QUOTA


# ---- OpenAI ----------------------------------------------------------------------------------------------------

def test_openai_tools_effort_and_tool_messages_on_the_wire():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "cash", "arguments": '{"company": "HASH"}'}},
            {"id": "call_2", "type": "function", "function": {"name": "cash", "arguments": '{"company": '}}]},
            "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}})

    out = OpenAIProvider("k", client=client(handler)).complete(
        CompletionRequest(messages=loop_messages(), tools=(CASH,), effort="max"), "gpt-x")
    body = seen["body"]
    assert body["tools"][0] == {"type": "function", "function": {"name": "cash", "description": "Cash by bank account",
                                                                  "parameters": CASH.parameters}}
    assert body["reasoning_effort"] == "high"
    assert body["messages"][1] == {"role": "assistant", "content": None, "tool_calls": [
        {"id": "tu_1", "type": "function", "function": {"name": "cash", "arguments": '{"company": "HASH"}'}}]}
    assert body["messages"][2] == {"role": "tool", "tool_call_id": "tu_1", "content": '{"cash": 1284560}'}
    assert out.finish_reason == "tool_calls"
    assert out.tool_calls == (ToolCall(id="call_1", name="cash", arguments={"company": "HASH"}),)  # broken JSON dropped


def test_openai_stream_text_and_tool_call_fragments():
    chunks = [{"choices": [{"delta": {"content": "Hel"}}]}, {"choices": [{"delta": {"content": "lo"}}]},
              {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "cash", "arguments": '{"co'}}]}}]},
              {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'mpany": "HASH"}'}}]}, "finish_reason": "tool_calls"}]},
              {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}]
    raw_sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=raw_sse.encode())

    items = list(OpenAIProvider("k", client=client(handler)).stream(
        CompletionRequest(messages=(Message(role="user", content="hi"),), tools=(CASH,)), "gpt-x"))
    assert seen["body"]["stream"] is True and seen["body"]["stream_options"] == {"include_usage": True}
    assert [i.text for i in items if isinstance(i, Delta)] == ["Hel", "lo"]
    assert [i for i in items if isinstance(i, ToolCall)] == [ToolCall(id="c1", name="cash", arguments={"company": "HASH"})]
    raw = items[-1]
    assert raw.text == "Hello" and raw.finish_reason == "tool_calls" and raw.usage.output_tokens == 3


# ---- gateway ---------------------------------------------------------------------------------------------------

ENV = {"OPENAI_API_KEY": "sk-o", "ANTHROPIC_API_KEY": "sk-a", "AJ_LLM_SELECTION": "ordered",
       "AJ_LLM_OPENAI_MODEL_STANDARD": "gpt-test"}


class StreamFake:
    def __init__(self, name, script):
        self.name, self.script, self.calls = name, list(script), 0

    def complete(self, request, model):
        self.calls += 1
        return RawCompletion(text="", finish_reason="tool_calls", usage=Usage(),
                             tool_calls=(ToolCall(id="x1", name="cash", arguments={"company": "HASH"}),),
                             replay=Replay(provider=self.name, model=model, content=({"type": "tool_use"},)))

    def stream(self, request, model):
        self.calls += 1
        step = self.script.pop(0) if self.script else "ok"
        if step == "fail_first":
            raise ProviderError(ErrorKind.QUOTA, self.name, "scripted")
        yield Delta("text", "Cash is ")
        if step == "fail_mid":
            raise ProviderError(ErrorKind.UNAVAILABLE, self.name, "scripted")
        yield Delta("text", "1,284,560.")
        yield RawCompletion(text="Cash is 1,284,560.", finish_reason="stop", usage=Usage(input_tokens=10, output_tokens=5))


def gateway(openai=(), anthropic=()):
    fakes = {"openai": StreamFake("openai", openai), "anthropic": StreamFake("anthropic", anthropic)}
    return Gateway(load_config(ENV), providers=fakes, retry_delay=0), fakes


def ask(**kw):
    return CompletionRequest(messages=(Message(role="user", content="cash?"),), tier="standard",
                             data_class="non_personal", **kw)


def test_complete_returns_tool_calls_and_replay_and_an_empty_text_tool_turn_is_not_a_failed_check():
    gw, fakes = gateway()
    out = gw.complete(ask(tools=(CASH,)))
    assert out.finish_reason == "tool_calls" and out.tool_calls[0].name == "cash"
    assert out.replay.provider == "openai" and out.selection != "escalated"
    assert fakes["anthropic"].calls == 0


def test_stream_yields_text_then_done_with_the_result():
    gw, _ = gateway()
    events = list(gw.stream(ask()))
    assert [e.type for e in events] == ["text", "text", "done"]
    assert "".join(e.text for e in events if e.type == "text") == events[-1].result.text == "Cash is 1,284,560."
    assert events[-1].result.provider == "openai" and events[-1].result.call_id


def test_stream_falls_back_before_the_first_word():
    gw, fakes = gateway(openai=["fail_first"])
    events = list(gw.stream(ask()))
    assert events[-1].type == "done" and events[-1].result.provider == "anthropic"
    assert events[-1].result.fallback_used and [a.outcome for a in events[-1].result.attempts] == ["quota", "ok"]


def test_stream_never_switches_model_after_words_were_sent():
    gw, fakes = gateway(openai=["fail_mid"])
    events = list(gw.stream(ask()))
    assert [e.type for e in events] == ["text", "error"]
    assert events[-1].error == "unavailable" and fakes["anthropic"].calls == 0


def test_http_stream_endpoint_and_client(monkeypatch):
    key = "k" * 40
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "true")
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", f"calibre:{key}")
    gw, _ = gateway()
    gw_http.set_gateway(gw)
    try:
        app = FastAPI()
        app.include_router(gw_http.router)
        tc = TestClient(app)
        r = tc.post("/v1/complete/stream", headers={"Authorization": f"Bearer {key}"},
                    content=ask(tools=(CASH,)).model_dump_json())
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        assert "event: text" in r.text and "event: done" in r.text
        bad = tc.post("/v1/complete/stream", headers={"Authorization": f"Bearer {key}"}, content=b"{}")
        assert bad.status_code == 422
        llm = LLMClient("http://testserver", key, client=tc)
        events = list(llm.stream(ask()))
        assert [e.type for e in events] == ["text", "text", "done"]
        assert events[-1].result.text == "Cash is 1,284,560."
    finally:
        gw_http.set_gateway(None)
