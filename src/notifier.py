"""Telegram & local markdown notifier for Instahyre Assistant."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import requests

logger = logging.getLogger("instahyre_notifier")


class Notifier:
    def __init__(self, bot_token: str | None = None, chat_id: str | None = None, reports_dir: str | Path = "data/reports") -> None:
        self.bot_token = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        self.reports_dir = Path(reports_dir)
        self.reports_dir.mkdir(parents=True, exist_ok=True)

    def send_message(self, text: str) -> bool:
        if not self.bot_token or not self.chat_id:
            return False
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{self.bot_token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text[:3900], "disable_web_page_preview": True},
                timeout=15,
            )
            return r.status_code == 200
        except Exception as exc:
            logger.error("Telegram send error: %s", exc)
            return False

    def send_urgent_alert(self, title: str, message: str) -> bool:
        return self.send_message(f"🚨 *[INSTAHYRE ALERT] {title}*\n\n{message}")

    def send_evening_briefing(self, report_md: str, report_date: str) -> tuple[bool, Path]:
        p = self.reports_dir / f"report_{report_date}.md"
        p.write_text(report_md, encoding="utf-8")
        return self.send_message(report_md), p
