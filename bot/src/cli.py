"""Command line options of the bot: normal mode (several X tabs) or lite mode (one X tab)."""
from __future__ import annotations

import argparse

from bot.src.config import NORMAL_X_TABS


def parse_mode(argv: list[str] | None = None) -> str | None:
    """'lite', 'normal' or None when no flag was given (then X_MAX_TABS in .env decides)."""
    parser = argparse.ArgumentParser(
        prog="python -m bot.src.main",
        description="Telegram feed reader bot. Danbooru and Telegram work in parallel in both modes.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--lite", action="store_true",
                       help="lite mode: one Chromium tab on X at a time (less RAM, gentler on X)")
    group.add_argument("--mode", choices=("normal", "lite"),
                       help="normal: several Chromium tabs on X at once (default); lite: one tab")
    args = parser.parse_args(argv)
    return "lite" if args.lite else args.mode


def resolve_x_tabs(mode: str | None, configured: int) -> int:
    """Chromium tabs that may read X at the same time.

    lite is always 1. normal is the .env value when that is 2 or 3, otherwise NORMAL_X_TABS. Without a flag the
    .env value is used as it is.
    """
    if mode == "lite":
        return 1
    if mode == "normal":
        return configured if configured >= 2 else NORMAL_X_TABS
    return configured
