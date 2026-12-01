"""Split visibility (elite capper model, Noel Dec 1 2026).

Splits are resolved by capper QUALITY, not headcount or dollars. Each side's
quality is its best elite capper (50+ graded, 55%+ wins, positive all-time
P&L); cold cappers (<50% over 10+ graded) never count. A side is shown only
when it has an elite capper and beats the other side's best by SPLIT_Q_MARGIN.
Otherwise both sides are hidden as a coin flip. Mirrors src/app.tsx splitInfo.
"""
import math

ELITE_MIN_N = 50
ELITE_MIN_WR = 0.55
COLD_MIN_N = 10
SPLIT_Q_MARGIN = 3.0
MIN_PROFIT_PER_BET = 10.0  # Noel Dec 1 8:17 AM: graded profit per graded bet; blocks arbitrage books


def _wilson(w, n, z=1.96):
    if n <= 0:
        return 0.0
    p = float(w) / n
    return (p + z * z / (2 * n) - z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / (1 + z * z / n)


def is_cold(w, l):
    n = (w or 0) + (l or 0)
    return n >= COLD_MIN_N and float(w) / n < 0.5


def is_elite(w, l, pnl, profit=None):
    """profit = graded-sample profit; None means unknown (fails the floor)."""
    n = (w or 0) + (l or 0)
    return (n >= ELITE_MIN_N and float(w) / n >= ELITE_MIN_WR and pnl is not None and pnl > 0
            and profit is not None and float(profit) / n >= MIN_PROFIT_PER_BET)


def quality(w, l, pnl, form_w=0, form_l=0, profit=None):
    """0 for non-elite; otherwise Wilson lower bound (pts) plus a small recent-form term."""
    if not is_elite(w, l, pnl, profit):
        return 0.0
    q = _wilson(w, w + l) * 100
    if (form_w or 0) + (form_l or 0) >= 10:
        q += (float(form_w) / (form_w + form_l) - 0.5) * 10
    return round(q, 2)


def side_quality(cappers):
    """cappers: iterable of dicts with w, l, pnl, formW, formL. Best elite quality on the side."""
    best = 0.0
    for c in cappers or []:
        if is_cold(c.get("w") or 0, c.get("l") or 0):
            continue
        best = max(best, quality(c.get("w") or 0, c.get("l") or 0, c.get("pnl"), c.get("formW") or 0, c.get("formL") or 0, c.get("profit")))
    return best


def stance(own_q, opp_q):
    """'majority' (show this side) | 'hide' (coin flip or weaker side)."""
    own_q, opp_q = float(own_q or 0), float(opp_q or 0)
    if own_q > 0 and own_q >= opp_q + SPLIT_Q_MARGIN:
        return 'majority'
    return 'hide'


def is_coin_flip(a_q, b_q):
    return stance(a_q, b_q) == 'hide' and stance(b_q, a_q) == 'hide'


def badge(own_n, opp_n):
    return '%d–%d' % (int(own_n or 0), int(opp_n or 0))
