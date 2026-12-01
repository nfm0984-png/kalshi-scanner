#!/usr/bin/env python3
"""Split + Coming Up checks for the Kalshi scanner (Nov 26). No network, no secrets."""
import os, re, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import split_policy as sp

class SplitPolicyTests(unittest.TestCase):
    """Elite model (Dec 1): splits by capper quality, not headcount/dollars."""
    ELITE = {"w": 120, "l": 80, "pnl": 25000, "profit": 20000}
    def test_headcount_no_longer_wins(self):
        cold_pile = [{"w": 9, "l": 11, "pnl": 5000}, {"w": 8, "l": 12, "pnl": 9000}, {"w": 40, "l": 45, "pnl": 1000}]
        qa = sp.side_quality([self.ELITE]); qb = sp.side_quality(cold_pile)
        self.assertEqual(qb, 0.0)
        self.assertEqual(sp.stance(qa, qb), 'majority')
        self.assertEqual(sp.stance(qb, qa), 'hide')
    def test_close_quality_is_coin_flip(self):
        q = sp.side_quality([self.ELITE])
        self.assertTrue(sp.is_coin_flip(q, q + 1))
    def test_no_elite_hidden(self):
        self.assertEqual(sp.stance(0, 0), 'hide')

class ComingUpHorizonTests(unittest.TestCase):
    def test_open_games_not_clipped_to_today(self):
        src = open(os.path.join(ROOT, "src", "app.tsx")).read()
        # Coming Up uses openGames (30-day horizon), not todayGames / inSlateWindow.
        self.assertIn('function openGames', src)
        self.assertRegex(src, r'30\s*\*\s*24\s*\*\s*3600|30\s*\*\s*86400')
        # ComingUpTab still reads props.games (openGames), not todayGames
        m = re.search(r'function ComingUpTab\([\s\S]{0,400}', src)
        self.assertTrue(m and 'todayGames' not in m.group(0))
        # Tab badge uses post-split Coming Up count
        self.assertIn('hideSplitsOnGames(games).games.reduce', src)

if __name__ == '__main__':
    unittest.main()
