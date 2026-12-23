"""Messages to the owner. Only the allowed user ever receives these."""
from __future__ import annotations

import html
import logging
import time

from telegram.constants import ParseMode
from telegram.error import TelegramError

from bot.src.config import ERROR_LOG
from bot.src.sender import NO_PREVIEW, DestinationLost, tg_call

log = logging.getLogger(__name__)
TAIL_CHARS = 2500


def log_tail(lines: int = 8) -> str:
    try:
        text = ERROR_LOG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.strip().splitlines()[-lines:])[-TAIL_CHARS:]


class Notifier:
    def __init__(self, bot, owner_id: int) -> None:
        self._bot = bot
        self._owner_id = owner_id
        self._last_sent: dict[str, float] = {}

    async def send(self, html_body: str, *, key: str | None = None, cooldown: float = 3600,
                   with_log_tail: bool = False) -> None:
        """Send to the owner's PM. With a key, the same key is sent at most once per cooldown."""
        if key:
            now = time.monotonic()
            last = self._last_sent.get(key)
            if last is not None and now - last < cooldown:
                return
            self._last_sent[key] = now
        text = html_body
        if with_log_tail:
            tail = log_tail()
            if tail:
                text += f"\n\nLast lines of logs/error.log:\n<pre>{html.escape(tail)}</pre>"
        try:
            # Paced and retried like every other send, so a cycle with many failing destinations cannot burst
            # messages into the owner's chat and run into Telegram's flood limit.
            await tg_call(lambda: self._bot.send_message(
                self._owner_id, text, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW),
                chat_id=self._owner_id)
        except (TelegramError, DestinationLost) as exc:
            log.warning("Could not notify the owner: %s", exc)
