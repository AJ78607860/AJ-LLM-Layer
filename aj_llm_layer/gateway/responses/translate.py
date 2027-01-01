"""Provider translation for the Responses-compatible endpoint.

OpenAI: forwarded to its own Responses API (full history replayed, `store`
off, no provider chaining), so hosted tools such as web search behave exactly
as before.

Anthropic: translated to the Messages API.
  instructions + system/developer messages -> system
  user/assistant messages                  -> messages (images as image blocks)
  function_call                            -> assistant tool_use block
  function_call_output                     -> user tool_result block
  function tools                           -> tools (input_schema)
  web_search tool                          -> Anthropic's server web search tool
  tool_choice auto/none/required/function  -> auto/none/any/tool
  text.format json                         -> a JSON-only instruction
and the reply back: text -> message item, tool_use -> function_call item.

`can_serve` says up front whether a provider can carry a request (e.g. an
OpenAI-only hosted tool), so the router skips it instead of failing mid-call.
"""
from __future__ import annotations

import json
import re
import secrets

from ..errors import ErrorKind, ProviderError
from ..providers.anthropic import token_counts
from ..providers.base import JSON_ONLY, cached_tokens
from .items import Call, Conversation, Image, Kept, Msg, Result, Text, to_responses_items

WEB_SEARCH_TYPES = ("web_search", "web_search_preview", "web_search_2025_08_26")
ANTHROPIC_WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 5}
_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|jpg|gif|webp));base64,(.+)$", re.S | re.I)


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(16)}"


def tool_kinds(tools: list) -> set[str]:
    kinds = set()
    for t in tools or []:
        kind = str((t or {}).get("type") or "")
        kinds.add("function" if kind == "function" else ("web_search" if kind.startswith("web_search") else kind))
    return kinds


def can_serve(provider: str, tools: list, convo: Conversation) -> str | None:
    """None if the provider can take this request, else a short reason."""
    if provider not in ("openai", "anthropic"):
        return "no_responses_support"
    if provider == "anthropic":
        unsupported = tool_kinds(tools) - {"function", "web_search"}
        if unsupported:
            return "tool_unsupported:" + ",".join(sorted(unsupported))
        for item in convo.items:
            if isinstance(item, Msg):
                for p in item.parts:
                    if isinstance(p, Image) and not (p.url.startswith("https://") or _DATA_URL.match(p.url)):
                        return "image_unsupported"
    return None


def wants_json(text_cfg) -> bool:
    fmt = (text_cfg or {}).get("format") if isinstance(text_cfg, dict) else None
    return isinstance(fmt, dict) and fmt.get("type") in ("json_object", "json_schema")


# ---------------------------------------------------------------- OpenAI ----
def openai_request(model: str, instructions: str | None, convo: Conversation, req: dict) -> dict:
    body = {"model": model, "input": to_responses_items(convo), "store": False}
    fmt = (req.get("text") or {}).get("format") if isinstance(req.get("text"), dict) else None
    if isinstance(fmt, dict) and fmt.get("type") == "json_object" and "json" not in json.dumps(body["input"]).lower():
        # JSON mode is refused (400) unless the word is in the input itself; the instructions don't count.
        body["input"].insert(0, {"role": "developer", "content": [{"type": "input_text", "text": JSON_ONLY}]})
    if instructions:
        body["instructions"] = instructions
    for key in ("tools", "tool_choice", "max_output_tokens", "temperature", "top_p", "text",
                "parallel_tool_calls", "reasoning", "truncation"):
        if req.get(key) is not None:
            body[key] = req[key]
    return body


def openai_output(payload: dict) -> tuple[list[dict], dict, str]:
    """-> (output items, usage {input_tokens, output_tokens}, status)."""
    items = [i for i in (payload.get("output") or []) if isinstance(i, dict) and i.get("type") != "reasoning"]
    usage = payload.get("usage") or {}
    return items, {"input_tokens": int(usage.get("input_tokens") or 0),
                   "output_tokens": int(usage.get("output_tokens") or 0),
                   "cached_tokens": cached_tokens(usage)}, str(payload.get("status") or "completed")


