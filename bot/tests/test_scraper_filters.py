import unittest
from unittest.mock import patch

from bot.src.scraper import _keep_body, _ordered_tweets, to_tweet


def item(**over):
    base = {"id": "1", "author": "Acme", "displayName": "Acme Inc", "text": "hi", "hints": {}, "context": "",
            "isReply": False, "truncated": False}
    base.update(over)
    return base


class ToTweet(unittest.TestCase):
    def test_own_post_kept(self):
        t = to_tweet(item(), "acme")
        self.assertIsNotNone(t)
        self.assertFalse(t.is_retweet)

    def test_repost_kept_and_flagged(self):
        t = to_tweet(item(author="Other", context="Acme Inc reposted"), "Acme")
        self.assertTrue(t.is_retweet)
        self.assertEqual(t.url, "https://x.com/Other/status/1")

    def test_reply_dropped(self):
        self.assertIsNone(to_tweet(item(isReply=True), "Acme"))

    def test_foreign_post_without_repost_context_dropped(self):
        self.assertIsNone(to_tweet(item(author="Other"), "Acme"))

    def test_pinned_dropped(self):
        self.assertIsNone(to_tweet(item(context="Pinned"), "Acme"))

    def test_empty_display_name_falls_back_to_handle(self):
        self.assertEqual(to_tweet(item(displayName=""), "Acme").display_name, "Acme")

    def test_repost_header_uses_the_reposting_account(self):
        t = to_tweet(item(author="Other", displayName="Other Name", context="Acme Inc reposted"), "Acme")
        self.assertEqual((t.is_retweet, t.reposter_name, t.header_name), (True, "Acme Inc", "Acme Inc"))
        self.assertEqual(to_tweet(item(), "Acme").header_name, "Acme Inc")
        self.assertEqual(to_tweet(item(author="Other", context="reposted"), "Acme").reposter_name, "")


class PageOrder(unittest.TestCase):
    def test_sort_ids_from_page_position_keep_the_timeline_order(self):
        # A fresh repost of an old post (small id) must stay first, as it is on the page.
        items = [item(id="500", author="Other", context="reposted", sort_id=str(10**12)),
                 item(id="900", sort_id=str(10**12 - 1)), item(id="800", sort_id=str(10**12 - 2))]
        tweets = [to_tweet(i, "Acme") for i in items]
        self.assertEqual([t.id for t in _ordered_tweets(tweets, 3)], ["500", "900", "800"])
        self.assertEqual([t.id for t in _ordered_tweets(tweets, 2)], ["500", "900"])


class KeepBody(unittest.IsolatedAsyncioTestCase):
    async def test_parses_once_deduplicates_and_keeps_one_capped_sample(self):
        class Response:
            def __init__(self, body):
                self.body = body

            async def text(self):
                return self.body

        first = item(id="1")
        second = item(id="2")
        first_body = '{"full_text":"first"}' + " " * 70_000
        second_body = '{"full_text":"second"}'
        parsed_items = {}
        captured = {}
        with patch("bot.src.scraper.parse_timeline", side_effect=[[first], [first, second]]) as parser:
            await _keep_body(Response(first_body), parsed_items, captured)
            await _keep_body(Response(second_body), parsed_items, captured)

        self.assertEqual(parsed_items, {"1": first, "2": second})
        self.assertEqual(captured, {"sample": first_body[:60_000]})
        self.assertEqual(parser.call_count, 2)


if __name__ == "__main__":
    unittest.main()
