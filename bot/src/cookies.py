"""Load exported browser cookies (JSON or Netscape cookies.txt) for X."""
from __future__ import annotations

import json
import time
from pathlib import Path

X_DOMAINS = ("x.com", "twitter.com")
SAMESITE = {"no_restriction": "None", "none": "None", "lax": "Lax", "strict": "Strict"}


class CookieError(Exception):
    """The cookie file exists but cannot be understood."""


def _is_x_domain(domain: str) -> bool:
    d = domain.lstrip(".").lower()
    return any(d == x or d.endswith("." + x) for x in X_DOMAINS)


def _from_json(data) -> list[dict]:
    items = data.get("cookies", []) if isinstance(data, dict) else data
    cookies = []
    for c in items:
        name, value, domain = c.get("name"), c.get("value"), c.get("domain")
        if not name or value is None or not domain or not _is_x_domain(domain):
            continue
        cookie = {
            "name": name,
            "value": str(value),
            "domain": domain,
            "path": c.get("path") or "/",
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        expires = c.get("expirationDate", c.get("expires"))
        if isinstance(expires, (int, float)) and expires > 0:
            cookie["expires"] = float(expires)
        same_site = SAMESITE.get(str(c.get("sameSite", "")).lower())
        if same_site:
            cookie["sameSite"] = same_site
        cookies.append(cookie)
    return cookies


def _from_netscape(text: str) -> list[dict]:
    cookies = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        http_only = line.startswith("#HttpOnly_")
        if http_only:
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        domain, _flag, path, secure, expires, name, value = parts
        if not _is_x_domain(domain):
            continue
        cookie = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": path or "/",
            "secure": secure.upper() == "TRUE",
            "httpOnly": http_only,
        }
        if expires.isdigit() and int(expires) > 0:
            cookie["expires"] = float(expires)
        cookies.append(cookie)
    return cookies


def load_cookies(path: Path) -> list[dict]:
    """Return Playwright-style cookie dicts. A missing file gives an empty list."""
    path = Path(path)
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        return []
    if text[0] in "[{":
        try:
            return _from_json(json.loads(text))
        except (ValueError, AttributeError) as exc:
            raise CookieError(f"{path.name} looks like JSON but could not be parsed: {exc}") from exc
    return _from_netscape(text)


def load_cookies_auto(configured: Path) -> tuple[list[dict], Path | None]:
    """Try the configured file, then cookies.txt and cookies.json next to it. First one with cookies wins.

    Returns (cookies, file_used). A file that exists but is broken is skipped with its error remembered;
    the error is raised only when no other candidate works.
    """
    configured = Path(configured)
    candidates = []
    for path in (configured, configured.with_name("cookies.txt"), configured.with_name("cookies.json")):
        if path not in candidates:
            candidates.append(path)
    first_error = None
    for path in candidates:
        try:
            cookies = load_cookies(path)
        except CookieError as exc:
            first_error = first_error or exc
            continue
        if cookies:
            return cookies, path
    if first_error:
        raise first_error
    return [], None


def has_session(cookies: list[dict]) -> bool:
    return any(c["name"] == "auth_token" for c in cookies)


def write_netscape(cookies: list[dict], path: Path) -> None:
    """gallery-dl only reads Netscape files, so the normalised cookies are written in that format."""
    far_future = int(time.time()) + 365 * 24 * 3600
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        domain = c["domain"]
        prefix = "#HttpOnly_" if c.get("httpOnly") else ""
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        expires = int(c.get("expires") or far_future)
        secure = "TRUE" if c.get("secure") else "FALSE"
        lines.append(f"{prefix}{domain}\t{include_sub}\t{c['path']}\t{secure}\t{expires}\t{c['name']}\t{c['value']}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
