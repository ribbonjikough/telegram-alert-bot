# Twitter/X Feed Reader Bot for Telegram

A self-hosted Telegram bot that watches X (Twitter) accounts and forwards new posts to your private chat, groups
and channels, in the style of FeedReaderBot. It checks every hour, never reposts a tweet, and can be controlled
only by one allowed user.

## Features

- Subscribe a private chat, group or channel to any number of X accounts and Danbooru searches (see
  [docs/supportedsites.md](docs/supportedsites.md) for the supported sites and how to add one)
- Hourly check (configurable) plus a manual `/check`
- Images and videos are sent as single messages, followed by one text message that is a Telegram reply to the last
  media message (when a long tweet is split, only the first text message is a reply):

  ```
  <b>Display Name</b>
  tweet text with hashtags and links
  <a href="https://x.com/user/status/123">tweet</a>
  ```
- Retweets and quote tweets are forwarded, replies and the pinned post are skipped. A repost is headed with the
  monitored account's name and starts with `RT @original:`, like FeedReaderBot
- t.co links are expanded to the real URL (kept as t.co when the real URL is longer than 100 characters)
- Long tweets are split into several messages
- Persistent deduplication in SQLite, so a restart never reposts
- Groups and channels are picked through Telegram's own chat picker, and the bot checks that it is an administrator
- Errors are logged to `logs/` and sent to the owner in PM (only the owner)

## Requirements

- Python 3.12
- A bot token from @BotFather
- Your numeric Telegram user id
- A cookie export from a logged-in x.com session, saved as `cookies.txt` or `cookies.json` (see `docs/cookies.md`)

## Setup

Always work inside the virtual environment `.venv`. Do not install the packages globally.

### Windows (PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env
```

If PowerShell blocks the activation script, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

### Linux / macOS

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env
```

On a fresh Linux server Chromium also needs system libraries: `python -m playwright install-deps chromium`
(needs sudo). `bot/scripts/setup.sh` and `bot/scripts/setup.ps1` run these steps for you.

Every time you open a new terminal, activate the environment again before running anything
(`source .venv/bin/activate` or `.\.venv\Scripts\Activate.ps1`).

## Configuration

Edit `.env`:

| Variable | Meaning |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | token from @BotFather |
| `ALLOWED_USER_ID` | your numeric Telegram id, the only user allowed to use the bot |
| `CHECK_INTERVAL_SECONDS` | seconds between checks, default 3600, minimum 60 |
| `COOKIES_FILE_PATH` | cookie file, JSON or Netscape, default `cookies.txt`; `cookies.json` is tried too if the first has no cookies |
| `DB_PATH` | SQLite file, default `bot_memory.db` |
| `DANBOORU_USERNAME` | your Danbooru username (needed for Danbooru searches) |
| `DANBOORU_API_KEY` | your Danbooru API key (needed for Danbooru searches) |
| `X_MAX_TABS` | optional, 1 to 3: Chromium tabs reading X at the same time when no mode flag is given (default 3) |

Reminder: `TELEGRAM_BOT_TOKEN` and `ALLOWED_USER_ID` ship as placeholders. The bot refuses to start until you
replace both. Relative paths are resolved from the repository root.

Constants that are not in `.env` (scrape depth, first-run count, pinned handling, URL length limit) live at the top of
`bot/src/config.py`.

## Danbooru

Danbooru searches use the official JSON API, without a browser. Send a search link to `/add`:

```
/add https://danbooru.donmai.us/posts?tags=umamusume+swimsuit
```

- Up to 3 tags per search. Extra parts of the link such as `&z=5` or a trailing `+` are ignored.
- No rating filter is added, so every rating is posted unless the link itself contains a `rating:` tag. Posting
  Explicit posts to public groups or channels can break Telegram's rules and get a chat restricted.
- Pages 1 to 5 (20 posts each) are read on the first check and on every check. New posts are sent oldest first.
- Rate limits: Danbooru allows 10 read requests per second in total. The bot makes about one request per second
  (a pause between pages and between searches) and waits for the `Retry-After` time on an HTTP 429. gallery-dl's own
  requests for videos are extra, so keep the number of Danbooru searches modest.
- Telegram limits a bot to about 1 message per second in a chat and 20 per minute in a group or channel. Every send is
  paced to stay under that (1.1 s in private chats, 3.1 s in groups and channels), so the first check of a new search
  with 100 posts takes about 5 minutes per group. A flood limit (HTTP 429) from Telegram holds back that chat only.
- A static image is sent as one message with a link preview. mp4 posts are downloaded with gallery-dl and sent as video
  (up to 50 MB). webm posts are converted to mp4 with ffmpeg first. ffmpeg is optional and must be on PATH; without it,
  after a failed conversion, or when the result is above 50 MB, the link preview message is sent instead. Anything
  else, or a failed download, also falls back to the link preview message.
