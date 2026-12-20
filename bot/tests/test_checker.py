"""The checker against fake sites, a real database and a fake Telegram sender."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot.src.logging_setup  # noqa: F401  (adds the SUCCESS log level the checker uses)
from bot.src import checker as checker_module
from bot.src.checker import Checker
from bot.src.db import Database
from bot.src.models import Prepared
from bot.src.sender import DestinationLost
from bot.src.supportedsites.common import FetchError, Post, Session, Site


class FakeSession(Session):
    async def fetch_posts(self, key, url=""):
        self.site.urls[key] = url
        feed = self.site.feed[key]
        if isinstance(feed, Exception):
            raise feed
        return [Post(pid, pid, f"https://example.test/{pid}") for pid in feed]  # newest first

    async def prepare(self, post):
        self.site.prepared.append(post.id)
        return Prepared(messages=[f"{self.site.category}:{post.id}"])


class FakeSite(Site):
    pause_between_keys = 0.0

    def __init__(self, category, first_run_limit=None):
        self.category, self.label, self.first_run_limit = category, category.title(), first_run_limit
        self.feed, self.prepared, self.urls = {}, [], {}

    def session(self, env):
        return FakeSession(self, env)


class CheckerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.sites = {"limited": FakeSite("limited", first_run_limit=2), "all": FakeSite("all")}
        self.sent, self.lost_chats = [], set()

        async def fake_send(bot, chat_id, prepared):
            if chat_id in self.lost_chats:
                raise DestinationLost("bot was kicked from the group chat")
            self.sent.append((chat_id, prepared.messages[0]))

        def get_site(category):
            return self.sites[category]

        for patcher in (patch.object(checker_module, "get_site", get_site),
                        patch.object(checker_module, "send_prepared", fake_send)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.notifier = SimpleNamespace(send=AsyncMock())
        settings = SimpleNamespace(cookies_path=Path("cookies.txt"))
        self.checker = Checker(None, self.db, settings, self.notifier)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_first_check_limit_then_only_new_posts(self):
        await self.db.add_subscription(1, 1, "limited", "k", "u")
        self.sites["limited"].feed["k"] = ["5", "4", "3", "2", "1"]
        stats = await self.checker.run()
        self.assertEqual(self.sent, [(1, "limited:4"), (1, "limited:5")])  # latest two, oldest first
        self.assertEqual(stats["posted"], 2)
        self.sites["limited"].feed["k"] = ["6", "5", "4", "3", "2", "1"]
        self.sent.clear()
        await self.checker.run()
        self.assertEqual(self.sent, [(1, "limited:6")])  # the three older posts were marked as seen, not sent

    async def test_a_site_without_first_run_limit_posts_everything_oldest_first(self):
        await self.db.add_subscription(1, 1, "all", "k", "u")
        self.sites["all"].feed["k"] = ["3", "2", "1"]
        await self.checker.run()
        self.assertEqual(self.sent, [(1, "all:1"), (1, "all:2"), (1, "all:3")])
        self.sent.clear()
        await self.checker.run()
        self.assertEqual(self.sent, [])  # restart safe: nothing is posted twice

    async def test_same_post_id_on_two_sites_is_posted_on_both(self):
        await self.db.add_subscription(1, 1, "limited", "k", "u")
        await self.db.add_subscription(1, 1, "all", "k", "u")
        self.sites["limited"].feed["k"] = ["7"]
        self.sites["all"].feed["k"] = ["7"]
        await self.checker.run()
        self.assertEqual(sorted(self.sent), [(1, "all:7"), (1, "limited:7")])

    async def test_a_post_is_prepared_once_for_several_destinations(self):
        await self.db.add_subscription(1, 1, "all", "k", "u")
        await self.db.add_subscription(1, -100, "all", "k", "u")
        self.sites["all"].feed["k"] = ["2", "1"]
        await self.checker.run()
        self.assertEqual(self.sites["all"].prepared, ["1", "2"])
        self.assertEqual(len(self.sent), 4)

    async def test_abort_site_error_skips_the_rest_of_that_site_only(self):
        for key in ("a", "b"):
            await self.db.add_subscription(1, 1, "limited", key, "u")
        await self.db.add_subscription(1, 1, "all", "c", "u")
        self.sites["limited"].feed.update(a=FetchError("login rejected", title="Login problem", abort_site=True), b=["1"])
        self.sites["all"].feed["c"] = ["9"]
        stats = await self.checker.run()
        self.assertEqual(self.sent, [(1, "all:9")])
        self.assertEqual(stats["errors"], 1)
        self.assertIn("Login problem", self.notifier.send.call_args.args[0])

    async def test_a_failed_key_does_not_stop_the_next_one(self):
        for key in ("a", "b"):
            await self.db.add_subscription(1, 1, "all", key, "u")
        self.sites["all"].feed.update(a=FetchError("not readable"), b=["1"])
        await self.checker.run()
        self.assertEqual(self.sent, [(1, "all:1")])

    async def test_the_stored_url_is_passed_to_the_site(self):
        await self.db.add_subscription(1, 1, "all", "k", "https://example.test/Typed")
        await self.db.add_subscription(1, -100, "all", "k", "https://example.test/other")
        self.sites["all"].feed["k"] = ["1"]
        await self.checker.run()
        self.assertEqual(self.sites["all"].urls["k"], "https://example.test/Typed")  # the first stored URL of the key

    async def test_unknown_site_is_skipped(self):
        await self.db.add_subscription(1, 1, "gone", "k", "u")
        await self.db.add_subscription(1, 1, "all", "k", "u")
        self.sites["all"].feed["k"] = ["1"]
        stats = await self.checker.run()
        self.assertEqual(self.sent, [(1, "all:1")])
        self.assertEqual(stats["errors"], 1)

    async def test_lost_destination_is_removed_with_its_subscriptions(self):
        await self.db.upsert_destination(1, -100, "supergroup", "Genshin VC")
        await self.db.add_subscription(1, -100, "all", "k", "u")
        self.sites["all"].feed["k"] = ["1"]
        self.lost_chats.add(-100)
        await self.checker.run()
        self.assertIsNone(await self.db.get_destination(1, -100))
        self.assertEqual(await self.db.list_subscriptions(-100), [])
        self.assertIn("Genshin VC", self.notifier.send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
