import html
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from bot.src.config import CHUNK_LIMIT
from bot.src.media import MediaError, MediaItem, MediaTooLarge
from bot.src.supportedsites import danbooru
from bot.src.supportedsites.common import Env, FetchError
from bot.tests.test_telegram_html import problems

PREVIEW = "https://cdn.donmai.us/360x360/86/7e/867e1ef0b5153752f8bb510bc7d7ec98.jpg"
EXAMPLE = {
    "id": 12024520,
    "tag_string_character": "t.m._opera_o_(umamusume) meisho_doto_(umamusume)",
    "tag_string_copyright": "umamusume",
    "tag_string_artist": "suzuneiroekaki",
    "tag_string": "2girls absurdres ahoge animal_ears bikini",
    "preview_file_url": PREVIEW,
    "file_ext": "jpg",
}


class ParseSearchUrl(unittest.TestCase):
    def test_example_from_the_spec(self):
        sub = danbooru.parse_search_url("https://danbooru.donmai.us/posts?tags=umamusume+translated+swimsuit+&z=5")
        self.assertEqual(sub.key, "umamusume translated swimsuit")
        self.assertEqual(sub.url, "https://danbooru.donmai.us/posts?tags=umamusume+translated+swimsuit")

    def test_variants_are_normalised(self):
        cases = {
            "https://danbooru.donmai.us/posts?tags=A%20b%20%20c": "a b c",
            "http://www.danbooru.donmai.us/posts/?tags=a+a+b": "a b",
            "danbooru.donmai.us/posts?page=2&tags=rating%3Ag+cat": "rating:g cat",
            "https://danbooru.donmai.us/posts?z=5&tags=cat+": "cat",
        }
        for text, key in cases.items():
            with self.subTest(text=text):
                self.assertEqual(danbooru.parse_search_url(text).key, key)

    def test_not_danbooru_gives_none(self):
        self.assertIsNone(danbooru.parse_search_url("https://x.com/a"))
        self.assertIsNone(danbooru.parse_search_url("https://notdanbooru.donmai.us/posts?tags=a"))

    def test_errors(self):
        for text in ("https://danbooru.donmai.us/posts", "https://danbooru.donmai.us/posts?tags=+",
                     "https://danbooru.donmai.us/posts?tags=a+b+c+d", "https://danbooru.donmai.us/posts/1",
                     "https://danbooru.donmai.us/"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    danbooru.parse_search_url(text)


class Title(unittest.TestCase):
    def test_example_from_the_spec(self):
        self.assertEqual(danbooru.build_title(EXAMPLE),
                         "t.m. opera o and meisho doto (umamusume) drawn by suzuneiroekaki")

    def test_fallbacks(self):
        self.assertEqual(danbooru.build_title({"tag_string_copyright": "original", "tag_string_artist": "a_b c"}),
                         "original drawn by a b and c")
        self.assertEqual(danbooru.build_title({"tag_string_character": "x_(other)", "tag_string_copyright": "umamusume"}),
                         "x (other) (umamusume) drawn by unknown artist")
        self.assertEqual(danbooru.build_title({}), "Untitled post drawn by unknown artist")
        self.assertEqual(danbooru.build_title({"tag_string_character": "solo_(umamusume)"}),
                         "solo (umamusume) drawn by unknown artist")

    def test_many_names_are_shortened(self):
        post = {"tag_string_copyright": "s", "tag_string_character": " ".join(f"c{i}_(s)" for i in range(8))}
        self.assertEqual(danbooru.build_title(post), "c0, c1, c2, c3, c4 and 3 more (s) drawn by unknown artist")


class FormatPost(unittest.TestCase):
    def test_exact_layout(self):
        link = '<a href="https://danbooru.donmai.us/posts/12024520">'
        self.assertEqual(
            danbooru.format_post("umamusume swimsuit", EXAMPLE),
            "<b>Danbooru: umamusume swimsuit</b>\n"
            f"{link}t.m. opera o and meisho doto (umamusume) drawn by suzuneiroekaki</a>\n\n"
            f"{link}{PREVIEW}</a> 2girls absurdres ahoge animal_ears bikini")

    def test_html_is_escaped(self):
        post = dict(EXAMPLE, tag_string_artist="a&b<c>", tag_string_character="x<y>_(umamusume)",
                    tag_string="r&d <tag> a>b", preview_file_url=PREVIEW + "?a=1&b=2")
        text = danbooru.format_post("<link or @handle> & more", post)
        self.assertEqual(problems(text), [])
        self.assertIn("&lt;link or @handle&gt; &amp; more", text)

    def test_missing_preview_and_tags(self):
        text = danbooru.format_post("cat", {"id": 1})
        self.assertEqual(text, '<b>Danbooru: cat</b>\n<a href="https://danbooru.donmai.us/posts/1">Untitled post drawn by unknown artist</a>')
        no_preview = danbooru.format_post("cat", {"id": 1, "tag_string": "a b"})
        self.assertTrue(no_preview.endswith("\n\na b"))

    def test_long_tag_string_is_cut_cleanly(self):
        for tag in ("word", "a&b<c>"):
            with self.subTest(tag=tag):
                text = danbooru.format_post("cat", dict(EXAMPLE, tag_string=" ".join([tag] * 3000)))
                visible = html.unescape(re.sub(r"<[^>]+>", "", text))
                self.assertLessEqual(len(visible), CHUNK_LIMIT)
                self.assertTrue(visible.endswith("..."))
                self.assertEqual(problems(text), [])


class FakeResp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers, self.text = status, body, headers or {}, ""

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeClient:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    async def get(self, url, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def posts(first, last):
    return [{"id": i} for i in range(first, last - 1, -1)]


def session(client, user="u", key="k", tmp=Path(".")):
    env = Env(SimpleNamespace(danbooru_username=user, danbooru_api_key=key), client, tmp, [], None)
    return danbooru.SITE.session(env)


@patch.object(danbooru, "DANBOORU_PAGE_PAUSE", 0)
@patch.object(danbooru, "RETRY_DELAY", 0)
class FetchPosts(unittest.IsolatedAsyncioTestCase):
    async def test_stops_at_a_short_page_and_keeps_newest_first(self):
        client = FakeClient([FakeResp(body=posts(120, 101)), FakeResp(body=posts(100, 81)), FakeResp(body=posts(80, 76))])
        result = await session(client).fetch_posts("cat")
        self.assertEqual([p.id for p in result], [str(i) for i in range(120, 75, -1)])
        self.assertEqual([c["params"]["page"] for c in client.calls], [1, 2, 3])
        self.assertEqual(client.calls[0]["params"], {"tags": "cat", "page": 1, "limit": 20})
        self.assertEqual(client.calls[0]["auth"], ("u", "k"))
        self.assertIn("by u on Danbooru", client.calls[0]["headers"]["User-Agent"])
        self.assertEqual(result[0].data["search_tags"], "cat")

    async def test_reads_at_most_five_pages(self):
        client = FakeClient([FakeResp(body=posts(1000 - 20 * n, 981 - 20 * n)) for n in range(8)])
        result = await session(client).fetch_posts("cat")
        self.assertEqual(len(client.calls), 5)
        self.assertEqual(len(result), 100)

    async def test_overlapping_pages_are_deduplicated(self):
        client = FakeClient([FakeResp(body=posts(40, 21)), FakeResp(body=posts(21, 3))])
        result = await session(client).fetch_posts("cat")
        self.assertEqual(len(result), len({p.id for p in result}))

    async def test_no_tag_filter_is_added(self):
        client = FakeClient([FakeResp(body=[])])
        await session(client).fetch_posts("cat rating:e")
        self.assertEqual(client.calls[0]["params"]["tags"], "cat rating:e")

    async def test_rate_limit_and_server_errors_are_retried(self):
        client = FakeClient([FakeResp(429, headers={"Retry-After": "0"}), FakeResp(503), FakeResp(body=posts(5, 1))])
        self.assertEqual(len(await session(client).fetch_posts("cat")), 5)
        self.assertEqual(len(client.calls), 3)

    async def test_rate_limit_gives_up(self):
        client = FakeClient([FakeResp(429)] * 3)
        with self.assertRaises(FetchError):
            await session(client).fetch_posts("cat")

    async def test_network_error_is_retried_then_reported(self):
        ok = FakeClient([httpx.TransportError("boom"), FakeResp(body=[])])
        self.assertEqual(await session(ok).fetch_posts("cat"), [])
        bad = FakeClient([httpx.TransportError("boom")] * 3)
        with self.assertRaises(FetchError) as ctx:
            await session(bad).fetch_posts("cat")
        self.assertFalse(ctx.exception.abort_site)

    async def test_rejected_login_stops_the_site(self):
        with self.assertRaises(FetchError) as ctx:
            await session(FakeClient([FakeResp(401)])).fetch_posts("cat")
        self.assertTrue(ctx.exception.abort_site)
        self.assertIn("DANBOORU_API_KEY", ctx.exception.hint)

    async def test_refused_search_keeps_the_message(self):
        body = {"success": False, "message": "You cannot search for more than 2 tags at a time"}
        with self.assertRaises(FetchError) as ctx:
            await session(FakeClient([FakeResp(422, body)])).fetch_posts("a b c")
        self.assertIn("more than 2 tags", str(ctx.exception))
        self.assertFalse(ctx.exception.abort_site)

    async def test_missing_credentials(self):
        client = FakeClient([])
        with self.assertRaises(FetchError) as ctx:
            await session(client, user="", key="").fetch_posts("cat")
        self.assertTrue(ctx.exception.abort_site)
        self.assertEqual(client.calls, [])

    async def test_unexpected_reply_shapes(self):
        for resp in (FakeResp(200, {"success": False}), FakeResp(200, None)):
            with self.subTest(resp=resp._body):
                with self.assertRaises(FetchError):
                    await session(FakeClient([resp])).fetch_posts("cat")


class Prepare(unittest.IsolatedAsyncioTestCase):
    def post(self, ext):
        return danbooru.Post("12024520", dict(EXAMPLE, file_ext=ext, search_tags="umamusume swimsuit"),
                             "https://danbooru.donmai.us/posts/12024520")

    async def test_static_image_is_a_link_preview_message(self):
        prepared = await session(FakeClient([])).prepare(self.post("jpg"))
        self.assertEqual(prepared.media, [])
        self.assertTrue(prepared.link_preview)
        self.assertEqual(prepared.messages, [danbooru.format_post("umamusume swimsuit", self.post("jpg").data)])

    async def test_video_is_uploaded_and_the_preview_is_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v.mp4"
            gallery = AsyncMock(return_value=[MediaItem("video", "https://cdn.donmai.us/x.mp4")])
            with patch.object(danbooru, "gallery_dl_media", gallery), \
                    patch.object(danbooru, "download", AsyncMock(return_value=video)):
                prepared = await session(FakeClient([]), tmp=Path(tmp)).prepare(self.post("mp4"))
            self.assertEqual(prepared.media, [("video", video)])
            self.assertFalse(prepared.link_preview)
            self.assertEqual(len(prepared.messages), 1)
            args = gallery.call_args.args
            self.assertEqual(args[0], "https://danbooru.donmai.us/posts/12024520")
            self.assertEqual(args[1], ("-u", "u", "-p", "k"))

    async def test_video_falls_back_to_the_preview_message(self):
        failures = [AsyncMock(side_effect=MediaError("gallery-dl failed")),
                    AsyncMock(return_value=[MediaItem("photo", "https://cdn.donmai.us/x.zip")]),
                    AsyncMock(return_value=[])]
        for gallery in failures:
            with self.subTest(gallery=gallery.side_effect or gallery.return_value):
                with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru, "gallery_dl_media", gallery):
                    prepared = await session(FakeClient([]), tmp=Path(tmp)).prepare(self.post("webm"))
                self.assertEqual(prepared.media, [])
                self.assertTrue(prepared.link_preview)

    async def test_video_above_the_upload_limit_falls_back(self):
        gallery = AsyncMock(return_value=[MediaItem("video", "https://cdn.donmai.us/x.mp4")])
        with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru, "gallery_dl_media", gallery), \
                patch.object(danbooru, "download", AsyncMock(side_effect=MediaTooLarge("x"))):
            prepared = await session(FakeClient([]), tmp=Path(tmp)).prepare(self.post("mp4"))
        self.assertEqual(prepared.media, [])
        self.assertTrue(prepared.link_preview)

    async def test_ugoira_and_gif_never_call_gallery_dl(self):
        gallery = AsyncMock()
        with patch.object(danbooru, "gallery_dl_media", gallery):
            for ext in ("zip", "gif", "png"):
                prepared = await session(FakeClient([])).prepare(self.post(ext))
                self.assertTrue(prepared.link_preview)
        gallery.assert_not_called()


if __name__ == "__main__":
    unittest.main()
