"""The scheduled check: read every subscribed source once, post new items to each destination.

The checker knows nothing about a particular website. Each site (bot/src/supportedsites) provides the posts of a key
(an X account, a Danbooru search) and the Telegram messages for a post.
"""
from __future__ import annotations

import asyncio
import html
import logging
import tempfile
from pathlib import Path

import httpx
from telegram.error import ChatMigrated, InvalidToken, TelegramError

from bot.src.config import ERROR_NOTIFY_COOLDOWN, Settings
from bot.src.cookies import CookieError, has_session, load_cookies_auto, write_netscape
from bot.src.db import Database
from bot.src.notify import Notifier
from bot.src.sender import DestinationLost, send_prepared
from bot.src.supportedsites import get_site
from bot.src.supportedsites.common import Env, FetchError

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
            log.success("Check finished: %d sources, %d posts sent, %d errors",
                        stats["accounts"], stats["posted"], stats["errors"])
        return stats

    async def _load_cookies(self) -> list[dict]:
        try:
            cookies, used = load_cookies_auto(self.settings.cookies_path)
        except CookieError as exc:
            log.error("Cookie file problem: %s", exc)
            await self.notifier.send(f"<b>Cookie file problem</b>\n{html.escape(str(exc))}",
                                     key="cookies", cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)
            return []
        if used:
            log.info("Using cookies from %s", used)
        if not cookies:
            log.warning("No cookies found (looked for %s, cookies.txt and cookies.json); X will probably ask for a login",
                        self.settings.cookies_path.name)
        elif not has_session(cookies):
            log.warning("The cookie file has no auth_token cookie; the session is probably not logged in")
        return cookies

    async def _run(self, stats: dict) -> None:
        by_site: dict[str, dict[str, dict]] = {}  # site -> key -> {"chats": [...], "url": first stored URL}
        for sub in await self.db.all_subscriptions():
            entry = by_site.setdefault(sub["source"], {}).setdefault(
                sub["twitter_username"], {"chats": [], "url": sub["twitter_url"]})
            entry["chats"].append(sub["target_chat_id"])
        if not by_site:
            log.info("No subscriptions, nothing to check")
            return

        cookies = await self._load_cookies() if "twitter" in by_site else []
        with tempfile.TemporaryDirectory(prefix="xfeed_") as tmp_name:
            tmp = Path(tmp_name)
            cookies_txt = None
            if cookies:
                cookies_txt = tmp / "cookies.txt"
                write_netscape(cookies, cookies_txt)
            async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
                env = Env(self.settings, client, tmp, cookies, cookies_txt)
                for category, keys in by_site.items():
                    try:
                        site = get_site(category)
                    except KeyError:
                        stats["errors"] += 1
                        log.error("Subscriptions for the unknown site %r are skipped", category)
                        continue
                    try:
                        await self._check_site(site, keys, env, stats)
                    except InvalidToken:
                        raise
                    except Exception as exc:  # noqa: BLE001 - one site failing must not stop the others
                        stats["errors"] += 1
                        log.exception("The %s check failed", site.label)
                        await self.notifier.send(
                            f"<b>{html.escape(site.label)} check failed</b>\n{html.escape(describe(exc))}",
                            key=f"site:{category}", cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)

    async def _check_site(self, site, keys: dict[str, dict], env: Env, stats: dict) -> None:
        async with site.session(env) as session:
            for index, (key, entry) in enumerate(keys.items()):
                if index:
                    await asyncio.sleep(site.pause_between_keys)
                stats["accounts"] += 1
                try:
                    await self._key(site, session, key, entry["chats"], entry["url"], stats)
                except FetchError as exc:
                    stats["errors"] += 1
                    title = exc.title or f"Could not read {site.label} {key}"
                    log.error("%s: %s", title, exc)
                    text = f"<b>{html.escape(title)}</b>\n{html.escape(str(exc))}"
                    if exc.hint:
                        text += f"\n{html.escape(exc.hint)}"
                    await self.notifier.send(
                        text, key=f"{site.category}:abort" if exc.abort_site else f"{site.category}:{key}",
                        cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)
                    if exc.abort_site:
                        break  # every other key of this site would fail the same way
                except InvalidToken:
                    raise
                except Exception as exc:  # noqa: BLE001
                    stats["errors"] += 1
                    log.exception("Unexpected error for %s %s", site.label, key)
                    await self.notifier.send(
                        f"<b>Unexpected error for {html.escape(site.label)} {html.escape(key)}</b>\n"
                        f"{html.escape(describe(exc))}",
                        key=f"unexpected:{site.category}:{key}", cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)

    async def _key(self, site, session, key: str, chats: list[int], url: str, stats: dict) -> None:
        posts = await session.fetch_posts(key, url)  # newest first
        if not posts:
            log.info("%s %s: no postable posts found", site.label, key)
            return

        plans: dict[int, list] = {}
        for chat_id in chats:
            seen = await self.db.seen_ids(chat_id, site.category, [p.id for p in posts])
            fresh = [p for p in posts if p.id not in seen]
            if await self.db.count_posted(chat_id, site.category, key) == 0 and site.first_run_limit is not None:
                # New key for this destination: post only the latest few, mark the rest as seen.
                older = fresh[site.first_run_limit:]
                fresh = fresh[:site.first_run_limit]
                await self.db.mark_posted_many(chat_id, site.category, key, [p.id for p in older])
                log.info("%s %s first check for chat %s: posting %d, marking %d as seen",
                         site.label, key, chat_id, len(fresh), len(older))
            plans[chat_id] = list(reversed(fresh))  # oldest first

        if not any(plans.values()):
            log.info("%s %s: nothing new", site.label, key)
            return

        prepared: dict[str, object] = {}
        for chat_id, plan in plans.items():
            for post in plan:
                if post.id not in prepared:
                    prepared[post.id] = await session.prepare(post)
                try:
                    chat_id = await self._deliver(chat_id, prepared[post.id])
                except DestinationLost as exc:
                    await self._lost(chat_id, str(exc))
                    break
                except InvalidToken:
                    raise
                except TelegramError as exc:
                    stats["errors"] += 1
                    log.error("Could not send %s to chat %s: %s", post.url or post.id, chat_id, describe(exc))
                    await self.notifier.send(
                        f"<b>Could not send a post</b>\n{html.escape(post.url or post.id)}\nChat {chat_id}: "
                        f"{html.escape(describe(exc))}",
                        key=f"send:{chat_id}:{type(exc).__name__}", cooldown=ERROR_NOTIFY_COOLDOWN,
                        with_log_tail=True)
                    break  # keep order: try this destination again at the next check
                await self.db.mark_posted(chat_id, site.category, key, post.id)
                stats["posted"] += 1
                log.success("Posted %s to chat %s", post.url or post.id, chat_id)

    async def _deliver(self, chat_id: int, prepared) -> int:
        """Send one prepared post. Returns the chat id that was used (it changes on group migration)."""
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
