"""Claude prompt caching: what is marked, when, and what a call then costs."""
import copy
import json

import httpx
import pytest

from aj_llm_layer.gateway import CompletionRequest, ErrorKind, Message, ProviderError, ToolDef
from aj_llm_layer.gateway.catalog import load_catalog
from aj_llm_layer.gateway.providers.anthropic import AnthropicProvider
from aj_llm_layer.gateway.providers.prompt_cache import CONTEXT_MARKER, KEPT_SECONDS, PromptCache

MARK = {"type": "ephemeral"}
RULES = "You are AJ. Rules that never change. " * 80
TOOLS = [{"name": "get_weather", "description": "d", "input_schema": {"type": "object", "properties": {}}}]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def body(system=RULES, tools=None, messages=None):
    out = {"model": "m", "max_tokens": 9, "messages": messages or [{"role": "user", "content": "hi"}]}
    if system:
        out["system"] = system
    if tools:
        out["tools"] = tools
    return out


def test_the_lasting_instructions_and_the_newest_message_are_marked_for_a_tool_loop():
    sent = body(f"{RULES}\n\n{CONTEXT_MARKER}\nTime: 10:00", TOOLS)
    before = copy.deepcopy(sent)
    out = PromptCache().marked(sent)
    assert out["system"] == [{"type": "text", "text": f"{RULES}\n\n", "cache_control": MARK},
                             {"type": "text", "text": f"{CONTEXT_MARKER}\nTime: 10:00"}]
    assert out["messages"][-1]["content"] == [{"type": "text", "text": "hi", "cache_control": MARK}]
    assert sent == before                      # a retry or another model gets the request as it was


def test_a_one_off_call_is_marked_only_if_the_same_instructions_went_out_lately():
    clock = Clock()
    cache = PromptCache(clock)
    assert cache.marked(body()) == body()                           # nothing to read it back: no surcharge
    clock.now += KEPT_SECONDS - 1
    again = cache.marked(body(messages=[{"role": "user", "content": "something else"}]))
    assert again["system"][0]["cache_control"] == MARK
    assert again["messages"] == [{"role": "user", "content": "something else"}]     # the question won't come again
    clock.now += KEPT_SECONDS + 1
    assert cache.marked(body()) == body()
    assert cache.marked({**body(), "model": "other"})["system"] == RULES            # a cache belongs to one model


def test_a_conversation_is_marked_unless_its_instructions_change_each_time():
    turns = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]
    assert PromptCache().marked(body(messages=turns))["messages"][-1]["content"][0]["cache_control"] == MARK
    moving = PromptCache().marked(body(f"{RULES}{CONTEXT_MARKER} 10:00", messages=turns))
    assert moving["messages"] == turns and moving["system"][0]["cache_control"] == MARK


def test_short_requests_and_tools_without_instructions():
    assert PromptCache().marked(body("Be brief.", TOOLS)) == body("Be brief.", TOOLS)
    big = [{**TOOLS[0], "description": "d" * 3000}]
    out = PromptCache().marked(body(None, big))
    assert out["tools"][-1]["cache_control"] == MARK and "system" not in out


def provider(handler):
    return AnthropicProvider("k", client=httpx.Client(transport=httpx.MockTransport(handler)))


USED = {"input_tokens": 200, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 1000, "output_tokens": 50}


def test_usage_counts_everything_read_and_the_cost_follows_the_bill():
    raw = provider(lambda r: httpx.Response(200, json={
        "content": [{"type": "text", "text": "ok"}], "usage": USED})).complete(
        CompletionRequest(messages=(Message(role="user", content="x"),)), "m")
    u = raw.usage
    assert (u.input_tokens, u.cached_tokens, u.stored_tokens, u.output_tokens) == (10200, 9000, 1000, 50)
    assert set(u.model_dump()) == {"input_tokens", "output_tokens"}      # older app copies refuse unknown fields
    m = load_catalog({}).get("claude-sonnet-5-5")
    expected = (200 * m.input + 1000 * m.input * 1.25 + 9000 * m.cached + 50 * m.output) / 1e6
    assert m.cost(u.input_tokens, u.output_tokens, u.cached_tokens, u.stored_tokens) == pytest.approx(expected)


STALE = {"error": {"type": "invalid_request_error", "message":
                   "messages.1.content.0: Invalid `signature` in `thinking` block. The block is bound to a different conversation."}}


def replayed():
    from aj_llm_layer.gateway.types import Replay, ToolCall, ToolResult
    call = ToolCall(id="t1", name="get_weather", arguments={})
    blocks = ({"type": "thinking", "thinking": "", "signature": "s"},
              {"type": "tool_use", "id": "t1", "name": "get_weather", "input": {}})
    return CompletionRequest(tools=(ToolDef(name="get_weather"),), messages=(
        Message(role="user", content="q"),
        Message(role="assistant", tool_calls=(call,), replay=Replay(provider="anthropic", model="m", content=blocks)),
        Message(role="user", tool_results=(ToolResult(call_id="t1", content="sunny"),))))


@pytest.mark.parametrize("streamed", [False, True])
def test_thinking_claude_no_longer_accepts_is_left_out_and_the_call_goes_through(streamed):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        if len(seen) == 1:
            return httpx.Response(400, json=STALE)
        if streamed:
            events = [{"type": "message_start", "message": {"usage": USED}},
                      {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                      {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}},
                      {"type": "message_stop"}]
            return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}], "usage": {}})
    p = provider(handler)
    out = list(p.stream(replayed(), "m"))[-1] if streamed else p.complete(replayed(), "m")
    assert out.text == "ok" and len(seen) == 2
    if streamed:
        assert (out.usage.input_tokens, out.usage.stored_tokens, out.usage.output_tokens) == (10200, 1000, 7)
    assert [b["type"] for b in seen[0]["messages"][1]["content"]] == ["thinking", "tool_use"]
    assert [b["type"] for b in seen[1]["messages"][1]["content"]] == ["tool_use"]


def test_other_refusals_are_not_tried_again():
    seen = []

    def handler(request):
        seen.append(1)
        return httpx.Response(400, json={"error": {"type": "invalid_request_error", "message": "bad field"}})
    with pytest.raises(ProviderError) as exc:
        provider(handler).complete(replayed(), "m")
    assert exc.value.kind is ErrorKind.BAD_REQUEST and len(seen) == 1
