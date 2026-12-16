import asyncio
import unittest

from bot.src.formatter import build_messages, expand_text, parse_username


class ParseUsername(unittest.TestCase):
    def test_accepted_forms(self):
        for raw in ("https://x.com/GenshinImpact", "https://twitter.com/GenshinImpact", "@GenshinImpact",
                    "x.com/GenshinImpact", "https://www.x.com/GenshinImpact/status/123?s=20"):
            self.assertEqual(parse_username(raw), "GenshinImpact")

    def test_rejected_forms(self):
        for raw in ("GenshinImpact", "https://x.com/home", "https://x.com/i/status/1", "@", "@toolongusername_1234",
                    "https://example.com/GenshinImpact", ""):
            with self.assertRaises(ValueError, msg=raw):
                parse_username(raw)


class BuildMessages(unittest.TestCase):
    def test_exact_layout(self):
        msgs = build_messages("Genshin Impact", "Line one\n#Tag & <b>", "GenshinImpact", "2132324705575018968")
        self.assertEqual(msgs, [
            "<b>Genshin Impact</b>\nLine one\n#Tag &amp; &lt;b&gt;\n"
            '<a href="https://x.com/GenshinImpact/status/2132324705575018968">tweet</a>'])

    def test_no_text(self):
        self.assertEqual(build_messages("A", "", "a", "1"), ['<b>A</b>\n<a href="https://x.com/a/status/1">tweet</a>'])

    def test_long_text_is_split_with_name_first_and_link_last(self):
        text = " ".join(["word"] * 2500)  # about 12500 characters
        msgs = build_messages("A", text, "a", "1")
        self.assertGreater(len(msgs), 1)
        self.assertTrue(msgs[0].startswith("<b>A</b>"))
        self.assertTrue(msgs[-1].endswith(">tweet</a>"))
        self.assertTrue(all("<b>A</b>" not in m for m in msgs[1:]))
        self.assertTrue(all("tweet</a>" not in m for m in msgs[:-1]))
        self.assertTrue(all(len(m) < 4096 for m in msgs))
        rebuilt = " ".join(m for m in " ".join(msgs).split() if m.startswith("word"))
        self.assertEqual(rebuilt.split(), text.split())


class ExpandText(unittest.TestCase):
    def run_expand(self, text, hints):
        # No network: every link here is either hinted or unresolvable, so the client is never used.
        class Client:
            async def get(self, *a, **k):
                raise AssertionError("network must not be used")
        return asyncio.run(expand_text(text, hints, Client()))

    def test_hint_is_used(self):
        hints = {"https://t.co/abc": "https://example.com/a", "https://t.co/abcd": "https://example.com/b"}
        out = self.run_expand("See https://t.co/abc and https://t.co/abcd", hints)
        self.assertEqual(out, "See https://example.com/a and https://example.com/b")

    def test_too_long_keeps_tco(self):
        long_url = "https://example.com/" + "x" * 200
        self.assertEqual(self.run_expand("https://t.co/abc", {"https://t.co/abc": long_url}), "https://t.co/abc")


if __name__ == "__main__":
    unittest.main()
