"""xAI (Grok) adapter: xAI's Chat Completions API has OpenAI's shape, with three differences handled here."""
from __future__ import annotations

from ..errors import ErrorKind, ProviderError
from ..types import Usage
from .base import cached_tokens, generic_status
from .openai import OpenAIProvider

NAME = "xai"
DEFAULT_BASE_URL = "https://api.x.ai/v1"


def classify(status: int, payload: dict) -> ProviderError:
    """xAI puts its explanation in `error` as plain text, or in OpenAI's nested shape."""
    error = payload.get("error")
    if isinstance(error, dict):
        text = f"{error.get('code') or ''} {error.get('message') or ''}"
    else:
        text = f"{payload.get('code') or ''} {error or ''}"
    text = text.lower()
    if status == 402 or status in (403, 429) and any(word in text for word in ("credit", "spending limit", "quota", "billing")):
        return ProviderError(ErrorKind.QUOTA, NAME, "out of credits", status)
    if status == 404:
        return ProviderError(ErrorKind.NOT_CONFIGURED, NAME, "model not found", status)
    if status == 400 and "api key" in text:
        return ProviderError(ErrorKind.AUTH, NAME, "authentication failed", status)
    return generic_status(NAME, status)


class XAIProvider(OpenAIProvider):
    name = NAME
    classify = staticmethod(classify)
    efforts = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}

    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE_URL, client=None):
        super().__init__(api_key, base_url=base_url, client=client)

    @staticmethod
    def usage(raw: dict) -> Usage:
        """xAI may count reasoning beside `completion_tokens`, not inside it. It is billed as output either way, so
        take whichever is larger: the reported count, or everything in the total that wasn't the prompt."""
        prompt, completion = int(raw.get("prompt_tokens") or 0), int(raw.get("completion_tokens") or 0)
        return Usage(input_tokens=prompt, output_tokens=max(completion, int(raw.get("total_tokens") or 0) - prompt), cached_tokens=cached_tokens(raw))
