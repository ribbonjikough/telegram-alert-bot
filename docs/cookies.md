# Exporting X cookies

X often hides timelines from logged-out visitors, so the bot loads cookies from a logged-in browser.

1. Log in to x.com in a normal browser. A separate account used only for the bot is safer than your main one.
2. Export the cookies of x.com with any browser cookie-export extension. Both formats are accepted:
   - JSON (a list of cookie objects, or a Playwright storage-state file with a "cookies" key)
   - Netscape `cookies.txt`
3. Save the file as `cookies.txt` (or `cookies.json`) in the repository root. The bot tries `COOKIES_FILE_PATH`, then
   `cookies.txt`, then `cookies.json`, and uses the first one that contains cookies.
4. The file must contain the `auth_token` and `ct0` cookies. The bot logs a warning when `auth_token` is missing.

Notes:
- Keep the X interface language of that account on English. The scraper recognises "Pinned" and "Replying to"
  by their English text.
- Treat the file like a password. It is in `.gitignore`; never commit it.
- Cookies expire. When they do, the owner receives a "X login problem" message in PM: export fresh cookies and
  replace the file. No restart is needed, the file is read at every check.
