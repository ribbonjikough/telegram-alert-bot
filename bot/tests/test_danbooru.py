import email.utils
import html
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from bot.src.config import CHUNK_LIMIT
from bot.src.db import Database
from bot.src.media import MediaError, MediaItem, MediaTooLarge
from bot.src.supportedsites import danbooru
from bot.src.supportedsites.common import Env, FetchError
from bot.tests.test_telegram_html import problems

PREVIEW = "https://cdn.donmai.us/360x360/86/7e/867e1ef0b5153752f8bb510bc7d7ec98.jpg"
SECRET = "SECRET-KEY-123"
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

    def test_key_is_lowercase_but_the_url_keeps_the_typed_casing(self):
        sub = danbooru.parse_search_url("https://danbooru.donmai.us/posts?tags=UMAMUSUME+Swimsuit+&z=5")
        self.assertEqual(sub.key, "umamusume swimsuit")
        self.assertEqual(sub.url, "https://danbooru.donmai.us/posts?tags=UMAMUSUME+Swimsuit")
        self.assertEqual(danbooru.tags_from_url(sub.url), "UMAMUSUME Swimsuit")
        self.assertEqual(danbooru.SITE.describe(sub.key, sub.url), "UMAMUSUME Swimsuit")
        self.assertEqual(danbooru.SITE.describe(sub.key, ""), "umamusume swimsuit")  # no stored URL: the key

    def test_repeated_tags_in_other_casing_are_removed_and_the_first_spelling_wins(self):
        sub = danbooru.parse_search_url("https://danbooru.donmai.us/posts?tags=Cat+cat+CAT+Dog")
        self.assertEqual((sub.key, danbooru.tags_from_url(sub.url)), ("cat dog", "Cat Dog"))

    def test_special_characters_survive_the_round_trip(self):
        sub = danbooru.parse_search_url("https://danbooru.donmai.us/posts?tags=Re%3AZero_%28x%29+a%26B")
        self.assertEqual(danbooru.tags_from_url(sub.url), "Re:Zero_(x) a&B")
        self.assertEqual(sub.key, "re:zero_(x) a&b")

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


class CaseInsensitiveSubscriptions(unittest.IsolatedAsyncioTestCase):
    async def test_the_same_search_in_another_casing_is_a_duplicate(self):
        first = danbooru.parse_search_url("https://danbooru.donmai.us/posts?tags=UMAMUSUME+Swimsuit")
        second = danbooru.parse_search_url("https://danbooru.donmai.us/posts?tags=umamusume+swimsuit+&z=5")
        self.assertEqual(first.key, second.key)
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "t.db")
            await db.connect()
            self.assertTrue(await db.add_subscription(1, 1, "danbooru", first.key, first.url))
            self.assertFalse(await db.add_subscription(1, 1, "danbooru", second.key, second.url))
            rows = await db.list_subscriptions(1)
            self.assertEqual(len(rows), 1)
            self.assertEqual(danbooru.SITE.describe(rows[0]["twitter_username"], rows[0]["twitter_url"]),
                             "UMAMUSUME Swimsuit")  # the first spelling is the one that is kept
            await db.close()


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


