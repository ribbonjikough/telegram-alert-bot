"""Concurrent per-destination pipelines, the shared in-flight cache, per-site slots and the database write lock."""
import asyncio
import io
import itertools
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot.src.logging_setup  # noqa: F401  (adds the SUCCESS log level the checker uses)
from bot.src import checker as checker_module
from bot.src.checker import Checker
from bot.src.cli import parse_mode, resolve_x_tabs
from bot.src.config import DANBOORU_MAX_CONCURRENT
from bot.src.db import Database
from bot.src.models import Prepared
from bot.src.sender import DestinationLost
from bot.src.supportedsites import danbooru, twitter
from bot.src.supportedsites.common import Env, FetchError, Post, Session, Site


class FakeSession(Session):
    def concurrency(self):
        return 8

    async def fetch_posts(self, key, url=""):
        self.site.fetches[key] = self.site.fetches.get(key, 0) + 1
        await asyncio.sleep(0.02)  # long enough for the other pipelines to ask for the same feed meanwhile
        feed = self.site.feed[key]
        if isinstance(feed, Exception):
            raise feed
        return [Post(pid, pid, f"https://example.test/{pid}") for pid in feed]  # newest first

    async def prepare(self, post):
        self.site.prepared.append(post.id)
        await asyncio.sleep(0.01)
        broken = self.site.prepare_errors.get(post.id)
        if broken:
            raise broken
        return Prepared(messages=[f"{self.site.category}:{post.id}"])


class FakeSite(Site):
    pause_between_keys = 0.0

    def __init__(self, category, first_run_limit=None):
        self.category, self.label, self.first_run_limit = category, category.title(), first_run_limit
        self.feed, self.prepared, self.fetches, self.prepare_errors = {}, [], {}, {}

    def session(self, env):
        return FakeSession(self, env)


class BrokenSession(FakeSession):
    async def __aenter__(self):
        self.site.starts += 1
        await asyncio.sleep(0.01)
        raise RuntimeError("chromium could not be launched")


class BrokenSite(FakeSite):
    starts = 0

    def session(self, env):
        return BrokenSession(self, env)


