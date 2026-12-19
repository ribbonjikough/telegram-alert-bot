"""Every HTML-mode message must be valid Telegram HTML: only allowed tags, and no raw <, > or & in the text."""
import unittest
from html.parser import HTMLParser

from bot.src.formatter import build_list_text, build_messages

ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "a", "code", "pre", "tg-spoiler"}
NASTY_TITLES = ["Genshin VC", "A<b>&\"c'>", "<link or @handle>", "R&D <team>", "x &amp; y"]


class _Checker(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.problems = []

    def handle_starttag(self, tag, attrs):
        if tag not in ALLOWED_TAGS:
            self.problems.append(f"unsupported start tag {tag!r}")

    def handle_endtag(self, tag):
        if tag not in ALLOWED_TAGS:
            self.problems.append(f"unsupported end tag {tag!r}")

    def handle_data(self, data):
        for ch in "<>&":
            if ch in data:
                self.problems.append(f"raw {ch!r} in text {data!r}")


def problems(text):
    checker = _Checker()
    checker.feed(text)
    checker.close()
    return checker.problems


def sub(url):
    return {"twitter_url": url, "twitter_username": url.rsplit("/", 1)[-1].lower()}


class ValidatorSelfTest(unittest.TestCase):
    def test_catches_the_original_bug(self):
        self.assertTrue(problems("Nothing yet. Use /add <link or @handle>."))
        self.assertTrue(problems("Tom & Jerry"))
        self.assertFalse(problems("Use /add &lt;link or @handle&gt; &amp; <b>go</b>"))


class ListText(unittest.TestCase):
    def test_empty_list_has_escaped_hint(self):
        text = build_list_text("Genshin VC", [])
        self.assertEqual(problems(text), [])
        self.assertIn("Use /add &lt;link or @handle&gt;.", text)
        self.assertTrue(text.startswith("Number of subscriptions: 0 (account: Genshin VC)"))

    def test_populated_list(self):
        text = build_list_text("Genshin VC", [sub("https://x.com/GenshinImpact"), sub("https://x.com/Other_1")])
        self.assertEqual(problems(text), [])
        self.assertIn('1. <a href="https://x.com/GenshinImpact">GenshinImpact (Twitter) </a>', text)
        self.assertIn("2. ", text)
        self.assertNotIn("Nothing yet", text)

    def test_titles_with_special_characters(self):
        for title in NASTY_TITLES:
            for subs in ([], [sub("https://x.com/Acme")]):
                with self.subTest(title=title, subs=len(subs)):
                    self.assertEqual(problems(build_list_text(title, subs)), [])


class ListTextWithSites(unittest.TestCase):
    def test_each_row_shows_its_site(self):
        subs = [sub("https://x.com/GenshinImpact"), sub("https://danbooru.donmai.us/posts?tags=a+b")]
        labels = {"https://x.com/GenshinImpact": ("GenshinImpact", "Twitter"),
                  "https://danbooru.donmai.us/posts?tags=a+b": ("a b", "Danbooru")}
        text = build_list_text("Genshin VC", subs, lambda s: labels[s["twitter_url"]])
        self.assertEqual(problems(text), [])
        self.assertIn(">GenshinImpact (Twitter) </a>", text)
        self.assertIn(">a b (Danbooru) </a>", text)

    def test_special_characters_in_names_and_labels_are_escaped(self):
        text = build_list_text("G", [sub("https://x.com/a")], lambda s: ("<a & b>", "T&D"))
        self.assertEqual(problems(text), [])


class TweetMessages(unittest.TestCase):
    def test_tweet_text_and_name_are_escaped(self):
        for name in NASTY_TITLES:
            for text in ("", "1 < 2 && 3 > 2 <script>", "see <link or @handle>"):
                with self.subTest(name=name, text=text):
                    for msg in build_messages(name, text, "Acme", "123"):
                        self.assertEqual(problems(msg), [])


if __name__ == "__main__":
    unittest.main()
