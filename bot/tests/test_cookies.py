import json
import tempfile
import unittest
from pathlib import Path

from bot.src.cookies import CookieError, has_session, load_cookies, write_netscape

JSON_COOKIES = [
    {"name": "auth_token", "value": "t", "domain": ".x.com", "path": "/", "secure": True, "httpOnly": True,
     "expirationDate": 1893456000.5, "sameSite": "no_restriction"},
    {"name": "ct0", "value": "c", "domain": ".twitter.com", "path": "/", "secure": True},
    {"name": "other", "value": "o", "domain": ".example.com", "path": "/"},
]
NETSCAPE = (
    "# Netscape HTTP Cookie File\n"
    "#HttpOnly_.x.com\tTRUE\t/\tTRUE\t1893456000\tauth_token\ttoken\n"
    ".x.com\tTRUE\t/\tTRUE\t0\tct0\tcsrf\n"
    ".example.com\tTRUE\t/\tFALSE\t0\tnope\tx\n"
)


class Cookies(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c"
            p.write_text(text, encoding="utf-8")
            return load_cookies(p)

    def test_json_list_filters_domains(self):
        cookies = self.load(json.dumps(JSON_COOKIES))
        self.assertEqual([c["name"] for c in cookies], ["auth_token", "ct0"])
        self.assertEqual(cookies[0]["sameSite"], "None")
        self.assertTrue(has_session(cookies))

    def test_json_storage_state(self):
        self.assertEqual(len(self.load(json.dumps({"cookies": JSON_COOKIES}))), 2)

    def test_netscape(self):
        cookies = self.load(NETSCAPE)
        self.assertEqual([c["name"] for c in cookies], ["auth_token", "ct0"])
        self.assertTrue(cookies[0]["httpOnly"])
        self.assertNotIn("expires", cookies[1])

    def test_missing_file_and_bad_json(self):
        self.assertEqual(load_cookies(Path("does-not-exist.json")), [])
        with self.assertRaises(CookieError):
            self.load("[{broken")

    def test_netscape_roundtrip(self):
        cookies = self.load(json.dumps(JSON_COOKIES))
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out.txt"
            write_netscape(cookies, out)
            again = load_cookies(out)
        self.assertEqual([(c["name"], c["value"]) for c in again], [(c["name"], c["value"]) for c in cookies])


if __name__ == "__main__":
    unittest.main()