class Harness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.sites = {"limited": FakeSite("limited", first_run_limit=2), "all": FakeSite("all")}
        self.sent, self.events, self.broken = [], [], set()
        self.active, self.max_active = {}, {}

        async def fake_send(bot, chat_id, prepared):
            text = prepared.messages[0]
            self.events.append(("start", chat_id, text))
            self.active[chat_id] = self.active.get(chat_id, 0) + 1
            self.max_active[chat_id] = max(self.max_active.get(chat_id, 0), self.active[chat_id])
            try:
                await asyncio.sleep(0.03)
                if chat_id in self.broken:
                    raise DestinationLost("bot was kicked from the group chat")
                self.sent.append((chat_id, text))
                self.events.append(("end", chat_id, text))
            finally:
                self.active[chat_id] -= 1

        for patcher in (patch.object(checker_module, "get_site", lambda category: self.sites[category]),
                        patch.object(checker_module, "send_prepared", fake_send)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.notifier = SimpleNamespace(send=AsyncMock())
        self.checker = Checker(None, self.db, SimpleNamespace(cookies_path=Path("cookies.txt")), self.notifier)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    def texts(self, chat_id):
        return [text for chat, text in self.sent if chat == chat_id]


class InFlightCache(Harness):
    async def test_two_destinations_with_the_same_feed_cause_one_fetch(self):
        await self.db.add_subscription(1, 1, "all", "k", "u")
        await self.db.add_subscription(1, -100, "all", "k", "u")
        self.sites["all"].feed["k"] = ["2", "1"]
        await self.checker.run()
        self.assertEqual(self.sites["all"].fetches, {"k": 1})
        self.assertEqual(self.sites["all"].prepared, ["1", "2"])  # media is prepared once as well
        self.assertEqual(self.texts(1), ["all:1", "all:2"])
        self.assertEqual(self.texts(-100), ["all:1", "all:2"])

    async def test_many_destinations_still_cause_one_fetch(self):
        for chat in (1, -100, -200, -300):
            await self.db.add_subscription(1, chat, "all", "k", "u")
        self.sites["all"].feed["k"] = ["1"]
        await self.checker.run()
        self.assertEqual(self.sites["all"].fetches, {"k": 1})
        self.assertEqual(len(self.sent), 4)

    async def test_every_destination_keeps_its_own_memory_of_what_was_posted(self):
        await self.db.add_subscription(1, 1, "all", "k", "u")
        await self.db.add_subscription(1, -100, "all", "k", "u")
        await self.db.mark_posted(1, "all", "k", "1")  # chat 1 already has post 1
        self.sites["all"].feed["k"] = ["2", "1"]
        await self.checker.run()
        self.assertEqual(self.texts(1), ["all:2"])
        self.assertEqual(self.texts(-100), ["all:1", "all:2"])
        self.assertEqual(self.sites["all"].fetches, {"k": 1})

    async def test_different_keys_and_different_sites_are_not_shared(self):
        for chat in (1, -100):
            for site, key in (("all", "a"), ("all", "b"), ("limited", "a")):
                await self.db.add_subscription(1, chat, site, key, "u")
        self.sites["all"].feed.update(a=["1"], b=["2"])
        self.sites["limited"].feed["a"] = ["3"]
        await self.checker.run()
        self.assertEqual(self.sites["all"].fetches, {"a": 1, "b": 1})
        self.assertEqual(self.sites["limited"].fetches, {"a": 1})

    async def test_a_failed_fetch_is_shared_and_reported_for_each_destination(self):
        await self.db.add_subscription(1, 1, "all", "k", "u")
        await self.db.add_subscription(1, -100, "all", "k", "u")
        self.sites["all"].feed["k"] = FetchError("not readable")
        stats = await self.checker.run()
        self.assertEqual(self.sites["all"].fetches, {"k": 1})
        self.assertEqual(stats["errors"], 2)
        self.assertEqual(self.sent, [])


class ErrorIsolation(Harness):
    async def test_a_pipeline_that_crashes_does_not_stop_the_others(self):
        await self.db.upsert_destination(1, -100, "supergroup", "Genshin VC")
        await self.db.add_subscription(1, -100, "all", "a", "u")
        await self.db.add_subscription(1, 1, "all", "b", "u")
        self.sites["all"].feed.update(a=["1"], b=["2"])
        self.broken.add(-100)  # Telegram refuses the group ...
        with patch.object(self.db, "delete_destination", AsyncMock(side_effect=RuntimeError("db broke"))):
            stats = await self.checker.run()  # ... and cleaning up crashes that destination's whole pipeline
        self.assertEqual(self.texts(1), ["all:2"])
        self.assertEqual((stats["destinations"], stats["posted"]), (2, 1))
        self.assertGreaterEqual(stats["errors"], 1)

    async def test_a_fetch_error_in_one_destination_leaves_the_others_alone(self):
        await self.db.add_subscription(1, 1, "all", "bad", "u")
        await self.db.add_subscription(1, -100, "all", "good", "u")
        self.sites["all"].feed.update(bad=FetchError("HTTP 429 from the API"), good=["7"])
        stats = await self.checker.run()
        self.assertEqual(self.sent, [(-100, "all:7")])
        self.assertEqual((stats["posted"], stats["errors"]), (1, 1))

    async def test_an_unexpected_error_only_skips_that_subscription(self):
        await self.db.add_subscription(1, 1, "all", "a", "u")
        await self.db.add_subscription(1, 1, "all", "b", "u")
        self.sites["all"].feed.update(a=["1"], b=["2"])
        self.sites["all"].prepare_errors["1"] = RuntimeError("download crashed")
        stats = await self.checker.run()
        self.assertEqual(self.sent, [(1, "all:2")])
        self.assertEqual(stats["errors"], 1)

    async def test_a_lost_destination_ends_only_its_own_pipeline(self):
        await self.db.upsert_destination(1, -100, "supergroup", "Genshin VC")
        await self.db.add_subscription(1, -100, "all", "a", "u")
        await self.db.add_subscription(1, -100, "all", "b", "u")
        await self.db.add_subscription(1, 1, "all", "c", "u")
        self.sites["all"].feed.update(a=["1"], b=["2"], c=["3"])
        self.broken.add(-100)
        await self.checker.run()
        self.assertEqual(self.sent, [(1, "all:3")])
        self.assertNotIn("b", self.sites["all"].fetches)  # the lost destination never got to its second subscription
        self.assertIsNone(await self.db.get_destination(1, -100))
        self.assertEqual(await self.db.list_subscriptions(-100), [])

    async def test_the_summary_adds_up_all_destinations(self):
        for chat, key in ((1, "a"), (-100, "b"), (-200, "c")):
            await self.db.add_subscription(1, chat, "all", key, "u")
        self.sites["all"].feed.update(a=["1", "0"], b=["2"], c=FetchError("nope"))
        stats = await self.checker.run()
        self.assertEqual(stats, {"destinations": 3, "subscriptions": 3, "posted": 3, "errors": 1})

    async def test_a_rejected_login_skips_that_site_for_every_destination(self):
        await self.db.add_subscription(1, 1, "limited", "a", "u")
        await self.db.add_subscription(1, 1, "limited", "b", "u")
        await self.db.add_subscription(1, -100, "all", "c", "u")
        self.sites["limited"].feed.update(a=FetchError("login rejected", abort_site=True), b=["1"])
        self.sites["all"].feed["c"] = ["9"]
        await self.checker.run()
        self.assertEqual(self.sent, [(-100, "all:9")])
        self.assertNotIn("b", self.sites["limited"].fetches)


class SessionStartFailure(Harness):
    async def test_a_site_that_cannot_start_is_reported_once_and_skipped_everywhere(self):
        self.sites["broken"] = BrokenSite("broken")
        for chat in (1, -100, -200):
            await self.db.add_subscription(1, chat, "broken", "a", "u")
            await self.db.add_subscription(1, chat, "broken", "b", "u")
            await self.db.add_subscription(1, chat, "all", f"k{chat}", "u")  # a feed of its own per destination
            self.sites["all"].feed[f"k{chat}"] = [str(abs(chat))]
        self.sites["broken"].feed.update(a=["1"], b=["2"])
        stats = await self.checker.run()
        self.assertEqual(self.sites["broken"].starts, 1)  # the browser is not started again for every key
        self.assertEqual(self.sites["broken"].fetches, {})
        self.assertEqual(sorted(self.sent), [(-200, "all:200"), (-100, "all:100"), (1, "all:1")])  # others go on
        reports = [call for call in self.notifier.send.call_args_list if "could not start" in call.args[0]]
        self.assertEqual(len(reports), 1)  # reported once, not once per key or per destination
        self.assertIn("chromium could not be launched", reports[0].args[0])
        self.assertEqual((stats["errors"], stats["posted"]), (1, 3))

    async def test_a_session_that_fails_to_start_is_not_retried_by_later_subscriptions(self):
        self.sites["broken"] = BrokenSite("broken")
        for key in ("a", "b", "c"):
            await self.db.add_subscription(1, 1, "broken", key, "u")
        await self.checker.run()
        self.assertEqual(self.sites["broken"].starts, 1)
        self.assertEqual(self.sites["broken"].fetches, {})


class PipelineOrder(Harness):
    async def test_destinations_run_in_parallel_and_each_one_stays_in_order(self):
        await self.db.add_subscription(1, 1, "all", "a1", "u")
        await self.db.add_subscription(1, 1, "all", "a2", "u")
        await self.db.add_subscription(1, -100, "all", "b1", "u")
        self.sites["all"].feed.update(a1=["11", "10"], a2=["21"], b1=["31"])
        await self.checker.run()
        self.assertEqual(self.texts(1), ["all:10", "all:11", "all:21"])  # feeds in subscription order, oldest first
        self.assertEqual(self.max_active[1], 1)  # inside one chat nothing is sent at the same time
        started = [chat for kind, chat, _ in self.events if kind == "start"]
        first_end = next(i for i, (kind, _, _) in enumerate(self.events) if kind == "end")
        self.assertEqual({1, -100}, {chat for kind, chat, _ in self.events[:first_end + 1] if kind == "start"})
        self.assertEqual(sorted(started), sorted([1, 1, 1, -100]))  # the two chats overlapped in time


class SlotsAndModes(unittest.IsolatedAsyncioTestCase):
    async def test_x_tabs_are_limited_in_normal_and_lite_mode(self):
        for tabs in (3, 2, 1):
            with self.subTest(tabs=tabs):
                scraper = SimpleNamespace(active=0, peak=0)

                class FakeScraper:
                    def __init__(self, cookies):
                        pass

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *exc):
                        return None

                    async def timeline(self, key):
                        scraper.active += 1
                        scraper.peak = max(scraper.peak, scraper.active)
                        await asyncio.sleep(0.02)
                        scraper.active -= 1
                        return []

                env = Env(SimpleNamespace(x_max_tabs=tabs), None, Path("."), [], None)
                with patch.object(twitter, "XScraper", FakeScraper), patch.object(twitter.SITE, "pause_between_keys", 0):
                    async with twitter.SITE.session(env) as session:
                        await asyncio.gather(*(session.fetch(f"k{i}") for i in range(9)))
                self.assertEqual(scraper.peak, tabs)

    async def test_danbooru_requests_are_limited_independently_of_the_x_mode(self):
        for tabs in (3, 1):
            with self.subTest(x_max_tabs=tabs):
                counts = SimpleNamespace(active=0, peak=0)

                class Client:
                    async def get(self, url, **kwargs):
                        counts.active += 1
                        counts.peak = max(counts.peak, counts.active)
                        await asyncio.sleep(0.02)
                        counts.active -= 1
                        return SimpleNamespace(status_code=200, headers={}, json=lambda: [])

                settings = SimpleNamespace(x_max_tabs=tabs, danbooru_username="u", danbooru_api_key="k")
                env = Env(settings, Client(), Path("."), [], None)
                with patch.object(danbooru.SITE, "pause_between_keys", 0):
                    session = danbooru.SITE.session(env)
                    await asyncio.gather(*(session.fetch(f"tag{i}") for i in range(8)))
                self.assertEqual(counts.peak, DANBOORU_MAX_CONCURRENT)

    async def test_the_polite_pause_is_taken_while_the_slot_is_held(self):
        class OneAtATime(FakeSession):
            def concurrency(self):
                return 1

        site = FakeSite("one")
        site.pause_between_keys = 0.05
        site.feed = {"a": [], "b": []}
        session = OneAtATime(site, None)
        starts = []

        async def timed(key):
            await session.fetch(key)

        original = FakeSession.fetch_posts

        async def record(self, key, url=""):
            starts.append(asyncio.get_running_loop().time())
            return await original(self, key, url)

        with patch.object(FakeSession, "fetch_posts", record):
            await asyncio.gather(timed("a"), timed("b"))
        self.assertGreaterEqual(starts[1] - starts[0], 0.05)  # the second read waits for the pause of the first

    def test_resolve_x_tabs(self):
        cases = [(None, 3, 3), (None, 2, 2), (None, 1, 1), ("lite", 3, 1), ("lite", 2, 1),
                 ("normal", 1, 3), ("normal", 2, 2), ("normal", 3, 3)]
        for mode, configured, expected in cases:
            with self.subTest(mode=mode, configured=configured):
                self.assertEqual(resolve_x_tabs(mode, configured), expected)

    def test_command_line_flags(self):
        self.assertIsNone(parse_mode([]))
        self.assertEqual(parse_mode(["--lite"]), "lite")
        self.assertEqual(parse_mode(["--mode", "lite"]), "lite")
        self.assertEqual(parse_mode(["--mode", "normal"]), "normal")
        for bad in (["--lite", "--mode", "normal"], ["--mode", "fast"]):
            with self.subTest(argv=bad), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_mode(bad)


