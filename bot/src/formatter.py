"""Pure text helpers: account parsing, link expansion and the FeedReaderBot-style message layout."""
from __future__ import annotations

import html
import logging
import re

import httpx

from bot.src.config import CHUNK_LIMIT, MAX_EXPANDED_URL_LEN

log = logging.getLogger(__name__)

_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_PROFILE_URL = re.compile(r"^(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/([^/?#\s]+)", re.IGNORECASE)
_RESERVED = {
    "home", "explore", "i", "search", "settings", "notifications", "messages",
    "compose", "login", "intent", "share", "hashtag", "tos", "privacy",
}
_TCO = re.compile(r"https://t\.co/\w+")


def parse_username(raw: str) -> str:
    """Accept https://x.com/Name, https://twitter.com/Name or @Name. Returns the handle as typed."""
    raw = raw.strip()
    if raw.startswith("@"):
        name = raw[1:]
    else:
        match = _PROFILE_URL.match(raw)
        if not match:
            raise ValueError("not an X link or @handle")
        name = match.group(1)
    if not _HANDLE.match(name) or name.lower() in _RESERVED:
        raise ValueError("not a valid X account")
    return name


async def _resolve_tco(client: httpx.AsyncClient, short: str) -> str | None:
    # t.co answers a plain 301 only to non-browser clients, so a curl-like agent is used on purpose.
    try:
        resp = await client.get(short, follow_redirects=False, headers={"User-Agent": "curl/8.5.0"}, timeout=10)
    except httpx.HTTPError as exc:
        log.debug("Could not expand %s: %s", short, exc)
        return None
    location = resp.headers.get("location")
    return location if resp.status_code in (301, 302, 303, 307, 308) and location else None


async def expand_text(text: str, hints: dict[str, str], client: httpx.AsyncClient) -> str:
    """Replace t.co links with the real URL, keeping t.co when the real URL is too long or unknown."""
    mapping: dict[str, str] = {}
    for short in set(_TCO.findall(text)):
        real = hints.get(short) or await _resolve_tco(client, short)
        mapping[short] = real if real and len(real) <= MAX_EXPANDED_URL_LEN else short
    return _TCO.sub(lambda m: mapping[m.group(0)], text)


def _split(text: str, limit: int) -> list[str]:
    parts = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        if cut <= 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


def build_messages(display_name: str, text: str, author: str, tweet_id: str) -> list[str]:
    """HTML messages for one tweet. One message normally, more only when the text is too long.

    Layout: bold name, tweet text, then the link labelled "tweet". The name sits in the first
    message and the link in the last one.
    """
    esc = lambda s: html.escape(s, quote=False)  # noqa: E731
    name = f"<b>{esc(display_name)}</b>"
    link = f'<a href="https://x.com/{html.escape(author)}/status/{html.escape(tweet_id)}">tweet</a>'
    chunks = _split(text, CHUNK_LIMIT) if text else [""]
    last = len(chunks) - 1
    messages = []
    for i, chunk in enumerate(chunks):
        lines = []
        if i == 0:
            lines.append(name)
        if chunk:
            lines.append(esc(chunk))
        if i == last:
            lines.append(link)
        messages.append("\n".join(lines))
    return messages


def handle_of(sub) -> str:
    """The account name as typed when it was added, taken from the stored URL."""
    return sub["twitter_url"].rstrip("/").rsplit("/", 1)[-1]


def build_list_text(title: str, subs: list, describe=None) -> str:
    """HTML text of /list. Every dynamic value is escaped and the hint uses &lt; and &gt; on purpose.

    describe(sub) returns (name, site label); without it every row is described as a Twitter account.
    """
    esc = html.escape
    lines = [f"Number of subscriptions: {len(subs)} (account: {esc(title)})", ""]
    for i, sub in enumerate(subs, 1):
        name, label = describe(sub) if describe else (handle_of(sub), "Twitter")
        lines.append(f'{i}. <a href="{esc(sub["twitter_url"])}">{esc(name)} ({esc(label)}) </a>')
    if not subs:
        lines.append("Nothing yet. Use /add &lt;link or @handle&gt;.")
    return "\n".join(lines)
