# Supported sites

Subscriptions are added with `/add <link>` in the private chat. The bot finds the right site from the link.

| Site | Category | URL Example | Method | Auth Required | Notes |
| --- | --- | --- | --- | --- | --- |
| X / Twitter | `twitter` | `https://x.com/GenshinImpact` or `@GenshinImpact` | Playwright reads the profile page (X timeline data when the page loads it); media through gallery-dl, then fxtwitter and fixupx | Yes: `cookies.txt` or `cookies.json` from a logged-in x.com session | Reposts and quote tweets are forwarded, replies and the pinned post are skipped. The first check posts the latest 10. |
| Danbooru | `danbooru` | `https://danbooru.donmai.us/posts?tags=umamusume+swimsuit` | Danbooru JSON API (`/posts.json`), no browser | Yes: `DANBOORU_USERNAME` and `DANBOORU_API_KEY` in `.env` | Up to 3 tags per search. All ratings are posted unless the link has a `rating:` tag. Reads 5 pages of 20 posts on the first check and on every check, and posts oldest first. mp4 posts are sent as video (gallery-dl, up to 50 MB). webm posts are converted to mp4 with ffmpeg first (ffmpeg is optional and must be on PATH); without ffmpeg, after a failed conversion, or when the result is above 50 MB, the message with the link preview is sent instead. Everything else is sent as a message with a link preview. The bold title shows the tags as typed. |

## Adding a site

Each site is one file in `bot/src/supportedsites/`, in the same spirit as the extractor modules of gallery-dl.

1. Create `bot/src/supportedsites/<name>.py` with a `Site` subclass and a module level `SITE = <Class>()`. The base
   classes are in `common.py`: `parse()` recognises and normalises a link, `session()` returns a `Session` whose
   `fetch_posts()` reads the newest posts and whose `prepare()` builds the Telegram messages.
2. Add `"<name>"` to `ENABLED` in `bot/src/supportedsites/__init__.py`.
3. Add a row to the table above. A test fails when a registered site is missing from this file.
4. Add tests in `bot/tests/`.

Deduplication, ordering, scheduling, error notifications and the database need no changes: posts are remembered per
chat, site and post id.

To limit how many requests to the new site run at the same time (all destinations share them), override
`Session.concurrency()`. The site's `pause_between_keys` is taken after each read while that slot is still held.
