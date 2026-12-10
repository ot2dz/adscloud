# -*- coding: utf-8 -*-
"""A 409 from Telegram during a deploy overlap is not reported; a lasting one is.

Run with:  python -m unittest -v test_telegram_conflict
"""
import unittest

import test_competitor  # noqa: F401  — sets the test DB env before db is imported
import telegram_bot


class ConflictTest(unittest.TestCase):
    def test_short_conflict_is_ignored(self):
        self.assertFalse(telegram_bot.conflict_is_real(0, 1000))
        self.assertFalse(telegram_bot.conflict_is_real(1000, 1060, grace_s=180))

    def test_lasting_conflict_is_reported(self):
        self.assertTrue(telegram_bot.conflict_is_real(1000, 1180, grace_s=180))


if __name__ == "__main__":
    unittest.main()
