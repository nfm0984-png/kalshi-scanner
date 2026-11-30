import os, sys, unittest
HERE=os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import cashout_help as co

def leg(ticker, yn, entry, bid=None, ask=None, result=None, peak=None):
    p = {"ticker": ticker, "yesNo": yn, "entry": entry, "yesBid": bid if yn == "Yes" else None,
         "noBid": bid if yn == "No" else None, "yesAsk": ask if yn == "Yes" else None,
         "noAsk": ask if yn == "No" else None, "result": result}
    return p

class T(unittest.TestCase):
    def test_single_always_hold(self):
        p = {"ticker": "KXEPLGAME-A", "yesNo": "Yes", "entry": 0.50, "yesBid": 0.40, "isCombo": False}
        s = co.signal(p, peaks={})
        self.assertEqual(s["signal"], "Hold")
        self.assertEqual(s["bid"], 0.40)
        self.assertEqual(s["entry"], 0.50)
        self.assertAlmostEqual(s["slipC"], -10.0)

    def test_sell_when_lock_rule_hits(self):
        a = leg("KXEPLGAME-A", "Yes", 0.50, bid=1.0, result="win")
        b = leg("KXEPLGAME-B", "Yes", 0.50, bid=0.50)
        p = {"isCombo": True, "legs": [a, b], "entry": 0.25}
        peaks = {"KXEPLGAME-B|Yes": {"peak": 0.70, "last": 0.50, "ts": 1}}
        # multiple = (1.0 * 0.50) / (0.50 * 0.50) = 2.0 >= 1.5; drop 20c to 50c
        s = co.signal(p, peaks=peaks)
        self.assertEqual(s["signal"], "Sell now")
        self.assertGreaterEqual(s["multiple"], 1.5)

    def test_hold_if_no_leg_won_or_drop_small(self):
        a = leg("KXEPLGAME-A", "Yes", 0.50, bid=0.70)
        b = leg("KXEPLGAME-B", "Yes", 0.50, bid=0.70)
        p = {"isCombo": True, "legs": [a, b]}
        s = co.signal(p, peaks={})
        self.assertEqual(s["signal"], "Hold")
        a = leg("KXEPLGAME-A", "Yes", 0.50, bid=1.0, result="win")
        b = leg("KXEPLGAME-B", "Yes", 0.50, bid=0.72)
        p = {"isCombo": True, "legs": [a, b]}
        peaks = {"KXEPLGAME-B|Yes": {"peak": 0.75, "last": 0.72, "ts": 1}}  # only 3c drop, still 72c
        s = co.signal(p, peaks=peaks)
        self.assertEqual(s["signal"], "Hold")

if __name__ == "__main__":
    unittest.main()
