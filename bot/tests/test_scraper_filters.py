import unittest

from bot.src.scraper import to_tweet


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


if __name__ == "__main__":
    unittest.main()
