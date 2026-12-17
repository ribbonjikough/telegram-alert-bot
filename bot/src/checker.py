"""The scheduled check: scrape every subscribed account once, post new tweets to each destination."""
from __future__ import annotations

import asyncio
import html
import logging
import tempfile
from pathlib import Path

import httpx
from telegram.error import ChatMigrated, InvalidToken, TelegramError

from bot.src.config import (ACCOUNT_DELAY_SECONDS, ERROR_NOTIFY_COOLDOWN, FIRST_RUN_POST_COUNT, Settings)
from bot.src.cookies import CookieError, has_session, load_cookies_auto, write_netscape
from bot.src.db import Database
from bot.src.formatter import build_messages, expand_text
from bot.src.media import MediaError, MediaTooLarge, download, resolve_media
from bot.src.notify import Notifier
from bot.src.scraper import LoginRequiredError, ScrapeError, Tweet, XScraper
from bot.src.sender import DestinationLost, Prepared, send_prepared

log = logging.getLogger(__name__)


def describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class Checker:
    def __init__(self, bot, db: Database, settings: Settings, notifier: Notifier) -> None:
        self.bot = bot
        self.db = db
        self.settings = settings
        self.notifier = notifier
        self.lock = asyncio.Lock()

    async def run(self) -> dict:
        stats = {"accounts": 0, "posted": 0, "errors": 0}
        async with self.lock:
            log.info("Check started")
            try:
                await self._run(stats)
            except Exception as exc:  # noqa: BLE001 - a failed cycle must not kill the scheduler
                stats["errors"] += 1
                log.exception("Check aborted: %s", describe(exc))
                await self.notifier.send(
                    f"<b>Check aborted</b>\n{html.escape(describe(exc))}",
                    key="abort", cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)
            log.success("Check finished: %d accounts, %d tweets posted, %d errors",
                        stats["accounts"], stats["posted"], stats["errors"])
        return stats

    async def _run(self, stats: dict) -> None:
        by_user: dict[str, list[int]] = {}
        for sub in await self.db.all_subscriptions():
            by_user.setdefault(sub["twitter_username"], []).append(sub["target_chat_id"])
        if not by_user:
            log.info("No subscriptions, nothing to check")
            return

        try:
            cookies, used = load_cookies_auto(self.settings.cookies_path)
            if used:
                log.info("Using cookies from %s", used)
        except CookieError as exc:
            log.error("Cookie file problem: %s", exc)
            await self.notifier.send(f"<b>Cookie file problem</b>\n{html.escape(str(exc))}",
                                     key="cookies", cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)
            cookies = []
        if not cookies:
            log.warning("No cookies found (looked for %s, cookies.txt and cookies.json); X will probably ask for a login",
                        self.settings.cookies_path.name)
        elif not has_session(cookies):
            log.warning("The cookie file has no auth_token cookie; the session is probably not logged in")

        with tempfile.TemporaryDirectory(prefix="xfeed_") as tmp_name:
            tmp = Path(tmp_name)
            cookies_txt = None
            if cookies:
                cookies_txt = tmp / "cookies.txt"
                write_netscape(cookies, cookies_txt)
            async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
                async with XScraper(cookies) as scraper:
                    for index, (username, chats) in enumerate(by_user.items()):
                        if index:
                            await asyncio.sleep(ACCOUNT_DELAY_SECONDS)
                        stats["accounts"] += 1
                        folder = tmp / username
                        folder.mkdir()
                        try:
                            await self._account(username, chats, scraper, client, folder, cookies_txt, stats)
                        except LoginRequiredError as exc:
                            stats["errors"] += 1
                            log.error("Login required while reading @%s: %s", username, exc)
                            await self.notifier.send(
                                f"<b>X login problem</b>\n{html.escape(str(exc))}\n"
                                "Export fresh cookies and replace the cookie file.",
                                key="login", cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)
                            break  # every other account would fail the same way
                        except ScrapeError as exc:
                            stats["errors"] += 1
                            log.error("Could not read @%s: %s", username, exc)
                            await self.notifier.send(
                                f"<b>Could not read @{html.escape(username)}</b>\n{html.escape(str(exc))}",
                                key=f"scrape:{username}", cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)
                        except InvalidToken:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            stats["errors"] += 1
                            log.exception("Unexpected error for @%s", username)
                            await self.notifier.send(
                                f"<b>Unexpected error for @{html.escape(username)}</b>\n{html.escape(describe(exc))}",
                                key=f"unexpected:{username}", cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)

    async def _account(self, username, chats, scraper, client, folder, cookies_txt, stats) -> None:
        tweets = await scraper.timeline(username)
        if not tweets:
            log.info("@%s: no postable tweets found", username)
            return

        plans: dict[int, list[Tweet]] = {}
        for chat_id in chats:
            seen = await self.db.seen_ids(chat_id, [t.id for t in tweets])
            fresh = [t for t in tweets if t.id not in seen]
            if await self.db.count_posted(chat_id, username) == 0:
                # New account for this destination: post only the latest few, mark the rest as seen.
                older = fresh[FIRST_RUN_POST_COUNT:]
                fresh = fresh[:FIRST_RUN_POST_COUNT]
                await self.db.mark_posted_many(chat_id, username, [t.id for t in older])
                log.info("@%s first check for chat %s: posting %d, marking %d as seen",
                         username, chat_id, len(fresh), len(older))
            plans[chat_id] = list(reversed(fresh))  # oldest first

        needed = {t.id: t for plan in plans.values() for t in plan}
        if not needed:
            log.info("@%s: nothing new", username)
            return
        for tweet in needed.values():
            if tweet.truncated:
                await scraper.fill_full_text(tweet)

        prepared: dict[str, Prepared] = {}
        for chat_id, plan in plans.items():
            for tweet in plan:
                if tweet.id not in prepared:
                    prepared[tweet.id] = await self._prepare(tweet, client, folder, cookies_txt)
                try:
                    chat_id = await self._deliver(chat_id, prepared[tweet.id])
                except DestinationLost as exc:
                    await self._lost(chat_id, str(exc))
                    break
                except InvalidToken:
                    raise
                except TelegramError as exc:
                    stats["errors"] += 1
                    log.error("Could not send %s to chat %s: %s", tweet.url, chat_id, describe(exc))
                    await self.notifier.send(
                        f"<b>Could not send a tweet</b>\n{html.escape(tweet.url)}\nChat {chat_id}: "
                        f"{html.escape(describe(exc))}",
                        key=f"send:{chat_id}:{type(exc).__name__}", cooldown=ERROR_NOTIFY_COOLDOWN,
                        with_log_tail=True)
                    break  # keep order: try this destination again at the next check
                await self.db.mark_posted(chat_id, username, tweet.id)
                stats["posted"] += 1
                log.success("Posted %s to chat %s", tweet.url, chat_id)

    async def _prepare(self, tweet: Tweet, client, folder: Path, cookies_txt) -> Prepared:
        media = []
        for i, item in enumerate(await resolve_media(tweet.author, tweet.id, tweet.url, client, cookies_txt)):
            try:
                media.append((item.kind, await download(client, item, folder, f"{tweet.id}_{i}")))
            except MediaTooLarge:
                log.warning("A %s of %s is above the 50 MB upload limit; only the tweet link is sent for it",
                            item.kind, tweet.url)
            except (MediaError, httpx.HTTPError, OSError) as exc:
                log.warning("Could not download a %s of %s: %s", item.kind, tweet.url, describe(exc))
        text = await expand_text(tweet.text, tweet.url_hints, client)
        if tweet.is_retweet:
            text = f"RT @{tweet.author}: {text}"  # same as FeedReaderBot; the link below goes to the original post
        return Prepared(media=media, messages=build_messages(tweet.header_name, text, tweet.author, tweet.id))

    async def _deliver(self, chat_id: int, prepared: Prepared) -> int:
        """Send one prepared tweet. Returns the chat id that was used (it changes on group migration)."""
        try:
            await send_prepared(self.bot, chat_id, prepared)
        except ChatMigrated as exc:
            log.warning("Chat %s migrated to %s", chat_id, exc.new_chat_id)
            await self.db.migrate_chat(chat_id, exc.new_chat_id)
            chat_id = exc.new_chat_id
            await send_prepared(self.bot, chat_id, prepared)
        return chat_id

    async def _lost(self, chat_id: int, reason: str) -> None:
        dest = await self.db.get_destination_by_chat(chat_id)
        if dest is None or dest["chat_type"] == "private":
            log.warning("Cannot send to the private chat (%s). Has the bot been blocked?", reason)
            return
        await self.db.delete_destination(chat_id)
        log.warning("Destination %s removed: %s", chat_id, reason)
        await self.notifier.send(
            f"<b>{html.escape(dest['title'])}</b> was removed from the bot: Telegram refused posting there "
            f"({html.escape(reason)}). Its subscriptions were deleted. Add the bot again as Administrator "
            "and configure the chat from scratch.")
