import unittest
from types import SimpleNamespace
from unittest.mock import patch

from telegram.error import Forbidden, RetryAfter

from bot.src import sender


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


class Pacing(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = FakeClock()
        sender._next_slot.clear()
        for patcher in (patch.object(sender, "time", SimpleNamespace(monotonic=self.clock.monotonic)),
                        patch.object(sender, "asyncio", SimpleNamespace(sleep=self.clock.sleep))):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_group_messages_are_spaced_to_stay_under_20_per_minute(self):
        for _ in range(21):
            await sender.pace(-100123)
        self.assertEqual(set(self.clock.sleeps), {sender.GROUP_INTERVAL})
        self.assertGreaterEqual(self.clock.now - 1000.0, 60.0)  # 21 messages cannot fit in one minute

    async def test_private_chat_is_spaced_to_about_one_per_second(self):
        for _ in range(3):
            await sender.pace(42)
        self.assertEqual(self.clock.sleeps, [1.1, 1.1])

    async def test_chats_are_paced_independently(self):
        await sender.pace(-1)
        await sender.pace(-2)
        await sender.pace(7)
        self.assertEqual(self.clock.sleeps, [])

    async def test_flood_wait_holds_back_the_whole_chat(self):
        calls = []

        async def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RetryAfter(39)
            return "sent"

        self.assertEqual(await sender.tg_call(flaky, chat_id=-5), "sent")
        self.assertEqual(self.clock.sleeps, [40.0])  # 39 s from Telegram plus one second of margin, slept once
        await sender.pace(-5)  # the next message to the same chat follows at the normal spacing
        self.assertEqual(self.clock.sleeps, [40.0, 3.1])

    async def test_calls_without_a_chat_are_not_paced_but_still_wait_for_a_flood_limit(self):
        calls = []

        async def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RetryAfter(5)
            return "ok"

        self.assertEqual(await sender.tg_call(flaky), "ok")
        self.assertEqual(self.clock.sleeps, [6.0])

    async def test_forbidden_is_reported_as_a_lost_destination(self):
        async def blocked():
            raise Forbidden("bot was kicked from the group chat")

        with self.assertRaises(sender.DestinationLost):
            await sender.tg_call(blocked, chat_id=-9)


if __name__ == "__main__":
    unittest.main()
