"""Prompt caching for Claude: text Anthropic has just read is billed at a tenth of the price or less when it comes again.

Unlike the other companies, Anthropic caches only what a request marks, and the marked text costs a quarter more the
first time (for five minutes, renewed by each use). So the Layer marks only text that is likely to come again:

* a call with tools, or in the middle of a conversation: the next step repeats all of it;
* instructions the Layer sent to the same model less than five minutes ago, even on one-off calls.

Two places are marked. The tools and the lasting part of the instructions, which end at `CONTEXT_MARKER` when an app
writes it (what follows changes with each request, such as the time); and the newest message, so a tool loop's next
call reads the conversation so far from the cache. Anthropic ignores marks on text too short to cache.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Callable

CONTEXT_MARKER = "--- CONTEXT FOR THIS USER AND THIS REQUEST ---"
KEPT_SECONDS = 290          # Anthropic keeps text for five minutes from the start of the call that used it
TOO_SHORT = 1500            # characters: well under the 512 tokens the newest models need
REMEMBERED = 1000
_MARK = {"type": "ephemeral"}
_MARKABLE = ("text", "image", "tool_use", "tool_result", "document")


class PromptCache:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._seen: OrderedDict[str, float] = OrderedDict()      # fingerprints only, never the text
        self._lock = threading.Lock()

    def _sent_lately(self, model: str, tools: list, head: str) -> bool:
        key = hashlib.sha256(json.dumps([model, tools, head], sort_keys=True).encode()).hexdigest()
        now = self._clock()
        with self._lock:
            last = self._seen.pop(key, None)
            self._seen[key] = now
            while len(self._seen) > REMEMBERED:
                self._seen.popitem(last=False)
        return last is not None and now - last < KEPT_SECONDS

    def marked(self, body: dict) -> dict:
        """The same request, with marks where they should pay for themselves. `body` itself is left as it was."""
        system, tools, messages = body.get("system") or "", body.get("tools") or [], body["messages"]
        if not isinstance(system, str):
            return body
        head, marker, rest = system.partition(CONTEXT_MARKER)
        if not head.strip():
            head, marker, rest = "", "", system if marker else ""
        lasting = len(head) + (len(json.dumps(tools)) if tools else 0)
        again = lasting >= TOO_SHORT and self._sent_lately(body["model"], tools, head)
        goes_on = bool(tools) or any(m["role"] == "assistant" for m in messages)
        if not (again or goes_on) or len(system) + len(json.dumps([tools, messages])) < TOO_SHORT:
            return body
        out = dict(body)
        if lasting >= TOO_SHORT:
            if head:
                out["system"] = [{"type": "text", "text": head, "cache_control": dict(_MARK)}]
                if marker:
                    out["system"].append({"type": "text", "text": marker + rest})
            else:
                out["tools"] = [*tools[:-1], {**tools[-1], "cache_control": dict(_MARK)}]
        # Without tools, the next call is the user's next message, and instructions that change by then spoil the match.
        if tools or (goes_on and not (marker or rest)):
            out["messages"] = [*messages[:-1], _mark_last(messages[-1])]
        return out


def _mark_last(message: dict) -> dict:
    content = message["content"]
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
    if not blocks or blocks[-1].get("type") not in _MARKABLE or blocks[-1].get("text") == "":
        return message
    blocks[-1] = {**blocks[-1], "cache_control": dict(_MARK)}
    return {**message, "content": blocks}
