# -*- coding: utf-8 -*-
"""Tests for the product lifecycle state (lifecycle.py).

Run with:  python -m unittest -v test_lifecycle
"""
import unittest
from datetime import date, timedelta

import lifecycle

TODAY = date(2026, 12, 6)


def ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


def code(**stats) -> str:
    return lifecycle.state(stats, TODAY)["code"]


class LifecycleStateTest(unittest.TestCase):
    def test_comeback_after_restock(self):
        r = lifecycle.state({"active": 2, "ads_count": 6, "first_launch": ago(90),
                             "last_launch": ago(3), "comeback_at": ago(3),
                             "comeback_days": 12}, TODAY)
        self.assertEqual(r["code"], "comeback")
        self.assertEqual(r["badge"], "🔁")
        self.assertEqual(r["since"], ago(3))
        self.assertIn("12", r["reason"])

    def test_short_pause_is_not_a_comeback(self):
        # 2 days off is budget noise, not a restock: falls through to winner.
        self.assertEqual(code(active=2, ads_count=6, first_launch=ago(90), last_launch=ago(3),
                              new_30d=1, comeback_at=ago(3), comeback_days=2), "winner")

    def test_old_comeback_is_no_longer_news(self):
        self.assertNotEqual(code(active=2, ads_count=6, first_launch=ago(90),
                                 last_launch=ago(20), new_30d=1, comeback_at=ago(20),
                                 comeback_days=12), "comeback")

    def test_comeback_needs_an_active_ad(self):
        self.assertNotEqual(code(active=0, ads_count=6, first_launch=ago(90),
                                 comeback_at=ago(3), comeback_days=12), "comeback")

    def test_scaling(self):
        self.assertEqual(code(active=5, ads_count=8, first_launch=ago(20), last_launch=ago(1),
                              new_7d=4, new_30d=6), "scaling")

    def test_new_ads_without_active_ones_is_not_scaling(self):
        self.assertNotEqual(code(active=1, ads_count=4, first_launch=ago(10),
                                 last_launch=ago(1), new_7d=3), "scaling")

    def test_fading(self):
        r = lifecycle.state({"active": 1, "ads_count": 7, "first_launch": ago(60),
                             "last_launch": ago(20), "new_30d": 2, "stopped_7d": 4,
                             "last_stop": ago(2), "max_days": 50}, TODAY)
        # Would be a winner on age + freshness, but most ads stopped this week.
        self.assertEqual(r["code"], "fading")
        self.assertIn("4", r["reason"])

    def test_one_stop_out_of_many_is_not_fading(self):
        self.assertEqual(code(active=6, ads_count=9, first_launch=ago(60), last_launch=ago(10),
                              new_30d=2, stopped_7d=1, last_stop=ago(2)), "winner")

    def test_winner_needs_a_fresh_creative(self):
        self.assertEqual(code(active=3, ads_count=5, first_launch=ago(45),
                              last_launch=ago(12), new_30d=1), "winner")
        self.assertNotEqual(code(active=3, ads_count=5, first_launch=ago(45),
                                 last_launch=ago(40), new_30d=0), "winner")

    def test_paused_winner(self):
        self.assertEqual(code(active=0, ads_count=4, first_launch=ago(80), last_launch=ago(40),
                              max_days=35, last_stop=ago(6)), "paused")

    def test_long_stopped_product_is_not_paused(self):
        self.assertNotEqual(code(active=0, ads_count=4, first_launch=ago(200),
                                 max_days=35, last_stop=ago(90)), "paused")

    def test_forgotten_ad_is_stale(self):
        # The 1,300-day single-ad case seen in the production bank.
        r = lifecycle.state({"active": 1, "ads_count": 1, "first_launch": ago(1300),
                             "last_launch": ago(1300), "max_days": 1300}, TODAY)
        self.assertEqual(r["code"], "stale")
        self.assertEqual(r["badge"], "🧓")

    def test_many_old_active_ads_are_not_stale(self):
        # Still spending on 5 ads, but no new creative: running, not winning.
        self.assertEqual(code(active=5, ads_count=5, first_launch=ago(300),
                              last_launch=ago(100)), "steady")

    def test_young_renewed_product_is_a_winner(self):
        # oneluna.xyz in production: 25 days old, last new ad 11 days ago.
        self.assertEqual(code(active=243, ads_count=300, first_launch=ago(25),
                              last_launch=ago(11), new_7d=0), "winner")

    def test_one_long_ad_without_renewal_is_steady(self):
        self.assertEqual(code(active=1, ads_count=1, first_launch=ago(20),
                              last_launch=ago(20), max_days=20), "steady")

    def test_young_store_stopping_its_first_batch_is_not_fading(self):
        # dz-pack-3 in production: 5 days old, 11 new, 10 stopped.
        self.assertEqual(code(active=1, ads_count=11, first_launch=ago(5), last_launch=ago(1),
                              new_7d=11, stopped_7d=10, last_stop=ago(1)), "passed")

    def test_bulk_stop_is_ended_not_failed(self):
        # lynedz in production: 0 of 67 active, every ad lived under 5 days.
        self.assertEqual(code(active=0, ads_count=67, first_launch=ago(20), max_days=3,
                              last_stop=ago(8)), "ended")

    def test_long_stopped_product_is_ended(self):
        self.assertEqual(code(active=0, ads_count=4, first_launch=ago(200),
                              max_days=35, last_stop=ago(90)), "ended")

    def test_testing(self):
        self.assertEqual(code(active=1, ads_count=1, first_launch=ago(2), last_launch=ago(2),
                              new_7d=1, new_30d=1), "testing")
        self.assertEqual(code(active=1, ads_count=1, first_launch=ago(4), last_launch=ago(4)),
                         "testing")

    def test_survived_the_test(self):
        # Panda shoes in production: 12 days, 3 ads, not scaling: past the test.
        self.assertEqual(code(active=2, ads_count=4, first_launch=ago(12), last_launch=ago(9),
                              new_7d=0), "passed")
        self.assertEqual(code(active=1, ads_count=1, first_launch=ago(5), last_launch=ago(5)),
                         "passed")
        # 15 days without a new creative is no longer "passed": steady.
        self.assertEqual(code(active=1, ads_count=1, first_launch=ago(15), last_launch=ago(15)),
                         "steady")

    def test_failed_test(self):
        self.assertEqual(code(active=0, ads_count=2, first_launch=ago(40), max_days=3,
                              last_stop=ago(36)), "failed")

    def test_empty_and_bad_input(self):
        self.assertEqual(code(), "unknown")
        self.assertEqual(lifecycle.state(None, TODAY)["code"], "unknown")
        self.assertEqual(code(active="x", first_launch="not a date"), "unknown")

    def test_iso_timestamps_use_algeria_date(self):
        # 23:30 UTC on Dec 5 is already Dec 6 in Algeria (UTC+1).
        self.assertEqual(lifecycle._to_date("2026-12-05T23:30:00+00:00"), TODAY)
        self.assertEqual(lifecycle._to_date("2026-12-05T23:30:00"), TODAY)

    def test_every_state_has_badge_and_label(self):
        for c in lifecycle.ORDER:
            self.assertIn(c, lifecycle.BADGES)
            self.assertIn(c, lifecycle.LABELS_AR)


if __name__ == "__main__":
    unittest.main()
