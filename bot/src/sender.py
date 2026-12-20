"""Telegram sending with retries and error classification."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from pathlib import Path

from telegram import LinkPreviewOptions, ReplyParameters
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

from bot.src.models import Prepared

log = logging.getLogger(__name__)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
LINK_PREVIEW_ON = LinkPreviewOptions(is_disabled=False)
UPLOAD_TIMEOUTS = {"read_timeout": 120, "write_timeout": 120, "connect_timeout": 30, "pool_timeout": 30}
# BadRequest texts that mean the bot can no longer post in the chat.
LOST_MARKERS = (
    "chat not found", "bot was kicked", "bot is not a member", "not enough rights", "have no rights",
    "need administrator rights", "chat_write_forbidden", "bot was blocked", "user is deactivated",
)


class DestinationLost(Exception):
    """The bot was removed from the chat, blocked, or lost the right to post there."""


def _seconds(value) -> float:
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


# Telegram's documented limits: about one message per second in a chat, and 20 per minute in a group (channels count
# as groups). Every photo, video and text is a message. Spacing sends just outside those limits keeps the bot away from
# the flood limit (HTTP 429), which would otherwise stall it for tens of seconds.
PRIVATE_INTERVAL = 1.1
GROUP_INTERVAL = 3.1
_next_slot: dict[int, float] = {}


async def pace(chat_id: int) -> None:
    """Wait until this chat may receive another message. Groups and channels have negative ids."""
    interval = GROUP_INTERVAL if chat_id < 0 else PRIVATE_INTERVAL
    now = time.monotonic()
    slot = max(_next_slot.get(chat_id, 0.0), now)
    _next_slot[chat_id] = slot + interval
    if slot > now:
        await asyncio.sleep(slot - now)


async def tg_call(factory, attempts: int = 4, chat_id: int | None = None):
    """Run a Telegram call and retry transient failures.

    RetryAfter (429) waits as told. With chat_id every attempt is paced (see pace), and a 429 holds back the whole
    chat for the time Telegram asks. TimedOut and other NetworkError (including 5xx) back off and retry.
    Forbidden (403) and rights-related BadRequest (400) raise DestinationLost. ChatMigrated, InvalidToken,
    Conflict and other BadRequest errors are not handled here and propagate to the caller.
    """
    delay = 2.0
    for attempt in range(1, attempts + 1):
        try:
            if chat_id is not None:
                await pace(chat_id)
            return await factory()
        except RetryAfter as exc:
            if attempt == attempts:
                raise
            wait = _seconds(exc.retry_after) + 1
            log.warning("Telegram flood limit (429): waiting %.0f s%s", wait,
                        f" for chat {chat_id}" if chat_id is not None else "")
            if chat_id is None:
                await asyncio.sleep(wait)
            else:  # the next attempt, and every other message to this chat, waits inside pace()
                _next_slot[chat_id] = max(_next_slot.get(chat_id, 0.0), time.monotonic() + wait)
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

    return await tg_call(go, chat_id=chat_id)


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
    preview = LINK_PREVIEW_ON if prepared.link_preview else NO_PREVIEW
    for index, body in enumerate(prepared.messages):
        reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if (index == 0 and reply_to) else None
        await tg_call(lambda b=body, r=reply: bot.send_message(
            chat_id, b, parse_mode=ParseMode.HTML, link_preview_options=preview, reply_parameters=r), chat_id=chat_id)
