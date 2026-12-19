"""Danbooru adapter: the public JSON API (no browser). Static posts are sent as a link-preview message."""
from __future__ import annotations

import asyncio
import html
import logging
import re
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from bot.src.config import (CHUNK_LIMIT, DANBOORU_MAX_TAGS, DANBOORU_PAGE_LIMIT, DANBOORU_PAGE_PAUSE,
                            DANBOORU_PAGES)
from bot.src.media import MediaError, MediaTooLarge, download, gallery_dl_media
from bot.src.models import Prepared
from bot.src.supportedsites.common import FetchError, Post, Session, Site, Subscription

log = logging.getLogger(__name__)

BASE = "https://danbooru.donmai.us"
POSTS_URL = f"{BASE}/posts.json"
VIDEO_EXTS = {"mp4", "webm"}  # ugoira zips and gifs have no video file to upload, they use the preview message
RETRIES = 3
RETRY_DELAY = 2.0
MAX_NAMES = 5
_HOST = re.compile(r"^(?:https?://)?(?:www\.)?danbooru\.donmai\.us(?=[/?#]|$)", re.IGNORECASE)


# URL parsing ----------------------------------------------------------------------

def parse_search_url(text: str) -> Subscription | None:
    """https://danbooru.donmai.us/posts?tags=a+b+ -> key "a b". Extra parameters such as z=5 are ignored."""
    text = text.strip()
    if not _HOST.match(text):
        return None
    parts = urlsplit(text if "://" in text else "https://" + text)
    if parts.path.rstrip("/") != "/posts":
        raise ValueError("only Danbooru search links (danbooru.donmai.us/posts?tags=...) are supported")
    tags = list(dict.fromkeys(parse_qs(parts.query).get("tags", [""])[0].lower().split()))
    if not tags:
        raise ValueError("the link has no tags")
    if len(tags) > DANBOORU_MAX_TAGS:
        raise ValueError(f"a search may have at most {DANBOORU_MAX_TAGS} tags")
    url = f"{BASE}/posts?tags=" + "+".join(quote(t, safe=":()_!*'~.-") for t in tags)
    return Subscription(key=" ".join(tags), url=url)


# message layout -------------------------------------------------------------------

def _pretty(tag: str) -> str:
    return tag.replace("_", " ")


def _join(names: list[str]) -> str:
    if len(names) > MAX_NAMES:
        names = names[:MAX_NAMES] + [f"{len(names) - MAX_NAMES} more"]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def build_title(post: dict) -> str:
    """'t.m. opera o and meisho doto (umamusume) drawn by suzuneiroekaki' from the post's tag groups."""
    copyrights = (post.get("tag_string_copyright") or "").split()
    characters = []
    for tag in (post.get("tag_string_character") or "").split():
        for copyright_tag in copyrights:
            suffix = f"_({copyright_tag})"  # the series is shown once, so it is removed from each name
            if tag.endswith(suffix) and len(tag) > len(suffix):
                tag = tag[: -len(suffix)]
                break
        characters.append(tag)
    names = _join([_pretty(t) for t in dict.fromkeys(characters)])
    series = _join([_pretty(t) for t in copyrights])
    subject = f"{names} ({series})" if names and series else (names or series or "Untitled post")
    artists = _join([_pretty(t) for t in (post.get("tag_string_artist") or "").split()]) or "unknown artist"
    return f"{subject} drawn by {artists}"


def _cut(text: str, room: int) -> str:
    """Shorten plain text at a word boundary. Escaping happens afterwards, so no entity is ever cut."""
    if room < 4:
        return ""
    cut = text.rfind(" ", 0, room - 3)
    return text[: cut if cut > 0 else room - 3].rstrip() + "..."


def format_post(tags_display: str, post: dict) -> str:
    esc = lambda s: html.escape(s, quote=False)  # noqa: E731
    url = html.escape(f"{BASE}/posts/{post['id']}")
    header = f"Danbooru: {tags_display}"
    title = build_title(post)
    preview = post.get("preview_file_url") or ""
    tags = (post.get("tag_string") or "").strip()
    room = CHUNK_LIMIT - len(header) - len(title) - len(preview) - 6
    if len(tags) > max(room, 0):
        tags = _cut(tags, room)
    lines = [f"<b>{esc(header)}</b>", f'<a href="{url}">{esc(title)}</a>']
    third = []
    if preview:
        third.append(f'<a href="{url}">{esc(preview)}</a>')
    if tags:
        third.append(esc(tags))
    if third:
        lines += ["", " ".join(third)]
    return "\n".join(lines)


# API access -----------------------------------------------------------------------

def _retry_after(resp) -> float | None:
    try:
        return min(float(resp.headers.get("Retry-After")), 60.0)
    except (TypeError, ValueError):
        return None


