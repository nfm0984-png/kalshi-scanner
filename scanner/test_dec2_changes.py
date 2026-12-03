#!/usr/bin/env python3
"""Dec 2 2026 changes: schedule + light follow, wider discovery, form backfill / hot, ladder screen.
No network, no secrets."""
import os, re, sys, time, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import form_screen as fs
import scan


def hold(event, series, mkts):
    """mkts: list of (ticker, signed, pnl_units)."""
    return {"event_ticker": event, "series_ticker": series,
            "market_holdings": [{"market_ticker": t, "signed_open_position": s, "pnl": None if p is None else int(p * 10000)} for t, s, p in mkts]}


NOW = 1796200000  # 2026-12-02
class FormBackfill(unittest.TestCase):
    def test_last20_month_and_sports_from_closed_positions(self):
        closed = []
        for d in range(1, 26):  # Nov 1..25: alternate W/L
            tk = "KXNBAGAME-26NOV%02dAAABBB-AAA" % d
            closed.append(hold("KXNBAGAME-26NOV%02dAAABBB" % d, "KXNBAGAME", [(tk, 100, 50.0 if d % 5 else -50.0)]))
        f = fs.form_from_closed_holdings(closed, [], NOW)
        self.assertEqual(f["form20"]["n"], 20)
        self.assertEqual(f["form20"]["w"] + f["form20"]["l"], 20)
        self.assertEqual(len(f["form20"]["dots"]), 20)
        self.assertEqual(f["sports"]["NBA"]["n"], 25)
        self.assertIn("closedPnl30", f)
        self.assertEqual(f["form20"]["settled"], 20)
        self.assertEqual(len(f["form20"]["bets"]), 20)
        # oldest -> newest, newest is the latest game day (Nov 25)
        self.assertTrue(f["form20"]["bets"][-1]["t"].startswith("KXNBAGAME-26NOV25"))
        self.assertEqual([b["ts"] for b in f["form20"]["bets"]], sorted(b["ts"] for b in f["form20"]["bets"]))

    def test_page_order_does_not_matter_and_pushes_are_grey(self):
        closed = [hold("KXNBAGAME-26NOV%02dAAABBB" % d, "KXNBAGAME", [("KXNBAGAME-26NOV%02dAAABBB-AAA" % d, 100, 0.0 if d == 7 else 10.0)]) for d in (9, 3, 7, 12, 1)]
        f = fs.form_from_closed_holdings(closed, [], NOW)["form20"]
        self.assertEqual(f["dots"], "WWPWW")
        self.assertEqual((f["n"], f["w"], f["l"], f["settled"]), (4, 4, 0, 5))
        self.assertTrue(f["bets"][-1]["t"].startswith("KXNBAGAME-26NOV12"))

    def test_undated_combo_uses_exact_settle_time_and_never_invents(self):
        mid = "01a1fb68-cb5e-7ed0-b3bc-5e89b2e28643"
        h = {"event_ticker": "KXMVECROSSCATEGORY-S1", "series_ticker": "KXMVECROSSCATEGORY",
             "market_holdings": [{"market_id": mid, "market_ticker": "KXMVECROSSCATEGORY-S1-AB", "signed_open_position": 5, "pnl": 123 * 10000}]}
        f = fs.form_from_closed_holdings([h], [], NOW, lookup=lambda tk: (1795000000, "yes A,yes B"))["form20"]
        self.assertEqual(f["bets"][0]["ts"], 1795000000)
        self.assertEqual(f["bets"][0]["ti"], "yes A,yes B")
        f2 = fs.form_from_closed_holdings([h], [], NOW)["form20"]   # no lookup: creation time from the UUIDv7 id
        self.assertEqual(f2["bets"][0]["ts"], 1795219311)
        self.assertIsNone(fs.form_from_closed_holdings([], [], NOW))

    def test_merge_keeps_union_and_latest_20(self):
        old = [{"t": "T%d" % i, "y": "", "ts": 1000 + i, "p": 1.0} for i in range(15)]
        new = [{"t": "T%d" % i, "y": "", "ts": 1000 + i, "p": 1.0} for i in range(10, 30)]
        m = fs.merge_bets(old, new)
        self.assertEqual(len(m), 20)
        self.assertEqual(m[-1]["t"], "T29")
        self.assertEqual(m[0]["t"], "T10")

    def test_posts_form_for_hidden_books(self):
        posts = [{"market_ticker": "KXNFLGAME-26NOV30CARTB-CAR", "side": "yes", "paid_out_cents": 200, "cost_cents": 100, "created_ts": 1795294859141724},
                 {"market_ticker": "KXNFLGAME-26NOV29AAABBB-AAA", "side": "no", "paid_out_cents": 0, "cost_cents": 100, "created_ts": 1795200000000000},
                 {"market_ticker": "KXNFLGAME-26NOV28AAABBB-AAA", "side": "no", "cost_cents": 100, "created_ts": 1795100000000000}]  # unsettled: ignored
        f = fs.form_from_posts(posts)
        self.assertEqual(f["dots"], "LW")
        self.assertEqual(f["src"], "posts")
        self.assertEqual(f["bets"][-1]["ts"], 1795294859)

    def test_open_tickers_and_non_sports_are_skipped(self):
        closed = [hold("KXNBAGAME-26NOV20AAABBB", "KXNBAGAME", [("KXNBAGAME-26NOV20AAABBB-AAA", 1, 10.0)])]
        self.assertIsNone(fs.form_from_closed_holdings(closed, ["KXNBAGAME-26NOV20AAABBB-AAA"], NOW))

    def test_hot_and_cold(self):
        self.assertIsNone(fs.is_hot(None))
        self.assertIsNone(fs.is_hot({"n": 9, "w": 9, "l": 0}))   # no form data -> keep
        self.assertTrue(fs.is_hot({"n": 20, "w": 11, "l": 9}))   # 55%
        self.assertFalse(fs.is_hot({"n": 20, "w": 10, "l": 10}))
        self.assertTrue(fs.is_form_cold({"n": 20, "w": 9, "l": 11}))
        self.assertFalse(fs.is_form_cold({"n": 20, "w": 10, "l": 10}))
        self.assertFalse(fs.is_form_cold({"n": 8, "w": 1, "l": 7}))

    def test_month_pnl_fallback_gate(self):
        # no monthlyPnl / tape30d -> closedPnl30 <= 0 drops (same gate, more data)
        cap = {"nickname": "x", "pnl": 5000, "yearlyPnl": 5000, "closedPnl30": -10}
        self.assertFalse(scan.capper_quality_ok(cap, NOW, {"lastTs": NOW - 60}, {}))
        cap["closedPnl30"] = 10
        self.assertTrue(scan.capper_quality_ok(cap, NOW, {"lastTs": NOW - 60}, {}))

    def test_cold_form_never_counts(self):
        cap = {"nickname": "x", "form20": {"n": 20, "w": 8, "l": 12}}
        self.assertFalse(scan.capper_form_ok(cap))
        self.assertTrue(scan.capper_form_ok({"nickname": "y", "form20": {"n": 20, "w": 12, "l": 8}}))
        self.assertTrue(scan.capper_form_ok({"nickname": "z"}))


