import sqlite3
import tempfile
import unittest
from pathlib import Path

from bot.src.db import Database


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "t.db"
        self.db = Database(self.path)
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_destination_upsert_and_unique(self):
        await self.db.upsert_destination(1, 1, "private", "Personal PM")
        await self.db.upsert_destination(1, -100, "supergroup", "Old")
        await self.db.upsert_destination(1, -100, "supergroup", "New")
        rows = await self.db.list_destinations(1)
        self.assertEqual([r["title"] for r in rows], ["Personal PM", "New"])

    async def test_subscription_unique_and_remove_clears_memory(self):
        self.assertTrue(await self.db.add_subscription(1, 1, "twitter", "acme", "https://x.com/Acme"))
        self.assertFalse(await self.db.add_subscription(1, 1, "twitter", "acme", "https://x.com/Acme"))
        await self.db.mark_posted(1, "twitter", "acme", "10")
        self.assertEqual(await self.db.count_posted(1, "twitter", "acme"), 1)
        self.assertTrue(await self.db.remove_subscription(1, "twitter", "acme"))
        self.assertEqual(await self.db.count_posted(1, "twitter", "acme"), 0)
        self.assertFalse(await self.db.remove_subscription(1, "twitter", "acme"))

    async def test_dedup_is_per_chat(self):
        await self.db.mark_posted_many(1, "twitter", "acme", ["10", "11", "10"])
        self.assertEqual(await self.db.seen_ids(1, "twitter", ["10", "11", "12"]), {"10", "11"})
        self.assertEqual(await self.db.seen_ids(2, "twitter", ["10"]), set())
        self.assertEqual(await self.db.seen_ids(1, "twitter", []), set())

    async def test_sources_do_not_collide(self):
        # The same id and the same key text can exist on two sites without touching each other.
        self.assertTrue(await self.db.add_subscription(1, 1, "twitter", "same", "https://x.com/same"))
        self.assertTrue(await self.db.add_subscription(1, 1, "danbooru", "same", "https://danbooru.donmai.us/posts?tags=same"))
        await self.db.mark_posted(1, "twitter", "same", "555")
        self.assertEqual(await self.db.seen_ids(1, "danbooru", ["555"]), set())
        await self.db.mark_posted(1, "danbooru", "same", "555")
        self.assertEqual(await self.db.seen_ids(1, "danbooru", ["555"]), {"555"})
        self.assertEqual(await self.db.count_posted(1, "twitter", "same"), 1)
        self.assertEqual([r["source"] for r in await self.db.list_subscriptions(1)], ["twitter", "danbooru"])
        self.assertTrue(await self.db.remove_subscription(1, "danbooru", "same"))
        self.assertEqual(await self.db.seen_ids(1, "twitter", ["555"]), {"555"})  # twitter memory untouched
        self.assertEqual(len(await self.db.list_subscriptions(1)), 1)

    async def test_get_subscription_by_id(self):
        await self.db.add_subscription(1, 1, "danbooru", "a b", "https://danbooru.donmai.us/posts?tags=a+b")
        row = (await self.db.list_subscriptions(1))[0]
        self.assertEqual((await self.db.get_subscription(row["id"]))["twitter_username"], "a b")
        self.assertIsNone(await self.db.get_subscription(9999))

    async def test_delete_destination_starts_over(self):
        await self.db.upsert_destination(1, -100, "channel", "Chan")
        await self.db.add_subscription(1, -100, "twitter", "acme", "https://x.com/Acme")
        await self.db.mark_posted(-100, "twitter", "acme", "10")
        self.assertTrue(await self.db.delete_destination(-100))
        self.assertEqual(await self.db.list_subscriptions(-100), [])
        self.assertEqual(await self.db.count_posted(-100, "twitter", "acme"), 0)
        self.assertFalse(await self.db.delete_destination(-100))

    async def test_migrate_chat(self):
        await self.db.upsert_destination(1, -5, "group", "G")
        await self.db.add_subscription(1, -5, "twitter", "acme", "https://x.com/Acme")
        await self.db.mark_posted(-5, "twitter", "acme", "10")
        await self.db.migrate_chat(-5, -100500)
        self.assertIsNotNone(await self.db.get_destination(1, -100500))
        self.assertEqual(len(await self.db.list_subscriptions(-100500)), 1)
        self.assertEqual(await self.db.seen_ids(-100500, "twitter", ["10"]), {"10"})


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_database_is_migrated_without_losing_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            old = sqlite3.connect(path)
            old.executescript("""
                CREATE TABLE destinations (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_user_id INTEGER NOT NULL,
                    target_chat_id INTEGER NOT NULL, chat_type TEXT NOT NULL, title TEXT NOT NULL,
                    is_admin BOOLEAN NOT NULL DEFAULT 0, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (owner_user_id, target_chat_id));
                CREATE TABLE subscriptions (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_user_id INTEGER NOT NULL,
                    target_chat_id INTEGER NOT NULL, twitter_username TEXT NOT NULL, twitter_url TEXT NOT NULL,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE (target_chat_id, twitter_username));
                CREATE TABLE posted_tweets (id INTEGER PRIMARY KEY AUTOINCREMENT, target_chat_id INTEGER NOT NULL,
                    twitter_username TEXT NOT NULL, tweet_id TEXT NOT NULL,
                    posted_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE (target_chat_id, tweet_id));
                CREATE INDEX idx_posted_chat_user ON posted_tweets (target_chat_id, twitter_username);
                INSERT INTO destinations (owner_user_id, target_chat_id, chat_type, title) VALUES (1, 1, 'private', 'Personal PM');
                INSERT INTO subscriptions (owner_user_id, target_chat_id, twitter_username, twitter_url)
                    VALUES (1, 1, 'genshinimpact', 'https://x.com/GenshinImpact');
                INSERT INTO posted_tweets (target_chat_id, twitter_username, tweet_id) VALUES (1, 'genshinimpact', '777');
            """)
            old.commit()
            old.close()

            db = Database(path)
            await db.connect()
            subs = await db.list_subscriptions(1)
            self.assertEqual([(s["source"], s["twitter_username"], s["twitter_url"]) for s in subs],
                             [("twitter", "genshinimpact", "https://x.com/GenshinImpact")])
            self.assertEqual(await db.seen_ids(1, "twitter", ["777"]), {"777"})
            self.assertEqual(await db.count_posted(1, "twitter", "genshinimpact"), 1)
            self.assertEqual(len(await db.list_destinations(1)), 1)
            # the rebuilt tables accept the same id from another site
            await db.mark_posted(1, "danbooru", "tags", "777")
            self.assertEqual(await db.seen_ids(1, "danbooru", ["777"]), {"777"})
            await db.close()

            again = Database(path)  # connecting a second time must not migrate again
            await again.connect()
            self.assertEqual(len(await again.list_subscriptions(1)), 1)
            await again.close()


if __name__ == "__main__":
    unittest.main()
