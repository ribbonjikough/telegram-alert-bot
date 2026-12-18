"""Read posts from X's GraphQL timeline responses, independent of the page markup.

The parser walks the JSON generically (instructions -> entries -> tweet_results) so small schema
changes, such as the screen name moving from legacy to core, do not break it.
"""
from __future__ import annotations

import html


def _user(result: dict) -> tuple[str, str]:
    user = ((result.get("core") or {}).get("user_results") or {}).get("result") or {}
    core, legacy = user.get("core") or {}, user.get("legacy") or {}
    return (core.get("screen_name") or legacy.get("screen_name") or "",
            core.get("name") or legacy.get("name") or "")


def _unwrap(result):
    """Tweets with visibility rules arrive wrapped as {"tweet": {...}}."""
    if isinstance(result, dict) and result.get("tweet") and not result.get("legacy"):
        return result["tweet"]
    return result


def _tweet_results(node, found: list) -> None:
    """Collect the tweets of one timeline entry without descending into a tweet (quotes, reposts)."""
    if isinstance(node, dict):
        results = node.get("tweet_results")
        if isinstance(results, dict) and results.get("result"):
            found.append(results["result"])
            return
        for value in node.values():
            _tweet_results(value, found)
    elif isinstance(node, list):
        for value in node:
            _tweet_results(value, found)


def _item(result, pinned: bool) -> dict | None:
    result = _unwrap(result)
    if not isinstance(result, dict):
        return None
    wrapper_legacy = result.get("legacy") or {}
    reposted = (wrapper_legacy.get("retweeted_status_result") or {}).get("result")
    source = _unwrap(reposted) if reposted else result
    legacy = source.get("legacy") or {}
    tweet_id = source.get("rest_id") or legacy.get("id_str")
    sort_id = (result.get("rest_id") or wrapper_legacy.get("id_str")) if reposted else tweet_id
    author, name = _user(source)
    if not tweet_id or not author:
        return None

    note = (((source.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result")) or {}
    text = note.get("text") or legacy.get("full_text") or ""
    entity_sets = [note.get("entity_set") or {}, legacy.get("entities") or {}, legacy.get("extended_entities") or {}]
    hints, strip = {}, []
    for entities in entity_sets:
        for link in entities.get("urls") or []:
            if link.get("url") and link.get("expanded_url"):
                hints[link["url"]] = link["expanded_url"]
        strip += [m["url"] for m in entities.get("media") or [] if m.get("url")]
    permalink = (legacy.get("quoted_status_permalink") or {}).get("url")
    if permalink:
        strip.append(permalink)
    for url in set(strip):  # media and quote links are shown as attachments, not as text
        text = text.replace(url, "")

    if pinned and reposted:
        context = "Pinned reposted"
    elif pinned:
        context = "Pinned"
    elif reposted:
        context = "reposted"
    else:
        context = ""
    return {
        "id": str(tweet_id),
        "sort_id": str(sort_id or tweet_id),
        "author": author,
        "displayName": name or author,
        "text": html.unescape(text).strip(),
        "hints": {k: v for k, v in hints.items() if k not in strip},
        "context": context,
        "isReply": bool(legacy.get("in_reply_to_status_id_str")),
        "truncated": False,
    }


def _instruction_blocks(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "instructions" and isinstance(value, list):
                yield value
            else:
                yield from _instruction_blocks(value)
    elif isinstance(node, list):
        for value in node:
            yield from _instruction_blocks(value)


def parse_timeline(data) -> list[dict]:
    """Posts of one GraphQL response in timeline order, shaped like the items the page script returns."""
    items = []
    for block in _instruction_blocks(data):
        for instruction in block:
            if not isinstance(instruction, dict):
                continue
            entries = instruction.get("entries") or ([instruction["entry"]] if instruction.get("entry") else [])
            for entry in entries:
                results: list = []
                _tweet_results(entry.get("content") or {}, results)
                for result in results:
                    item = _item(result, pinned=instruction.get("type") == "TimelinePinEntry")
                    if item:
                        items.append(item)
    return items
