"""Provider-neutral request/response contracts for the execution gateway.

Every app (AJ Assistant, Calibre, ...) speaks only these types. Provider
adapters translate them to and from each vendor's wire format.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Role = Literal["user", "assistant"]
Tier = Literal["auto", "fast", "standard", "smart"]
# "code": private source code. Its own class, so approving a company for code never approves it for personal data.
DataClass = Literal["personal", "non_personal", "code"]
# How hard the model thinks before it answers. None: the provider's default. Providers map it to their own
# control (Anthropic output_config.effort with adaptive thinking; OpenAI reasoning_effort).
# Which models may answer. "private": only companies rated private. "all": every company the app's own rule allows.
# "open": of those the app's rule allows, only models whose weights are published.
ModelPool = Literal["private", "all", "open"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]

MAX_TOOLS = 64
_TOOL_NAME = r"^[a-zA-Z0-9_-]{1,64}$"

MAX_MESSAGES = 200
MAX_CHARS = 400_000  # total prompt characters accepted per request


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolDef(_Strict):
    """A tool the model may call. `parameters` is a JSON Schema object for its arguments."""

    name: str = Field(pattern=_TOOL_NAME)
    description: str = Field(default="", max_length=4000)
    parameters: dict = Field(default_factory=lambda: {"type": "object", "properties": {}})

    @field_validator("parameters")
    @classmethod
    def _object_schema(cls, schema):
        if schema.get("type") != "object":
            raise ValueError("tool parameters must be a JSON Schema with type object")
        return schema


class ToolCall(_Strict):
    """The model asked for a tool. `id` links the call to its ToolResult."""

    id: str = Field(min_length=1, max_length=200)
    name: str = Field(pattern=_TOOL_NAME)
    arguments: dict = Field(default_factory=dict)


class ToolResult(_Strict):
    """What a tool returned, sent back in the next user turn."""

    call_id: str = Field(min_length=1, max_length=200)
    content: str = Field(default="", max_length=MAX_CHARS)
    is_error: bool = False


class Replay(_Strict):
    """A provider's own record of an assistant turn (thinking blocks with their signatures, text, tool calls), in
    its wire format. Echoed back unchanged when the next call goes to the same provider and model, so thinking
    carries across a tool loop; ignored by any other model, which rebuilds the turn from text and tool_calls."""

    provider: str
    model: str
    content: tuple[dict, ...] = ()


class Message(_Strict):
    role: Role
    content: str = Field(default="", max_length=MAX_CHARS)
    tool_calls: tuple[ToolCall, ...] = ()      # assistant turns only
    tool_results: tuple[ToolResult, ...] = ()  # user turns only
    replay: Replay | None = None               # assistant turns only

    @model_validator(mode="after")
    def _parts(self):
        if self.role == "user" and (self.tool_calls or self.replay is not None):
            raise ValueError("only an assistant turn carries tool_calls or replay")
        if self.role == "assistant" and self.tool_results:
            raise ValueError("only a user turn carries tool_results")
        if not self.content and not self.tool_calls and not self.tool_results:
            raise ValueError("a message needs content, tool_calls or tool_results")
        return self

    def chars(self) -> int:
        return (len(self.content) + sum(len(r.content) for r in self.tool_results)
                + sum(len(str(c.arguments)) for c in self.tool_calls))


class CompletionRequest(_Strict):
    """One model call. `data_class` decides which providers may see the content."""

    messages: tuple[Message, ...] = Field(min_length=1, max_length=MAX_MESSAGES)
    system: str | None = Field(default=None, max_length=MAX_CHARS)
    purpose: str = Field(default="general", pattern=r"^[a-z0-9_]{1,64}$")
    # Kind of work, from the routing taxonomy (aj_llm_layer.routing.tasks.FAMILIES), or
    # "auto" to let the Layer read the question. Evidence of which model is best is kept per family.
    task_family: str = "auto"
    strategy: Literal["best_value", "cost_efficient", "quality_first", "balanced", "latency_sensitive"] | None = None
    tier: Tier = "auto"  # "auto": the Layer reads the question and decides (understand.py)
    data_class: DataClass = "personal"  # fail safe: assume personal unless the app says otherwise
    max_tokens: int = Field(default=1024, ge=1, le=64_000)
    temperature: float | None = Field(default=None, ge=0, le=2)
    json_mode: bool = False
    timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    providers: tuple[str, ...] | None = Field(default=None, max_length=8)
    model: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9._:/@~+-]{1,200}$")
    # Native tool calling: the model answers in prose or asks for tools; see docs/GATEWAY.md.
    tools: tuple[ToolDef, ...] = Field(default=(), max_length=MAX_TOOLS)
    tool_choice: Literal["auto", "none"] = "auto"
    effort: Effort | None = None
    # The user's choice, passed on by the app. None: the app's own rule (AJ_LLM_APP_MODELS), which no choice can widen.
    model_pool: ModelPool | None = None
    # Set by the gateway when the choice is "open", because it then settles `model_pool` to the app's "all" or "private".
    open_only: bool = False

    # Set by the gateway for /v1/responses, whose conversation can be longer than what is copied here for routing.
    input_chars: int = Field(default=0, ge=0)

    @property
    def wants_open(self) -> bool:
        return self.open_only or self.model_pool == "open"

    @model_validator(mode="after")
    def _pinned_model(self):
        if self.model is not None and (not self.providers or len(self.providers) != 1):
            raise ValueError("an explicit model needs exactly one provider in `providers`")
        return self

    @model_validator(mode="after")
    def _tools(self):
        names = [t.name for t in self.tools]
        if len(names) != len(set(names)):
            raise ValueError("tool names must be unique")
        if self.tools and self.json_mode:
            raise ValueError("json_mode and tools can't be combined: the model answers in prose with tools")
        asked = {c.id for m in self.messages for c in m.tool_calls}
        for m in self.messages:
            for r in m.tool_results:
                if r.call_id not in asked:
                    raise ValueError("a tool result answers no earlier tool call")
        return self

    @field_validator("task_family")
    @classmethod
    def _family(cls, family):
        from ..routing.tasks import FAMILIES
        if family != "auto" and family not in FAMILIES:
            raise ValueError(f"unknown task_family; use auto or one of: {', '.join(sorted(FAMILIES))}")
        return family

    @field_validator("messages")
    @classmethod
    def _shape(cls, messages):
        if messages[-1].role != "user":
            raise ValueError("last message must be from the user")
        total = sum(m.chars() for m in messages)
        if total > MAX_CHARS:
            raise ValueError("prompt too large")
        return messages


class Usage(_Strict):
    input_tokens: int = 0
    output_tokens: int = 0
    # How many of the input tokens the company had kept from earlier calls and bills at its lower price. Left out of
    # what apps receive, because an app holding an older copy of this class refuses fields it doesn't know.
    cached_tokens: int = Field(default=0, exclude=True)
    # Anthropic only: input tokens it stored for the next call, billed at a quarter more. Left out for the same reason.
    stored_tokens: int = Field(default=0, exclude=True)


class Attempt(_Strict):
    """Content-free record of one provider attempt (safe to log and return)."""

    provider: str
    model: str
    outcome: str  # "ok" or an ErrorKind value, or "skipped:<reason>"
    latency_ms: int = 0
    # Where we hold two accounts at a company: which one this was (1 or 2), and any that turned the call down first, with
    # why. For the owner's call log; left out of what apps receive, because an older copy of this class refuses new fields.
    account: int = Field(default=0, exclude=True)
    refused: tuple[tuple[int, str], ...] = Field(default=(), exclude=True)


class CompletionResult(_Strict):
    text: str
    tool_calls: tuple[ToolCall, ...] = ()   # finish_reason "tool_calls": run them, send ToolResults back
    replay: Replay | None = None            # put on the assistant Message you send back (keeps thinking)
    provider: str
    model: str
    finish_reason: str
    usage: Usage
    cost_usd: float | None
    latency_ms: int
    fallback_used: bool
    attempts: tuple[Attempt, ...]
    call_id: str = ""        # send to POST /v1/feedback to grade this answer
    task_family: str = ""    # the family used (the app's label, or what the Layer read)
    tier: str = ""           # the tier used
    understanding: dict = {} # how the family/tier were decided: source, confidence, rule names
    selection: str = ""      # why this model: proven | untested | explore | stronger_tier | ...


class StreamEvent(_Strict):
    """One event of a streamed completion (POST /v1/complete/stream, Gateway.stream, LLMClient.stream).

    text      a piece of the answer, in order
    thinking  the model is thinking (no content: providers don't return raw reasoning)
    tool_call the model asked for a tool (arrives whole, once its arguments are complete)
    done      the end: `result` is the same CompletionResult /v1/complete returns
    error     the call failed: `error` is an ErrorKind value; after text was sent, no other model is tried
    """

    type: Literal["text", "thinking", "tool_call", "done", "error"]
    text: str = ""
    tool_call: ToolCall | None = None
    result: CompletionResult | None = None
    error: str = ""
    attempts: tuple[Attempt, ...] = ()
