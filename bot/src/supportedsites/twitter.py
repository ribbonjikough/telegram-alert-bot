"""X / Twitter adapter: page reading (scraper.py), media (media.py) and message layout (formatter.py)."""
from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path

import httpx

from bot.src.config import ACCOUNT_DELAY_SECONDS, FIRST_RUN_POST_COUNT
from bot.src.formatter import build_messages, expand_text, parse_username
from bot.src.media import MediaError, MediaTooLarge, download, resolve_media
from bot.src.models import Prepared
from bot.src.scraper import LoginRequiredError, ScrapeError, XScraper
from bot.src.supportedsites.common import FetchError, Post, Session, Site, Subscription

log = logging.getLogger(__name__)

_X_URL = re.compile(r"^(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/", re.IGNORECASE)


def _why(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class TwitterSession(Session):
    async def __aenter__(self) -> "TwitterSession":
        self._scraper = XScraper(self.env.cookies)
        await self._scraper.__aenter__()
        return self

    async def __aexit__(self, *exc) -> None:
        await self._scraper.__aexit__(*exc)

    def concurrency(self) -> int:
        return max(1, int(getattr(self.env.settings, "x_max_tabs", 1)))  # Chromium tabs at the same time

    async def fetch_posts(self, key: str, url: str = "") -> list[Post]:
        try:
            tweets = await self._scraper.timeline(key)
        except LoginRequiredError as exc:
            raise FetchError(str(exc), title="X login problem", abort_site=True,
                             hint="Export fresh cookies and replace the cookie file.") from exc
        except ScrapeError as exc:
            raise FetchError(str(exc), title=f"Could not read @{key}") from exc
        return [Post(t.id, t, t.url) for t in tweets]

    async def prepare(self, post: Post) -> Prepared:
        tweet = post.data
        if tweet.truncated:
            async with self.slots:  # opening the post page takes a tab like any other read
                await self._scraper.fill_full_text(tweet)
        # A folder of its own: two feeds can contain the same tweet and are prepared at the same time.
        folder = Path(tempfile.mkdtemp(prefix=f"twitter_{tweet.id}_", dir=self.env.tmp))
        media = []
        items = await resolve_media(tweet.author, tweet.id, tweet.url, self.env.client, self.env.cookies_txt)
        for i, item in enumerate(items):
            try:
                media.append((item.kind, await download(self.env.client, item, folder, f"{tweet.id}_{i}")))
            except MediaTooLarge:
                log.warning("A %s of %s is above the 50 MB upload limit; only the tweet link is sent for it",
                            item.kind, tweet.url)
            except (MediaError, httpx.HTTPError, OSError) as exc:
                log.warning("Could not download a %s of %s: %s", item.kind, tweet.url, _why(exc))
        text = await expand_text(tweet.text, tweet.url_hints, self.env.client)
        if tweet.is_retweet:
            text = f"RT @{tweet.author}: {text}"  # same as FeedReaderBot; the link goes to the original post
        return Prepared(media=media, messages=build_messages(tweet.header_name, text, tweet.author, tweet.id))


class TwitterSite(Site):
    category = "twitter"
    label = "Twitter"
    first_run_limit = FIRST_RUN_POST_COUNT
    pause_between_keys = ACCOUNT_DELAY_SECONDS

    def parse(self, text: str) -> Subscription | None:
        text = text.strip()
        if not (text.startswith("@") or _X_URL.match(text)):
            return None
        name = parse_username(text)  # raises ValueError with a message for the user
        return Subscription(key=name.lower(), url=f"https://x.com/{name}")

    def describe(self, key: str, url: str) -> str:
        return url.rstrip("/").rsplit("/", 1)[-1]

    def session(self, env) -> TwitterSession:
        return TwitterSession(self, env)


SITE = TwitterSite()
