import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from telegram.error import BadRequest, Forbidden, RetryAfter

from bot.src import sender
from bot.src.notify import Notifier


class FakeClock:
    """A clock that only moves when the code sleeps, so the tests run instantly."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(round(seconds, 3))
        self.now += seconds


class FakeBot:
    def __init__(self, failures=()):
        self.sent, self.failures = [], list(failures)

    async def send_message(self, chat_id, text, **kwargs):
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append((chat_id, text))


class OwnerNotifications(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = FakeClock()
        sender._next_slot.clear()
        for patcher in (patch.object(sender, "time", SimpleNamespace(monotonic=self.clock.monotonic)),
                        patch.object(sender, "asyncio", SimpleNamespace(sleep=self.clock.sleep))):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_concurrent_notifications_are_paced_like_every_other_send(self):
        bot = FakeBot()
        notifier = Notifier(bot, 42)
        await asyncio.gather(*(notifier.send(f"m{i}", key=f"k{i}") for i in range(4)))
        self.assertEqual([text for _, text in bot.sent], ["m0", "m1", "m2", "m3"])
        self.assertEqual(self.clock.sleeps, [1.1, 1.1, 1.1])  # one message per spacing interval, no burst

    async def test_the_same_key_is_sent_once_per_cooldown(self):
        bot = FakeBot()
        notifier = Notifier(bot, 42)
        await notifier.send("a", key="same")
        await notifier.send("b", key="same")
        self.assertEqual([text for _, text in bot.sent], ["a"])

    async def test_a_flood_limit_is_waited_out_and_the_message_still_arrives(self):
        bot = FakeBot([RetryAfter(5)])
        await Notifier(bot, 42).send("hello")
        self.assertEqual([text for _, text in bot.sent], ["hello"])
        self.assertEqual(self.clock.sleeps, [6.0])

    async def test_a_blocked_bot_or_a_rejected_message_never_raises(self):
        for failure in (Forbidden("bot was blocked by the user"), BadRequest("message is too long")):
            with self.subTest(failure=type(failure).__name__):
                bot = FakeBot([failure])
                with self.assertLogs("bot.src.notify", "WARNING"):
                    await Notifier(bot, 42).send("hello")
                self.assertEqual(bot.sent, [])


if __name__ == "__main__":
    unittest.main()
