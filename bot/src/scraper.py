"""Playwright scraper for X profile timelines."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import suppress
from dataclasses import dataclass, field

from bot.src.config import LOG_DIR, SKIP_PINNED, TWEETS_PER_CHECK
from bot.src.cookies import has_session
from bot.src.graphql import parse_timeline

log = logging.getLogger(__name__)

PAGE_TIMEOUT_MS = 45_000
TIMELINE_TIMEOUT_MS = 45_000
SCROLL_PAUSE_MS = 1_500
MAX_SCROLLS = 12
MAX_STALLS = 3
PAGE_ORDER_BASE = 10**12  # sort ids for posts read from the page, counted down so the page order is kept
BLOCKED_RESOURCES = {"media"}  # videos are fetched separately; images and fonts must load or X may render a blank page
ARTICLE = 'article a[href*="/status/"]'  # a post is ready once its permalink exists


class ScrapeError(Exception):
    """A profile could not be read."""


class LoginRequiredError(ScrapeError):
    """X wants a login: cookies are missing, invalid or expired."""


class AccountUnavailableError(ScrapeError):
    """The account does not exist, is suspended or is protected."""


@dataclass
class Tweet:
    id: str
    author: str
    display_name: str
    text: str
    url_hints: dict = field(default_factory=dict)
    is_retweet: bool = False
    truncated: bool = False
    reposter_name: str = ""  # display name of the monitored account when this is a repost
    sort_id: str = ""

    def __post_init__(self) -> None:
        self.sort_id = self.sort_id or self.id

    @property
    def url(self) -> str:
        return f"https://x.com/{self.author}/status/{self.id}"

    @property
    def header_name(self) -> str:
        """Name shown in bold: the account that posted it, which for a repost is the reposting account."""
        return self.reposter_name if self.is_retweet and self.reposter_name else self.display_name


# Runs inside the page. Emoji images become their alt text, t.co anchors keep the t.co link
# plus the expanded URL from the title attribute when X provides one.
EXTRACT_JS = r"""
() => {
  const results = [];
  document.querySelectorAll('article').forEach((article) => {
    const link = Array.from(article.querySelectorAll('a[href*="/status/"]')).find(
      (a) => /^\/[^\/?#]+\/status\/\d+\/?(?:[?#].*)?$/.test(a.getAttribute('href') || ''));
    if (!link) return;
    const m = link.getAttribute('href').match(/^\/([^\/?#]+)\/status\/(\d+)/);

    const inQuote = (el) => {
      const link = el.closest('[role="link"]');
      return !!link && article.contains(link);
    };
    const isShowMore = (n) => n.textContent.trim() === 'Show more'
      && (n.children.length === 0 || n.tagName === 'A' || n.tagName === 'BUTTON' || n.getAttribute('role') === 'button');
    const hints = {};
    const textOf = (node) => {
      let out = '';
      const walk = (n) => {
        if (n.nodeType === Node.TEXT_NODE) { out += n.textContent; return; }
        if (n.nodeType !== Node.ELEMENT_NODE) return;
        if (isShowMore(n)) return;  // the control is not part of the post
        if (n.tagName === 'IMG') { out += n.getAttribute('alt') || ''; return; }
        if (n.tagName === 'BR') { out += '\n'; return; }
        if (n.tagName === 'A') {
          const href = n.getAttribute('href') || '';
          if (href.startsWith('https://t.co/')) {
            const title = n.getAttribute('title') || '';
            if (title.startsWith('http')) hints[href] = title;
            out += href;
            return;
          }
        }
        n.childNodes.forEach(walk);
      };
      walk(node);
      return out;
    };

    const authorBox = article.querySelector('[id$="-author"]');
    const socialBox = article.querySelector('[id$="-social"]');
    const inHeader = (el) => (authorBox && authorBox.contains(el)) || (socialBox && socialBox.contains(el));
    const nameEl = Array.from(article.querySelectorAll('[data-testid="User-Name"]')).find((el) => !inQuote(el));
    let displayName = '';
    if (nameEl) {
      displayName = textOf(nameEl.querySelector('a') || nameEl).trim();
    } else if (authorBox) {
      displayName = textOf(authorBox.querySelector('div[dir="auto"]') || authorBox).trim();
    }
    let textEl = Array.from(article.querySelectorAll('[data-testid="tweetText"]')).find((el) => !inQuote(el));
    if (!textEl) {
      textEl = Array.from(article.querySelectorAll('[lang]')).find(
        (el) => !inQuote(el) && !inHeader(el) && el.innerText.trim());
    }
    let text = textEl ? textOf(textEl).trim() : '';
    if (!textEl) {  // last resort: the lines between the timestamp and the engagement counters
      const lines = article.innerText.split('\n').map((l) => l.trim());
      const at = lines.findIndex((l) => /^(\d+[smhd]|[A-Z][a-z]{2} \d{1,2}(, \d{4})?)$/.test(l));
      if (at >= 0) {
        const rest = lines.slice(at + 1);
        while (rest.length && (rest[rest.length - 1] === '' || /^[\d.,]+[KMB]?$/.test(rest[rest.length - 1])
               || /^From /.test(rest[rest.length - 1]))) rest.pop();
        text = rest.filter((l) => l !== 'Show more').join('\n').trim();
      }
    }
    const showMore = Array.from(article.querySelectorAll('a, button, [role="button"], span')).some(
      (el) => !inQuote(el) && isShowMore(el));
    if (showMore) text = text.replace(/\s*Show more\s*$/, '');
    const ctx = socialBox || article.querySelector('[data-testid="socialContext"]');
    results.push({
      id: m[2],
      author: m[1],
      displayName,
      text,
      hints,
      context: ctx ? ctx.innerText : '',
      isReply: /^Replying to @/m.test(article.innerText),
      truncated: showMore || !!article.querySelector('[data-testid="tweet-text-show-more-link"]'),
    });
  });
  return results;
}
"""


# Clicks "Show more" in the first post of a post page, so the whole text is on the page before it is read.
EXPAND_JS = r"""
() => {
  const article = document.querySelector('article');
  if (!article) return false;
  const control = Array.from(article.querySelectorAll('a, button, [role="button"], span')).find(
    (el) => el.textContent.trim() === 'Show more'
      && (el.children.length === 0 || el.tagName === 'A' || el.tagName === 'BUTTON' || el.getAttribute('role') === 'button'));
  if (!control) return false;
  control.click();
  return true;
}
"""


def _reposter(context: str) -> str:
    """'Genshin Impact reposted' gives 'Genshin Impact'; empty when the label carries no name."""
    name = (context or "").strip()
    if name.lower().endswith("reposted"):
        name = name[: -len("reposted")].strip()
    return name


def reject_reason(item: dict, profile: str) -> str | None:
    """Why an extracted article must not be posted, or None when it is fine."""
    context = (item.get("context") or "").strip()
    is_retweet = item["author"].lower() != profile.lower()
    if item.get("isReply"):
        return "reply"
    if is_retweet and not context:
        return "other account without a repost label"
    if SKIP_PINNED and "pinned" in context.lower():
        return "pinned"
    return None


def to_tweet(item: dict, profile: str) -> Tweet | None:
    """Turn one extracted article into a Tweet, or None when it must not be posted.

    Kept: own posts, quote tweets and reposts. Dropped: replies, pinned post (see SKIP_PINNED),
    and thread context from other accounts that is not a repost.
    """
    if reject_reason(item, profile):
        return None
    is_retweet = item["author"].lower() != profile.lower()
    text = item.get("text") or ""
    truncated = bool(item.get("truncated"))
    without_control = re.sub(r"\s*Show more\s*$", "", text)
    if without_control != text:  # the "Show more" control must never reach the message
        text, truncated = without_control.rstrip(), True
    return Tweet(
        id=item["id"],
        author=item["author"],
        display_name=item.get("displayName") or item["author"],
        text=text,
        url_hints=dict(item.get("hints") or {}),
        is_retweet=is_retweet,
        truncated=truncated,
        reposter_name=_reposter(item.get("context")) if is_retweet else "",
        sort_id=item.get("sort_id") or item["id"],
    )


def _sort_id_value(sort_id, fallback) -> int:
    try:
        return int(sort_id)
    except (TypeError, ValueError):
        try:
            return int(fallback)
        except (TypeError, ValueError):
            return 0


def _tweet_sort_key(tweet: Tweet) -> int:
    return _sort_id_value(tweet.sort_id, tweet.id)


def _ordered_tweets(tweets, limit: int) -> list[Tweet]:
    unique: dict[str, Tweet] = {}
    for tweet in tweets:
        current = unique.get(tweet.id)
        if current is None or _tweet_sort_key(tweet) > _tweet_sort_key(current):
            unique[tweet.id] = tweet
    return sorted(unique.values(), key=_tweet_sort_key, reverse=True)[:limit]


PROBE_JS = r"""
() => {
  const count = (s) => document.querySelectorAll(s).length;
  const time = document.querySelector('time');
  const holder = time && (time.closest('article') || time.closest('[data-testid="cellInnerDiv"]') || time.parentElement);
  return {
    article: count('article'),
    articleTestidTweet: count('article[data-testid="tweet"]'),
    tweetText: count('[data-testid="tweetText"]'),
    userName: count('[data-testid="User-Name"]'),
    time: count('time'),
    cellInnerDiv: count('[data-testid="cellInnerDiv"]'),
    holderTag: holder ? holder.tagName : null,
    holderAttrs: holder ? Array.from(holder.attributes).map((a) => a.name + '=' + a.value.slice(0, 60)) : null,
    holderHtml: holder ? holder.outerHTML.slice(0, 3500) : null,
    readyState: document.readyState,
    scripts: document.scripts.length,
    initialState: typeof window.__INITIAL_STATE__ !== 'undefined',
    resourceCount: performance.getEntriesByType('resource').length,
    badResources: performance.getEntriesByType('resource').filter((r) => r.responseStatus >= 400).slice(0, 12)
      .map((r) => r.responseStatus + ' ' + r.name.slice(0, 110)),
    articlesHtml: (() => {
      const keep = new Set(['href', 'id', 'role', 'dir', 'lang', 'alt', 'aria-label', 'datetime']);
      const clean = (el) => {
        const c = el.cloneNode(true);
        c.querySelectorAll('svg').forEach((s) => s.replaceChildren());
        c.querySelectorAll('*').forEach((n) => {
          Array.from(n.attributes).forEach((a) => {
            if (!keep.has(a.name) && !a.name.startsWith('data-')) n.removeAttribute(a.name);
          });
        });
        return c.outerHTML;
      };
      return Array.from(document.querySelectorAll('article')).slice(0, 2).map((a) => clean(a).slice(0, 7000));
    })(),
  };
}
"""


async def _keep_body(resp, parsed_items: dict[str, dict], captured: dict) -> None:
    try:
        text = await resp.text()
    except Exception:  # noqa: BLE001
        return
    if not captured.get("sample") and "full_text" in text:
        captured["sample"] = text[:60_000]
    if len(text) >= 5_000_000:
        return
    try:
        for item in parse_timeline(json.loads(text)):
            current = parsed_items.get(item["id"])
            if current is None or _sort_id_value(item.get("sort_id"), item["id"]) > \
                    _sort_id_value(current.get("sort_id"), current["id"]):
                parsed_items[item["id"]] = item
    except (ValueError, TypeError, AttributeError, KeyError):
        return


async def _dump(page, username: str, api_errors: list, captured: dict) -> None:
    """Save what the page looked like when no post rendered, so the cause can be read from logs/debug."""
    folder = LOG_DIR / "debug"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        try:
            body = (await page.inner_text("body", timeout=5_000))[:2000]
        except Exception as exc:  # noqa: BLE001
            body = f"(could not read the page text: {exc})"
        try:
            title = await page.title()
        except Exception:  # noqa: BLE001
            title = "(unknown)"
        try:
            probe = json.dumps(await page.evaluate(PROBE_JS), indent=1)
        except Exception as exc:  # noqa: BLE001
            probe = f"(probe failed: {exc})"
        (folder / f"{username}.txt").write_text(
            f"url: {page.url}\ntitle: {title}\nevents:\n" + "\n".join(api_errors)
            + f"\n\ndom probe:\n{probe}\n\npage text:\n{body}\n", encoding="utf-8")
        sample = captured.get("sample", "")
        if sample:
            (folder / f"{username}_usertweets.json").write_text(sample, encoding="utf-8")
        if captured.get("raw"):
            (folder / f"{username}_raw.json").write_text(captured["raw"], encoding="utf-8")
        await page.screenshot(path=str(folder / f"{username}.jpg"), type="jpeg", quality=55, timeout=10_000)
        log.warning("Saved debug files for @%s to %s", username, folder)
    except Exception as exc:  # noqa: BLE001 - debugging aid, never a reason to fail
        log.warning("Could not save debug files: %s", exc)


async def _diagnose(page, username: str, logged_in: bool) -> None:
    """Called when no post rendered: raise the most specific error that explains why."""
    try:
        body = (await page.inner_text("body", timeout=5_000)).lower().replace("\u2019", "'")
    except Exception:  # noqa: BLE001 - diagnosis must never hide the real problem
        body = ""
    if "account doesn't exist" in body:
        raise AccountUnavailableError(f"@{username} does not exist")
    if "account suspended" in body:
        raise AccountUnavailableError(f"@{username} is suspended")
    if "posts are protected" in body or "tweets are protected" in body:
        raise AccountUnavailableError(f"@{username} is protected")
    if not logged_in:
        raise LoginRequiredError("no logged-in cookies were loaded (cookies.txt or cookies.json with auth_token)")
    if "/login" in page.url or "/i/flow" in page.url or await page.query_selector('[data-testid="loginButton"]'):
        raise LoginRequiredError("X asks for a login: cookies are missing, invalid or expired")
    if "rate limit" in body or "something went wrong" in body:
        raise ScrapeError("X returned an error page (rate limit or temporary failure)")
    raise ScrapeError(f"no posts rendered for @{username}")


class XScraper:
    """One headless Chromium per check cycle, shared by all accounts."""

    def __init__(self, cookies: list[dict]) -> None:
        self._cookies = cookies
        self._pw = None
        self._browser = None
        self._context = None

    async def __aenter__(self) -> "XScraper":
        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        try:
            args = ["--disable-blink-features=AutomationControlled"]
            try:
                # Full Chromium in new headless mode looks more like a normal browser than the headless shell.
                self._browser = await self._pw.chromium.launch(headless=True, channel="chromium", args=args)
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not start full Chromium (%s); using the default headless browser", exc)
                self._browser = await self._pw.chromium.launch(headless=True, args=args)
            agent = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{self._browser.version} Safari/537.36"
            )
            self._context = await self._browser.new_context(
                user_agent=agent, locale="en-US", viewport={"width": 1280, "height": 2000},
                service_workers="block",  # lets the page events see X's own requests
            )
            await self._context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            if self._cookies:
                await self._context.add_cookies(self._cookies)
            await self._context.route("**/*", self._route)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        for closer in (self._context, self._browser):
            if closer is not None:
                with suppress(Exception):
                    await asyncio.wait_for(closer.close(), 20)
        if self._pw is not None:
            with suppress(Exception):
                await self._pw.stop()

    @staticmethod
    async def _route(route) -> None:
        if route.request.resource_type in BLOCKED_RESOURCES:
            await route.abort()
        else:
            await route.continue_()

    async def timeline(self, username: str, limit: int = TWEETS_PER_CHECK) -> list[Tweet]:
        """Recent posts of one account, newest first in timeline order."""
        page = await self._context.new_page()
        api_errors: list = []
        parsed_items: dict[str, dict] = {}
        captured: dict = {}
        pending: set[asyncio.Task] = set()

        def note(kind: str, text: str) -> None:
            if len(api_errors) < 40:
                api_errors.append(f"{kind}: {text[:200]}")

        def body_done(task: asyncio.Task) -> None:
            pending.discard(task)
            with suppress(asyncio.CancelledError):
                task.exception()

        def on_response(resp) -> None:
            if resp.status >= 400:
                note(f"http {resp.status}", resp.url.split("?")[0][-110:])
            if "/i/api/graphql/" in resp.url and resp.status == 200:
                note("graphql", resp.url.split("?")[0][-60:])
                task = asyncio.create_task(_keep_body(resp, parsed_items, captured))
                pending.add(task)
                task.add_done_callback(body_done)

        page.on("response", on_response)
        page.on("console", lambda m: note("console", m.text) if m.type in ("error", "warning") else None)
        page.on("pageerror", lambda e: note("pageerror", str(e)))
        page.on("requestfailed", lambda r: note("requestfailed", f"{r.url[:120]} {r.failure}"))

        def json_items() -> list:
            """Posts parsed from X's own timeline responses (independent of the page markup)."""
            return list(parsed_items.values())
        try:
            try:
                await page.goto(f"https://x.com/{username}", wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001
                raise ScrapeError(f"could not open the profile of @{username}: {exc}") from exc
            ready = False
            for _ in range(TIMELINE_TIMEOUT_MS // 500):
                if json_items() or await page.query_selector(ARTICLE):
                    ready = True
                    break
                await page.wait_for_timeout(500)
            if not ready:
                await _dump(page, username, api_errors, captured)
                await _diagnose(page, username, has_session(self._cookies))
            await page.wait_for_timeout(1_000)

            found: dict[str, Tweet] = {}
            raw_items: list = []
            reasons: dict = {}
            raw_seen: set[str] = set()
            page_order: dict[str, str] = {}  # the page has no sort ids of its own
            stalls = 0
            for _ in range(MAX_SCROLLS):
                fresh_raw = False
                items = json_items()
                from_json = bool(items)
                if not from_json:
                    items = await page.evaluate(EXTRACT_JS)
                for item in items:
                    if not from_json:
                        # The page already lists posts newest first, reposts included. Keep that order instead of
                        # sorting by tweet id, which would push a fresh repost of an old post to the end.
                        item["sort_id"] = page_order.setdefault(item["id"], str(PAGE_ORDER_BASE - len(page_order)))
                    is_new = item["id"] not in raw_seen
                    if is_new:
                        raw_seen.add(item["id"])
                        fresh_raw = True
                        raw_items.append(item)
                    tweet = to_tweet(item, username)
                    if tweet:
                        current = found.get(tweet.id)
                        if current is None or _tweet_sort_key(tweet) > _tweet_sort_key(current):
                            found[tweet.id] = tweet
                    elif is_new:
                        why = reject_reason(item, username)
                        reasons[why] = reasons.get(why, 0) + 1
                if len(found) >= limit:
                    break
                stalls = 0 if fresh_raw else stalls + 1
                if stalls >= MAX_STALLS:
                    break
                await page.evaluate("window.scrollBy(0, Math.max(600, window.innerHeight * 0.9))")
                await page.wait_for_timeout(SCROLL_PAUSE_MS)
            log.info("@%s: %d posts on the page, %d kept, dropped: %s", username, len(raw_seen), len(found),
                     reasons or "none")
            if not found:
                captured["raw"] = json.dumps(raw_items, ensure_ascii=False, indent=1)[:60000]
                await _dump(page, username, api_errors, captured)
            own_name = next((t.display_name for t in found.values() if not t.is_retweet), username)
            for t in found.values():
                if t.is_retweet and not t.reposter_name:
                    t.reposter_name = own_name
            return _ordered_tweets(found.values(), limit)
        finally:
            page.remove_listener("response", on_response)
            try:
                await page.close()
            finally:
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

    async def fill_full_text(self, tweet: Tweet) -> None:
        """The timeline cuts long posts at 'Show more'. Open the post page, press 'Show more' there if it is still
        offered, and read the whole text."""
        page = await self._context.new_page()
        try:
            await page.goto(tweet.url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            await page.wait_for_selector(ARTICLE, timeout=TIMELINE_TIMEOUT_MS)
            if await page.evaluate(EXPAND_JS):
                await page.wait_for_timeout(1_000)
            for item in await page.evaluate(EXTRACT_JS):
                if item["id"] == tweet.id:
                    tweet.text = re.sub(r"\s*Show more\s*$", "", item["text"] or tweet.text)
                    tweet.url_hints.update(item["hints"])
                    if item.get("truncated"):
                        log.warning("%s still offers 'Show more' after opening it; the text may be cut", tweet.url)
                    tweet.truncated = False
                    break
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not load the full text of %s, using the shortened text: %s", tweet.url, exc)
        finally:
            await page.close()
