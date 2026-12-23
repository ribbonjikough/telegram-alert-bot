import logging
import re
import unittest

from bot.src.logging_setup import COLORS, RESET, SUCCESS, ColorFormatter


def record(level, message, **extra):
    return logging.makeLogRecord({"levelno": level, "levelname": logging.getLevelName(level), "msg": message, **extra})


class ConsoleColours(unittest.TestCase):
    def test_only_the_timestamp_and_level_are_coloured(self):
        for level in (logging.INFO, SUCCESS, logging.WARNING, logging.ERROR):
            with self.subTest(level=logging.getLevelName(level)):
                line = ColorFormatter().format(record(level, "Posted https://example.test/1 to chat 5"))
                color = COLORS[level]
                self.assertTrue(line.startswith(color))
                head, rest = line.split(RESET, 1)
                self.assertRegex(head, r"^\x1b\[[0-9;]+m\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \| " + logging.getLevelName(level) + r" *$")
                self.assertEqual(rest, " | Posted https://example.test/1 to chat 5")  # normal colour, no escape codes
                self.assertNotIn("\x1b", rest)

    def test_the_text_layout_is_unchanged(self):
        line = ColorFormatter().format(record(logging.INFO, "Check started"))
        plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
        self.assertRegex(plain, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \| INFO    \| Check started$")

    def test_arguments_and_tracebacks_stay_in_the_normal_colour(self):
        try:
            raise ValueError("boom")
        except ValueError:
            import sys
            error = record(logging.ERROR, "Failed %s", args=("x",), exc_info=sys.exc_info())
        line = ColorFormatter().format(error)
        rest = line.split(RESET, 1)[1]
        self.assertTrue(rest.startswith(" | Failed x\nTraceback"))
        self.assertIn("ValueError: boom", rest)
        self.assertNotIn("\x1b", rest)


if __name__ == "__main__":
    unittest.main()
