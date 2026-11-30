#!/usr/bin/env python3
"""Display-only early cash-out helper for the Kalshi scanner.

The signal matches the paper-race lock-profit rule and never places or changes
a bet. Singles always Hold (the rule is for two-leg combos). Do not read any
user Kalshi account — public market bids and the scanner's already-published
picks only.
"""
from __future__ import annotations

import json, os, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PEAK_PATH = os.path.join(ROOT, "data", "cashout_peaks.json")

# Same constants as scanner-paper-race/race.py (Race 2 lock-profit rule).
LOCK_VALUE = 1.50   # one leg won, combo worth >= 1.5x cost
LOCK_DROP = 0.08    # live leg has fallen >= 8c from its high
LOCK_MAXPX = 0.60   # ...to <= 60c


def fnum(x, default=None):
    try:
        if x is None or x == "":
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


def yes_no_of(p):
    yn = (p.get("yesNo") or (p.get("view") or {}).get("yesNo") or "").strip().lower()
    return yn


def side_bid(p):
    """Best bid on the backed side, in dollars (0-1), or None."""
    yn = yes_no_of(p)
    if yn == "yes":
        return fnum(p.get("yesBid") if p.get("yesBid") is not None else (p.get("view") or {}).get("yesBid"))
    if yn == "no":
        return fnum(p.get("noBid") if p.get("noBid") is not None else (p.get("view") or {}).get("noBid"))
    return fnum(p.get("bid"))


def side_ask(p):
    yn = yes_no_of(p)
    if yn == "yes":
        return fnum(p.get("yesAsk") if p.get("yesAsk") is not None else (p.get("view") or {}).get("yesAsk"))
    if yn == "no":
        return fnum(p.get("noAsk") if p.get("noAsk") is not None else (p.get("view") or {}).get("noAsk"))
    return fnum(p.get("price") or (p.get("view") or {}).get("price"))


def side_mark(p):
    """(price, source). Prefer the live bid (what a sell would hit); fall back to ask/last."""
    b = side_bid(p)
    if b is not None:
        return b, "bid"
    a = side_ask(p)
    if a is not None:
        return a, "ask"
    last = fnum(p.get("price") or (p.get("view") or {}).get("price"))
    if last is not None:
        return last, "last"
    return None, None


def entry_of(p):
    e = fnum(p.get("entry"))
    if e is not None:
        return e
    avgs = []
    for b in p.get("backers") or []:
        a = fnum(b.get("avg") or b.get("entry"))
        if a:
            avgs.append(a)
    return (sum(avgs) / len(avgs)) if avgs else None


def peak_key(p):
    tk = (p.get("ticker") or (p.get("view") or {}).get("ticker") or "").upper()
    yn = yes_no_of(p) or "yes"
    if not tk:
        return ""
    return "%s|%s" % (tk, yn.title())


def load_peaks(path=PEAK_PATH):
    if not os.path.exists(path):
        return {}
    try:
        return json.load(open(path))
    except Exception:
        return {}


