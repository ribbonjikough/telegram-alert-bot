import asyncio
import json
import unittest
from unittest.mock import patch

from bot.src.graphql import parse_timeline
from bot.src.scraper import _keep_body, _ordered_tweets, to_tweet


def tweet(rest_id, text, screen="Acme", name="Acme Inc", legacy_extra=None, new_user=False, **extra):
    user = {"core": {"screen_name": screen, "name": name}} if new_user else {"legacy": {"screen_name": screen, "name": name}}
    legacy = {"full_text": text, "entities": {}}
    legacy.update(legacy_extra or {})
    return {"__typename": "Tweet", "rest_id": rest_id, "core": {"user_results": {"result": user}},
            "legacy": legacy, **extra}


def entry(result, entry_id="tweet-1"):
    return {"entryId": entry_id, "content": {"itemContent": {"tweet_results": {"result": result}}}}


def response(entries, pin=None):
    instructions = [{"type": "TimelineAddEntries", "entries": entries}]
    if pin:
        instructions.insert(0, {"type": "TimelinePinEntry", "entry": pin})
    return {"data": {"user": {"result": {"timeline": {"timeline": {"instructions": instructions}}}}}}


class ParseTimeline(unittest.TestCase):
    def test_order_pinned_and_filters(self):
        data = response(
            [entry(tweet("3", "newest")), entry(tweet("2", "a reply", legacy_extra={"in_reply_to_status_id_str": "9"})),
             entry(tweet("1", "oldest")), {"entryId": "cursor-bottom-1", "content": {"value": "x"}}],
            pin=entry(tweet("0", "pinned one"), "tweet-0"))
        items = parse_timeline(data)
        self.assertEqual([i["id"] for i in items], ["0", "3", "2", "1"])
        kept = [t.id for t in (to_tweet(i, "acme") for i in items) if t]
        self.assertEqual(kept, ["3", "1"])  # pinned and reply dropped

    def test_text_cleaning_and_hints(self):
        legacy = {"entities": {"urls": [{"url": "https://t.co/L1", "expanded_url": "https://example.com/page"}],
                               "media": [{"url": "https://t.co/M1"}]},
                  "quoted_status_permalink": {"url": "https://t.co/Q1"}}
        item = parse_timeline(response([entry(tweet(
            "5", "Tom &amp; Jerry &lt;3 https://t.co/L1 https://t.co/M1 https://t.co/Q1", legacy_extra=legacy))]))[0]
        self.assertEqual(item["text"], "Tom & Jerry <3 https://t.co/L1")
        self.assertEqual(item["hints"], {"https://t.co/L1": "https://example.com/page"})

    def test_repost_uses_original_author(self):
        original = tweet("7", "original text", screen="Other", name="Other Name")
        wrapper = tweet("8", "RT @Other: original text", legacy_extra={"retweeted_status_result": {"result": original}})
        item = parse_timeline(response([entry(wrapper)]))[0]
        self.assertEqual((item["id"], item["sort_id"], item["author"], item["displayName"], item["context"]),
                         ("7", "8", "Other", "Other Name", "reposted"))
        repost = to_tweet(item, "Acme")
        self.assertTrue(repost.is_retweet)
        self.assertEqual(repost.url, "https://x.com/Other/status/7")

    def test_out_of_order_responses_are_sorted_before_limiting(self):
        older = parse_timeline(response([entry(tweet("100", "older"))]))
        newer = parse_timeline(response([entry(tweet("300", "newer"))]))
        tweets = [to_tweet(item, "Acme") for item in older + newer]
        self.assertEqual([t.id for t in _ordered_tweets(tweets, 1)], ["300"])

    def test_fresh_repost_sorts_by_wrapper_id_and_deduplicates_original(self):
        original = tweet("100", "reposted text", screen="Other")
        repost = tweet("300", "RT @Other: reposted text",
                       legacy_extra={"retweeted_status_result": {"result": original}})
        older_post = tweet("200", "older post")

        class FakeResponse:
            def __init__(self, data):
                self.data = data

            async def text(self):
                return json.dumps(self.data)

        parsed_items = {}

        async def collect_responses():
            await _keep_body(FakeResponse(response([entry(original), entry(older_post)])), parsed_items, {})
            await _keep_body(FakeResponse(response([entry(repost), entry(repost, "tweet-2")])), parsed_items, {})

        asyncio.run(collect_responses())
        tweets = [to_tweet(item, "Acme") for item in parsed_items.values()]
        ordered = _ordered_tweets(tweets, 10)
        self.assertEqual([t.id for t in ordered], ["100", "200"])
        self.assertEqual([t.sort_id for t in ordered], ["300", "200"])
        self.assertTrue(ordered[0].is_retweet)

    def test_pinned_repost_is_dropped_when_skipping_pinned(self):
        original = tweet("7", "original text", screen="Other", name="Other Name")
        wrapper = tweet("8", "RT @Other: original text", legacy_extra={"retweeted_status_result": {"result": original}})
        item = parse_timeline(response([], pin=entry(wrapper)))[0]
        self.assertEqual(item["context"], "Pinned reposted")
        with patch("bot.src.scraper.SKIP_PINNED", True):
            self.assertIsNone(to_tweet(item, "Acme"))

    def test_visibility_wrapper_new_user_schema_and_long_text(self):
        inner = tweet("9", "short", new_user=True,
                      note_tweet={"note_tweet_results": {"result": {"text": "the full long text", "entity_set": {}}}})
        item = parse_timeline(response([entry({"__typename": "TweetWithVisibilityResults", "tweet": inner})]))[0]
        self.assertEqual((item["author"], item["text"]), ("Acme", "the full long text"))

    def test_module_entries_and_garbage(self):
        module = {"entryId": "profile-conversation-1", "content": {"items": [
            {"item": {"itemContent": {"tweet_results": {"result": tweet("11", "in a module")}}}}]}}
        self.assertEqual([i["id"] for i in parse_timeline(response([module]))], ["11"])
        self.assertEqual(parse_timeline({"data": {}}), [])
        self.assertEqual(parse_timeline([1, "x", None]), [])


if __name__ == "__main__":
    unittest.main()