class RetryAfterHeader(unittest.TestCase):
    def value(self, header):
        return danbooru._retry_after(FakeResp(headers={} if header is None else {"Retry-After": header}))

    def test_delay_seconds_are_honored_in_full(self):
        self.assertEqual(self.value("120"), 120.0)
        self.assertEqual(self.value("3600"), 3600.0)  # no 60 second cap any more
        self.assertEqual(self.value("0.5"), 0.5)
        self.assertEqual(self.value(" 30 "), 30.0)
        self.assertEqual(self.value("0"), 0.0)

    def test_negative_delays_become_zero(self):
        self.assertEqual(self.value("-5"), 0.0)

    def test_http_date_in_the_future(self):
        when = datetime.now(timezone.utc) + timedelta(seconds=90)
        seconds = self.value(email.utils.format_datetime(when, usegmt=True))
        self.assertGreater(seconds, 80)
        self.assertLessEqual(seconds, 90)

    def test_http_date_in_the_past_becomes_zero(self):
        when = datetime.now(timezone.utc) - timedelta(hours=1)
        self.assertEqual(self.value(email.utils.format_datetime(when, usegmt=True)), 0.0)
        self.assertEqual(self.value("Wed, 21 Oct 2015 07:28:00 GMT"), 0.0)

    def test_http_date_without_a_zone_is_read_as_utc(self):
        when = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=60)
        seconds = self.value(email.utils.format_datetime(when))  # a naive datetime is written with -0000
        self.assertGreater(seconds, 50)
        self.assertLessEqual(seconds, 60)

    def test_missing_empty_or_malformed_gives_none(self):
        for header in (None, "", "   ", "soon", "nan", "inf", "-inf", "12abc", "Wed, 99 Foo 2026 07:28:00 GMT"):
            with self.subTest(header=header):
                self.assertIsNone(self.value(header))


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
        self.assertEqual(result[0].data["display_tags"], "cat")  # no stored URL: the key is shown

    async def test_the_request_uses_the_lowercase_key_but_the_title_keeps_the_typed_tags(self):
        sub = danbooru.parse_search_url("https://danbooru.donmai.us/posts?tags=UMAMUSUME+Swimsuit+&z=5")
        client = FakeClient([FakeResp(body=[dict(EXAMPLE, id=5)])])
        result = await session(client).fetch_posts(sub.key, sub.url)
        self.assertEqual(client.calls[0]["params"]["tags"], "umamusume swimsuit")
        prepared = await session(FakeClient([])).prepare(result[0])
        self.assertTrue(prepared.messages[0].startswith("<b>Danbooru: UMAMUSUME Swimsuit</b>\n"))

    async def test_typed_tags_are_html_escaped_in_the_title(self):
        sub = danbooru.parse_search_url("https://danbooru.donmai.us/posts?tags=R%26D+%3Cb%3E")
        result = await session(FakeClient([FakeResp(body=[dict(EXAMPLE, id=5)])])).fetch_posts(sub.key, sub.url)
        prepared = await session(FakeClient([])).prepare(result[0])
        self.assertEqual(problems(prepared.messages[0]), [])
        self.assertIn("<b>Danbooru: R&amp;D &lt;b&gt;</b>", prepared.messages[0])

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

    async def test_retry_after_is_awaited_in_full_before_the_retry(self):
        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        client = FakeClient([FakeResp(429, headers={"Retry-After": "120"}), FakeResp(body=posts(5, 1))])
        with patch.object(danbooru, "asyncio", SimpleNamespace(sleep=fake_sleep)), self.assertLogs(danbooru.log, "WARNING") as logs:
            self.assertEqual(len(await session(client).fetch_posts("cat")), 5)
        self.assertEqual(slept, [120.0])
        self.assertIn("waiting 120.0 s (Retry-After header)", logs.output[0])

    async def test_without_retry_after_the_backoff_delay_is_used(self):
        slept = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        client = FakeClient([FakeResp(503), FakeResp(503), FakeResp(body=[])])
        with patch.object(danbooru, "RETRY_DELAY", 2.0), patch.object(danbooru, "asyncio", SimpleNamespace(sleep=fake_sleep)):
            await session(client).fetch_posts("cat")
        self.assertEqual(slept, [2.0, 4.0])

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
        return danbooru.Post("12024520", dict(EXAMPLE, file_ext=ext, search_tags="umamusume swimsuit",
                                              display_tags="umamusume swimsuit"),
                             "https://danbooru.donmai.us/posts/12024520")

    async def test_static_image_is_a_link_preview_message(self):
        prepared = await session(FakeClient([])).prepare(self.post("jpg"))
        self.assertEqual(prepared.media, [])
        self.assertTrue(prepared.link_preview)
        self.assertEqual(prepared.messages, [danbooru.format_post("umamusume swimsuit", self.post("jpg").data)])

    async def test_mp4_is_uploaded_as_it_is_and_the_preview_is_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v.mp4"
            gallery = AsyncMock(return_value=[MediaItem("video", "https://cdn.donmai.us/x.mp4")])
            convert = AsyncMock()
            with patch.object(danbooru, "gallery_dl_media", gallery), \
                    patch.object(danbooru, "download", AsyncMock(return_value=video)), \
                    patch.object(danbooru, "transcode_to_mp4", convert):
                prepared = await session(FakeClient([]), tmp=Path(tmp)).prepare(self.post("mp4"))
            self.assertEqual(prepared.media, [("video", video)])
            self.assertFalse(prepared.link_preview)
            self.assertEqual(len(prepared.messages), 1)
            self.assertEqual(gallery.call_args.args[0], "https://danbooru.donmai.us/posts/12024520")
            convert.assert_not_called()

    async def test_video_falls_back_to_the_preview_message(self):
        failures = [AsyncMock(side_effect=MediaError("gallery-dl failed")),
                    AsyncMock(return_value=[MediaItem("photo", "https://cdn.donmai.us/x.zip")]),
                    AsyncMock(return_value=[])]
        for gallery in failures:
            with self.subTest(gallery=gallery.side_effect or gallery.return_value):
                with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru, "gallery_dl_media", gallery):
                    prepared = await session(FakeClient([]), tmp=Path(tmp)).prepare(self.post("mp4"))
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


