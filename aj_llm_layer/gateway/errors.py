"""Normalised provider failures. The kind decides whether the gateway falls back."""
from __future__ import annotations

from enum import Enum


class ErrorKind(str, Enum):
    QUOTA = "quota"              # out of credits / billing hard limit
    RATE_LIMIT = "rate_limit"    # 429 that will clear on its own
    AUTH = "auth"                # bad or missing API key
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"  # 5xx, overloaded, network failure
    BAD_REQUEST = "bad_request"  # our request is wrong; another provider won't help
    REFUSED = "refused"          # content policy refusal
    NOT_CONFIGURED = "not_configured"
    TOO_COSTLY = "too_costly"    # this one call could cost more than the company allows at once; smaller ones still work
    APP_LIMIT = "app_limit"      # the app has used its own weekly limit (app_limits.py); no company was asked


# Failures where trying the next provider is worthwhile.
FALLBACK_KINDS = frozenset({ErrorKind.QUOTA, ErrorKind.RATE_LIMIT, ErrorKind.AUTH,
                            ErrorKind.TIMEOUT, ErrorKind.UNAVAILABLE, ErrorKind.NOT_CONFIGURED,
                            ErrorKind.TOO_COSTLY})
# Failures worth one quick retry on the same provider before moving on.
RETRY_KINDS = frozenset({ErrorKind.TIMEOUT, ErrorKind.UNAVAILABLE})
# Failures that say something about the model itself. The others are about our account (credit, key, limits) or the
# request, and must not count against a model's record.
MODEL_FAULTS = frozenset({ErrorKind.TIMEOUT, ErrorKind.UNAVAILABLE, ErrorKind.NOT_CONFIGURED})
# Benching durations for quota/auth/rate-limit failures live in health.py.


class ProviderError(Exception):
    """Raised by adapters. `detail` is a short fixed phrase, never provider text or content."""

    def __init__(self, kind: ErrorKind, provider: str, detail: str = "", status: int | None = None):
        self.kind = kind
        self.retry_after: float | None = None   # seconds the provider asked us to wait, where it said
        self.account = 0                        # which of our two accounts there failed: 1 or 2. 0 when we have one
        self.refused: tuple[tuple[int, str], ...] = ()   # accounts that turned the call down before it, and why
        self.provider = provider
        self.detail = detail
        self.status = status
        super().__init__(f"{provider}: {kind.value}{' (' + detail + ')' if detail else ''}")


class GatewayError(Exception):
    """No provider produced an answer. Carries the content-free attempt trail."""

    def __init__(self, kind: ErrorKind, attempts: tuple, message: str, *, retry_after: float | None = None):
        self.kind = kind
        self.retry_after = retry_after          # seconds after which trying again makes sense, where we know
        self.attempts = attempts
        super().__init__(message)
