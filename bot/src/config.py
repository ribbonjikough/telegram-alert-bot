"""Settings and fixed constants. Secrets come only from .env, nothing is hardcoded."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOG_DIR = ROOT / "logs"
ERROR_LOG = LOG_DIR / "error.log"

TWEETS_PER_CHECK = 15          # how many recent posts are read per account per check
FIRST_RUN_POST_COUNT = 10      # first check of a new account posts only this many latest posts
SKIP_PINNED = True             # flip to False to treat the pinned post like any other post
MAX_EXPANDED_URL_LEN = 100     # longer expanded links fall back to the t.co link
ACCOUNT_DELAY_SECONDS = 3      # pause between two accounts to stay polite to X
FIRST_CHECK_DELAY_SECONDS = 5  # the first check runs right after startup, then every interval
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # Telegram bot upload limit
CHUNK_LIMIT = 3800             # per-message text budget, margin under Telegram's 4096 limit
ERROR_NOTIFY_COOLDOWN = 6 * 3600     # same scrape error is sent to the owner at most this often
OWNER_PM_TITLE = "Personal PM"
DANBOORU_PAGES = 5            # pages read per Danbooru search, on the first run and on every check
DANBOORU_PAGE_LIMIT = 20      # posts per page
DANBOORU_PAGE_PAUSE = 1.0     # seconds between two page requests
DANBOORU_MAX_TAGS = 3         # tags per search link
DANBOORU_MAX_CONCURRENT = 2   # Danbooru requests that may run at the same time across all destinations
NORMAL_X_TABS = 3             # Chromium tabs reading X at the same time in normal mode (lite mode uses 1)


class ConfigError(RuntimeError):
    """Raised when .env is incomplete or invalid."""


@dataclass(frozen=True)
class Settings:
    token: str
    allowed_user_id: int
    check_interval: int
    cookies_path: Path
    db_path: Path
    danbooru_username: str = ""
    danbooru_api_key: str = ""
    x_max_tabs: int = NORMAL_X_TABS


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value or value.startswith("YOUR_"):
        raise ConfigError(f"{name} is not set. Open .env and fill it in (see .env.example).")
    return value


def _optional(name: str) -> str:
    value = os.getenv(name, "").strip()
    return "" if value.startswith("YOUR_") else value


def resolve_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def load_settings() -> Settings:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    token = _required("TELEGRAM_BOT_TOKEN")
    try:
        allowed = int(_required("ALLOWED_USER_ID"))
    except ValueError:
        raise ConfigError("ALLOWED_USER_ID must be a number.") from None
    try:
        interval = int(os.getenv("CHECK_INTERVAL_SECONDS", "3600"))
    except ValueError:
        raise ConfigError("CHECK_INTERVAL_SECONDS must be a number.") from None
    if interval < 60:
        raise ConfigError("CHECK_INTERVAL_SECONDS must be at least 60.")
    try:
        tabs = int(os.getenv("X_MAX_TABS", str(NORMAL_X_TABS)) or NORMAL_X_TABS)
    except ValueError:
        raise ConfigError("X_MAX_TABS must be a number from 1 to 3.") from None
    if not 1 <= tabs <= 3:
        raise ConfigError("X_MAX_TABS must be a number from 1 to 3.")
    return Settings(
        token=token,
        allowed_user_id=allowed,
        check_interval=interval,
        cookies_path=resolve_path(os.getenv("COOKIES_FILE_PATH", "cookies.txt")),
        db_path=resolve_path(os.getenv("DB_PATH", "bot_memory.db")),
        danbooru_username=_optional("DANBOORU_USERNAME"),
        danbooru_api_key=_optional("DANBOORU_API_KEY"),
        x_max_tabs=tabs,
    )
