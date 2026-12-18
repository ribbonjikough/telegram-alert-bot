"""Telegram sending with retries and error classification."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from telegram import LinkPreviewOptions, ReplyParameters
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

log = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
UPLOAD_TIMEOUTS = {"read_timeout": 120, "write_timeout": 120, "connect_timeout": 30, "pool_timeout": 30}
# BadRequest texts that mean the bot can no longer post in the chat.
LOST_MARKERS = (
    "chat not found", "bot was kicked", "bot is not a member", "not enough rights", "have no rights",
    "need administrator rights", "chat_write_forbidden", "bot was blocked", "user is deactivated",
)


class DestinationLost(Exception):
    """The bot was removed from the chat, blocked, or lost the right to post there."""


@dataclass
class Prepared:
    """One tweet ready to send: downloaded media in order, then the text message(s)."""
    media: list = field(default_factory=list)     # list of (kind, Path)
    messages: list = field(default_factory=list)  # HTML strings


def _seconds(value) -> float:
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


async def tg_call(factory, attempts: int = 4):
    """Run a Telegram call and retry transient failures.

    RetryAfter (429) waits as told. TimedOut and other NetworkError (including 5xx) back off and retry.
    Forbidden (403) and rights-related BadRequest (400) raise DestinationLost. ChatMigrated, InvalidToken,
    Conflict and other BadRequest errors are not handled here and propagate to the caller.
    """
    delay = 2.0
    for attempt in range(1, attempts + 1):
        try:
            return await factory()
        except RetryAfter as exc:
            if attempt == attempts:
                raise
            wait = _seconds(exc.retry_after) + 1
            log.warning("Telegram flood limit (429): waiting %.0f s", wait)
            await asyncio.sleep(wait)
        except Forbidden as exc:
            raise DestinationLost(str(exc)) from exc
        except BadRequest as exc:  # must come before NetworkError, BadRequest is a subclass of it
            if any(marker in str(exc).lower() for marker in LOST_MARKERS):
                raise DestinationLost(str(exc)) from exc
            raise
        except (TimedOut, NetworkError) as exc:
            if attempt == attempts:
                raise
            log.warning("Network problem talking to Telegram (%s); retry %d/%d in %.0f s",
                        exc, attempt, attempts - 1, delay)
            await asyncio.sleep(delay)
            delay *= 2


async def _send_file(bot, chat_id: int, kind: str, path: Path):
    async def go():
        with open(path, "rb") as fh:
            if kind == "photo":
                return await bot.send_photo(chat_id, fh, **UPLOAD_TIMEOUTS)
            if kind == "video":
                return await bot.send_video(chat_id, fh, supports_streaming=True, **UPLOAD_TIMEOUTS)
            return await bot.send_document(chat_id, fh, **UPLOAD_TIMEOUTS)

    return await tg_call(go)


async def send_prepared(bot, chat_id: int, prepared: Prepared) -> None:
    """Media as single messages in order, then the text.

    The first text message is a Telegram reply to the media message sent right before it (like
    FeedReaderBot); further text messages of a long tweet are plain messages. A media file Telegram
    rejects is retried as a document, then skipped.
    """
    reply_to = None
    for kind, path in prepared.media:
        sent = None
        try:
            sent = await _send_file(bot, chat_id, kind, path)
        except BadRequest as exc:
            log.warning("Telegram rejected a %s (%s); retrying it as a document", kind, exc)
            try:
                sent = await _send_file(bot, chat_id, "document", path)
            except BadRequest as exc2:
                log.warning("Telegram rejected the document too (%s); skipping this media file", exc2)
        if sent is not None:
            reply_to = sent.message_id
    for index, body in enumerate(prepared.messages):
        reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if (index == 0 and reply_to) else None
        await tg_call(lambda b=body, r=reply: bot.send_message(
            chat_id, b, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW, reply_parameters=r))
