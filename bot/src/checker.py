"""The scheduled check, run as one concurrent pipeline per destination.

Every destination (private chat, group, channel) is a pipeline of its own and all pipelines run at the same time.
Inside a pipeline the destination's subscriptions run one after another, so the posts of one chat always arrive in
order. A feed that several destinations subscribe to is fetched once per cycle and shared, and so is the media
preparation of its posts. Each destination still does its own deduplication and its own delivery.

The checker knows nothing about a particular website. Each site (bot/src/supportedsites) provides the posts of a key
(an X account, a Danbooru search) and the Telegram messages for a post, and limits how many requests run at once.
"""
from __future__ import annotations

import asyncio
import html
import logging
import tempfile
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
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


def _mark_retrieved(task: asyncio.Future) -> None:
    if not task.cancelled():
        task.exception()  # a shared task whose every waiter went away must not warn about an unread error


class SiteUnavailable(FetchError):
    """A site's session could not start (for example Chromium failed to launch).

    It was reported once when it happened, so the pipelines that meet it only skip the site.
    """


@dataclass
class _Cycle:
    """State shared by all pipelines of one check."""
    env: Env
    stack: AsyncExitStack
    urls: dict                                       # (site, key) -> first stored subscription URL
    report_start_failure: object                     # async callable(site, exc), called once per failed site
    start_failures: list = field(default_factory=list)
    sessions: dict = field(default_factory=dict)     # site -> Session, or the error that stopped it from starting
    feeds: dict = field(default_factory=dict)        # (site, key) -> task fetching that feed
    prepared: dict = field(default_factory=dict)     # (site, key, post id) -> task preparing that post
    aborted: set = field(default_factory=set)        # sites that failed in a way that affects every key
    session_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def session(self, site):
        """The one session of a site for this cycle, started when the first pipeline needs it (one browser only)."""
        async with self.session_lock:
            found = self.sessions.get(site.category)
            if found is None:
                try:
                    found = await self.stack.enter_async_context(site.session(self.env))
                except Exception as exc:  # noqa: BLE001
                    # A session that cannot start affects every key of the site: report it once and skip the site
                    # for the rest of the cycle, while the other sites and destinations carry on.
                    self.aborted.add(site.category)
                    self.start_failures.append(exc)
                    await self.report_start_failure(site, exc)
                    found = SiteUnavailable(f"{site.label} could not start: {describe(exc)}", abort_site=True)
                self.sessions[site.category] = found
        if isinstance(found, SiteUnavailable):
            raise found
        return found

    def _shared(self, cache: dict, token: tuple, factory):
        """Start the work once per token. Later callers wait for the same task instead of repeating it."""
        task = cache.get(token)
        if task is None:
            task = asyncio.ensure_future(factory())
            task.add_done_callback(_mark_retrieved)
            cache[token] = task
        return asyncio.shield(task)  # one waiting pipeline being cancelled must not cancel the others' work

    async def posts(self, site, key: str) -> list:
        async def fetch():
            session = await self.session(site)
            return await session.fetch(key, self.urls.get((site.category, key), ""))
        return await self._shared(self.feeds, (site.category, key), fetch)

    async def prepare(self, site, key: str, post):
        async def prepare():
            session = await self.session(site)
            return await session.prepare(post)
        return await self._shared(self.prepared, (site.category, key, post.id), prepare)