class ApiKeyHandling(unittest.IsolatedAsyncioTestCase):
    def post(self):
        return danbooru.Post("77", dict(EXAMPLE, file_ext="mp4", search_tags="cat", display_tags="cat"),
                             "https://danbooru.donmai.us/posts/77")

    async def test_the_key_goes_into_a_private_config_file_and_never_into_the_arguments(self):
        seen = {}

        async def fake_gallery(url, args, redact=()):
            seen.update(args=args, redact=redact)
            config = Path(args[1])
            seen["existed"] = config.is_file()
            seen["content"] = json.loads(config.read_text(encoding="utf-8"))
            if os.name == "posix":
                seen["mode"] = stat.S_IMODE(config.stat().st_mode)
            return [MediaItem("video", "https://cdn.donmai.us/x.mp4")]

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "v.mp4"
            with patch.object(danbooru, "gallery_dl_media", fake_gallery), \
                    patch.object(danbooru, "download", AsyncMock(return_value=video)):
                prepared = await session(FakeClient([]), key=SECRET, tmp=Path(tmp)).prepare(self.post())
            self.assertFalse(Path(seen["args"][1]).exists())  # deleted as soon as gallery-dl is done
        self.assertEqual(prepared.media, [("video", video)])
        self.assertTrue(seen["existed"])
        self.assertEqual(seen["args"][0], "--config")
        self.assertEqual(len(seen["args"]), 2)
        self.assertFalse(any(SECRET in str(a) for a in seen["args"]))
        self.assertNotIn("-p", seen["args"])
        self.assertNotIn("-u", seen["args"])
        self.assertEqual(seen["content"], {"extractor": {"danbooru": {"username": "u", "password": SECRET}}})
        self.assertEqual(seen["redact"], (SECRET,))
        if os.name == "posix":
            self.assertEqual(seen["mode"], 0o600)

    async def test_the_config_file_is_deleted_when_gallery_dl_fails_and_nothing_is_logged(self):
        seen = {}

        async def failing_gallery(url, args, redact=()):
            seen["config"] = Path(args[1])
            raise MediaError("gallery-dl exit code 1: HTTP 401 for [***]")

        with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru, "gallery_dl_media", failing_gallery), \
                self.assertLogs(danbooru.log, "WARNING") as logs:
            prepared = await session(FakeClient([]), key=SECRET, tmp=Path(tmp)).prepare(self.post())
            self.assertFalse(seen["config"].exists())
        self.assertTrue(prepared.link_preview)
        self.assertNotIn(SECRET, "\n".join(logs.output))
        self.assertNotIn(SECRET, "\n".join(prepared.messages))

    async def test_the_config_file_is_deleted_when_it_cannot_be_used_afterwards(self):
        seen = {}

        async def gallery(url, args, redact=()):
            seen["config"] = Path(args[1])
            return []  # no video found

        with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru, "gallery_dl_media", gallery):
            await session(FakeClient([]), key=SECRET, tmp=Path(tmp)).prepare(self.post())
            self.assertFalse(seen["config"].exists())

    async def test_without_credentials_no_config_file_is_written(self):
        gallery = AsyncMock(return_value=[])
        with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru, "gallery_dl_media", gallery):
            await session(FakeClient([]), user="", key="", tmp=Path(tmp)).prepare(self.post())
            self.assertEqual(gallery.call_args.args[1], ())
            self.assertEqual(list(Path(tmp).rglob("gallery-dl-auth.json")), [])