- The bold title shows the tags as you typed them (`UMAMUSUME Swimsuit`), while searches, duplicates and `/remove` use
  the lowercase form, so the same search in another casing is not added twice.
- Your API key is handed to gallery-dl through a temporary config file in the post's temp folder (readable only by you
  on Linux and macOS), never on the command line, and the file is deleted as soon as gallery-dl has run. It is also
  removed from error messages.

API key: log in to Danbooru, open My Account, generate an API key, then copy it into `DANBOORU_API_KEY` in `.env`
and put your account name in `DANBOORU_USERNAME`. Reminder: both ship as placeholders; fill them in `.env` before the
first live check. Without them Danbooru searches are skipped and you get a message in PM.

## Run

```bash
python -m bot.src.main            # normal mode
python -m bot.src.main --lite     # lite mode
```

Every check runs one pipeline per destination (your private chat, each group, each channel), all at the same time.
Inside a destination the subscriptions run one after another, so its posts stay in order. A feed that several
destinations share is fetched once per check, and the failure of one destination never stops another.

| Mode | Command | X tabs at once | Use it when |
| --- | --- | --- | --- |
| Normal | `python -m bot.src.main` or `--mode normal` | 3 (`X_MAX_TABS=2` allows 2) | you follow several X accounts and want fast checks |
| Lite | `python -m bot.src.main --lite` or `--mode lite` | 1 | low RAM, or you want to be gentle with X's rate limits |

There is still a single Chromium process in both modes; the modes only change how many tabs read X at once. Danbooru
requests (2 at a time) and Telegram sends (different chats in parallel) work the same in both. `--lite` always means
1 tab. Without a flag, `X_MAX_TABS` in `.env` decides (default 3), and `--mode normal` uses 3 unless `X_MAX_TABS` is 2.
The startup line in the log shows the mode in use.

A check runs 5 seconds after startup (it reads the latest 15 posts of every account), then every `CHECK_INTERVAL_SECONDS`. Stop with Ctrl+C.
Run only one instance per token; a second one causes a 409 Conflict.

## Using the bot

Everything happens in your private chat with the bot.

| Command | What it does |
| --- | --- |
| `/start` | registers your private chat and shows help |
| `/group` | shows saved groups plus "-- Configure a new group --", which opens Telegram's group picker |
| `/channel` | the same for channels |
| `/group_list` (or `/destinations`) | lists saved destinations with their ids |
| `/add <link or @handle>` | subscribe the selected chat to one or more X accounts or Danbooru search links |
| `/remove` | shows inline buttons with the selected chat's accounts to remove (or `/remove <link>`) |
| `/list` | lists the selected chat's subscriptions |
| `/check` | runs a check right now |
| `/cancel` | back to the private chat |

Adding a group or channel:

1. Add the bot to the group or channel and promote it to Administrator (for a channel it must be allowed to post).
2. Send `/group` or `/channel` and press "-- Configure a new group --" (or "channel").
3. Choose the chat in Telegram's picker. The bot checks that it is in the chat and is an administrator, then saves it.
4. Use `/add`, `/remove` and `/list`. They apply to the selected chat until you send `/cancel`, which returns to your
   private chat. Saved chats appear as buttons next time (`/group Name`).

If the bot is added and promoted by you, it also registers the chat by itself and tells you in PM. If the bot is removed
or demoted, the chat, its subscriptions and its dedup memory are deleted and you have to configure it again.

Example `/list` output:

```
Number of subscriptions: 2 (account: Genshin VC)

1. GenshinImpact (Twitter)
2. umamusume swimsuit (Danbooru)
```

## Logs

`logs/bot.log` holds the normal log, `logs/error.log` only errors. Both rotate. The console shows the same lines in
colour. Errors that need your attention also arrive in your PM with the last lines of `error.log`.

## Tests

```bash
python -m unittest discover -s bot/tests -t .
```

`python -m bot.tools.scrape_test <username> [--media]` reads one account without Telegram, which is the quickest way
to debug cookies or X layout changes.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| "ALLOWED_USER_ID is not set" at startup | fill in `.env` |
| "X login problem" in PM | cookies missing or expired, export new ones (`docs/cookies.md`) |
| "no posts rendered" | X returned an empty or error page, try `bot.tools.scrape_test`; check the account language is English |
| "Executable doesn't exist" | run `python -m playwright install chromium` |
| Conflict (409) | another copy of the bot is running with the same token |
| Chat removed after a send error | Telegram answered 403 or a rights error; add the bot as Administrator again |
| No videos | gallery-dl and fxtwitter both failed or the file is above 50 MB; the tweet link is still sent |

## Known limits

- Scraping X is fragile. If X changes its page layout, `EXTRACT_JS` in `bot/src/scraper.py` is the place to fix.
- A repost is shown like FeedReaderBot: the monitored account's name, `RT @original: text`, and a link to the original post.
- The scraper reads English labels ("Pinned", "Replying to"), so keep the cookie account's language on English.