class Spy:
    """Wraps the database connection and records which task runs each statement, yielding at every one."""

    def __init__(self, real, log):
        self.real, self.log = real, log

    async def execute(self, sql, params=()):
        self.log.append(asyncio.current_task().get_name())
        await asyncio.sleep(0)  # lets another task run here unless something prevents it
        return await self.real.execute(sql, params)

    async def commit(self):
        self.log.append(asyncio.current_task().get_name())
        await asyncio.sleep(0)
        return await self.real.commit()

    def __getattr__(self, name):
        return getattr(self.real, name)


class NoLock:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return None


class DatabaseWriteLock(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.log = []
        self.db._db = Spy(self.db._db, self.log)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def write_concurrently(self):
        tasks = [asyncio.create_task(self.db.mark_posted_many(1, "s", "k", [f"{n}-{i}" for i in range(3)]), name=f"w{n}")
                 for n in range(20)]
        await asyncio.gather(*tasks)

    def runs(self):
        return [name for name, _ in itertools.groupby(self.log)]

    async def test_concurrent_writes_never_interleave_their_statements_and_commits(self):
        await self.write_concurrently()
        runs = self.runs()
        self.assertEqual(len(runs), len(set(runs)))  # every task's statements and its commit are one unbroken run
        self.assertEqual(await self.db.count_posted(1, "s", "k"), 60)

    async def test_the_spy_does_notice_interleaving_without_the_lock(self):
        self.db._lock = NoLock()
        await self.write_concurrently()
        runs = self.runs()
        self.assertGreater(len(runs), len(set(runs)))  # proves the test above can fail
        self.assertEqual(await self.db.count_posted(1, "s", "k"), 60)

    async def test_different_kinds_of_writes_share_the_lock(self):
        await self.db.upsert_destination(1, -100, "supergroup", "G")
        await asyncio.gather(
            asyncio.create_task(self.db.add_subscription(1, -100, "twitter", "a", "u"), name="add"),
            asyncio.create_task(self.db.mark_posted_many(-100, "twitter", "a", ["1", "2"]), name="mark"),
            asyncio.create_task(self.db.remove_subscription(-100, "twitter", "zzz"), name="remove"),
            asyncio.create_task(self.db.migrate_chat(-100, -200), name="migrate"),
            asyncio.create_task(self.db.delete_destination(-300), name="delete"))
        runs = self.runs()
        self.assertEqual(len(runs), len(set(runs)))

    async def test_reads_are_not_blocked_by_a_running_write(self):
        await self.db.upsert_destination(1, 5, "private", "PM")
        async with self.db._lock:  # a write is "in progress"
            rows = await asyncio.wait_for(self.db.list_destinations(1), 1)
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