# ------------------------------------------------------------- Anthropic ----
def _image_block(img: Image) -> dict:
    m = _DATA_URL.match(img.url)
    if m:
        media = m.group(1).lower().replace("jpg", "jpeg")
        data = re.sub(r"\s+", "", m.group(2))
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
    return {"type": "image", "source": {"type": "url", "url": img.url}}


def _anthropic_messages(convo: Conversation, model: str = "") -> tuple[list[str], list[dict]]:
    system, messages = [], []
    asked = max((i for i, item in enumerate(convo.items) if isinstance(item, Msg) and item.role == "user"), default=-1)
    said = 0         # plain items still to come that a kept turn has already said

    def push(role, block):
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].append(block)
        else:
            messages.append({"role": role, "content": [block]})

    for i, item in enumerate(convo.items):
        if isinstance(item, Kept):       # thinking matters while its tool loop runs; once the user speaks it is left out
            if item.model == model and i > asked:
                said = item.covers
                for block in item.blocks:
                    push("assistant", dict(block))
        elif said:
            said -= 1
        elif isinstance(item, Msg):
            if item.role == "system":
                system.extend(p.text for p in item.parts if isinstance(p, Text) and p.text)
                continue
            for p in item.parts:
                if isinstance(p, Text):
                    if p.text:
                        push(item.role, {"type": "text", "text": p.text})
                elif item.role == "user":
                    push("user", _image_block(p))
        elif isinstance(item, Call):
            try:
                args = json.loads(item.arguments) if item.arguments else {}
            except ValueError:
                args = {"_raw": item.arguments}
            push("assistant", {"type": "tool_use", "id": item.call_id, "name": item.name,
                               "input": args if isinstance(args, dict) else {"value": args}})
        elif isinstance(item, Result):
            push("user", {"type": "tool_result", "tool_use_id": item.call_id, "content": item.output or ""})
    if not messages or messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "(conversation continues)"}]})
    if messages[-1]["role"] == "assistant" and messages[-1]["content"][-1].get("type") == "text":
        push("user", {"type": "text", "text": "Continue."})      # Claude refuses to go on from its own half-written turn
    return system, messages


def _anthropic_tools(tools: list) -> list[dict]:
    out = []
    for t in tools or []:
        kind = str(t.get("type") or "")
        if kind == "function":
            out.append({"name": t["name"], "description": t.get("description") or "",
                        "input_schema": t.get("parameters") or {"type": "object", "properties": {}}})
        elif kind.startswith("web_search"):
            out.append(dict(ANTHROPIC_WEB_SEARCH))
    return out


def _anthropic_tool_choice(choice):
    """(tool_choice for Anthropic, extra system instruction). Current Claude models reject the forced types
    ``any`` and ``tool`` with HTTP 400, so a forced choice is sent as ``auto`` plus an explicit instruction."""
    if choice in (None, "auto"):
        return None, None
    if choice == "none":
        return {"type": "none"}, None
    if choice == "required":
        return {"type": "auto"}, "You must answer by calling one of the provided tools."
    if isinstance(choice, dict) and choice.get("type") == "function" and choice.get("name"):
        return {"type": "auto"}, f"You must answer by calling the tool named {choice['name']}."
    return None, None


SHORT_ANSWER = 2048
THINKING_ROOM = 1024
_EFFORT = {"none": "low", "minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh",
           "max": "max"}


def _asked_effort(req: dict) -> str:
    return str((req.get("reasoning") or {}).get("effort") or "") if isinstance(req.get("reasoning"), dict) else ""


