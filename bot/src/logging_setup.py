"""Console logging is coloured per level; log files are plain text."""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from bot.src.config import ERROR_LOG, LOG_DIR

SUCCESS = 25
logging.addLevelName(SUCCESS, "SUCCESS")
logging.Logger.success = lambda self, msg, *a, **k: self.log(SUCCESS, msg, *a, **k)

COLORS = {
    logging.DEBUG: "\033[36m",       # Cyan
    logging.INFO: "\033[34m",        # Dark Blue
    SUCCESS: "\033[32m",             # Green
    logging.WARNING: "\033[33m",     # Yellow
    logging.ERROR: "\033[31m",       # Red
    logging.CRITICAL: "\033[1;35m",  # Bold Magenta
}
RESET = "\033[0m"
LINE_FORMAT = "%(asctime)s | %(levelname)-7s | %(message)s"
# httpx logs full request URLs at INFO, and Telegram URLs contain the bot token.
NOISY_LOGGERS = ("httpx", "httpcore", "telegram", "apscheduler", "asyncio", "hpack")


class ColorFormatter(logging.Formatter):
    """Colours the timestamp and the level name. The message after them keeps the terminal's normal colour."""

    _message = logging.Formatter("%(message)s")  # message plus traceback, if any

    def format(self, record: logging.LogRecord) -> str:
        head = f"{self.formatTime(record)} | {record.levelname:<7}"
        return f"{COLORS.get(record.levelno, '')}{head}{RESET} | {self._message.format(record)}"


def setup_logging() -> None:
    root = logging.getLogger()
    if getattr(root, "_xfeed_configured", False):
        return
    if os.name == "nt":
        os.system("")  # enables ANSI colours in the Windows console
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(ColorFormatter(LINE_FORMAT))

    plain = logging.Formatter(LINE_FORMAT)
    normal = RotatingFileHandler(LOG_DIR / "bot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    normal.setFormatter(plain)
    normal.setLevel(logging.INFO)
    errors = RotatingFileHandler(ERROR_LOG, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    errors.setFormatter(plain)
    errors.setLevel(logging.ERROR)

    root.setLevel(logging.INFO)
    for handler in (console, normal, errors):
        root.addHandler(handler)
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    root._xfeed_configured = True