def _message(resp) -> str:
    try:
        body = resp.json()
    except ValueError:
        return (getattr(resp, "text", "") or "")[:200]
    return str(body.get("message") or body.get("error") or "") if isinstance(body, dict) else ""


class DanbooruSession(Session):
    def _credentials(self) -> tuple[str, str]:
        settings = self.env.settings
        if not (settings.danbooru_username and settings.danbooru_api_key):
            raise FetchError("DANBOORU_USERNAME and DANBOORU_API_KEY are not set in .env",
                             title="Danbooru credentials missing", hint="Fill them in .env and restart the bot.",
                             abort_site=True)
        return settings.danbooru_username, settings.danbooru_api_key

    async def _get_page(self, tags: str, page: int) -> list:
        user, api_key = self._credentials()
        params = {"tags": tags, "page": page, "limit": DANBOORU_PAGE_LIMIT}
        headers = {"User-Agent": f"telegram-alert-bot/1.0 (by {user} on Danbooru)"}
        delay = RETRY_DELAY
        for attempt in range(1, RETRIES + 1):
            last = attempt == RETRIES
            try:
                resp = await self.env.client.get(POSTS_URL, params=params, auth=(user, api_key),
                                                 headers=headers, timeout=30)
            except httpx.TransportError as exc:  # timeouts, resets, DNS problems
                if last:
                    raise FetchError(f"network error: {type(exc).__name__}: {exc}") from exc
                log.warning("Danbooru network problem (%s); retry %d/%d", exc, attempt, RETRIES - 1)
                await asyncio.sleep(delay)
                delay *= 2
                continue
            status = resp.status_code
            if status == 429 or status >= 500:
                if last:
                    raise FetchError(f"Danbooru answered HTTP {status} {RETRIES} times in a row")
                wait = _retry_after(resp) or delay
                log.warning("Danbooru answered HTTP %s; waiting %.0f s", status, wait)
                await asyncio.sleep(wait)
                delay *= 2
                continue
            if status in (401, 403):
                raise FetchError(f"Danbooru rejected the login (HTTP {status})", title="Danbooru login problem",
                                 hint="Check DANBOORU_USERNAME and DANBOORU_API_KEY in .env.", abort_site=True)
            if status != 200:
                raise FetchError(f"Danbooru answered HTTP {status}: {_message(resp)}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise FetchError("Danbooru did not answer with JSON") from exc
            if not isinstance(data, list):
                raise FetchError(f"unexpected Danbooru reply: {str(data)[:200]}")
            return data
        raise FetchError("Danbooru could not be reached")  # not reached, keeps the function total

    async def fetch_posts(self, key: str) -> list[Post]:
        """Up to DANBOORU_PAGES pages, newest first. The caller reverses the list to post oldest first."""
        posts, seen = [], set()
        for page in range(1, DANBOORU_PAGES + 1):
            if page > 1:
                await asyncio.sleep(DANBOORU_PAGE_PAUSE)
            batch = await self._get_page(key, page)
            for item in batch:
                post_id = str(item["id"])
                if post_id not in seen:  # a new post can shift items between two page requests
                    seen.add(post_id)
                    posts.append(Post(post_id, dict(item, search_tags=key), f"{BASE}/posts/{post_id}"))
            if len(batch) < DANBOORU_PAGE_LIMIT:
                break
        return posts

    async def _video(self, post_id: str, post_url: str):
        settings = self.env.settings
        folder = self.env.tmp / f"danbooru_{post_id}"
        folder.mkdir(exist_ok=True)
        try:
            items = await gallery_dl_media(post_url, ("-u", settings.danbooru_username, "-p", settings.danbooru_api_key))
            video = next((i for i in items if i.kind == "video"), None)
            if video is None:
                return None
            return await download(self.env.client, video, folder, f"danbooru_{post_id}")
        except MediaTooLarge:
            log.warning("The video of %s is above the 50 MB upload limit; sending the preview message", post_url)
        except (MediaError, httpx.HTTPError, OSError) as exc:
            log.warning("Could not get the video of %s (%s: %s); sending the preview message",
                        post_url, type(exc).__name__, exc)
        return None

    async def prepare(self, post: Post) -> Prepared:
        data = post.data
        text = format_post(data["search_tags"], data)
        if (data.get("file_ext") or "").lower() in VIDEO_EXTS:
            video = await self._video(post.id, post.url)
            if video:
                return Prepared(media=[("video", video)], messages=[text], link_preview=False)
        return Prepared(messages=[text], link_preview=True)


class DanbooruSite(Site):
    category = "danbooru"
    label = "Danbooru"
    first_run_limit = None  # the first check posts everything found, up to DANBOORU_PAGES pages
    pause_between_keys = 1.0

    def parse(self, text: str) -> Subscription | None:
        return parse_search_url(text)

    def describe(self, key: str, url: str) -> str:
        return key

    def session(self, env) -> DanbooruSession:
        return DanbooruSession(self, env)


SITE = DanbooruSite()
