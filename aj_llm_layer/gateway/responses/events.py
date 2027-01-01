"""A streamed answer on `/v1/responses`, as the events OpenAI's own SDK reads.

Text goes out as it is written. Everything else (tool calls, searches, sources) is sent whole at the end, when it is
certain. In a streamed answer the messages therefore come first in `output`, and the other items after them.
"""
from __future__ import annotations

from .translate import new_id


def _text(item: dict) -> str:
    return "".join(c.get("text") or "" for c in item.get("content") or []
                   if isinstance(c, dict) and c.get("type") == "output_text")


class Events:
    def __init__(self):
        self._sent = 0
        self._open: list[dict] = []        # messages begun, in order: {id, part, text, closed}
        self.begun = False

    def _event(self, kind: str, **fields) -> dict:
        event = {"type": kind, "sequence_number": self._sent, **fields}
        self._sent += 1
        return event

    def begin(self, response: dict):
        if not self.begun:
            self.begun = True
            yield self._event("response.created", response=response)
            yield self._event("response.in_progress", response=response)

    def text(self, delta: str, part: str = ""):
        if not self._open or self._open[-1]["part"] != part:
            if self._open:
                yield from self._close(len(self._open) - 1)
            at, item_id = len(self._open), part or new_id("msg")
            self._open.append({"id": item_id, "part": part, "text": "", "closed": False})
            yield self._event("response.output_item.added", output_index=at, item={
                "id": item_id, "type": "message", "role": "assistant", "status": "in_progress", "content": []})
            yield self._event("response.content_part.added", item_id=item_id, output_index=at, content_index=0,
                              part={"type": "output_text", "text": "", "annotations": []})
        now = self._open[-1]
        now["text"] += delta
        yield self._event("response.output_text.delta", item_id=now["id"], output_index=len(self._open) - 1,
                          content_index=0, delta=delta, logprobs=[])

    def _close(self, at: int, item: dict | None = None):
        now = self._open[at]
        if now["closed"]:
            return
        now["closed"] = True
        item = item or {"id": now["id"], "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": now["text"], "annotations": []}]}
        where = {"item_id": now["id"], "output_index": at, "content_index": 0}
        yield self._event("response.output_text.done", **where, text=now["text"], logprobs=[])
        yield self._event("response.content_part.done", **where, part=item["content"][0])
        yield self._event("response.output_item.done", output_index=at, item=item)

    def finish(self, response: dict):
        """The rest of the answer. Changes `response["output"]` to the order the items were sent in."""
        # A message without text, such as a written refusal, is sent whole like the other items.
        messages = [i for i in response["output"] if i.get("type") == "message" and _text(i)]
        others = [i for i in response["output"] if i.get("type") != "message" or not _text(i)]
        for at, item in enumerate(messages):
            if at >= len(self._open):
                yield from self.text(_text(item), str(item.get("id") or at))
            item["id"] = self._open[at]["id"]
            yield from self._close(at, item)
        response["output"] = messages + others
        for at, item in enumerate(others, len(messages)):
            yield self._event("response.output_item.added", output_index=at, item={
                **item, "status": "in_progress", **({"arguments": ""} if item.get("type") == "function_call" else {})})
            if item.get("type") == "function_call":
                where = {"item_id": item.get("id"), "output_index": at}
                yield self._event("response.function_call_arguments.delta", **where, delta=item["arguments"])
                yield self._event("response.function_call_arguments.done", **where, arguments=item["arguments"],
                                  name=item.get("name"))
            yield self._event("response.output_item.done", output_index=at, item=item)
        kind = "response.incomplete" if response["status"] == "incomplete" else "response.completed"
        yield self._event(kind, response=response)

    def fail(self, response: dict, code: str | None, message: str):
        yield self._event("response.failed", response={
            **response, "status": "failed", "error": {"code": code or "server_error", "message": message}})
