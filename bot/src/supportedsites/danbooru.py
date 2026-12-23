"""Danbooru adapter: the public JSON API (no browser). Static posts are sent as a link-preview message."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import re
import shutil
import tempfile
from contextlib import suppress
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from bot.src.config import (CHUNK_LIMIT, DANBOORU_MAX_CONCURRENT, DANBOORU_MAX_TAGS, DANBOORU_PAGE_LIMIT,
                            DANBOORU_PAGE_PAUSE, DANBOORU_PAGES, MAX_UPLOAD_BYTES)
from bot.src.media import MediaError, MediaItem, MediaTooLarge, download, gallery_dl_media
from bot.src.models import Prepared
from bot.src.supportedsites.common import FetchError, Post, Session, Site, Subscription

log = logging.getLogger(__name__)

BASE = "https://danbooru.donmai.us"
POSTS_URL = f"{BASE}/posts.json"
# Telegram plays MPEG4 only. mp4 is uploaded as it is; webm is converted to mp4 with ffmpeg first. Anything else
# (ugoira zips, gifs, images) has no video file to upload and uses the link-preview message.
DIRECT_VIDEO_EXTS = {"mp4"}
CONVERT_VIDEO_EXTS = {"webm"}
VIDEO_EXTS = DIRECT_VIDEO_EXTS | CONVERT_VIDEO_EXTS
FFMPEG_TIMEOUT = 300
RETRIES = 3
RETRY_DELAY = 2.0
MAX_NAMES = 5
_HOST = re.compile(r"^(?:https?://)?(?:www\.)?danbooru\.donmai\.us(?=[/?#]|$)", re.IGNORECASE)


# URL parsing ----------------------------------------------------------------------

def parse_search_url(text: str) -> Subscription | None:
    """https://danbooru.donmai.us/posts?tags=A+b+ gives the key "a b" and a URL that keeps the typed casing.

    The key (lowercase, deduplicated) is used for API requests, uniqueness and /remove. The URL keeps the tags as
    typed, so the message title can show them that way. Extra parameters such as z=5 are dropped.
    """
    text = text.strip()
    if not _HOST.match(text):
        return None
    parts = urlsplit(text if "://" in text else "https://" + text)
    if parts.path.rstrip("/") != "/posts":
        raise ValueError("only Danbooru search links (danbooru.donmai.us/posts?tags=...) are supported")
    typed: dict[str, str] = {}
    for tag in parse_qs(parts.query).get("tags", [""])[0].split():
        typed.setdefault(tag.lower(), tag)  # the first spelling of a tag wins
    if not typed:
        raise ValueError("the link has no tags")
    if len(typed) > DANBOORU_MAX_TAGS:
        raise ValueError(f"a search may have at most {DANBOORU_MAX_TAGS} tags")
    url = f"{BASE}/posts?tags=" + "+".join(quote(t, safe=":()_!*'~.-") for t in typed.values())
    return Subscription(key=" ".join(typed), url=url)


def tags_from_url(url: str) -> str:
    """The tags of a stored search URL as they were typed, or an empty string when there are none."""
    if not url:
        return ""
    return " ".join(parse_qs(urlsplit(url).query).get("tags", [""])[0].split())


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


# video ----------------------------------------------------------------------------

def _write_private_json(path: Path, data: dict) -> None:
    """Create a file only its owner can read, from the first byte on (no window where others could read it)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    if os.name == "posix":
        os.chmod(path, 0o600)


def ffmpeg_command(ffmpeg: str, src: Path, dst: Path) -> list[str]:
    """WebM to H.264/AAC mp4 that Telegram can play. The scale filter keeps both sides even, as H.264 requires."""
    return [ffmpeg, "-y", "-loglevel", "error", "-i", str(src),
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
            "-c:a", "aac", "-movflags", "+faststart", str(dst)]


