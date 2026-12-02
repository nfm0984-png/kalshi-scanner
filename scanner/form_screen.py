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


def form_from_closed_holdings(closed_holdings, open_tickers, now):
    """Return {form20, closedPnl30, sports} from settled sports positions, or None."""
    open_t = {t.lower() for t in (open_tickers or []) if t}
    rows = []
    for ev, se, tk, _signed, pnl in _positions(closed_holdings):
        if pnl is None or tk.lower() in open_t:
            continue
        if not lib.is_sports_ticker(tk) or lib.is_esports(tk):
            continue
        day = ticker_day(tk)
        rows.append((day if day is not None else -1, tk, pnl))
    if not rows:
        return None
    rows.sort(key=lambda r: r[0], reverse=True)
    last = [r for r in rows if r[0] >= 0][:FORM_N]
    out = {}
    if last:
        res = ["W" if r[2] > 0.5 else ("L" if r[2] < -0.5 else "P") for r in last]
        w, l = res.count("W"), res.count("L")
        out["form20"] = {
            "n": w + l, "w": w, "l": l,
            "pnl": round(sum(r[2] for r in last), 2),
            "dots": "".join(reversed([x for x in res if x != "P"])),
        }
    today_day = int(now // 86400)
    recent = [r for r in rows if r[0] >= 0 and today_day - r[0] <= 30]
    if recent:
        out["closedPnl30"] = round(sum(r[2] for r in recent), 2)
    sports = {}
    for day, tk, pnl in rows:
        fam = lib.sport_family(lib.league_of(tk) or "")
        if not fam or fam in ("Sports", "Esports"):
            continue
        s = sports.setdefault(fam, {"n": 0, "w": 0, "l": 0, "roi": None, "profit": 0.0})
        if pnl > 0.5:
            s["w"] += 1
        elif pnl < -0.5:
            s["l"] += 1
        else:
            continue
        s["n"] += 1
        s["profit"] = round(s["profit"] + pnl, 2)
    out["sports"] = {k: v for k, v in sports.items() if v["n"]}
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
