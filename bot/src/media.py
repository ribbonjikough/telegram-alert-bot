"""Find and download the media of one tweet.

Order of attempts: gallery-dl, then the fxtwitter / fixupx API, then nothing (the text message
with the tweet link is still sent).
"""
from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from bot.src.config import MAX_UPLOAD_BYTES

log = logging.getLogger(__name__)

GALLERY_DL_TIMEOUT = 90
FX_HOSTS = ("api.fxtwitter.com", "api.fixupx.com")


class MediaError(Exception):
    """A media source failed."""


class MediaTooLarge(MediaError):
    """The file is above Telegram's upload limit."""


@dataclass
class MediaItem:
    kind: str  # "photo" or "video"
    url: str


def _kind_from_url(url: str) -> str | None:
    path = urlparse(url).path.lower()
    if path.endswith(".m3u8"):
        return None  # HLS playlists cannot be uploaded as a file
    if "video.twimg.com" in url or path.endswith((".mp4", ".webm")):
        return "video"
    return "photo"


async def _gallery_dl(page_url: str, cookies_txt: Path | None, extra_args: tuple = (),
                      redact: tuple = ()) -> list[MediaItem]:
    cmd = [sys.executable, "-m", "gallery_dl", "-g", *extra_args]
    if cookies_txt:
        cmd += ["--cookies", str(cookies_txt)]
    cmd.append(page_url)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except OSError as exc:
        raise MediaError(f"could not start gallery-dl: {exc}") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), GALLERY_DL_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise MediaError("gallery-dl timed out") from None
    urls = [ln.strip() for ln in out.decode(errors="replace").splitlines() if ln.strip().startswith("http")]
    if proc.returncode != 0 and not urls:
        tail = err.decode(errors="replace").strip()[-300:]
        for secret in redact:  # an error message must never carry a credential
            if secret:
                tail = tail.replace(secret, "***")
        raise MediaError(f"gallery-dl exit code {proc.returncode}: {tail}")
    items = []
    for url in urls:
        kind = _kind_from_url(url)
        if kind:
            items.append(MediaItem(kind, url))
    return items


async def gallery_dl_media(page_url: str, extra_args: tuple = (), redact: tuple = ()) -> list[MediaItem]:
    """Direct media URLs of any page gallery-dl supports. Raises MediaError when gallery-dl fails.

    Strings in redact are replaced by *** in error messages.
    """
    return await _gallery_dl(page_url, None, extra_args, redact)


async def _fx(host: str, author: str, tweet_id: str, client: httpx.AsyncClient) -> list[MediaItem]:
    resp = await client.get(f"https://{host}/{author}/status/{tweet_id}", timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 200:
        raise MediaError(f"{host} answered code {data.get('code')}")
    media = ((data.get("tweet") or {}).get("media") or {}).get("all") or []
    items = []
    for m in media:
        url = m.get("url")
        if not url:
            continue
        kind = "photo" if m.get("type") == "photo" else "video"
        if kind == "video" and _kind_from_url(url) is None:
            continue
        items.append(MediaItem(kind, url))
    return items


async def resolve_media(author: str, tweet_id: str, tweet_url: str, client: httpx.AsyncClient,
                        cookies_txt: Path | None) -> list[MediaItem]:
    try:
        return await _gallery_dl(tweet_url, cookies_txt)
    except MediaError as exc:
        log.warning("gallery-dl failed for %s (%s); trying fxtwitter", tweet_url, exc)
    for host in FX_HOSTS:
        try:
            return await _fx(host, author, tweet_id, client)
        except (MediaError, httpx.HTTPError, ValueError) as exc:
            log.warning("%s failed for %s: %s", host, tweet_url, exc)
    log.warning("No media source worked for %s; only the tweet link will be sent", tweet_url)
    return []


async def download(client: httpx.AsyncClient, item: MediaItem, folder: Path, name: str) -> Path:
    video_ext = ".webm" if item.url.split("?")[0].lower().endswith(".webm") else ".mp4"
    path = folder / f"{name}{video_ext if item.kind == 'video' else '.jpg'}"
    size = 0
    async with client.stream("GET", item.url, timeout=60) as resp:
        resp.raise_for_status()
        if int(resp.headers.get("content-length") or 0) > MAX_UPLOAD_BYTES:
            raise MediaTooLarge(item.url)
        with open(path, "wb") as fh:
            async for chunk in resp.aiter_bytes(65_536):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise MediaTooLarge(item.url)
                fh.write(chunk)
    return path
