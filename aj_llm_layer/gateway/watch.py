"""Watches another copy of the Layer from outside, because a service that is down can't say so itself.

`AJ_LLM_WATCH_URLS` holds the addresses of the other copies, such as production's on staging and staging's on
production. A thread asks each one's `/readyz` every two minutes. Two bad answers in a row send one alert to
`AJ_LLM_ALERT_URL`, and the first good one afterwards sends another. It is free: no model is asked.

What it remembers is this process's own, so a restart while the other copy is down can repeat an alert.
"""
from __future__ import annotations

import logging
import os
import threading
from urllib.parse import urlsplit

import httpx

from .brain_settings import BrainSettings

log = logging.getLogger("aj.llm_layer.gateway.watch")
EVERY = 120.0       # seconds
IN_A_ROW = 2        # bad answers before the owner is told: one alone is often a passing network fault
PARTS = {"keys": "no app key is set", "companies": "no AI company can take a call",
         "personal": "no company approved for personal data can take a call", "history": "the history store is away",
         "brain": "the brain has stopped"}


def addresses(env: dict[str, str]) -> list[str]:
    """Only an address over https (its path is ignored). Anything else is left out and logged without being shown."""
    out = []
    for raw in filter(None, map(str.strip, (env.get("AJ_LLM_WATCH_URLS") or "").split(","))):
        try:
            parts = urlsplit(raw)
            good = parts.scheme == "https" and parts.hostname and not parts.username and parts.port != 0   # a bad port raises
        except ValueError:
            good = False
        if good:
            out.append(f"https://{parts.netloc}")
        else:
            log.warning("AJ_LLM_WATCH_URLS: an entry isn't an https:// address, so it isn't watched")
    return list(dict.fromkeys(out))


class Watch:
    def __init__(self, urls: list[str], alert_url: str, client: httpx.Client | None = None):
        self.urls, self.alert_url = urls, alert_url
        self.client = client or httpx.Client()
        self._bad = dict.fromkeys(urls, 0)
        self._told: dict[str, str] = {}         # address -> the trouble the owner was told about

    def run(self, stop: threading.Event) -> None:
        while not stop.wait(EVERY):
            self.round()

    def round(self) -> None:
        for url in self.urls:
            try:
                self._look(url)
            except Exception as exc:  # noqa: BLE001 - one bad round must not end the watch
                log.warning("watch_failed error=%s", type(exc).__name__)

    def _look(self, url: str) -> None:
        trouble, name = self.trouble(url), urlsplit(url).hostname
        self._bad[url] = self._bad[url] + 1 if trouble else 0
        if trouble and self._bad[url] >= IN_A_ROW and self._told.get(url) != trouble:
            log.warning("watched_copy_in_trouble name=%s", name)
            if self._send(f"{name} {trouble}"):
                self._told[url] = trouble
        elif not trouble and url in self._told and self._send(f"{name} is working again."):
            del self._told[url]

    def trouble(self, url: str) -> str:
        """What is wrong, in words for the owner; "" when nothing is."""
        try:
            response = self.client.get(url + "/readyz", timeout=20)
        except httpx.HTTPError:
            return "isn't answering at all. Apps that use it get no AI answers unless they have a backup."
        try:
            said = response.json()
            status, parts = said.get("status"), said.get("parts")
        except (ValueError, AttributeError):
            status, parts = None, None
        if status == "ready":
            return ""
        if status not in ("degraded", "not_ready") or not isinstance(parts, dict):
            return f"answers, but not as AJ-LLM should (HTTP {response.status_code})."
        down = ", ".join(text for part, text in PARTS.items() if parts.get(part, "ok") != "ok")
        return ("can answer calls, but " if status == "degraded" else "can't answer calls: ") + down + "."

    def _send(self, text: str) -> bool:
        try:
            if self.client.post(self.alert_url, json={"text": "AJ-LLM watch: " + text}, timeout=10).is_success:
                return True
        except httpx.HTTPError:
            pass
        log.warning("alert_not_delivered")      # tried again next round
        return False


def start(stop: threading.Event) -> None:
    env = dict(os.environ)
    urls, alert_url = addresses(env), BrainSettings.from_env(env).alert_url
    if not urls:
        return
    if not alert_url:
        log.warning("AJ_LLM_WATCH_URLS needs AJ_LLM_ALERT_URL: nothing is watched")
        return
    threading.Thread(target=Watch(urls, alert_url).run, args=(stop,), name="aj-llm-watch", daemon=True).start()