class Checker:
    def __init__(self, bot, db: Database, settings: Settings, notifier: Notifier) -> None:
        self.bot = bot
        self.db = db
        self.settings = settings
        self.notifier = notifier
        self.lock = asyncio.Lock()

    async def run(self) -> dict:
        stats = {"destinations": 0, "subscriptions": 0, "posted": 0, "errors": 0}
        async with self.lock:
            log.info("Check started")
            try:
                await self._run(stats)
            except Exception as exc:  # noqa: BLE001 - a failed cycle must not kill the scheduler
                stats["errors"] += 1
                log.exception("Check aborted: %s", describe(exc))
                await self._notify(f"<b>Check aborted</b>\n{html.escape(describe(exc))}", key="abort")
            log.success("Check finished: %d destinations, %d subscriptions checked, %d posts sent, %d errors",
                        stats["destinations"], stats["subscriptions"], stats["posted"], stats["errors"])
        return stats

    async def _notify(self, text: str, key: str | None = None) -> None:
        """Message to the owner. Never raises: a failing notification must not stop a pipeline."""
        try:
            await self.notifier.send(text, key=key, cooldown=ERROR_NOTIFY_COOLDOWN, with_log_tail=True)
        except Exception as exc:  # noqa: BLE001
            log.error("Could not notify the owner: %s", describe(exc))

    async def _report_start_failure(self, site, exc: BaseException) -> None:
        log.error("%s could not start: %s", site.label, describe(exc), exc_info=exc)
        await self._notify(f"<b>{html.escape(site.label)} could not start</b>\n{html.escape(describe(exc))}",
                           key=f"site:{site.category}")

    async def _load_cookies(self) -> list[dict]:
        try:
            cookies, used = load_cookies_auto(self.settings.cookies_path)
        except CookieError as exc:
            log.error("Cookie file problem: %s", exc)
            await self._notify(f"<b>Cookie file problem</b>\n{html.escape(str(exc))}", key="cookies")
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
        subs = await self.db.all_subscriptions()
        if not subs:
            log.info("No subscriptions, nothing to check")
            return
        by_chat: dict[int, list] = {}
        urls: dict[tuple[str, str], str] = {}
        for sub in subs:  # ordered by id: this is the order inside each destination
            by_chat.setdefault(sub["target_chat_id"], []).append(sub)
            urls.setdefault((sub["source"], sub["twitter_username"]), sub["twitter_url"])

        cookies = await self._load_cookies() if any(s["source"] == "twitter" for s in subs) else []
        with tempfile.TemporaryDirectory(prefix="xfeed_") as tmp_name:
            tmp = Path(tmp_name)
            cookies_txt = None
            if cookies:
                cookies_txt = tmp / "cookies.txt"
                write_netscape(cookies, cookies_txt)
            async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client, \
                    AsyncExitStack() as stack:
                cycle = _Cycle(Env(self.settings, client, tmp, cookies, cookies_txt), stack, urls,
                               self._report_start_failure)
                results = await asyncio.gather(
                    *(self._pipeline(chat_id, chat_subs, cycle) for chat_id, chat_subs in by_chat.items()),
                    return_exceptions=True)  # one destination failing must not stop or cancel another

        stats["errors"] += len(cycle.start_failures)  # a site that could not start counts once, not once per destination
        fatal = None
        for chat_id, result in zip(by_chat, results):
            stats["destinations"] += 1
            if isinstance(result, BaseException):
                stats["errors"] += 1
                log.error("The pipeline of destination %s failed: %s", chat_id, describe(result), exc_info=result)
                await self._notify(f"<b>Destination {chat_id} failed</b>\n{html.escape(describe(result))}",
                                   key=f"pipeline:{chat_id}")
                if isinstance(result, InvalidToken):
                    fatal = result
                continue
            for name in ("subscriptions", "posted", "errors"):
                stats[name] += result[name]
            log.info("Destination %s: %d subscriptions, %d posts sent, %d errors",
                     chat_id, result["subscriptions"], result["posted"], result["errors"])
        if fatal is not None:
            raise fatal

    async def _pipeline(self, chat_id: int, subs: list, cycle: _Cycle) -> dict:
        """All subscriptions of one destination, one after another, so its posts stay in order."""
        stats = {"subscriptions": 0, "posted": 0, "errors": 0}
        for sub in subs:
            source, key = sub["source"], sub["twitter_username"]
            try:
                site = get_site(source)
            except KeyError:
                stats["errors"] += 1
                log.error("Subscriptions for the unknown site %r are skipped", source)
                continue
            if source in cycle.aborted:
                continue  # for example a rejected login: every other key of that site would fail the same way
            stats["subscriptions"] += 1
            try:
                chat_id = await self._subscription(site, key, chat_id, cycle, stats)
            except DestinationLost as exc:
                await self._lost(chat_id, str(exc))
                break  # nothing more can be sent to this destination
            except SiteUnavailable:
                cycle.aborted.add(source)  # already reported once, when its session failed to start
            except FetchError as exc:
                stats["errors"] += 1
                title = exc.title or f"Could not read {site.label} {key}"
                log.error("%s: %s", title, exc)
                text = f"<b>{html.escape(title)}</b>\n{html.escape(str(exc))}"
                if exc.hint:
                    text += f"\n{html.escape(exc.hint)}"
                await self._notify(text, key=f"{site.category}:abort" if exc.abort_site else f"{site.category}:{key}")
                if exc.abort_site:
                    cycle.aborted.add(source)
            except InvalidToken:
                raise
            except Exception as exc:  # noqa: BLE001 - one subscription failing must not stop the next one
                stats["errors"] += 1
                log.exception("Unexpected error for %s %s in chat %s", site.label, key, chat_id)
                await self._notify(
                    f"<b>Unexpected error for {html.escape(site.label)} {html.escape(key)}</b>\n"
                    f"{html.escape(describe(exc))}", key=f"unexpected:{site.category}:{key}")
        return stats

    async def _subscription(self, site, key: str, chat_id: int, cycle: _Cycle, stats: dict) -> int:
        """Post what is new for one subscription of one destination. Returns the chat id in use."""
        posts = await cycle.posts(site, key)  # newest first; shared with every destination that has this feed
        if not posts:
            log.info("%s %s: no postable posts found", site.label, key)
            return chat_id

        seen = await self.db.seen_ids(chat_id, site.category, [p.id for p in posts])  # this destination's memory
        fresh = [p for p in posts if p.id not in seen]
        if await self.db.count_posted(chat_id, site.category, key) == 0 and site.first_run_limit is not None:
            # New key for this destination: post only the latest few, mark the rest as seen.
            older = fresh[site.first_run_limit:]
            fresh = fresh[:site.first_run_limit]
            await self.db.mark_posted_many(chat_id, site.category, key, [p.id for p in older])
            log.info("%s %s first check for chat %s: posting %d, marking %d as seen",
                     site.label, key, chat_id, len(fresh), len(older))
        if not fresh:
            log.info("%s %s: nothing new for chat %s", site.label, key, chat_id)
            return chat_id

        for post in reversed(fresh):  # oldest first
            prepared = await cycle.prepare(site, key, post)
            try:
                chat_id = await self._deliver(chat_id, prepared)
            except (DestinationLost, InvalidToken):
                raise
            except TelegramError as exc:
                stats["errors"] += 1
                log.error("Could not send %s to chat %s: %s", post.url or post.id, chat_id, describe(exc))
                await self._notify(
                    f"<b>Could not send a post</b>\n{html.escape(post.url or post.id)}\nChat {chat_id}: "
                    f"{html.escape(describe(exc))}", key=f"send:{chat_id}:{type(exc).__name__}")
                break  # keep order: try this destination again at the next check
            await self.db.mark_posted(chat_id, site.category, key, post.id)
            stats["posted"] += 1
            log.success("Posted %s to chat %s", post.url or post.id, chat_id)
        return chat_id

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
        await self._notify(
            f"<b>{html.escape(dest['title'])}</b> was removed from the bot: Telegram refused posting there "
            f"({html.escape(reason)}). Its subscriptions were deleted. Add the bot again as Administrator "
            "and configure the chat from scratch.")
