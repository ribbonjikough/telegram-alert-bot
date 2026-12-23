"""Entry point: python -m bot.src.main"""
from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import replace

from telegram import BotCommand
from telegram.error import InvalidToken
from telegram.ext import Application, ContextTypes

from bot.src.checker import Checker
from bot.src.cli import parse_mode, resolve_x_tabs
from bot.src.config import FIRST_CHECK_DELAY_SECONDS, ConfigError, load_settings
from bot.src.db import Database
from bot.src.handlers import register
from bot.src.logging_setup import setup_logging
from bot.src.notify import Notifier

log = logging.getLogger("main")

COMMANDS = [
    BotCommand("group", "Choose or configure a group"),
    BotCommand("channel", "Choose or configure a channel"),
    BotCommand("group_list", "List saved groups and channels"),
    BotCommand("add", "Subscribe to an X account or a Danbooru search"),
    BotCommand("remove", "Remove a subscription"),
    BotCommand("list", "Show subscriptions"),
    BotCommand("check", "Check all feeds now"),
    BotCommand("cancel", "Back to the private chat"),
]


def _ignore_connection_reset(loop, context: dict) -> None:
    """Windows' proactor loop logs WinError 10053 or 10054 when a peer closes a socket first, for example an
    HTTP connection at the end of a check. It is harmless, so only that case is hidden; everything else is
    reported as usual."""
    exc = context.get("exception")
    if isinstance(exc, (ConnectionAbortedError, ConnectionResetError)) and \
            "_call_connection_lost" in str(context.get("message", "")):
        log.debug("Ignored a closed connection: %s", exc)
        return
    loop.default_exception_handler(context)


async def post_init(app: Application) -> None:
    asyncio.get_running_loop().set_exception_handler(_ignore_connection_reset)
    settings = app.bot_data["settings"]
    db = Database(settings.db_path)
    await db.connect()
    notifier = Notifier(app.bot, settings.allowed_user_id)
    app.bot_data.update(db=db, notifier=notifier, checker=Checker(app.bot, db, settings, notifier))
    try:
        me = await app.bot.get_me()
        await app.bot.set_my_commands(COMMANDS)
    except InvalidToken:
        log.critical("Telegram rejected TELEGRAM_BOT_TOKEN. Check the value in .env.")
        raise SystemExit(1) from None
    log.success("Bot started as @%s, checking every %d seconds, %s mode (%d X tab%s at a time)", me.username,
                settings.check_interval, "lite" if settings.x_max_tabs == 1 else "normal", settings.x_max_tabs,
                "" if settings.x_max_tabs == 1 else "s")


async def post_shutdown(app: Application) -> None:
    db = app.bot_data.get("db")
    if db is not None:
        await db.close()
    log.info("Bot stopped")


async def scheduled_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    checker = context.application.bot_data["checker"]
    if checker.lock.locked():
        log.warning("The previous check is still running; skipping this scheduled run")
        return
    await checker.run()


def main() -> None:
    mode = parse_mode()  # --lite or --mode lite: one X tab; normal (default): several
    setup_logging()
    try:
        settings = load_settings()
    except ConfigError as exc:
        log.critical("%s", exc)
        sys.exit(1)
    settings = replace(settings, x_max_tabs=resolve_x_tabs(mode, settings.x_max_tabs))
    app = Application.builder().token(settings.token).post_init(post_init).post_shutdown(post_shutdown).build()
    app.bot_data["settings"] = settings
    register(app)
    if app.job_queue is None:
        log.critical('JobQueue is unavailable. Install the extra: pip install "python-telegram-bot[job-queue]"')
        sys.exit(1)
    app.job_queue.run_repeating(scheduled_check, interval=settings.check_interval,
                                first=FIRST_CHECK_DELAY_SECONDS, name="check")
    try:
        app.run_polling(allowed_updates=["message", "callback_query", "my_chat_member"])
    except KeyboardInterrupt:
        # On Windows Ctrl+C can reach us while python-telegram-bot is already shutting down.
        # That is a normal way to stop the bot, so it is not reported as an error.
        log.info("Stopped with Ctrl+C")
    sys.exit(0)


if __name__ == "__main__":
    main()
