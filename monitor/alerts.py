"""Telegram notifications."""
from __future__ import annotations

import html
import logging
import os
import time

import httpx

log = logging.getLogger(__name__)
TELEGRAM_API = os.getenv("TELEGRAM_API_URL", "https://api.telegram.org").rstrip("/")


class TelegramNotifier:
    def __init__(
        self,
        token: str | None,
        chat_id: str | None,
        transport: httpx.BaseTransport | None = None,
        retries: int = 3,
    ) -> None:
        self.token = token
        self.chat_id = chat_id
        self.enabled = bool(token and chat_id)
        self._transport = transport
        self._retries = retries

    def send(self, text: str) -> bool:
        """Send an HTML-formatted message. Returns True on success. Never raises."""
        if not self.enabled:
            log.info("Telegram not configured; alert only logged: %s", text.replace("\n", " | "))
            return False
        url = f"{TELEGRAM_API}/bot{self.token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(1, self._retries + 1):
            try:
                with httpx.Client(timeout=10, transport=self._transport) as client:
                    response = client.post(url, json=payload)
                if response.status_code == 200:
                    return True
                log.warning(
                    "Telegram returned %s (attempt %d/%d): %s",
                    response.status_code, attempt, self._retries, response.text[:200],
                )
                if response.status_code in (400, 401, 403, 404):
                    return False  # bad token / chat id: retrying will not help
            except httpx.HTTPError as exc:
                log.warning("Telegram request failed (attempt %d/%d): %s",
                            attempt, self._retries, type(exc).__name__)
            if attempt < self._retries:
                time.sleep(2**attempt)
        return False

    # ---- message builders ----------------------------------------------------------------
    def notify_down(self, name: str, url: str, error: str | None, failures: int) -> bool:
        return self.send(
            "🔴 <b>DOWN</b>: {name}\n{url}\nReason: {error}\nFailed checks in a row: {n}".format(
                name=html.escape(name), url=html.escape(url),
                error=html.escape(error or "unknown"), n=failures,
            )
        )

    def notify_recovered(self, name: str, url: str, downtime_seconds: float) -> bool:
        return self.send(
            f"🟢 <b>RECOVERED</b>: {html.escape(name)}\n{html.escape(url)}\n"
            f"Downtime: {format_duration(downtime_seconds)}"
        )

    def notify_ssl(self, name: str, url: str, days_left: int) -> bool:
        return self.send(
            f"⚠️ <b>SSL certificate expiring</b>: {html.escape(name)}\n{html.escape(url)}\nDays left: {days_left}"
        )


def format_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)