def anthropic_request(model: str, instructions: str | None, convo: Conversation, req: dict) -> dict:
    system, messages = _anthropic_messages(convo, model)
    if instructions:
        system.insert(0, instructions)
    if wants_json(req.get("text")):
        system.append(JSON_ONLY)
    most, effort = int(req.get("max_output_tokens") or 4096), _EFFORT.get(_asked_effort(req))
    if most < SHORT_ANSWER:       # Claude's thinking counts towards the limit, and used to leave nothing for the answer
        most, effort = most + THINKING_ROOM, effort or "low"
    body = {"model": model, "messages": messages, "max_tokens": most}
    if effort:
        body["output_config"] = {"effort": effort}
    if system:
        body["system"] = "\n\n".join(system)
    tools = _anthropic_tools(req.get("tools"))
    if tools:
        body["tools"] = tools
        choice, must = _anthropic_tool_choice(req.get("tool_choice"))
        if choice:
            body["tool_choice"] = choice
        if must:
            body["system"] = (body.get("system", "") + "\n\n" + must).strip()
    # temperature/top_p are accepted from the caller but never forwarded: current Claude models reject them (HTTP 400).
    return body


def _citations(block: dict, start: int) -> list[dict]:
    """The web pages Claude drew a piece of text from, as OpenAI's `url_citation` annotations."""
    return [{"type": "url_citation", "url": c["url"], "title": str(c.get("title") or "")[:300],
             "start_index": start, "end_index": start + len(block["text"])}
            for c in block.get("citations") or [] if isinstance(c, dict)
            and str(c.get("url") or "").startswith(("https://", "http://"))]


def anthropic_output(payload: dict) -> tuple[list[dict], dict, str]:
    texts, calls, searches, sources = [], [], [], []
    for block in payload.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and block.get("text"):
            sources += _citations(block, sum(map(len, texts)))
            texts.append(block["text"])
        elif block.get("type") == "server_tool_use" and block.get("name") == "web_search":
            searches.append({"type": "web_search_call", "id": new_id("ws"), "status": "completed", "action": {
                "type": "search", "query": str((block.get("input") or {}).get("query") or "")[:500]}})
        elif block.get("type") == "tool_use":
            calls.append({"type": "function_call", "id": new_id("fc"), "call_id": block.get("id") or new_id("call"),
                          "name": block.get("name") or "", "arguments": json.dumps(block.get("input") or {}),
                          "status": "completed"})
    if payload.get("stop_reason") == "refusal" and not texts and not calls:
        raise ProviderError(ErrorKind.REFUSED, "anthropic", "refusal")
    items = list(searches)
    if texts:
        items.append({"type": "message", "id": new_id("msg"), "role": "assistant", "status": "completed",
                      "content": [{"type": "output_text", "text": "".join(texts), "annotations": sources}]})
    items.extend(calls)
    usage = payload.get("usage") or {}
    stop = payload.get("stop_reason")
    status = "incomplete" if stop == "max_tokens" else "completed"
    return items, token_counts(usage), status


def kept_turn(model: str, payload: dict, covers: int) -> list:
    """Claude's own blocks of a turn that thought and then asked for tools, to send back with the results."""
    blocks = [b for b in payload.get("content") or [] if isinstance(b, dict)]
    kinds = {b.get("type") for b in blocks}
    return [Kept(model, tuple(blocks), covers)] if "tool_use" in kinds and kinds & {"thinking", "redacted_thinking"} else []


def items_to_conversation(items: list[dict]) -> list:
    """Output items -> neutral items, to remember a reply for the next turn of a chain."""
    out = []
    for i in items:
        if i.get("type") == "message":
            text = "".join(c.get("text") or "" for c in i.get("content") or [] if isinstance(c, dict))
            out.append(Msg("assistant", (Text(text),) if text else ()))
        elif i.get("type") == "function_call":
            out.append(Call(str(i.get("call_id") or ""), str(i.get("name") or ""), str(i.get("arguments") or "{}")))
    return out
