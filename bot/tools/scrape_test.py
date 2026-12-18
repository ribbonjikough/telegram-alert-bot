"""Manual check of the scraper without Telegram.

Usage (from the repository root, venv active):
    python -m bot.tools.scrape_test GenshinImpact
    python -m bot.tools.scrape_test GenshinImpact --media
"""
from __future__ import annotations

import argparse
import asyncio
import os
import tempfile
from pathlib import Path

import httpx
from dotenv import load_dotenv

from bot.src.config import ROOT, resolve_path
from bot.src.cookies import has_session, load_cookies_auto, write_netscape
from bot.src.logging_setup import setup_logging
from bot.src.media import resolve_media
from bot.src.scraper import XScraper


async def run(username: str, with_media: bool) -> None:
    cookies, used = load_cookies_auto(resolve_path(os.getenv("COOKIES_FILE_PATH", "cookies.txt")))
    print(f"cookies loaded: {len(cookies)} from {used}, logged-in session cookie present: {has_session(cookies)}")
    async with XScraper(cookies) as scraper:
        tweets = await scraper.timeline(username)
    print(f"{len(tweets)} tweets found for @{username}")
    async with httpx.AsyncClient(follow_redirects=True) as client:
        with tempfile.TemporaryDirectory() as tmp:
            cookies_txt = None
            if cookies:
                cookies_txt = Path(tmp) / "cookies.txt"
                write_netscape(cookies, cookies_txt)
            for t in tweets:
                kind = "repost" if t.is_retweet else "post"
                preview = t.text.replace("\n", " ")[:80]
                print(f"- {t.id} [{kind}] {t.display_name}: {preview}")
                if with_media:
                    items = await resolve_media(t.author, t.id, t.url, client, cookies_txt)
                    for item in items:
                        print(f"    {item.kind}: {item.url}")


def main() -> None:
    load_dotenv(ROOT / ".env")
    setup_logging()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("username")
    parser.add_argument("--media", action="store_true", help="also resolve media URLs")
    args = parser.parse_args()
    asyncio.run(run(args.username.lstrip("@"), args.media))


if __name__ == "__main__":
    main()
