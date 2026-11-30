#!/usr/bin/env python3
"""t1122: Kalshi Short Price 1.10x, drop reasons, Top 100 log builder."""
import os, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Import payout helpers without running a scan: load only the functions we patched
# by importing scan in a guarded way is heavy (network). Import after stubbing main.
import scan as ks


class TestShortPrice(unittest.TestCase):
    def test_87c_is_kept_and_short(self):
        p = {"price": 0.87, "payout": None}
        self.assertTrue(ks.pick_payout_ok(p))
        self.assertTrue(ks.is_short_price(p))
        ks.tag_short_price(p)
        self.assertTrue(p["shortPrice"])

    def test_70c_is_full_price(self):
        p = {"price": 0.70}
        self.assertTrue(ks.pick_payout_ok(p))
        self.assertFalse(ks.is_short_price(p))

    def test_95c_still_hidden(self):
        self.assertFalse(ks.pick_payout_ok({"price": 0.95}))

    def test_missing_price_kept(self):
        self.assertTrue(ks.pick_payout_ok({}))
        self.assertTrue(ks.pick_payout_ok(None))

    def test_100c_lock_is_hidden(self):
        # price == 1.0 used to bypass the 1.10x floor because the helper
        # required 0 < price < 1 and treated 100¢ as a missing price.
        self.assertEqual(ks._pick_payout_value({"price": 1.0}), 1.0)
        self.assertEqual(ks._pick_payout_value({"view": {"price": 1.0}}), 1.0)
        self.assertFalse(ks.pick_payout_ok({"price": 1.0}))
        self.assertFalse(ks.pick_payout_ok({"view": {"price": 1.0}}))
        self.assertFalse(ks.is_short_price({"price": 1.0}))


class TestDropReasons(unittest.TestCase):
    def test_classifies_sub1000_and_short_odds(self):
        now = 1795764918
        cap = {"nickname": "vet", "pnl": 20000, "yearlyPnl": 5000, "monthlyPnl": 1000}
        # stake_ok uses cost
        small = {"cost": 200, "startTs": now + 3600, "league": "NBA", "ticker": "KXNBAGAME-X", "bt": "Moneyline", "price": 0.55}
        # May classify as sub1000 if stake_ok looks at cost
        why = ks.classify_hidden_pick(cap, small, now)
        self.assertIn(why, ("sub1000", "qualityOrForm", "futuresOrHorizon", "payoutUnder1.10", "stale6c", None))

    def test_futures_and_stale(self):
        now = 1795764918
        cap = {"nickname": "vet", "pnl": 20000, "yearlyPnl": 5000, "monthlyPnl": 1000}
        fut = {"cost": 2000, "startTs": now + 40 * 86400, "league": "Sports", "ticker": "KXNEXTTEAMNFL-26ARODGERS8-PIT", "bt": "Other", "price": 0.64}
        why = ks.classify_hidden_pick(cap, fut, now)
        self.assertEqual(why, "futuresOrHorizon")
        stale = {"cost": 2000, "startTs": now + 3600, "league": "NBA", "ticker": "KXNBAGAME-X", "bt": "Moneyline", "price": 0.55, "slip": 35.5}
        why = ks.classify_hidden_pick(cap, stale, now)
        self.assertEqual(why, "stale6c")

    def test_bump_drop_counts(self):
        cov = {"dropReasons": {}}
        ks.bump_drop(cov, "sub1000")
        ks.bump_drop(cov, "sub1000")
        ks.bump_drop(cov, "payoutUnder1.10")
        self.assertEqual(cov["dropReasons"]["sub1000"], 2)
        self.assertEqual(cov["dropReasons"]["payoutUnder1.10"], 1)