class WebmHandling(unittest.IsolatedAsyncioTestCase):
    def post(self):
        return danbooru.Post("88", dict(EXAMPLE, file_ext="webm", search_tags="cat", display_tags="cat"),
                             "https://danbooru.donmai.us/posts/88")

    async def prepare(self, tmp, transcode):
        webm = Path(tmp) / "downloaded.webm"
        webm.write_bytes(b"webm data")
        gallery = AsyncMock(return_value=[MediaItem("video", "https://cdn.donmai.us/x.webm")])
        with patch.object(danbooru, "gallery_dl_media", gallery), \
                patch.object(danbooru, "download", AsyncMock(return_value=webm)), \
                patch.object(danbooru, "transcode_to_mp4", transcode):
            return await session(FakeClient([]), tmp=Path(tmp)).prepare(self.post()), webm

    async def test_webm_is_converted_and_the_mp4_is_uploaded_as_video(self):
        async def fake_transcode(src, dst):
            dst.write_bytes(b"mp4 data")
            return True

        with tempfile.TemporaryDirectory() as tmp:
            prepared, webm = await self.prepare(tmp, fake_transcode)
            self.assertEqual(prepared.media, [("video", webm.with_suffix(".mp4"))])
            self.assertEqual(prepared.media[0][1].suffix, ".mp4")
            self.assertFalse(prepared.link_preview)

    async def test_webm_without_ffmpeg_uses_the_preview_message(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru.shutil, "which", lambda name: None):
            webm = Path(tmp) / "downloaded.webm"
            webm.write_bytes(b"webm data")
            gallery = AsyncMock(return_value=[MediaItem("video", "https://cdn.donmai.us/x.webm")])
            with patch.object(danbooru, "gallery_dl_media", gallery), \
                    patch.object(danbooru, "download", AsyncMock(return_value=webm)):
                prepared = await session(FakeClient([]), tmp=Path(tmp)).prepare(self.post())
        self.assertEqual(prepared.media, [])  # not sent as a document either
        self.assertTrue(prepared.link_preview)

    async def test_failed_conversion_uses_the_preview_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            prepared, _ = await self.prepare(tmp, AsyncMock(return_value=False))
        self.assertEqual(prepared.media, [])
        self.assertTrue(prepared.link_preview)

    async def test_converted_video_above_the_upload_limit_uses_the_preview_message(self):
        async def big_transcode(src, dst):
            dst.write_bytes(b"x" * 100)
            return True

        with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru, "MAX_UPLOAD_BYTES", 10):
            prepared, webm = await self.prepare(tmp, big_transcode)
            self.assertFalse(webm.with_suffix(".mp4").exists())  # the oversized file is removed
        self.assertEqual(prepared.media, [])
        self.assertTrue(prepared.link_preview)


class Transcoding(unittest.IsolatedAsyncioTestCase):
    def test_command_makes_a_telegram_playable_mp4(self):
        cmd = danbooru.ffmpeg_command("ffmpeg", Path("in.webm"), Path("out.mp4"))
        self.assertEqual(cmd[cmd.index("-i") + 1], "in.webm")
        self.assertEqual(cmd[-1], "out.mp4")
        for expected in ("libx264", "yuv420p", "aac", "+faststart"):
            self.assertIn(expected, cmd)
        self.assertEqual(cmd[cmd.index("-movflags") + 1], "+faststart")

    async def test_missing_ffmpeg_is_reported_as_failure_without_files(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(danbooru.shutil, "which", lambda name: None):
            dst = Path(tmp) / "out.mp4"
            self.assertFalse(await danbooru.transcode_to_mp4(Path(tmp) / "in.webm", dst))
            self.assertFalse(dst.exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe are not installed")
    async def test_real_conversion_gives_even_sized_h264_with_the_index_up_front(self):
        with tempfile.TemporaryDirectory() as tmp:
            webm, mp4 = Path(tmp) / "in.webm", Path(tmp) / "out.mp4"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc=duration=1:size=65x49:rate=10", "-c:v", "libvpx", "-b:v", "200k", str(webm)],
                           check=True)
            self.assertTrue(await danbooru.transcode_to_mp4(webm, mp4))
            info = json.loads(subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                 "stream=codec_name,pix_fmt,width,height", "-of", "json", str(mp4)],
                check=True, capture_output=True, text=True).stdout)["streams"][0]
            self.assertEqual((info["codec_name"], info["pix_fmt"]), ("h264", "yuv420p"))
            self.assertEqual((info["width"] % 2, info["height"] % 2), (0, 0))
            data = mp4.read_bytes()
            self.assertLess(data.index(b"moov"), data.index(b"mdat"))  # faststart

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    async def test_real_conversion_of_a_broken_file_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            webm, mp4 = Path(tmp) / "broken.webm", Path(tmp) / "out.mp4"
            webm.write_bytes(b"this is not a video")
            self.assertFalse(await danbooru.transcode_to_mp4(webm, mp4))
            self.assertFalse(mp4.exists())


if __name__ == "__main__":
    unittest.main()