def save_peaks(peaks, path=PEAK_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(peaks, f, indent=2)
        f.write("\n")
    return peaks


def update_peaks(picks, now=None, peaks=None, path=PEAK_PATH):
    """Track the live high on each backed side so the 8¢ drop can be judged."""
    now = int(now or time.time())
    peaks = dict(peaks if peaks is not None else load_peaks(path))
    for p in picks or []:
        for leg in (p.get("legs") or [p]):
            k = peak_key(leg if leg.get("ticker") else p)
            if not k:
                continue
            px, _src = side_mark(leg if leg.get("yesNo") or leg.get("yesAsk") is not None or leg.get("yesBid") is not None else p)
            if px is None:
                continue
            prev = peaks.get(k) or {}
            high = max(fnum(prev.get("peak"), px) or px, px)
            peaks[k] = {"peak": round(high, 4), "last": round(px, 4), "ts": now}
    # Drop stale keys older than 14 days
    cutoff = now - 14 * 86400
    peaks = {k: v for k, v in peaks.items() if int((v or {}).get("ts") or 0) >= cutoff}
    try:
        save_peaks(peaks, path)
    except Exception:
        pass  # CI workspaces are fresh; peaks also live on data["cashoutPeaks"]
    return peaks


def _leg_result(leg):
    res = (leg.get("result") or leg.get("status") or "").lower()
    if res in ("w", "win", "yes") and yes_no_of(leg) == "yes":
        return "won"
    if res in ("w", "win", "no") and yes_no_of(leg) == "no":
        return "won"
    if res in ("l", "loss"):
        return "lost"
    mark, _ = side_mark(leg)
    if mark is not None and mark >= 0.99:
        return "won"
    if mark is not None and mark <= 0.01:
        return "lost"
    return "live"


def _combo_multiple(legs):
    """Live mark product / entry product, or None if a leg is missing a number."""
    live = 1.0
    entry = 1.0
    src = "bid"
    for leg in legs:
        px, s = side_mark(leg)
        ent = entry_of(leg)
        if px is None or not ent:
            return None, None
        if s != "bid":
            src = s
        st = _leg_result(leg)
        live *= (1.0 if st == "won" else (0.0 if st == "lost" else px))
        entry *= ent
    if not entry:
        return None, None
    return live / entry, src


def signal(pick, peaks=None):
    """Return a display dict: Hold or Sell now, with bid vs entry.

    Sell now only when the lock-profit combo rule is fully met. Otherwise Hold.
    """
    peaks = peaks if peaks is not None else load_peaks()
    legs = list(pick.get("legs") or [])
    is_combo = bool(pick.get("isCombo") or pick.get("legs") or (pick.get("bt") or "").lower() == "parlay")
    if is_combo and len(legs) < 2:
        # Some combo rows store the book on the parent and legs without prices.
        if pick.get("ticker") and not legs:
            is_combo = True
    entry = entry_of(pick)
    mark, src = side_mark(pick)
    out = {
        "signal": "Hold",
        "reason": "Ride it — the lock-profit rule is for two-leg combos after one leg has won.",
        "entry": round(entry, 4) if entry is not None else None,
        "bid": round(mark, 4) if mark is not None else None,
        "bidSrc": src,
        "slipC": round((mark - entry) * 100, 1) if (mark is not None and entry is not None) else None,
        "multiple": None,
        "combo": bool(is_combo and len(legs) >= 2),
    }
    if not (is_combo and len(legs) >= 2):
        if mark is not None and entry is not None:
            out["reason"] = "Hold. Live %s is %s¢ vs entry %s¢ (%s%s¢)." % (
                src or "price", _cents(mark), _cents(entry),
                "+" if (out["slipC"] or 0) >= 0 else "", out["slipC"])
        elif mark is None:
            out["reason"] = "Hold. No live bid or ask on this contract yet."
        return out

    states = [_leg_result(lg) for lg in legs]
    won = sum(1 for s in states if s == "won")
    lost = sum(1 for s in states if s == "lost")
    live_i = [i for i, s in enumerate(states) if s == "live"]
    multiple, msrc = _combo_multiple(legs)
    out["multiple"] = round(multiple, 3) if multiple is not None else None
    out["bidSrc"] = msrc or src
    if lost:
        out["reason"] = "Hold (or already lost). A combo is dead once a leg loses — this helper does not sell for you."
        return out
    if won == 0:
        out["reason"] = "Hold. No leg has won yet, so the lock-profit rule does not apply."
        return out
    if won >= 2 and not live_i:
        out["reason"] = "The combo has already won. Nothing to sell."
        out["signal"] = "Hold"
        return out
    if len(live_i) != 1 or won != 1:
        out["reason"] = "Hold. The lock-profit rule needs exactly one won leg and one still live."
        return out
    if multiple is None:
        out["reason"] = "Hold. Missing a live bid or entry on one of the legs."
        return out
    if multiple < LOCK_VALUE:
        out["reason"] = "Hold. Combo is worth %.2fx cost; the lock rule needs %.2fx or more." % (multiple, LOCK_VALUE)
        return out
    rest = legs[live_i[0]]
    px, psrc = side_mark(rest)
    if px is None:
        out["reason"] = "Hold. No live price on the last leg."
        return out
    key = peak_key(rest)
    peak = fnum((peaks.get(key) or {}).get("peak"))
    if peak is None:
        # Without a recorded high, use the higher of entry and current — we cannot
        # claim an 8¢ drop from a high we have not seen.
        peak = max(entry_of(rest) or px, px)
        out["needPeak"] = True
    drop = peak - px
    out["lastBid"] = round(px, 4)
    out["lastPeak"] = round(peak, 4)
    out["lastDropC"] = round(drop * 100, 1)
    if drop >= LOCK_DROP and px <= LOCK_MAXPX:
        out["signal"] = "Sell now"
        out["reason"] = (
            "Lock profit: one leg has won, the combo is worth %.2fx cost, and the last leg "
            "has dropped %.0f¢ from its high (%.0f¢) to %.0f¢ (at or under 60¢). "
            "Guidance only — this site never places or changes a real bet."
        ) % (multiple, drop * 100, peak * 100, px * 100)
        return out
    why = []
    if drop < LOCK_DROP:
        why.append("the last leg has only dropped %.0f¢ from its high (needs 8¢)" % (drop * 100))
    if px > LOCK_MAXPX:
        why.append("the last leg is still at %.0f¢ (needs to be at or under 60¢)" % (px * 100))
    out["reason"] = "Hold. Combo is worth %.2fx, but %s." % (multiple, " and ".join(why) or "the drop rule is not met")
    return out


def _cents(px):
    return str(int(round(float(px) * 100)))


def attach(pick, peaks=None):
    """Copy a compact helper onto the pick for the page (display only)."""
    info = signal(pick, peaks=peaks)
    pick["cashout"] = info
    return info
