import unittest
from unittest.mock import patch

from bot.src import media


class FakeProc:
    def __init__(self, out=b"", err=b"", code=0):
        self.out, self.err, self.returncode = out, err, code

    async def communicate(self):
        return self.out, self.err


class GalleryDlCommand(unittest.IsolatedAsyncioTestCase):
    async def run_gallery(self, proc, *args):
        captured = {}

        async def fake_exec(*cmd, **kwargs):
            captured["cmd"] = cmd
            return proc

        with patch.object(media.asyncio, "create_subprocess_exec", fake_exec):
            try:
                return captured, await media.gallery_dl_media(*args)
            except media.MediaError as exc:
                return captured, exc

    async def test_extra_arguments_come_before_the_url(self):
        out = (b"https://cdn.donmai.us/original/a.webm\nhttps://cdn.donmai.us/original/b.mp4\n"
               b"https://cdn.donmai.us/original/c.jpg\nhttps://cdn.donmai.us/x.m3u8\nnot a url\n")
        captured, items = await self.run_gallery(FakeProc(out), "https://danbooru.donmai.us/posts/1",
                                                 ("--config", "/tmp/c.json"))
        cmd = list(captured["cmd"])
        self.assertEqual(cmd[cmd.index("--config") + 1], "/tmp/c.json")
        self.assertEqual(cmd[-1], "https://danbooru.donmai.us/posts/1")
        self.assertLess(cmd.index("--config"), len(cmd) - 1)
        self.assertEqual([(i.kind, i.url.rsplit(".", 1)[-1]) for i in items],
                         [("video", "webm"), ("video", "mp4"), ("photo", "jpg")])

    async def test_secrets_are_removed_from_error_messages(self):
        proc = FakeProc(err=b"HTTP 401: bad password SECRET-KEY-123 for user", code=1)
        captured, error = await self.run_gallery(proc, "https://danbooru.donmai.us/posts/1",
                                                 ("--config", "/tmp/c.json"), ("SECRET-KEY-123",))
        self.assertIsInstance(error, media.MediaError)
        self.assertNotIn("SECRET-KEY-123", str(error))
        self.assertIn("***", str(error))
        self.assertNotIn("SECRET-KEY-123", " ".join(captured["cmd"]))

    async def test_a_failure_without_urls_is_an_error_but_urls_win_over_a_nonzero_exit(self):
        _, error = await self.run_gallery(FakeProc(err=b"boom", code=1), "https://x.test/1")
        self.assertIsInstance(error, media.MediaError)
        _, items = await self.run_gallery(FakeProc(out=b"https://cdn.donmai.us/a.mp4\n", code=1), "https://x.test/1")
        self.assertEqual(len(items), 1)


if __name__ == "__main__":
    unittest.main()