async def transcode_to_mp4(src: Path, dst: Path) -> bool:
    """Convert with ffmpeg. False when ffmpeg is missing, fails or takes too long (nothing is left behind)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        log.warning("ffmpeg is not installed, so WebM posts are sent as the preview message")
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            *ffmpeg_command(ffmpeg, src, dst),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    except OSError as exc:
        log.warning("Could not start ffmpeg: %s", exc)
        return False
    try:
        _, err = await asyncio.wait_for(proc.communicate(), FFMPEG_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning("ffmpeg took longer than %d s on %s", FFMPEG_TIMEOUT, src.name)
        with suppress(OSError):
            dst.unlink(missing_ok=True)
        return False
    if proc.returncode != 0 or not dst.is_file():
        log.warning("ffmpeg could not convert %s (exit code %s): %s", src.name, proc.returncode,
                    err.decode(errors="replace").strip()[-300:])
        with suppress(OSError):
            dst.unlink(missing_ok=True)
        return False
    return True


# API access -----------------------------------------------------------------------

def _retry_after(resp) -> float | None:
    """Seconds the server asks us to wait, from Retry-After as delay-seconds or as an HTTP date.

    Never negative. None when the header is missing, empty or cannot be understood.
    """
    raw = (resp.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _message(resp) -> str:
    try:
        body = resp.json()
    except ValueError:
        return (getattr(resp, "text", "") or "")[:200]
    return str(body.get("message") or body.get("error") or "") if isinstance(body, dict) else ""


class DanbooruSession(Session):
    def concurrency(self) -> int:
        return DANBOORU_MAX_CONCURRENT  # requests at the same time, shared by every destination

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
                asked = _retry_after(resp)  # the full delay the server asks for, however long
                wait = delay if asked is None else asked
                log.warning("Danbooru answered HTTP %s; waiting %.1f s (%s)", status, wait,
                            "Retry-After header" if asked is not None else "backoff")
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

    async def fetch_posts(self, key: str, url: str = "") -> list[Post]:
        """Up to DANBOORU_PAGES pages, newest first. The caller reverses the list to post oldest first.

        key is the normalised search; url is the stored subscription URL, which keeps the tags as typed.
        """
        display = tags_from_url(url) or key
        posts, seen = [], set()
        for page in range(1, DANBOORU_PAGES + 1):
            if page > 1:
                await asyncio.sleep(DANBOORU_PAGE_PAUSE)
            batch = await self._get_page(key, page)
            for item in batch:
                post_id = str(item["id"])
                if post_id not in seen:  # a new post can shift items between two page requests
                    seen.add(post_id)
                    posts.append(Post(post_id, dict(item, search_tags=key, display_tags=display),
                                      f"{BASE}/posts/{post_id}"))
            if len(batch) < DANBOORU_PAGE_LIMIT:
                break
        return posts

    async def _find_video(self, post_url: str, folder: Path) -> MediaItem | None:
        """Ask gallery-dl for the post's video. The API key goes in a private temporary config file, never in argv."""
        settings = self.env.settings
        config_path = folder / "gallery-dl-auth.json"
        args: tuple = ()
        redact: tuple = ()
        try:
            if settings.danbooru_username and settings.danbooru_api_key:
                _write_private_json(config_path, {"extractor": {"danbooru": {
                    "username": settings.danbooru_username, "password": settings.danbooru_api_key}}})
                args = ("--config", str(config_path))
                redact = (settings.danbooru_api_key,)
            async with self.slots:  # gallery-dl asks Danbooru for the post as well
                items = await gallery_dl_media(post_url, args, redact)
        finally:
            with suppress(OSError):
                config_path.unlink(missing_ok=True)
        return next((i for i in items if i.kind == "video"), None)

    async def _to_mp4(self, webm: Path) -> Path | None:
        mp4 = webm.with_suffix(".mp4")
        if not await transcode_to_mp4(webm, mp4):
            return None
        if mp4.stat().st_size > MAX_UPLOAD_BYTES:
            log.warning("The converted video of %s is above the 50 MB upload limit; sending the preview message",
                        webm.name)
            with suppress(OSError):
                mp4.unlink()
            return None
        return mp4

    async def _video(self, post_id: str, post_url: str) -> Path | None:
        """A ready-to-upload mp4 for the post, or None when the preview message should be used instead."""
        # A folder of its own: two searches can contain the same post and are prepared at the same time.
        folder = Path(tempfile.mkdtemp(prefix=f"danbooru_{post_id}_", dir=self.env.tmp))
        try:
            video = await self._find_video(post_url, folder)
            if video is None:
                return None
            downloaded = await download(self.env.client, video, folder, f"danbooru_{post_id}")
            if downloaded.suffix.lower() == ".webm":
                return await self._to_mp4(downloaded)
            return downloaded
        except MediaTooLarge:
            log.warning("The video of %s is above the 50 MB upload limit; sending the preview message", post_url)
        except (MediaError, httpx.HTTPError, OSError) as exc:
            log.warning("Could not get the video of %s (%s: %s); sending the preview message",
                        post_url, type(exc).__name__, exc)
        return None

    async def prepare(self, post: Post) -> Prepared:
        data = post.data
        text = format_post(data.get("display_tags") or data["search_tags"], data)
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
        return tags_from_url(url) or key

    def session(self, env) -> DanbooruSession:
        return DanbooruSession(self, env)


SITE = DanbooruSite()