class LadderScreen(unittest.TestCase):
    def _ladder_book(self):
        hs = []
        for d in range(1, 21):  # 20 spread events with 3 rungs each, same direction
            ev = "KXNBASPREAD-26NOV%02dAAABBB" % d
            hs.append(hold(ev, "KXNBASPREAD", [(ev + "-AAA3", 100, 5.0), (ev + "-AAA5", 100, 5.0), (ev + "-AAA7", 100, 5.0)]))
        return hs

    def test_ladder_book_flagged(self):
        p = fs.hedge_profile(self._ladder_book())
        self.assertTrue(p["flag"])
        self.assertEqual(p["ladder"], 20)

    def test_two_sided_moneyline_flagged(self):
        hs = []
        for d in range(1, 21):
            ev = "KXNBAGAME-26NOV%02dAAABBB" % d
            hs.append(hold(ev, "KXNBAGAME", [(ev + "-AAA", 100, 5.0), (ev + "-BBB", 100, -5.0)]))
        self.assertTrue(fs.hedge_profile(hs)["flag"])

    def test_yes_a_no_b_is_one_side(self):
        hs = []
        for d in range(1, 21):
            ev = "KXNBAGAME-26NOV%02dAAABBB" % d
            hs.append(hold(ev, "KXNBAGAME", [(ev + "-AAA", 100, 5.0), (ev + "-BBB", -100, 5.0)]))
        self.assertFalse(fs.hedge_profile(hs)["flag"])

    def test_normal_book_not_flagged_and_small_sample_not_flagged(self):
        hs = [hold("KXNBAGAME-26NOV%02dAAABBB" % d, "KXNBAGAME", [("KXNBAGAME-26NOV%02dAAABBB-AAA" % d, 100, 5.0)]) for d in range(1, 21)]
        self.assertFalse(fs.hedge_profile(hs)["flag"])
        self.assertFalse(fs.hedge_profile(self._ladder_book()[:6])["flag"])  # under the sample floor

    def test_flag_screens_pick_and_follow(self):
        cap = {"nickname": "regine", "hedge": {"flag": True}, "pnl": 1e5, "yearlyPnl": 1e5, "monthlyPnl": 1e4}
        self.assertFalse(scan.capper_shown_ok(cap, NOW, {"lastTs": NOW - 60}))
        self.assertEqual(scan.follow_fail_reason(dict(cap, positionsVisible=True, postsVisible=True)), "ladder / two-sided book")


