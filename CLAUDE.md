# CLAUDE.md

Guidance for Claude (and other agents) working in this repository.

## Rules that always apply

1. No emojis anywhere: code, comments, docstrings, log messages, database values, README text and every Telegram
   reply the bot generates. Use plain ASCII punctuation and Telegram HTML tags (`b`, `i`, `a`, `code`, `pre`) only.
   Text scraped from a tweet is passed through as written.
2. Do not assume. If a behaviour is not defined in the README, this file or the original spec, ask the owner first.
3. The bot answers only the user in `ALLOWED_USER_ID`, only in a private chat. Error notifications go only to that user.
4. Never hardcode secrets or the allowed user id. They come from `.env`. Never log the bot token (httpx logging is
   kept at WARNING for that reason).
5. Never commit `.env`, `cookies.json`, `cookies.txt`, `bot_memory.db` or log files.

## Layout

- `bot/src` application code, `bot/tests` unit tests (stdlib unittest), `bot/scripts` setup scripts,
  `bot/tools` manual tools, `docs` documentation, `plans` design notes for future work (see
  `plans/multi_user_pipelines.md`), `logs` runtime logs (ignored by git).
- Run from the repository root with the venv active: `python -m bot.src.main`.
- Tests: `python -m unittest discover -s bot/tests -t .`

## Conventions

- Python 3.12, async everywhere, aiosqlite for storage, python-telegram-bot v20+ (JobQueue for scheduling).
- Log with `logging.getLogger(__name__)`. Levels: DEBUG, INFO, SUCCESS (custom, `log.success`), WARNING, ERROR,
  CRITICAL. The console colours are defined in `bot/src/logging_setup.py`; do not change them without being asked.
- Telegram errors are classified in `bot/src/sender.py::tg_call`. `BadRequest` is a subclass of `NetworkError` in
  python-telegram-bot, so it must be caught first.
- Media order is fixed: gallery-dl, then fxtwitter, then fixupx, then link only. Never add yt-dlp.
- Database access goes through `bot/src/db.py`. Everything is scoped by `owner_user_id` for multi-tenant readiness.
- A new website is one file in `bot/src/supportedsites/` (see `docs/supportedsites.md`): a `Site` subclass, a module
  level `SITE`, an entry in `ENABLED` and a row in the docs table. `checker.py` and `handlers.py` must stay site-agnostic.
- Every Telegram send to a chat goes through `tg_call(..., chat_id=...)` so it is paced under Telegram's limits.
- The check runs one concurrent pipeline per destination (`checker.py`); the subscriptions inside a destination stay
  sequential so its posts keep their order. Feeds and media preparation are shared per cycle through in-flight tasks.
  Never fetch a feed from inside a pipeline directly: go through `_Cycle.posts()` and `_Cycle.prepare()`.
- Site limits live in `Session.concurrency()` (X tabs, Danbooru requests). Database writes must use the `_locked`
  decorator in `db.py`, never a bare `execute` plus `commit` outside it.
- Run modes: `python -m bot.src.main` is normal mode (3 X tabs, or `X_MAX_TABS` 2), `--lite` or `--mode lite` is
  lite mode (1 X tab, for low RAM or X rate-limit caution). Danbooru and Telegram stay parallel in both.
- Keep changes small. New non-trivial logic gets a unit test in `bot/tests`.

## Behaviour decided with the owner

- Keep emojis that appear inside scraped tweet text.
- Skip the pinned post (`SKIP_PINNED` in config). Forward retweets and quote tweets, skip replies.
- A repost is headed with the monitored account's name, its text starts with `RT @original:`, and the `tweet` link
  goes to the original post.
- The first text message is a Telegram reply to the last media message; further messages of a split tweet are not.
- Posts are ordered newest first by `sort_id`: repost time when X's timeline data is used, page position otherwise.
- Danbooru: up to 3 tags, no default rating filter, 5 pages of 20 on the first check and on every check, posted oldest
  first. Static posts are one HTML message with link preview on; mp4 is sent as video through gallery-dl (up to 50 MB),
  webm is converted to mp4 with ffmpeg first (never sent as a document), everything else falls back to the preview
  message. The bold title shows the tags exactly as typed; the lowercase key is used for requests and duplicates.
  The API key never goes on a command line: gallery-dl gets a temporary config file with `extractor.danbooru.username`
  and `extractor.danbooru.password` (the API key is the password), deleted right after the call.
- Expand t.co links, but keep the t.co link when the expanded URL is longer than 100 characters.
- Split long tweets into several messages. Name is in the first message, the tweet link in the last.
- First check of a new account for a destination posts the latest 10 and marks the rest of the 15 scraped as seen.
- Videos above 50 MB are not sent; the text message with the tweet link still is.
- When the bot is removed or demoted in a chat, the chat and its subscriptions are deleted.