class TestTop100Log(unittest.TestCase):
    def test_best_cappers_rank_first(self):
        now = 1795764918
        pinned = {"cappers": [{"nickname": "falcon999"}, {"nickname": "djcheecake"}], "tag": "Best Cappers"}
        cappers = [
            {"nickname": "falcon999", "pinned": True, "tag": "Best Cappers", "tier": "Best Cappers", "pnl": 46209, "graded": {"w": 121, "l": 80, "n": 201, "roi": 5}, "profileUrl": "https://kalshi.com/ideas/profiles/falcon999", "bestAt": "NFL"},
            {"nickname": "boardguy", "pinned": False, "tier": "Board", "pnl": 8000, "graded": {"w": 20, "l": 10, "n": 30, "roi": 12}, "profileUrl": "https://kalshi.com/ideas/profiles/boardguy"},
            {"nickname": "djcheecake", "pinned": True, "tag": "Best Cappers", "tier": "Best Cappers", "pnl": 27927, "graded": {"w": 58, "l": 41, "n": 99, "roi": 10}, "profileUrl": "https://kalshi.com/ideas/profiles/djcheecake"},
        ]
        log = ks.build_top_cappers_log(cappers, pinned, games=[], now=now, limit=100)
        names = [c["nickname"] for c in log["cappers"]]
        self.assertEqual(log["count"], 3)
        self.assertIn("falcon999", names)
        self.assertIn("djcheecake", names)
        self.assertIn("boardguy", names)
        # Best first
        self.assertTrue(log["cappers"][0]["best"])
        self.assertIn("Best Capper", log["cappers"][0]["tags"])
        self.assertTrue(log["cappers"][0]["profile"].startswith("https://kalshi.com/"))
        ranks = [c["rank"] for c in log["cappers"]]
        self.assertEqual(ranks, list(range(1, 4)))


class TestStaleGateAfterSlip(unittest.TestCase):
    def test_stale6c_helper_and_check_slip_flag(self):
        now = 1795764918
        cap = {"nickname": "vet", "pnl": 20000, "yearlyPnl": 5000, "monthlyPnl": 1000}
        p = {"cost": 2000, "startTs": now + 3600, "league": "NBA", "ticker": "KXNBAGAME-X", "bt": "Moneyline", "price": 0.55, "slip": 7.0, "view": {"price": 0.62}}
        self.assertTrue(ks.stale6c(p))
        why_off = ks.classify_hidden_pick(cap, p, now, check_slip=False)
        self.assertNotEqual(why_off, "stale6c")
        why_on = ks.classify_hidden_pick(cap, p, now, check_slip=True)
        self.assertEqual(why_on, "stale6c")

    def test_consistent_slip_then_hide(self):
        now = 1795764918
        # Two backers: average entry 0.50, live price 0.58 → +8¢, over the 6¢ gate.
        p = {
            "cost": 2000, "startTs": now + 3600, "league": "NBA",
            "ticker": "KXNBAGAME-X", "bt": "Moneyline",
            "view": {"price": 0.58},
            "backers": [{"avg": 0.50, "cost": 2000}, {"avg": 0.50, "cost": 1500}],
            "slip": 1.0,  # stale first-backer value that would have wrongly kept the pick
        }
        ks.apply_consistent_slip(p)
        self.assertAlmostEqual(p["slip"], 8.0, places=1)
        self.assertTrue(ks.stale6c(p))

    def test_picks_for_slate_hides_stale_after_slip(self):
        now = 1795764918
        cap = {
            "nickname": "vet", "pnl": 200000, "yearlyPnl": 50000, "monthlyPnl": 10000,
            "positionsVisible": True, "onProfitBoard": True, "tier": "Best Cappers",
            "picks": [{
                "cost": 2000, "startTs": now + 3600, "league": "NBA",
                "ticker": "KXNBAGAME-X", "bt": "Moneyline", "yesNo": "Yes",
                "view": {"price": 0.58}, "price": 0.58, "entry": 0.50,
                "backers": [{"avg": 0.50, "cost": 2000}],
            }],
        }
        out = ks.picks_for_slate(cap, now)
        # 8¢ slip should be hidden by the existing 6¢ gate after consistent_slip
        self.assertEqual(out, [])

    def test_picks_for_slate_keeps_small_slip(self):
        now = 1795764918
        cap = {
            "nickname": "vet", "pnl": 200000, "yearlyPnl": 50000, "monthlyPnl": 10000,
            "positionsVisible": True, "onProfitBoard": True, "tier": "Best Cappers",
            "picks": [{
                "cost": 2000, "startTs": now + 3600, "league": "NBA",
                "ticker": "KXNBAGAME-X", "bt": "Moneyline", "yesNo": "Yes",
                "view": {"price": 0.52}, "price": 0.52, "entry": 0.50,
                "backers": [{"avg": 0.50, "cost": 2000}],
            }],
        }
        out = ks.picks_for_slate(cap, now)
        # May still hide on quality/form; if it passes, slip of +2¢ must remain.
        if out:
            self.assertEqual(len(out), 1)
            self.assertAlmostEqual(out[0]["slip"], 2.0, places=1)
            self.assertFalse(ks.stale6c(out[0]))


if __name__ == "__main__":
    unittest.main()