class LightFollow(unittest.TestCase):
    def test_light_set_is_elite_plus_open_picks(self):
        elite = {"nickname": "elite", "pnl": 5000, "graded": {"w": 40, "l": 20, "profit": 6000}}
        quiet = {"nickname": "quiet", "pnl": 5000, "graded": {"w": 4, "l": 3, "profit": 10}}
        busy = {"nickname": "busy", "pnl": 5000, "graded": {"w": 4, "l": 3, "profit": 10}}
        flagged = {"nickname": "flagged", "pnl": 5000, "graded": {"w": 40, "l": 20, "profit": 6000}, "hedge": {"flag": True}}
        prev_caps = {k: v for k, v in [("elite", elite), ("quiet", quiet), ("busy", busy), ("flagged", flagged)]}
        prev = {"following": {"picks": [{"nickname": "busy"}]}, "games": []}
        got = scan.light_follow_names(["elite", "quiet", "busy", "flagged"], prev_caps, {"cappers": []}, prev)
        self.assertEqual(sorted(got), ["busy", "elite"])

    def test_unknown_book_is_checked(self):
        self.assertEqual(scan.light_follow_names(["new1"], {}, {"cappers": []}, {}), ["new1"])


class Wiring(unittest.TestCase):
    def setUp(self):
        self.yml = open(os.path.join(ROOT, ".github/workflows/scanner.yml")).read()
        self.fc = open(os.path.join(ROOT, ".github/workflows/follow-check.yml")).read()
        self.loop = open(os.path.join(HERE, "follow_loop.sh")).read()
        self.app = open(os.path.join(ROOT, "src/app.tsx")).read()

    def test_crons_and_chain(self):
        for c in ("0,30 * * * *", "10,40 * * * *", "20,50 * * * *", "5,35 * * * *"):
            self.assertIn('cron: "%s"' % c, self.yml)
        self.assertIn("chain:", self.yml)
        self.assertIn("Chain the next full scan", self.yml)
        self.assertIn("-f chain=true", self.yml)
        self.assertIn("another scanner run is in progress", self.yml)
        self.assertIn("< 25 * 60", self.yml)

    def test_cron_fires_do_not_wait(self):
        self.assertIn('if [ "$GITHUB_EVENT_NAME" = "schedule" ]; then TRIES=1; fi', self.yml)

    def test_chain_dispatch_input_is_declared_and_quiet_hours_respected(self):
        self.assertRegex(self.yml, r"-lt 6")
        self.assertIn("SCAN_START", self.yml)

    def test_follow_loop_push_fix_and_interval(self):
        self.assertIn("git checkout -q -- .", self.loop)
        self.assertLess(self.loop.index("git checkout -q -- ."), self.loop.index("git pull --rebase origin main && git push"))
        self.assertIn("FOLLOW_LIGHT", self.loop)
        self.assertIn('FOLLOW_INTERVAL: "600"', self.fc)
        self.assertIn('FOLLOW_LIGHT: "1"', self.fc)

    def test_discovery_widened(self):
        self.assertGreaterEqual(scan.NEW_PER_SCAN_DEFAULT, 150)
        self.assertGreaterEqual(scan.HOURLY_CANDIDATE_BATCH_DEFAULT, 400)
        self.assertGreaterEqual(scan.TAPE_PAGES_PER_SERIES, 2)
        self.assertGreater(len(scan.TAPE_SERIES), 18)
        self.assertEqual(scan.TARGET_FOLLOW, 300)
        self.assertIn("'250'", self.yml)
        self.assertGreaterEqual(scan.NEW_PER_SCAN_DEFAULT, 250)
        self.assertGreaterEqual(scan.TAPE_PAGES_PER_SERIES, 5)
        for ser in ("KXMVECROSSCATEGORY", "KXMVESPORTSMULTIGAMEEXTENDED", "KXNCAAMBGAME"):
            self.assertIn(ser, scan.TAPE_SERIES)

    def test_combo_board_is_discovery_only(self):
        # names from the Combos leaderboard must not look like profit-board members
        people = {}
        class H:
            def get(self, url, params=None):
                return {"rank_list": [{"nickname": "combo.guy", "rank": 1}]}
        scan.fetch_combo_board_names(H(), people, log=lambda *a: None)
        rec = people["combo.guy"]
        self.assertFalse(rec.get("profitRanks"))
        self.assertTrue(rec.get("comboBoard"))
        self.assertFalse(scan.on_profit_leaderboard({"nickname": "combo.guy", "profitRanks": rec.get("profitRanks"), "pnl": rec.get("pnl")}, people))

    def test_tape_usd_and_review_order(self):
        tk, mk = scan._trade_usd({"count_fp": "1000", "price_dollars": "0.40", "taker_side": "yes"})
        self.assertAlmostEqual(tk, 400.0); self.assertAlmostEqual(mk, 600.0)
        people = {"a": {"nickname": "a", "sources": ["t"], "tapeUsd": 50}, "b": {"nickname": "b", "sources": ["t"], "tapeUsd": 5000}, "c": {"nickname": "c", "sources": ["x"], "comboBoard": True}}
        q = {}
        added = scan.enqueue_new(q, people, set(), 3, NOW, log=lambda *a: None)
        self.assertEqual(added, ["c", "b", "a"])   # combos board, then biggest print, then smaller

    def test_frontend_hot_and_ladder(self):
        self.assertIn("formHot(c) === false", self.app)
        self.assertIn("isHedgeBook(", self.app)
        self.assertIn("isFormCold(c)", self.app)
        self.assertIn("qualityNum(c.closedPnl30)", self.app)
        # existing gates untouched
        self.assertIn("data-last20-src", self.app)
        self.assertIn("newest ▸", self.app)
        self.assertIn("of 20 settled", self.app)
        self.assertIn("ELITE_MIN_N = 50", self.app)
        self.assertIn("ELITE_MIN_WR = 0.55", self.app)
        self.assertIn("ELITE_MIN_PROFIT_PER_BET = 10", self.app)


    def test_bet_size_history_stays_under_github_cap(self):
        import bet_size as bs, tempfile, os, json
        self.assertLessEqual(bs.MAX_STORED, 80)
        self.assertLessEqual(bs.MAX_FILE_BYTES, 90 * 1024 * 1024)
        hist = {"n%d" % i: [{"id": "t%d-%d" % (i, j), "cost": 12.34, "avg": 0.4, "ts": 1000 + j} for j in range(400)] for i in range(30)}
        path = os.path.join(tempfile.mkdtemp(), "h.json")
        bs.save_store(hist, path=path, now=1)
        d = json.load(open(path))
        self.assertTrue(all(len(v) <= bs.MAX_STORED for v in d["cappers"].values()))
        self.assertLess(os.path.getsize(path), bs.MAX_FILE_BYTES)

if __name__ == "__main__":
    unittest.main()
