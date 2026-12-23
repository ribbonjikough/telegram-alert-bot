# Architecture

```
bot/src/main.py        startup, scheduler (JobQueue), wiring
bot/src/handlers.py    commands, chat picker, membership tracking, access guard, error handler
bot/src/checker.py     the hourly check: one concurrent pipeline per destination, feeds shared per cycle
bot/src/supportedsites/  one module per website (common.py interface, twitter.py, danbooru.py) and the registry
bot/src/models.py      data classes shared by the sender and the sites
bot/src/scraper.py     Playwright timeline reader and tweet filters
bot/src/graphql.py     reads posts from X's own timeline JSON responses when the page loads them
bot/src/media.py       media lookup (gallery-dl, then fxtwitter, then fixupx) and download
bot/src/formatter.py   link parsing, t.co expansion, message layout and splitting
bot/src/sender.py      Telegram sends with retry and error classification
bot/src/notify.py      messages to the owner (PM only), with throttling and log tail
bot/src/db.py          aiosqlite storage
bot/src/cookies.py     JSON / Netscape cookie loading
bot/src/cli.py         command line flags (--lite, --mode) and the number of X tabs
bot/src/config.py      .env settings and constants
bot/src/logging_setup.py coloured console log, bot.log and error.log
```

## Check cycle

The check runs one pipeline per destination (your private chat, every group, every channel) and all pipelines run at
the same time (`asyncio.gather(..., return_exceptions=True)`, so one destination failing never stops another).
Inside a pipeline the destination's subscriptions run one after another, so its posts stay in order.

1. Read all subscriptions and group them by destination. A site's browser or client starts only when the first
   pipeline needs it, and there is one Chromium for the whole cycle (each read opens its own tab).
2. A feed `(site, key)` that several destinations subscribe to is fetched once per cycle. The first pipeline that asks
   starts the fetch as a task, and every other pipeline waits for the same task. The media preparation of its posts is
   shared the same way. Each destination then does its own deduplication and delivery.
3. For each feed, up to 15 recent X posts (replies and the pinned post are skipped) or up to 5 pages of Danbooru posts
   are read. X posts are ordered newest first: by repost time when X's timeline data is available, otherwise by their
   position on the page (which keeps a fresh repost of an old post in its right place).
4. For each subscription of a destination:
   - First check for that key and destination: X posts the latest 10 and marks the rest as seen; Danbooru posts
     everything found (up to 5 pages of 20).
   - Otherwise post every post not yet in `posted_tweets`, oldest first.
5. A post is prepared once (media lookup, download, link expansion, message text) and sent to every destination.
6. A post is marked as posted only after Telegram accepted it, so a failed send is retried at the next check.
7. The summary adds up every destination: destinations, subscriptions checked, posts sent and errors.

### Limits that keep it polite

| What | Limit |
| --- | --- |
| Chromium tabs on X at once | normal mode 3 (`X_MAX_TABS` 2 or 3), lite mode 1 (`--lite`) |
| Danbooru requests at once | 2, plus a pause between pages and after each search |
| Telegram messages | paced per chat (1.1 s private, 3.1 s group or channel); different chats go in parallel |
| Database writes | one at a time (`asyncio.Lock` in `db.py`); reads stay concurrent |

Each site session holds a semaphore (`Session.slots`) sized by `Session.concurrency()`, and the site's polite pause is
taken while the slot is still held. An error that affects a whole site, such as a rejected login, skips that site for
the remaining pipelines of the cycle. A destination that loses its post rights ends only its own pipeline.

Future multi-user grouping is described in `plans/multi_user_pipelines.md`.

## Media order

gallery-dl, then `api.fxtwitter.com`, then `api.fixupx.com`. If none works, or a file is above 50 MB, only the
text message with the tweet link is sent. Images and videos go out as single messages, never as albums. The first
text message is a Telegram reply to the last media message, like FeedReaderBot.

## Error handling

| Telegram error | Handling |
| --- | --- |
| 429 RetryAfter | wait the requested time, retry (4 attempts); sends are also paced per chat (1.1 s private, 3.1 s group or channel) so the limit is rarely reached |
| TimedOut, NetworkError, 5xx | exponential backoff, retry (4 attempts), then retried at the next check |
| 403 Forbidden, rights-related 400 | destination removed with its subscriptions, owner notified in PM |
| ChatMigrated | chat id updated in the database, send repeated |
| Other 400 BadRequest on media | retried as a document, then skipped |
| 409 Conflict, 401/404 InvalidToken | logged as critical, owner notified |

Scraper errors (login required, account missing, suspended or protected, rate limited) are logged and sent to the
owner once per six hours per kind of problem.

## Access control

Every update passes `guard` first. Only the allowed user in a private chat gets through; other users in PM get the
refusal text, and everything in groups and channels is ignored. Membership updates (`my_chat_member`) are decided in
their own handler.
