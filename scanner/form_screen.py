"""Form, month P&L, per-sport records and ladder / two-sided screen.

All of it is computed from a capper's public holdings (open + closed) that the
scanner already fetches, so it adds no API calls. Pure functions, no network.
Noel Dec 2 2026 (approved proposals 3 and 4).
"""
import re

import lib_cappers as lib

FORM_N = 20
HOT_MIN_N = 10        # same sample floor as the cold rule
HOT_MIN_WR = 0.55     # lead a pick only when the last-20 win rate is at least this
COLD_WR = 0.50        # below this over 10+ settled = cold (never counts)

HEDGE_MIN_EVENTS = 4      # qualifying events needed before a capper is flagged
HEDGE_MIN_SHARE = 0.20    # and they must be at least this share of the events seen
HEDGE_MIN_SAMPLE = 12     # events seen before judging at all

_MONEY_RE = re.compile(r"(GAME|MATCH|WINNER|FIGHT|MONEYLINE)$")
_THREE_WAY_RE = re.compile(r"(EPL|LALIGA|LIGUE|SERIEA|BUNDES|MLS|UCL|UEL|UECL|WC|FRIEND|LIGAMX|EREDIV|SOCCER|CLUB|UFLGAME)", re.I)
_MONTHS = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
_DATE_RE = re.compile(r"-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})", re.I)


def ticker_day(ticker):
    """Game day from the ticker date (e.g. KXNBAGAME-26NOV24DALDEN) as days since epoch, or None."""
    m = _DATE_RE.search(ticker or "")
    if not m:
        return None
    import datetime
    try:
        d = datetime.date(2000 + int(m.group(1)), _MONTHS[m.group(2).upper()], int(m.group(3)))
    except Exception:
        return None
    return (d - datetime.date(1970, 1, 1)).days


def _positions(holdings):
    """Yield (event, series, ticker, signed, pnl_usd_or_None) per market holding."""
    for h in holdings or []:
        ev = h.get("event_ticker") or ""
        se = h.get("series_ticker") or ""
        for mh in h.get("market_holdings") or []:
            tk = mh.get("market_ticker") or ""
            if not tk:
                continue
            try:
                signed = float(mh.get("signed_open_position") or 0)
            except Exception:
                signed = 0.0
            yield ev, se, tk, signed, lib.usd_units(mh.get("pnl"))


def _uuid_ms(market_id):
    """Kalshi market ids are UUIDv7: the first 48 bits are the market's creation time (ms)."""
    try:
        return int(str(market_id).replace("-", "")[:12], 16) / 1000.0
    except Exception:
        return None


def _day_ts(day):
    """Noon Pacific on a ticker's game day (20:00 UTC), so the date reads right in PT."""
    return day * 86400 + 20 * 3600


UNDATED_CANDIDATES = 30   # newest-created undated markets (combos) looked up for an exact settle time


def _bet(tk, signed, ts, pnl, title=None):
    b = {"t": tk, "y": "Y" if signed > 0 else ("N" if signed < 0 else ""), "ts": int(ts), "p": round(pnl, 2)}
    if title:
        b["ti"] = str(title)[:110]
    return b


def _result(p):
    return "W" if p > 0.5 else ("L" if p < -0.5 else "P")


def pack_form20(bets, keep_bets=True):
    """bets: oldest -> newest real bets. Returns the form20 dict (dots include P for push/void)."""
    last = bets[-FORM_N:]
    res = [_result(b["p"]) for b in last]
    w, l = res.count("W"), res.count("L")
    out = {
        "n": w + l, "w": w, "l": l, "settled": len(last),
        "pnl": round(sum(b["p"] for b in last), 2),
        "dots": "".join(res),
    }
    if keep_bets:
        out["bets"] = last
    return out


def merge_bets(old_bets, new_bets):
    """Union by (ticker, side), newest data wins, oldest -> newest, then the latest FORM_N."""
    m = {}
    for b in list(old_bets or []) + list(new_bets or []):
        if isinstance(b, dict) and b.get("t") and isinstance(b.get("p"), (int, float)) and b.get("ts"):
            m[(b["t"], b.get("y") or "")] = b
    return sorted(m.values(), key=lambda b: b["ts"])[-FORM_N:]


