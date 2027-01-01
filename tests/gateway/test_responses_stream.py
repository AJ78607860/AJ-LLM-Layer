"""/v1/responses: streaming, web sources, and thinking that carries across a tool loop."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from aj_llm_layer.api import app
from aj_llm_layer.gateway import ErrorKind, Gateway, SelectorSettings, load_config
from aj_llm_layer.gateway import http as gateway_http
from aj_llm_layer.gateway.providers.anthropic import AnthropicProvider
from aj_llm_layer.gateway.providers.openai import OpenAIProvider
from aj_llm_layer.gateway.responses import ResponsesError, ResponsesService, parse_input
from aj_llm_layer.gateway.responses.translate import anthropic_output, anthropic_request

from .test_responses import ALL, KEY, TOOLS
from .test_router import Clock
from .test_selection import Rng

QUOTA = httpx.Response(429, json={"error": {"code": "insufficient_quota"}})


def sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def claude(*blocks, stop="end_turn", end=True):
    """Anthropic's events for an answer made of these blocks."""
    out = [{"type": "message_start", "message": {"usage": {"input_tokens": 50, "output_tokens": 1}}}]
    for i, b in enumerate(blocks):
        start, deltas = dict(b), []
        if b["type"] == "text":
            start["text"] = ""
            deltas = [{"type": "text_delta", "text": w} for w in (b["text"][:4], b["text"][4:]) if w]
            deltas += [{"type": "citations_delta", "citation": c} for c in start.pop("citations", [])]
        elif b["type"] == "thinking":
            start["signature"] = ""
            deltas = [{"type": "signature_delta", "signature": b["signature"]}]
        elif b["type"] in ("tool_use", "server_tool_use"):
            start["input"] = {}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(b["input"])}]
        out.append({"type": "content_block_start", "index": i, "content_block": start})
        out += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
        out.append({"type": "content_block_stop", "index": i})
    if end:
        out += [{"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 10}},
                {"type": "message_stop"}]
    return httpx.Response(200, text=sse(out))


def gateway(anthropic=(), openai=()):
    """A gateway with the real adapters, talking to scripted companies. Returns it and what each was sent."""
    sent = {"anthropic": [], "openai": []}
    scripts = {"anthropic": list(anthropic), "openai": list(openai)}

    def handler(request):
        name = "anthropic" if "anthropic" in request.url.host else "openai"
        sent[name].append(json.loads(request.content))
        return scripts[name].pop(0) if scripts[name] else QUOTA
    http = httpx.Client(transport=httpx.MockTransport(handler))
    clock = Clock()
    clock.now = 1_790_000_000
    gw = Gateway(load_config({"OPENAI_API_KEY": "k", "ANTHROPIC_API_KEY": "k", **ALL}), retry_delay=0, clock=clock,
                 providers={"anthropic": AnthropicProvider("k", client=http), "openai": OpenAIProvider("k", client=http)},
                 wall_clock=clock, rng=Rng(1.0), settings=SelectorSettings(explore_rate=0))
    return gw, sent


CLAUDE = "claude-sonnet-5-5"
SEARCH = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "bank rate"}}
CITED = {"type": "text", "text": "The rate is 4%.", "citations": [
    {"type": "web_search_result_location", "url": "https://bank.example/x", "title": "Bank", "cited_text": "4%"},
    {"type": "web_search_result_location", "url": "javascript:alert(1)", "title": "bad"}]}
THOUGHT = {"type": "thinking", "thinking": "", "signature": "sig"}
CALL = {"type": "tool_use", "id": "t1", "name": "get_weather", "input": {"city": "Leeds"}}


def run(gw, body, svc=None):
    return list((svc or ResponsesService(gw)).stream({"model": CLAUDE, **body}, app="aj"))


def test_text_streams_and_the_end_carries_searches_sources_and_calls():
    gw, _ = gateway([claude(THOUGHT, SEARCH, CITED, CALL, stop="tool_use")], [])
    gw.health.record_failure("openai", ErrorKind.QUOTA)
    events = run(gw, {"input": "rate?", "tools": TOOLS})
    assert [e["sequence_number"] for e in events] == list(range(len(events)))
    kinds = [e["type"] for e in events]
    assert kinds[:4] == ["response.created", "response.in_progress", "response.output_item.added",
                         "response.content_part.added"]
    assert "".join(e["delta"] for e in events if e["type"] == "response.output_text.delta") == "The rate is 4%."
    final = events[-1]["response"]
    assert events[-1]["type"] == "response.completed" and final["id"] == events[0]["response"]["id"]
    assert [i["type"] for i in final["output"]] == ["message", "web_search_call", "function_call"]
    assert final["output"][0]["content"][0]["annotations"] == [
        {"type": "url_citation", "url": "https://bank.example/x", "title": "Bank", "start_index": 0, "end_index": 15}]
    assert final["output"][1]["action"]["query"] == "bank rate"
    done = [e for e in events if e["type"] == "response.output_item.done"]
    assert [e["output_index"] for e in done] == [0, 1, 2] and [e["item"] for e in done] == final["output"]
    assert final["usage"]["output_tokens"] == 10 and gw.usage is not None


