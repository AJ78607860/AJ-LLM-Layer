"""Reading AJ_LLM_GATEWAY_KEYS (`app:key,app:key`) without ever repeating a key.

A malformed entry is skipped with a reason and the other apps keep working. The reason names the app only when
the text before the colon really reads like an app name. If someone pastes a key on its own, or swaps the two
round, that text could be the key itself, so the entry is called "entry 3" instead.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

MIN_KEY_CHARS = 32

# Words, with at most two digits at the end: `aj_assistant`, `caliber-qa`, `sandbox2`. Random key text has digits
# or capitals mixed through it, so it never passes.
_APP_NAME = re.compile(r"^(?=.{1,31}$)[a-z]+(?:[_-][a-z]+)*[0-9]{0,2}$")


@dataclass(frozen=True)
class SkippedEntry:
    entry: int           # position in the list, from 1
    app: str | None      # None when the text can't be shown safely
    why: str

    @property
    def label(self) -> str:
        return f"entry {self.entry}" + (f", {self.app}" if self.app else "")


def parse_app_keys(raw: str | None) -> tuple[dict[str, str], tuple[SkippedEntry, ...]]:
    """The working keys by app, and what was skipped and why."""
    keys: dict[str, str] = {}
    skipped: list[SkippedEntry] = []
    for n, entry in enumerate((raw or "").split(","), 1):
        entry = entry.strip()
        if not entry:
            continue
        app, sep, key = entry.partition(":")
        app = app.strip()
        why = ("no `app:` before the key" if not (sep and app) else
               "the app name is as long as a key, so the two may be swapped" if len(app) >= MIN_KEY_CHARS else
               f"key shorter than {MIN_KEY_CHARS} characters" if len(key) < MIN_KEY_CHARS else
               "key has a character that isn't plain ASCII" if not key.isascii() else
               "key has a space or line break in it" if any(c.isspace() for c in key) else
               "the same app is listed twice" if app in keys else "")
        if why:
            skipped.append(SkippedEntry(n, app if sep and _APP_NAME.match(app) else None, why))
        else:
            keys[app] = key
    return keys, tuple(skipped)


def skipped_app(raw: str | None, supplied: str) -> str | None:
    """The app whose skipped entry holds exactly this key. It still can't sign in: this only says whose failed
    sign-in it was, so the dashboard can name the app whose entry needs fixing."""
    found = None
    names = {e.entry: e.app for e in parse_app_keys(raw)[1] if e.app}
    for n, entry in enumerate((raw or "").split(","), 1):
        key = entry.strip().partition(":")[2]
        if n in names and key and secrets.compare_digest(key.encode(), supplied.encode()):
            found = found or names[n]
    return found