def form_from_closed_holdings(closed_holdings, open_tickers, now, lookup=None, old_bets=None, keep_bets=True):
    """Return {form20, closedPnl30, sports} from settled sports positions, or None.

    The closed-positions feed carries no settle time and its page order is NOT
    chronological, so the caller pages the whole history and we sort here.
    Dated tickers use their game day; undated ones (combos) use the market's
    exact settle time via lookup(ticker) -> (ts, title), falling back to its
    creation time (UUIDv7 market id). Nothing is invented.
    """
    open_t = {t.lower() for t in (open_tickers or []) if t}
    dated, undated = [], []
    for h in closed_holdings or []:
        for mh in h.get("market_holdings") or []:
            tk = mh.get("market_ticker") or ""
            pnl = lib.usd_units(mh.get("pnl"))
            if not tk or pnl is None or tk.lower() in open_t:
                continue
            if not lib.is_sports_ticker(tk) or lib.is_esports(tk):
                continue
            try:
                signed = float(mh.get("signed_open_position") or 0)
            except Exception:
                signed = 0.0
            day = ticker_day(tk)
            if day is not None:
                dated.append((_day_ts(day), tk, signed, pnl, None, day))
            else:
                undated.append((_uuid_ms(mh.get("market_id")) or 0, tk, signed, pnl))
    undated.sort(key=lambda r: r[0], reverse=True)
    rows = list(dated)
    for created, tk, signed, pnl in undated[:UNDATED_CANDIDATES]:
        ts, title = created, None
        if lookup is not None:
            try:
                got = lookup(tk)
            except Exception:
                got = None
            if got and got[0]:
                ts, title = got[0], got[1]
        if ts:
            rows.append((ts, tk, signed, pnl, title, None))
    if not rows:
        return None
    rows.sort(key=lambda r: r[0])
    bets = merge_bets(old_bets, [_bet(r[1], r[2], r[0], r[3], r[4]) for r in rows[-(FORM_N * 3):]])
    out = {"form20": pack_form20(bets, keep_bets)}
    # 30-day P&L: every settled position dated in the last 30 days (dated tickers only; exact).
    today_day = int(now // 86400)
    recent = [r for r in dated if r[5] is not None and today_day - r[5] <= 30]
    if recent:
        out["closedPnl30"] = round(sum(r[3] for r in recent), 2)
    sports = {}
    for r in rows + [(0, u[1], u[2], u[3], None, None) for u in undated[UNDATED_CANDIDATES:]]:
        fam = lib.sport_family(lib.league_of(r[1]) or "")
        if not fam or fam in ("Sports", "Esports"):
            continue
        sp = sports.setdefault(fam, {"n": 0, "w": 0, "l": 0, "roi": None, "profit": 0.0})
        if r[3] > 0.5:
            sp["w"] += 1
        elif r[3] < -0.5:
            sp["l"] += 1
        else:
            continue
        sp["n"] += 1
        sp["profit"] = round(sp["profit"] + r[3], 2)
    out["sports"] = {k: v for k, v in sports.items() if v["n"]}
    return out


def _post_ts(p):
    """Seconds from a post's created_ts. (lib.post_created_ts mis-scales microsecond stamps
    as nanoseconds; left untouched because other gates read it - reported separately.)"""
    raw = p.get("created_ts") or p.get("created_time") or 0
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return 0
    if n > 10**17:
        return n // 10**9
    if n > 10**14:
        return n // 10**6
    if n > 10**11:
        return n // 10**3
    return n


def form_from_posts(posts, old_bets=None, keep_bets=True):
    """Last-20 from settled idea posts (hidden books that publish picks). Post time = order."""
    best = {}
    for p in posts or []:
        tk = p.get("market_ticker") or ""
        side = (p.get("side") or "").lower()
        if not tk or not lib.post_is_settled(p):
            continue
        if lib.is_esports(tk) or not (lib.is_sports_ticker(tk) or tk.upper().startswith("KXMVE")):
            continue
        key = tk + "|" + side
        prev = best.get(key)
        if not prev or _post_ts(p) >= _post_ts(prev):
            best[key] = p
    bets = []
    for p in best.values():
        cost = lib.post_cost_dollars(p) or 0.0
        paid = p.get("paid_out_cents")
        try:
            paid_d = float(paid) / 100.0 if paid is not None else None
        except (TypeError, ValueError):
            paid_d = None
        pnl = p.get("dollar_roi")
        if pnl is None and paid_d is not None:
            pnl = paid_d - cost
        ts = _post_ts(p)
        if pnl is None or not ts:
            continue
        side = (p.get("side") or "").lower()
        bets.append(_bet(p.get("market_ticker") or "", 1 if side == "yes" else (-1 if side == "no" else 0), ts, float(pnl)))
    bets = merge_bets(old_bets, sorted(bets, key=lambda b: b["ts"]))
    if not bets:
        return None
    out = pack_form20(bets, keep_bets)
    out["src"] = "posts"
    return out


def hedge_profile(*holding_lists):
    """Ladder / two-sided profile from open + closed holdings.

    Two-sided: a 2-way moneyline event where the capper is long BOTH outcomes
    (same sign on two different markets). 3-way soccer needs 3 markets.
    Ladder: 2+ rungs on one spread / total / prop event, all the same direction.
    """
    events = {}
    for hl in holding_lists:
        for ev, se, tk, signed, _pnl in _positions(hl):
            if not ev or not lib.is_sports_ticker(tk):
                continue
            e = events.setdefault(ev, {"series": se, "m": {}})
            e["m"][tk] = signed
    seen = ladder = two = 0
    for ev, e in events.items():
        seen += 1
        se = e["series"] or ev.split("-")[0]
        signs = list(e["m"].values())
        pos = sum(1 for s in signs if s > 0)
        neg = sum(1 for s in signs if s < 0)
        same = max(pos, neg)
        if _MONEY_RE.search(se):
            need = 3 if _THREE_WAY_RE.search(se) else 2
            if same >= need:
                two += 1
        elif same >= 2:
            ladder += 1
    q = ladder + two
    flag = bool(seen >= HEDGE_MIN_SAMPLE and q >= HEDGE_MIN_EVENTS and q / float(seen) >= HEDGE_MIN_SHARE)
    return {"events": seen, "ladder": ladder, "twoSided": two, "flag": flag}


def is_hot(form20):
    """None = no form data (keep). Otherwise True/False."""
    if not form20 or (form20.get("n") or 0) < HOT_MIN_N:
        return None
    return float(form20.get("w") or 0) / form20["n"] >= HOT_MIN_WR


def is_form_cold(form20):
    if not form20 or (form20.get("n") or 0) < HOT_MIN_N:
        return False
    return float(form20.get("w") or 0) / form20["n"] < COLD_WR