def test_thinking_goes_back_with_the_tool_result_and_not_after_the_next_question():
    gw, sent = gateway([claude(THOUGHT, CALL, stop="tool_use"), claude({"type": "text", "text": "Sunny"}),
                        claude({"type": "text", "text": "Yes"})])
    svc = ResponsesService(gw)
    first = run(gw, {"input": "weather?", "tools": TOOLS}, svc)[-1]["response"]
    second = run(gw, {"previous_response_id": first["id"], "tools": TOOLS, "input": [
        {"type": "function_call_output", "call_id": "t1", "output": "sunny"}]}, svc)[-1]["response"]
    blocks = [b["type"] for m in sent["anthropic"][1]["messages"] for b in m["content"]]
    assert blocks == ["text", "thinking", "tool_use", "tool_result"] and second["output_text"] == "Sunny"
    run(gw, {"previous_response_id": second["id"], "tools": TOOLS, "input": "sure?"}, svc)
    blocks = [b["type"] for m in sent["anthropic"][2]["messages"] for b in m["content"]]
    assert blocks == ["text", "tool_use", "tool_result", "text", "text"]


def test_json_is_checked_before_it_is_sent():
    gw, _ = gateway([claude({"type": "text", "text": '```json\n{"a": 1}\n```'})])
    events = run(gw, {"input": "json", "text": {"format": {"type": "json_object"}}})
    assert "".join(e["delta"] for e in events if e["type"] == "response.output_text.delta") == '{"a": 1}'


def test_a_failure_before_the_first_word_moves_on_and_after_it_ends_the_answer():
    said = [{"type": "response.created", "response": {}},
            {"type": "response.output_text.delta", "item_id": "msg_1", "delta": "Hello"},
            {"type": "response.completed", "response": {"status": "completed", "usage": {}, "output": [
                {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": "Hello", "annotations": []}]}]}}]
    gw, sent = gateway([QUOTA], [httpx.Response(200, text=sse(said))])
    final = run(gw, {"input": "hi"})[-1]
    assert final["response"]["output_text"] == "Hello" and final["response"]["aj_layer"]["fallback_used"]
    assert sent["openai"][0]["stream"] is True and sent["openai"][0]["store"] is False

    gw, sent = gateway([claude({"type": "text", "text": "Half an answer"}, end=False)])
    events = run(gw, {"input": "hi"})
    assert events[-1]["type"] == "response.failed" and sent["openai"] == []
    assert events[-1]["response"]["error"]["code"] == "upstream_unavailable"


def test_an_app_that_hangs_up_is_counted_and_charged():
    gw, _ = gateway([claude({"type": "text", "text": "A long answer"})])
    seen = []
    gw.usage.record = lambda call, *a, **k: seen.append(call)
    stream = ResponsesService(gw).stream({"model": CLAUDE, "input": "hi"}, app="aj")
    while next(stream)["type"] != "response.output_text.delta":
        pass
    stream.close()
    assert [c.error for c in seen] == ["stopped"] and seen[0].billed[0].cost_usd > 0


def test_http_stream_and_plain_errors_before_it(monkeypatch):
    monkeypatch.setenv("AJ_LLM_GATEWAY_ENABLED", "true")
    monkeypatch.setenv("AJ_LLM_GATEWAY_KEYS", f"aj_assistant:{KEY}")
    gw, _ = gateway([claude({"type": "text", "text": "Hello"})])
    gateway_http.set_gateway(gw)
    try:
        c, head = TestClient(app), {"Authorization": f"Bearer {KEY}"}
        r = c.post("/v1/responses", headers=head, json={"model": CLAUDE, "input": "hi", "stream": True})
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        assert "event: response.completed\n" in r.text
        r = c.post("/v1/responses", headers=head, json={"model": CLAUDE, "input": "hi", "stream": True})
        assert r.status_code == 429 and r.json()["error"]["code"] == "insufficient_quota"
        assert c.post("/v1/responses", headers=head, json={"input": [], "stream": True}).status_code == 400
    finally:
        gateway_http.set_gateway(None)


def test_requests_claude_used_to_refuse_or_answer_with_nothing():
    half = parse_input([{"role": "user", "content": "a"}, {"role": "assistant", "content": "half"}])
    assert anthropic_request("m", None, half, {})["messages"][-1]["role"] == "user"
    body = anthropic_request("m", None, parse_input("hi"), {"max_output_tokens": 50})
    assert body["max_tokens"] > 1000 and body["output_config"] == {"effort": "low"}
    body = anthropic_request("m", None, parse_input("hi"), {"reasoning": {"effort": "high"}, "max_output_tokens": 9000})
    assert body["max_tokens"] == 9000 and body["output_config"] == {"effort": "high"}
    assert "output_config" not in anthropic_request("m", None, parse_input("hi"), {})
    gw, _ = gateway([httpx.Response(200, json={"content": [], "stop_reason": "refusal", "usage": {}})])
    with pytest.raises(ResponsesError) as exc:
        ResponsesService(gw).respond({"model": CLAUDE, "input": "x"}, app="aj")
    assert exc.value.code == "content_policy_violation"
    items, _, _ = anthropic_output({"content": [{"type": "text", "text": "hi"}], "usage": {}})
    assert items[0]["content"][0]["annotations"] == []
