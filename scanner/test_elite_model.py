#!/usr/bin/env python3
"""Elite capper model (Noel, Dec 1 2026). No network, no secrets."""
import os, re, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import split_policy as sp


class EliteRules(unittest.TestCase):
    def test_elite_needs_50_graded_55pct_positive_pnl(self):
        self.assertTrue(sp.is_elite(30, 20, 1))
        self.assertFalse(sp.is_elite(27, 22, 1))      # n 49
        self.assertFalse(sp.is_elite(54, 46, 1))      # 54%
        self.assertFalse(sp.is_elite(60, 40, -1))     # losing P&L
        self.assertFalse(sp.is_elite(371, 29, None))  # no P&L known

    def test_under_50_is_cold_and_never_counts(self):
        self.assertTrue(sp.is_cold(47, 105))
        self.assertFalse(sp.is_cold(4, 5))            # under 10 graded
        self.assertEqual(sp.side_quality([{"w": 47, "l": 105, "pnl": 9e5}]), 0.0)

    def test_thin_earner_exception_removed(self):
        src = open(os.path.join(HERE, "scan.py")).read()
        body = src[src.index("def follow_fail_reason"):src.index("def is_thin_proven_earner")]
        self.assertNotIn("is_thin_proven_earner(", body)

    def test_frontend_wired(self):
        src = open(os.path.join(ROOT, "src", "app.tsx")).read()
        self.assertIn("return applyEliteModel(filterMinStakeGames(", src)
        self.assertIn("ELITE_MIN_N = 50", src)
        self.assertIn("ELITE_MIN_WR = 0.55", src)
        self.assertRegex(src, r"ownQ > 0 && ownQ >= oppQ \+ SPLIT_Q_MARGIN")
        self.assertIn("!isColdKalshi(", src)
        # Safety gates still present
        self.assertIn("filterMinStakeGames", src)
        self.assertIn("MIN_PAYOUT_SHORT", src)


if __name__ == "__main__":
    unittest.main()
