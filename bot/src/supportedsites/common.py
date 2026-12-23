"""Shared interface of every supported website, modeled on gallery-dl's extractor classes.

A site module defines one Site subclass (category, label, parse, describe, session) and a module level SITE
instance. To add a website: drop a new file in this folder, add its module name to ENABLED in __init__.py and
add a row to docs/supportedsites.md.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from bot.src.models import Prepared


@dataclass(frozen=True)
class Subscription:
    key: str  # normalised identifier stored in the database (a lowercase X handle, Danbooru tags)
    url: str  # canonical URL shown in /list


@dataclass
class Post:
    id: str          # unique within the site; the deduplication key together with the site category
    data: object     # whatever the site needs to build the message
    url: str = ""    # link to the post, used in logs


@dataclass
class Env:
    """What a site session may use during one check cycle."""
    settings: object
    client: object            # httpx.AsyncClient
    tmp: Path                 # folder that is deleted at the end of the cycle
    cookies: list
    cookies_txt: Path | None


class FetchError(Exception):
    """A key (account or search) could not be read. abort_site skips the remaining keys of that site."""

    def __init__(self, message: str, *, title: str = "", hint: str = "", abort_site: bool = False) -> None:
        super().__init__(message)
        self.title = title
        self.hint = hint
        self.abort_site = abort_site


class Session:
    """One check cycle of one site. Expensive things (a browser) live here, so they start once per cycle."""

    def __init__(self, site: "Site", env: Env) -> None:
        self.site = site
        self.env = env
        self.slots = asyncio.Semaphore(self.concurrency())

    def concurrency(self) -> int:
        """How many requests to this site may run at the same time (X tabs, Danbooru calls)."""
        return 1

    async def __aenter__(self) -> "Session":
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def fetch_posts(self, key: str, url: str = "") -> list[Post]:
        """Recent posts of one key, newest first. url is the stored subscription URL (it keeps the typed casing)."""
        raise NotImplementedError

    async def fetch(self, key: str, url: str = "") -> list[Post]:
        """fetch_posts under the site's concurrency limit, then the site's polite pause while the slot is still held."""
        async with self.slots:
            try:
                return await self.fetch_posts(key, url)
            finally:
                if self.site.pause_between_keys:
                    await asyncio.sleep(self.site.pause_between_keys)

    async def prepare(self, post: Post) -> Prepared:
        """Download media and build the Telegram messages for one post."""
        raise NotImplementedError


class Site:
    category = ""                          # stable id stored in the database
    label = ""                             # shown in /list and in messages
    first_run_limit: int | None = None     # posts sent on the first check of a new key; None means all found
    pause_between_keys = 0.0               # seconds between two keys of this site in one cycle

    def parse(self, text: str) -> Subscription | None:
        """None when the text is not for this site. ValueError when it is, but malformed."""
        raise NotImplementedError

    def describe(self, key: str, url: str) -> str:
        return key

    def session(self, env: Env) -> Session:
        raise NotImplementedError
