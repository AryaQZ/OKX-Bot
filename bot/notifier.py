from __future__ import annotations

import logging

import requests

from .config import env, okx_demo

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, cfg):
        self.token, self.chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
        self.enabled = bool(cfg.telegram.enabled and self.token and self.chat)
        self.prefix = "🧪 [DEMO] " if okx_demo(cfg) else ""

    def send(self, text: str) -> None:
        text = self.prefix + text
        log.info(text.replace("\n", " | "))
        if not self.enabled:
            return
        try:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                              json={"chat_id": self.chat, "text": text}, timeout=10)
            if not r.ok:
                log.warning("Telegram ditolak (%s): %s", r.status_code, r.text[:200])
        except Exception as e:  # noqa: BLE001
            # Pesan error requests memuat URL lengkap (berisi token bot) -> sensor sebelum masuk log
            log.warning("Telegram gagal: %s", str(e).replace(self.token, "<TOKEN>"))
