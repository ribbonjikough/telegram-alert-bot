import unittest

from bot.src.config import ROOT
from bot.src.supportedsites import ENABLED, SITES, get_site, match_site


class Registry(unittest.TestCase):
    def test_twitter_links_and_handles(self):
        for text in ("https://x.com/GenshinImpact", "https://twitter.com/GenshinImpact", "@GenshinImpact",
                     "  https://www.x.com/GenshinImpact/status/123?s=20  "):
            with self.subTest(text=text):
                site, sub = match_site(text)
                self.assertEqual((site.category, sub.key, sub.url), ("twitter", "genshinimpact", "https://x.com/GenshinImpact"))

    def test_danbooru_links(self):
        for text in ("https://danbooru.donmai.us/posts?tags=umamusume+translated+swimsuit+&z=5",
                     "danbooru.donmai.us/posts?tags=UMAMUSUME%20translated%20swimsuit"):
            with self.subTest(text=text):
                site, sub = match_site(text)
                self.assertEqual((site.category, sub.key), ("danbooru", "umamusume translated swimsuit"))

    def test_unsupported_text_is_rejected(self):
        for text in ("https://example.com/GenshinImpact", "GenshinImpact", "https://pixiv.net/en/users/1", "",
                     "https://gelbooru.com/index.php?page=post&s=list&tags=a"):
            with self.subTest(text=text):
                self.assertIsNone(match_site(text))

    def test_recognised_but_invalid_links_give_a_message(self):
        for text in ("https://x.com/home", "@", "https://danbooru.donmai.us/posts?tags=",
                     "https://danbooru.donmai.us/posts?tags=a+b+c+d", "https://danbooru.donmai.us/posts/12024520"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    match_site(text)

    def test_get_site(self):
        self.assertEqual(get_site("danbooru").label, "Danbooru")
        self.assertEqual(get_site("twitter").label, "Twitter")
        with self.assertRaises(KeyError):
            get_site("nowhere")

    def test_registry_and_docs_agree(self):
        self.assertEqual([s.category for s in SITES], ENABLED)
        docs = (ROOT / "docs" / "supportedsites.md").read_text(encoding="utf-8")
        for site in SITES:
            with self.subTest(site=site.category):
                self.assertIn(f"`{site.category}`", docs)
                self.assertTrue(site.label)


if __name__ == "__main__":
    unittest.main()
