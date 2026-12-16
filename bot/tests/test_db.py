import tempfile
import unittest
from pathlib import Path

from bot.src.db import Database


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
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
        self.assertTrue(await self.db.add_subscription(1, 1, "acme", "https://x.com/Acme"))
        self.assertFalse(await self.db.add_subscription(1, 1, "acme", "https://x.com/Acme"))
        await self.db.mark_posted(1, "acme", "10")
        self.assertEqual(await self.db.count_posted(1, "acme"), 1)
        self.assertTrue(await self.db.remove_subscription(1, "acme"))
        self.assertEqual(await self.db.count_posted(1, "acme"), 0)
        self.assertFalse(await self.db.remove_subscription(1, "acme"))

    async def test_dedup_is_per_chat(self):
        await self.db.mark_posted_many(1, "acme", ["10", "11", "10"])
        self.assertEqual(await self.db.seen_ids(1, ["10", "11", "12"]), {"10", "11"})
        self.assertEqual(await self.db.seen_ids(2, ["10"]), set())
        self.assertEqual(await self.db.seen_ids(1, []), set())

    async def test_delete_destination_starts_over(self):
        await self.db.upsert_destination(1, -100, "channel", "Chan")
        await self.db.add_subscription(1, -100, "acme", "https://x.com/Acme")
        await self.db.mark_posted(-100, "acme", "10")
        self.assertTrue(await self.db.delete_destination(-100))
        self.assertEqual(await self.db.list_subscriptions(-100), [])
        self.assertEqual(await self.db.count_posted(-100, "acme"), 0)
        self.assertFalse(await self.db.delete_destination(-100))

    async def test_migrate_chat(self):
        await self.db.upsert_destination(1, -5, "group", "G")
        await self.db.add_subscription(1, -5, "acme", "https://x.com/Acme")
        await self.db.mark_posted(-5, "acme", "10")
        await self.db.migrate_chat(-5, -100500)
        self.assertIsNotNone(await self.db.get_destination(1, -100500))
        self.assertEqual(len(await self.db.list_subscriptions(-100500)), 1)
        self.assertEqual(await self.db.seen_ids(-100500, ["10"]), {"10"})


if __name__ == "__main__":
    unittest.main()
