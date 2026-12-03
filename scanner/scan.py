#!/usr/bin/env python3
"""Kalshi Scanner: Sports leaderboard cappers with public books, grouped into game cards.

Source: Kalshi's public social + trade APIs (api.elections.kalshi.com).
Kalshi has no 30-day leaderboard period; the closest is 'monthly'.
Capper DB: data/cappers_active.json, data/cappers_queue.json, data/cappers_rejected.json.
Scan order: refresh active, review the queue (active vs rejected), then enqueue 10 new names.
Reject = hidden book, market-maker, or no sports activity at all — never rechecked.
A visible sports trader with no open picks today stays in the active db.
W-L is reconstructed from the public sports trade tape — never fabricated.
"""
from __future__ import annotations

import json, os, re, sys, time, datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import lib_cappers as lib
import form_screen as fsc
import split_policy
from write_last20 import last20_map

PT = lib.PT
MIN_BET_SINGLE = 1000  # show a capper's single when their stake on that side is $1,000+
MIN_BET_COMBO = 1000  # combos also $1,000+
MIN_BET = MIN_BET_SINGLE  # default collect floor; stake_ok raises combos to MIN_BET_COMBO
MAX_ENTRY = 0.90
WINDOW_SECS = 24 * 3600
DECIDED_PX = 0.97
KFINAL = ("finalized", "determined", "settled")  # result is in
KSOFT_CLOSED = ("closed", "deactivated", "inactive")  # not enough alone if the game is still live or not started
FINISH_GRACE_SECS = 30 * 60  # short OT window past typical duration, if the market is still mid-price
LIVE_HOURS = {
    "NFL": 4, "CFB": 4, "NCAAF": 4, "MLB": 3.5, "ATP": 3.5, "WTA": 3.5, "TENNIS": 3.5,
    "UFC": 6, "MMA": 6, "BOXING": 6, "CBB": 2.75, "NCAAB": 2.75, "NCAAMB": 2.75,
    "NBA": 3, "NHL": 3, "CS2": 3.5, "DOTA2": 3.5, "LOL": 3.5, "VAL": 3.5, "ESPORTS": 3.5,
}


def live_secs(league):
    return int(3600 * LIVE_HOURS.get((league or "").upper(), 3))


def pt(ts):
    return lib.pt(ts) if ts else ""


def bet_type(ticker, label=""):
    if lib.is_combo_ticker(ticker):
        return "Combo"
    ser = ((ticker or "").split("-")[0] or "").upper()
    if re.search(r"SPREAD", ser):
        return "Spread"
    if re.search(r"TOTAL", ser):
        return "Totals"
    if re.search(r"BTTS", ser):
        return "Both teams to score"
    if re.search(r"(GAME|FIGHT|MATCH|WINNER)$", ser):
        return "Moneyline"
    if re.search(r"(PTS|PASS|RSH|RUSH|REC|YDS|REB|AST|TD|3PT|SOG|SAVE|STRIKE|HIT|GOAL)", ser):
        return "Player props"
    lab = label or ""
    if re.search(r"spread|\+\d|-\d+\.5", lab, re.I):
        return "Spread"
    if re.search(r"^(over|under)\b", lab, re.I):
        return "Totals"
    return "Other"


def board_set(boards, period, n):
    out = set()
    for nick, rec in boards.items():
        r = (rec.get("ranks") or {}).get(period)
        if r and r <= n:
            out.add(nick)
    return out


def capper_tier(nick, at50, mo50, at100, mo100):
    if nick in at50 and nick in mo50:
        return "Core"
    if nick in at50 or nick in mo50:
        return "Top 50"
    if nick in at100 or nick in mo100:
        return "Board"
    return "Weekly"


def _mid_price(info):
    ya, na, px = info.get("yes_ask"), info.get("no_ask"), info.get("price")
    def mid(v):
        return v is not None and (1 - DECIDED_PX) < float(v) < DECIDED_PX
    if mid(ya) or mid(na) or mid(px):
        return True
    if ya is not None and na is not None:
        return float(ya) < DECIDED_PX and float(na) < DECIDED_PX
    return False

def game_finished(info, now, league):
    """True when the Kalshi market is done or the event has clearly ended.

    Live in-progress games stay up: a still-active mid-price market gets a short
    grace window past typical duration (overtime). After that, or once Kalshi
    settles/closes the market or the result is in, the pick is dropped.
    """
    status = (info.get("status") or info.get("state") or "").lower()
    result = (info.get("result") or "")
    if isinstance(result, str):
        result = result.lower()
    if result in ("yes", "no"):
        return True, "kalshi " + str(result)
    if status in KFINAL:
        return True, "kalshi " + status
    start = info.get("start_ts") or 0
    close = info.get("close_ts") or 0
    # "inactive" / "closed" / "deactivated" are not treated as settled on their
    # own — Kalshi often uses them before tip or while a live market is halted.
    # Those picks stay up until the result is in, the price is decided after
    # start, or the typical game length (plus a short OT grace) has passed.
    if close and now >= close:
        return True, "past close"
    ya, na, px = info.get("yes_ask"), info.get("no_ask"), info.get("price")
    started = bool(start and now >= start)
    if started:
        kind = bet_type(info.get("ticker") or "", info.get("title") or "")
        if (league or "").upper() not in ("UFC", "MMA", "BOXING"):
            if kind == "Moneyline" and ((ya is not None and ya >= DECIDED_PX) or (na is not None and na >= DECIDED_PX)):
                return True, "decided at %s/%s" % (ya, na)
            if px is not None and (px >= DECIDED_PX or px <= 1 - DECIDED_PX):
                return True, "decided at %s" % px
    if start and now >= start + live_secs(league):
        active = status in ("", "active", "open", "initialized", "unopened")
        if active and _mid_price(info) and now < start + live_secs(league) + FINISH_GRACE_SECS:
            return False, ""
        return True, "past max duration"
    return False, ""


def rec_line(nick, graded, pnl, age, extra="", best_at=None):
    parts = [nick]
    if graded and graded.get("n"):
        parts.append("%d-%d" % (graded.get("w") or 0, graded.get("l") or 0))
        if graded.get("roi") is not None:
            parts.append("%s%.0f%%" % ("+" if graded["roi"] >= 0 else "", graded["roi"]))
    if best_at:
        parts.append("Best at " + str(best_at))
    if pnl is not None:
        parts.append(signed_k(pnl) + " all")
    if extra:
        parts.append(extra)
    return " · ".join(parts)


def signed_k(n):
    sign = "+" if n >= 0 else "-"
    a = abs(n)
    if a >= 1_000_000:
        return sign + "$" + ("%.2f" % (a / 1_000_000)).rstrip("0").rstrip(".") + "M"
    if a >= 10_000:
        return sign + "$" + "%.1fk" % (a / 1000)
    if a >= 1000:
        return sign + "$" + "%.2fk" % (a / 1000) if a % 1000 else sign + "$" + "%dk" % (a // 1000)
    return sign + "$" + ("%d" % round(a) if abs(n - round(n)) < 0.5 else "%.0f" % a)


DATA_DIR = os.path.join(ROOT, "data")
ACTIVE_PATH = os.path.join(DATA_DIR, "cappers_active.json")
QUEUE_PATH = os.path.join(DATA_DIR, "cappers_queue.json")
REJECTED_PATH = os.path.join(DATA_DIR, "cappers_rejected.json")
PINNED_PATH = os.path.join(DATA_DIR, "cappers_pinned.json")
TRIAL_PATH = os.path.join(DATA_DIR, "trial_picks.json")
HISTORY_PATH = os.path.join(DATA_DIR, "scan_history.json")
CARRY_SEED_PATH = os.path.join(DATA_DIR, "carry_seed.json")
DATA_JSON_PATH = os.path.join(ROOT, "data.json")
HISTORY_KEEP = 48
# Drop-in from another worker: if this appears, names are merged into the pinned list.
PINNED_DROPINS = [
    "/workspace/kalshi-top10-cappers.json",
    os.path.join(ROOT, "kalshi-top10-cappers.json"),
    os.path.join(DATA_DIR, "kalshi-top10-cappers.json"),
]
PINNED_TAG = "Best Cappers"
PINNED_TAGS = {PINNED_TAG, "My 40", "Top 10", "Following"}  # accept older badge labels

def is_pin_tag(v):
    return (v or "") in PINNED_TAGS

TARGET_FOLLOW = 300  # persistent top 300 of *good* cappers; manuals stay pinned (was 200; widened Nov 30 2026)
# Best Cappers is a persistent top-200 database of official-leaderboard cappers whose public
# positions or posts are viewable, official all-time profit is positive, and the
# closed record is a real winning sample (n>=10, W>L; if n>=100 the win rate
# must be at least 52.5%, otherwise Wilson lower bound >= 0.40) with recent
# form not collapsing. Losing or coin-flip books rotate off.
# Noel's manual pins (falcon999, BWmarkets) stay even if they fail those gates,
# but their records are labeled honestly.
MIN_FOLLOW_SAMPLE = 10
MIN_FOLLOW_WILSON = 0.40  # small-sample (n<100) 95% Wilson lower bound
MIN_FOLLOW_LARGE_N = 100
MIN_FOLLOW_LARGE_WR = 0.525  # n>=100 must clear 52.5% (drops coin-flip whales)
MIN_FOLLOW_FORM_N = 5
# Proven-earner lane (Nov 30 2026): official profit-leaderboard names with a big official
# profit but a thin reconstructed record (n<10) may join Best Cappers when the small record
# is still winning (W>L, at most 1 loss). Veterans (n>=10) still rank above them via
# rotation_score. Bet-level gates ($1k min, MM, jackpot, stale, payout floor) are unchanged.
MIN_THIN_EARNER_PNL = 5000.0
MAX_THIN_EARNER_LOSSES = 1
MIN_FOLLOW_PNL = 0.01  # any official profit > 0
FOLLOW_WORKERS = 12  # parallel inspect in follow-check so ~200 names finish in about 5–8 min
SCAN_WORKERS = 6  # parallel inspect on the full scan so 200 pins + 200 rotates fit the job timeout
MIN_FOLLOW_PNL_EARNER = 100000.0  # unused for follows; no-trade earners are Watching
FOLLOW_HORIZON_DAYS = 30  # Best Cappers keeps near-term sports only, not months-out futures
FOLLOW_HORIZON_SECS = FOLLOW_HORIZON_DAYS * 86400
NEW_PER_SCAN_DEFAULT = 250  # each full scan: new official-board + tape names get first claim on the candidate batch
HOURLY_CANDIDATE_BATCH_DEFAULT = 400  # new/unreviewed + rotating actives (Best Cappers are always refreshed on top of this)


def _env_int(name, default, lo=0, hi=200):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return max(lo, min(hi, int(float(str(raw).strip()))))
    except Exception:
        return default


FOLLOW_LIGHT = os.environ.get("FOLLOW_LIGHT", "").strip().lower() in ("1", "true", "yes")
NEW_PER_SCAN = _env_int("NEW_PER_SCAN", _env_int("NEW_NAMES", NEW_PER_SCAN_DEFAULT, hi=400), hi=400)
HOURLY_CANDIDATE_BATCH = _env_int("HOURLY_CANDIDATE_BATCH", HOURLY_CANDIDATE_BATCH_DEFAULT, lo=20, hi=500)
REVIEW_NEW = os.environ.get("REVIEW_NEW", "").strip().lower() in ("1", "true", "yes")
SCAN_MODE = os.environ.get("KALSHI_SCAN_MODE", "scan").strip().lower()  # "scan" | "follow"

# Already reviewed in the first live scan (visible sports traders stay active
# even with no open pick today). Market-makers go to rejected and are never rechecked.
BOOTSTRAP_ACTIVE = [
    "WorkerTrader", "BWmarkets", "reluctant.fox5394", "iluminado", "past.grass",
    "autofade", "breezy.panther", "norrisfan", "devex", "bama0037", "regine",
]
BOOTSTRAP_REJECTED = [
    ("clis41", "market-maker", "MM-like tape and 658 open markets"),
    ("BitcoinTradingChallenge", "market-maker", "MM-like tape and 33 open markets"),
]

BOARD_CATS = ["Sports", "Politics", "Economics", "Crypto", "Mentions"]
# Extra sport-specific board names; empty API results are ignored.
SPORT_BOARD_CATS = [
    "NFL", "NBA", "MLB", "NHL", "NCAAF", "NCAAB", "CFB", "CBB", "WNBA",
    "Soccer", "Football", "Basketball", "Tennis", "MMA", "UFC", "Golf",
    "MLS", "EPL", "NCAAMB", "College Football", "College Basketball",
]
BOARD_PERIODS = ["all_time", "monthly", "weekly", "yearly"]
BOARD_METRICS = ["projected_pnl", "volume"]
ALL_BOARD_CATS = BOARD_CATS + [c for c in SPORT_BOARD_CATS if c not in BOARD_CATS]


def today_pt(now=None):
    return dt.datetime.fromtimestamp(int(now or time.time()), PT).strftime("%Y-%m-%d")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        return json.load(open(path))
    except Exception:
        return default


def save_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    json.dump(payload, open(tmp, "w"), indent=2)
    os.replace(tmp, path)


def nick_key(n):
    return (n or "").strip()


def load_dbs():
    active = load_json(ACTIVE_PATH, {"updatedAt": "", "cappers": []})
    queue = load_json(QUEUE_PATH, {"updatedAt": "", "cappers": []})
    rejected = load_json(REJECTED_PATH, {"updatedAt": "", "cappers": []})
    if not active.get("cappers") and not rejected.get("cappers") and not queue.get("cappers"):
        now_s = today_pt()
        active["cappers"] = [{"nickname": n, "addedAt": now_s, "source": "bootstrap"} for n in BOOTSTRAP_ACTIVE]
        rejected["cappers"] = [
            {"nickname": n, "reason": reason, "date": now_s, "ts": int(time.time()), "detail": detail}
            for n, reason, detail in BOOTSTRAP_REJECTED
        ]
    return active, queue, rejected


def save_dbs(active, queue, rejected, now):
    ts = pt(now)
    active["updatedAt"] = ts
    queue["updatedAt"] = ts
    rejected["updatedAt"] = ts
    save_json(ACTIVE_PATH, active)
    save_json(QUEUE_PATH, queue)
    save_json(REJECTED_PATH, rejected)


def known_nicks(active, queue, rejected):
    s = set()
    for row in active.get("cappers") or []:
        if row.get("nickname"):
            s.add(nick_key(row["nickname"]))
    for row in queue.get("cappers") or []:
        if row.get("nickname"):
            s.add(nick_key(row["nickname"]))
    for row in rejected.get("cappers") or []:
        if row.get("nickname"):
            s.add(nick_key(row["nickname"]))
    return s


def rejected_set(rejected):
    return {nick_key(r["nickname"]) for r in (rejected.get("cappers") or []) if r.get("nickname")}


def reject(rejected, nick, reason, detail="", now=None):
    now = int(now or time.time())
    if is_pinned(nick):
        return
    if nick_key(nick) in rejected_set(rejected):
        return
    rejected.setdefault("cappers", []).append({
        "nickname": nick,
        "reason": reason,
        "date": today_pt(now),
        "ts": now,
        "detail": detail or "",
    })


def parse_capper_names(raw):
    """Accept a list of nicks, {cappers|nicknames|names|top10: [...]}, or newline text."""
    names = []
    if raw is None:
        return names
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = [n.strip() for n in raw.splitlines() if n.strip() and not n.strip().startswith("#")]
    if isinstance(raw, dict):
        raw = raw.get("cappers") or raw.get("nicknames") or raw.get("names") or raw.get("top10") or raw.get("traders") or []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                names.append(item.strip())
            elif isinstance(item, dict):
                n = item.get("nickname") or item.get("name") or item.get("nick") or item.get("username")
                if n and str(n).strip():
                    names.append(str(n).strip())
    out, seen = [], set()
    for n in names:
        k = nick_key(n).lower()
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(nick_key(n))
    return out


def load_pinned_file():
    return load_json(PINNED_PATH, {"tag": PINNED_TAG, "updatedAt": "", "cappers": []})


def save_pinned_file(payload, now=None):
    payload["tag"] = payload.get("tag") or PINNED_TAG
    payload["target"] = TARGET_FOLLOW
    payload["note"] = (
        "Best Cappers is a rotating top %d of good official Kalshi projected-PnL "
        "leaderboard cappers whose public trades can be tracked, official "
        "all-time profit is positive, and they have no losing reconstructed "
        "record. Each full scan reranks by performance (veteran Wilson record, "
        "recent form, then official PnL) and keeps the top of the list. Manual "
        "pins stay. If a board fetch fails, the last list is kept. Leaderboard "
        "earners with no public trades go to Watching. doNotPin still blocks "
        "current losers; names who later pass the good-only gate can re-enter."
        % TARGET_FOLLOW
    )
    if now:
        payload["updatedAt"] = pt(now)
    save_json(PINNED_PATH, payload)


def do_not_pin_entries(pinned=None):
    """Normalize doNotPin to {nickname, reason, at} dicts. Older files stored bare names."""
    pinned = pinned if pinned is not None else load_pinned_file()
    out = []
    seen = set()
    for n in (pinned.get("doNotPin") or []):
        if isinstance(n, dict):
            nick = nick_key(n.get("nickname") or n.get("name"))
            reason = (n.get("reason") or "excluded").strip() or "excluded"
            at = n.get("at") or n.get("updatedAt") or ""
        else:
            nick = nick_key(n)
            reason, at = "reviewed", ""
        k = nick.lower()
        if not nick or k in seen:
            continue
        seen.add(k)
        out.append({"nickname": nick, "reason": reason, "at": at})
    return out


def do_not_pin_set(pinned=None):
    return {e["nickname"].lower() for e in do_not_pin_entries(pinned)}


def add_do_not_pin(pinned, nick, reason, now=None):
    """Exclude a nickname from auto-follow / drop-in seeding, with a reason."""
    entries = do_not_pin_entries(pinned)
    k = nick_key(nick).lower()
    at = pt(now) if now else today_pt()
    for e in entries:
        if e["nickname"].lower() == k:
            e["reason"] = reason
            e["at"] = e.get("at") or at
            pinned["doNotPin"] = entries
            return entries
    entries.append({"nickname": nick_key(nick), "reason": reason, "at": at})
    pinned["doNotPin"] = entries
    return entries


def merge_dropin_pins(pinned, log=print):
    """If a worker dropped kalshi-top10-cappers.json, merge those nicks into the pinned list.
    Names on doNotPin (reviewed, no winning record) are never re-seeded."""
    added = []
    have = {nick_key(r.get("nickname") if isinstance(r, dict) else r).lower() for r in (pinned.get("cappers") or [])}
    skip = do_not_pin_set(pinned)
    # Drop any excluded names already sitting on the pinned list
    pinned["cappers"] = [
        r for r in (pinned.get("cappers") or [])
        if nick_key(r.get("nickname") if isinstance(r, dict) else r).lower() not in skip
    ]
    have = {nick_key(r.get("nickname") if isinstance(r, dict) else r).lower() for r in (pinned.get("cappers") or [])}
    for path in PINNED_DROPINS:
        if not os.path.exists(path):
            continue
        try:
            raw = json.load(open(path))
        except Exception as e:
            log("pinned drop-in unreadable %s: %s" % (path, e))
            continue
        for nick in parse_capper_names(raw):
            k = nick.lower()
            if k in have:
                continue
            if k in skip:
                log("pinned: not re-seeding doNotPin %s from %s" % (nick, path))
                continue
            have.add(k)
            pinned.setdefault("cappers", []).append({
                "nickname": nick,
                "tag": PINNED_TAG,
                "source": path,
                "addedAt": today_pt(),
            })
            added.append(nick)
        if added:
            log("pinned: merged %d from %s: %s" % (len(added), path, ", ".join(added)))
    return added


def pinned_names(pinned=None):
    pinned = pinned if pinned is not None else load_pinned_file()
    names = []
    for r in pinned.get("cappers") or []:
        n = nick_key(r.get("nickname") if isinstance(r, dict) else r)
        if n:
            names.append(n)
    return names


def is_pinned(nick, pinned=None):
    k = nick_key(nick).lower()
    return bool(k) and k in {n.lower() for n in pinned_names(pinned)}


STICKY_MANUAL = {"falcon999", "bwmarkets"}


def is_manual_pin(row, nick=None):
    """Noel's manual Best Cappers (falcon999, BWmarkets) stay unless he says otherwise.

    doNotPin still wins. Other auto members rotate on each full scan.
    """
    name = nick_key(nick or ((row.get("nickname") if isinstance(row, dict) else row) or ""))
    if name.lower() in STICKY_MANUAL:
        return True
    if not isinstance(row, dict):
        return False
    src = (row.get("source") or "").strip().lower()
    return bool(row.get("manual")) or src in ("manual", "user")


def wilson_lower(w, n, z=1.96):
    if not n or n <= 0:
        return 0.0
    z2 = z * z
    p = float(w) / float(n)
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    spread = z * ((p * (1.0 - p) + z2 / (4.0 * n)) / n) ** 0.5
    return max(0.0, (center - spread) / denom)


def rotation_score(cap):
    """Veterans first (Wilson record x experience), then recent form, then official PnL."""
    g = follow_record(cap) or {}
    w, l, n = graded_wl(g)
    rec = wilson_lower(w, n) * (n / (n + 40.0))
    veteran = 1 if (n >= 10 and w > l) else 0
    form = 0.0
    if cap.get("tape7d") is not None:
        form = float(cap.get("tape7d") or 0)
    elif cap.get("weeklyPnl") is not None:
        form = float(cap.get("weeklyPnl") or 0)
    elif cap.get("tape30d") is not None:
        form = float(cap.get("tape30d") or 0)
    pnl = official_pnl(cap) or 0.0
    return (veteran, rec, form, pnl, n, w - l)


def apply_pins(active, queue, rejected, pinned, now, log=print):
    """Seed pinned nicks into active, un-reject them, pull them out of the queue. Never reject."""
    moved = []
    have = {nick_key(r.get("nickname")).lower(): r for r in (active.get("cappers") or []) if r.get("nickname")}
    for nick in pinned_names(pinned):
        k = nick.lower()
        # pull out of rejected / queue
        before_r = len(rejected.get("cappers") or [])
        rejected["cappers"] = [r for r in (rejected.get("cappers") or []) if nick_key(r.get("nickname")).lower() != k]
        if len(rejected.get("cappers") or []) != before_r:
            log("pinned: un-rejected %s" % nick)
        queue["cappers"] = [r for r in (queue.get("cappers") or []) if nick_key(r.get("nickname")).lower() != k]
        if k in have:
            row = have[k]
            row["pinned"] = True
            row["tag"] = PINNED_TAG
            continue
        row = {"nickname": nick, "addedAt": today_pt(now), "source": "pinned", "pinned": True, "tag": PINNED_TAG}
        active.setdefault("cappers", []).append(row)
        have[k] = row
        moved.append(nick)
    if moved:
        log("pinned: seeded %d into active: %s" % (len(moved), ", ".join(moved)))
    # Clear follow flags on anyone not on the pinned list (they stay in the active db).
    pinset = {n.lower() for n in pinned_names(pinned)}
    skip = do_not_pin_set(pinned)
    for row in active.get("cappers") or []:
        k = nick_key(row.get("nickname")).lower()
        if k in pinset and k not in skip:
            row["pinned"] = True
            row["tag"] = PINNED_TAG
        else:
            if row.get("pinned") or is_pin_tag(row.get("tag")) or is_pin_tag(row.get("tier")):
                clear_follow_flags(row)
    return moved


def apply_follow_safeguard(pinned, previous_names, cappers, now, log=print):
    """Do not shrink Best Cappers versus the last good list unless a name failed a real gate.

    If this run did not re-evaluate a previously followed capper, keep them.
    """
    skip = do_not_pin_set(pinned)
    have = {n.lower() for n in pinned_names(pinned)}
    by = {nick_key(c.get("nickname")).lower(): c for c in cappers if c.get("nickname")}
    restored = []
    for nick in previous_names or []:
        k = nick_key(nick).lower()
        if not k or k in have or k in skip:
            continue
        cap = by.get(k)
        why = follow_fail_reason(cap) if cap else None
        if cap and why:
            log("safeguard: not restoring %s (%s)" % (nick, why))
            continue
        if not cap:
            log("safeguard: keeping %s (not re-evaluated this run)" % nick)
        pinned.setdefault("cappers", []).append({
            "nickname": nick_key(nick),
            "tag": PINNED_TAG,
            "source": "safeguard",
            "addedAt": today_pt(now),
        })
        have.add(k)
        if cap:
            cap["pinned"] = True
            cap["tag"] = PINNED_TAG
            cap["tier"] = PINNED_TAG
        restored.append(nick_key(nick))
    if restored:
        log("safeguard: restored %d previously followed: %s" % (len(restored), ", ".join(restored)))
    return restored


def lift_stale_do_not_pin(pinned, cappers, now, log=print):
    """Re-open doNotPin names who now pass the good-only gate.

    An older "reviewed" or outdated "negative profit" mark was a permanent ban,
    which locked out books such as WorkerTrader (winning record, large official
    profit). Losing and still-negative books stay banned until they actually
    pass can_follow (trackable, official profit > 0, n>=10 W>L, Wilson/win-rate
    bar, form not collapsing).
    """
    by = {nick_key(c.get("nickname")).lower(): c for c in (cappers or []) if c.get("nickname")}
    entries = do_not_pin_entries(pinned)
    kept, lifted = [], []
    for e in entries:
        nick = nick_key(e.get("nickname") if isinstance(e, dict) else e)
        cap = by.get(nick.lower()) if nick else None
        if cap and can_follow(cap) and not is_negative_profit(official_pnl(cap)):
            lifted.append("%s (was %s)" % (nick, (e.get("reason") if isinstance(e, dict) else None) or "doNotPin"))
            continue
        kept.append(e if isinstance(e, dict) else {"nickname": nick, "reason": "doNotPin", "at": ""})
    if lifted:
        pinned["doNotPin"] = kept
        log("doNotPin: lifted %d who now pass the good-only gate: %s" % (len(lifted), ", ".join(lifted)))
    return lifted


def build_capper_database(pinned, cappers, now):
    """Persistent top-N snapshot stored in encrypted data.json."""
    by = {nick_key(c.get("nickname")).lower(): c for c in (cappers or []) if c.get("nickname")}
    rows = []
    for i, raw in enumerate(pinned.get("cappers") or []):
        nick = nick_key(raw.get("nickname") if isinstance(raw, dict) else raw)
        if not nick:
            continue
        cap = by.get(nick.lower()) or (raw if isinstance(raw, dict) else {})
        g = follow_record(cap) or {}
        w, l, n_raw = graded_wl(g)
        n = (w + l) if (w + l) > 0 else n_raw
        sc = rotation_score(cap) if cap else (0, 0, 0, 0, 0, 0)
        rows.append({
            "rank": i + 1,
            "nickname": nick,
            "w": w,
            "l": l,
            "n": n,
            "pnl": official_pnl(cap),
            "recordLine": cap.get("recordLine") or nick,
            "manual": is_manual_pin(raw if isinstance(raw, dict) else {}, nick),
            "positionsVisible": bool(cap.get("positionsVisible")),
            "postsVisible": bool(cap.get("postsVisible")),
            "score": [sc[0], round(float(sc[1]), 6), round(float(sc[2]), 4), sc[3], sc[4], sc[5]],
        })
    return {
        "target": TARGET_FOLLOW,
        "size": len(rows),
        "updatedAt": pt(now) if now else "",
        "cappers": rows,
        "note": "Persistent good-only Best Cappers database (target %d). Rechecked about every 5 minutes. If fewer than %d qualify, this is the true count — losing books are never added to fill the list." % (TARGET_FOLLOW, TARGET_FOLLOW),
    }


def attach_capper_database(following, live_cappers, pinned, now):
    db = build_capper_database(pinned, live_cappers or [], now)
    following["database"] = db
    by = {(r.get("nickname") or "").lower(): r for r in db.get("cappers") or []}
    for rec in following.get("cappers") or []:
        row = by.get(nick_key(rec.get("nickname")).lower())
        if row:
            rec["rank"] = row.get("rank")
            rec["manual"] = row.get("manual")
    following["cappers"] = sorted(
        following.get("cappers") or [],
        key=lambda r: (r.get("rank") or 9999, (r.get("nickname") or "").lower()),
    )
    return following


def _score_sort_key(cap, nick=""):
    sc = rotation_score(cap) if cap else (0, 0, 0, 0, 0, 0)
    return (-sc[0], -sc[1], -sc[2], -sc[3], -sc[4], -sc[5], nick_key(nick or (cap or {}).get("nickname")).lower())


def _add_qualifying(still, have, skip, cappers, now, prev_rows, log, label):
    """Append can_follow names, best first, until the database hits TARGET_FOLLOW."""
    scored = []
    for cap in cappers or []:
        k = nick_key(cap.get("nickname")).lower()
        if not k or k in have or k in skip:
            continue
        if can_follow(cap):
            scored.append((rotation_score(cap), cap))
    scored.sort(key=lambda x: (-x[0][0], -x[0][1], -x[0][2], -x[0][3], -x[0][4], -x[0][5], nick_key(x[1].get("nickname")).lower()))
    added = []
    for _sc, cap in scored:
        if len(still) >= TARGET_FOLLOW:
            break
        nick = cap["nickname"]
        k = nick_key(nick).lower()
        g = cap.get("graded") or {}
        pnl = official_pnl(cap)
        still.append(keep_row_fn(nick, cap, "auto-winning", prev_rows.get(k), now))
        have.add(k)
        added.append("%s %d-%d %s" % (nick, g.get("w") or 0, g.get("l") or 0, signed_k(pnl) if pnl is not None else ""))
    if added:
        log("follow: %s %d (target %d): %s" % (label, len(added), TARGET_FOLLOW, ", ".join(added)))
    return added


# used by _add_qualifying; set on each reconcile call
keep_row_fn = None


def reconcile_follow_list(active, pinned, cappers, people, now, log=print, rotate=None):
    """Keep Best Cappers as a rotating top TARGET_FOLLOW, plus Noel's manual pins.

    Auto members come only from official projected-PnL leaderboards, must be
    publicly trackable, have a winning n>=10 record (W>L; n>=100 needs a 52.5% win rate, smaller
    samples need Wilson lower bound >= 0.40), positive official profit, and recent form that is not
    collapsing. doNotPin names never enter. On each successful full scan
    the list is reranked by performance (veteran Wilson/experience, then recent
    form, then official PnL) and trimmed to the top TARGET_FOLLOW. Manual pins
    stay even if they fail those gates. Ranking-based drops are allowed; if the
    board fetch fails or this is a follow-check (incomplete pool), the last
    good list is kept except non-manuals who now fail the quality gates.
    Negative official profit still unpins non-manual names and adds them to
    doNotPin.
    """
    if rotate is None:
        rotate = SCAN_MODE not in ("follow", "follow-check", "follow_check")
    previous_names = list(dict.fromkeys(
        pinned_names(pinned) + [nick_key(n) for n in (pinned.get("lastGoodFollows") or []) if nick_key(n)]
    ))
    lift_stale_do_not_pin(pinned, cappers, now, log)
    skip = do_not_pin_set(pinned)
    by = {nick_key(c.get("nickname")).lower(): c for c in cappers if c.get("nickname")}
    prev_rows = {}
    for row in list(pinned.get("cappers") or []):
        nick = nick_key(row.get("nickname") if isinstance(row, dict) else row)
        if nick:
            prev_rows[nick.lower()] = row if isinstance(row, dict) else {"nickname": nick, "tag": PINNED_TAG}

    def keep_row(nick, cap, source, row=None):
        base = dict(row) if isinstance(row, dict) else {}
        base["nickname"] = nick
        base["tag"] = PINNED_TAG
        if source:
            base["source"] = source
        if source == "manual" or is_manual_pin(base, nick):
            base["source"] = "manual"
            base["manual"] = True
        base.setdefault("addedAt", today_pt(now))
        if cap:
            cap["pinned"] = True
            cap["tag"] = PINNED_TAG
            cap["tier"] = PINNED_TAG
        return base

    still, dropped = [], []
    have = set()
    global keep_row_fn
    keep_row_fn = lambda nick, cap, source, row, _now=now: keep_row(nick, cap, source, row)

    def drop_name(nick, cap, why):
        pnl = official_pnl(cap)
        if cap and is_negative_profit(pnl) and not is_manual_pin(prev_rows.get(nick.lower()) or {}, nick):
            add_do_not_pin(pinned, nick, "negative profit", now)
            why = "negative profit %s" % signed_k(pnl)
        dropped.append("%s (%s)" % (nick, why))
        if cap:
            clear_follow_flags(cap, people)

    # Always honor doNotPin. Manual pins stay through rotation and failed fetches.
    for nick in previous_names:
        k = nick.lower()
        if not k or k in have:
            continue
        cap = by.get(k)
        row = prev_rows.get(k)
        if k in skip:
            drop_name(nick, cap, "doNotPin")
            continue
        if is_manual_pin(row or {}, nick):
            still.append(keep_row(nick, cap, "manual", row))
            have.add(k)
            continue
        if not rotate:
            # Incomplete run or failed board fetch: keep the last list.
            # Only drop a non-manual we re-evaluated this run who now has negative official profit.
            if cap and is_negative_profit(official_pnl(cap)):
                drop_name(nick, cap, "negative profit")
                continue
            if cap and not can_follow(cap):
                drop_name(nick, cap, follow_fail_reason(cap) or "failed quality gate")
                continue
            still.append(keep_row(nick, cap, (row or {}).get("source") if row else "safeguard", row))
            have.add(k)

    skip = do_not_pin_set(pinned)
    if rotate:
        _add_qualifying(still, have, skip, cappers, now, prev_rows, log, "rotated in")
        # Anyone previously followed who did not make this cut rotates off.
        for nick in previous_names:
            k = nick.lower()
            if k and k not in have and k not in skip:
                cap = by.get(k)
                if is_manual_pin(prev_rows.get(k) or {}, nick):
                    continue
                dropped.append("%s (rotated)" % nick)
                if cap:
                    clear_follow_flags(cap, people)
    elif len(still) < TARGET_FOLLOW:
        # Follow-check may lift a stale doNotPin; top up from already-known books.
        _add_qualifying(still, have, skip, cappers, now, prev_rows, log, "topped up")

    # Re-score and re-rank the persistent database (manuals stay, losing manuals sort last).
    def _row_key(row):
        nick = nick_key(row.get("nickname") if isinstance(row, dict) else row)
        return _score_sort_key(by.get(nick.lower()), nick)
    still.sort(key=_row_key)

    pinned["cappers"] = still
    if dropped:
        log("follow: unpinned: " + ", ".join(dropped))
    if rotate or not pinned.get("lastGoodFollows"):
        current = pinned_names(pinned)
        if current:
            pinned["lastGoodFollows"] = current
    log("follow: %d/%d pinned%s; discovery continues every half hour" % (
        len(pinned["cappers"]), TARGET_FOLLOW, "" if rotate else " (list held)"))
    save_pinned_file(pinned, now)
    pinset = {nick_key(r.get("nickname") if isinstance(r, dict) else r).lower() for r in (pinned.get("cappers") or [])}
    for row in active.get("cappers") or []:
        k = nick_key(row.get("nickname")).lower()
        if k in pinset:
            row["pinned"] = True
            row["tag"] = PINNED_TAG
            row["tier"] = PINNED_TAG
        else:
            clear_follow_flags(row, people)
    return pinned


def fetch_all_boards(http, log=print):
    """Every official profit/volume board window, plus sport-specific categories.

    Kalshi rejects limit 200, so we use 100 and follow cursors until a list is
    exhausted so the follow pool is not just the first page.
    """
    people = {}
    coverage = {}
    for cat in ALL_BOARD_CATS:
        for period in BOARD_PERIODS:
            for metric in BOARD_METRICS:
                key = "%s:%s:%s" % (cat, period, metric)
                cursor = None
                rows_all = []
                for _page in range(10):
                    params = {
                        "metric_name": metric,
                        "category": cat,
                        "time_period": period,
                        "limit": 100,
                    }
                    if cursor:
                        params["cursor"] = cursor
                    data = http.get(f"{lib.SOCIAL}/leaderboard", params) or {}
                    rows = data.get("rank_list") or []
                    if not rows:
                        break
                    rows_all.extend(rows)
                    cursor = data.get("cursor")
                    if not cursor:
                        break
                coverage[key] = len(rows_all)
                if not rows_all and cat not in BOARD_CATS:
                    continue
                for row in rows_all:
                    nick = nick_key(row.get("nickname") or "")
                    if not nick:
                        continue
                    rec = people.setdefault(nick, {"nickname": nick, "ranks": {}, "pnl": {}, "profitRanks": {}, "sources": []})
                    rec["ranks"].setdefault(cat, {})
                    if rec["ranks"][cat].get(period) is None or (row.get("rank") or 9999) < rec["ranks"][cat][period]:
                        rec["ranks"][cat][period] = row.get("rank")
                    if metric == "projected_pnl":
                        pr = rec.setdefault("profitRanks", {})
                        pr.setdefault(cat, {})
                        if pr[cat].get(period) is None or (row.get("rank") or 9999) < pr[cat][period]:
                            pr[cat][period] = row.get("rank")
                        if cat == "Sports":
                            rec["pnl"][period] = row.get("value")
                    rec["sources"].append("%s %s #%s" % (cat, period, row.get("rank")))
                    rec["is_anonymous"] = bool(row.get("is_anonymous"))
    nonempty = sum(1 for n in coverage.values() if n)
    log("boards: %d unique names across %d lists (%d nonempty)" % (len(people), len(coverage), nonempty))
    return people, coverage


# High-traffic traditional-sports series used to find traders on live books.
# series_ticker is a supported social-trades filter; a bare "ticker" param is ignored.
TAPE_SERIES = [
    "KXNFLGAME", "KXNFLSPREAD", "KXNFLTOTAL",
    "KXNBAGAME", "KXNBASPREAD", "KXNBATOTAL",
    "KXNCAAFGAME", "KXNCAAFSPREAD", "KXNCAAFTOTAL",
    "KXNCAABGAME", "KXNHLGAME", "KXMLBGAME",
    "KXATPMATCH", "KXWTAMATCH", "KXUFCFIGHT",
    "KXEPLGAME", "KXUCLGAME", "KXMLSGAME",
    # Dec 2 2026: wider discovery (each verified to return named traders)
    "KXNHLSPREAD", "KXNHLTOTAL", "KXMLBSPREAD", "KXMLBTOTAL",
    "KXWNBAGAME", "KXLALIGAGAME", "KXBUNDESLIGAGAME",
    # Dec 3 2026: combos/parlays (where $1k+ combo bettors live), props and extra leagues.
    # KXNCAABGAME above returns nothing; KXNCAAMBGAME is the live college-hoops series.
    "KXMVECROSSCATEGORY", "KXMVECROSSCATEGORY0", "KXMVESPORTSMULTIGAMEEXTENDED",
    "KXMVENFLMULTIGAME", "KXMVENFLSINGLEGAME", "KXNCAAMBGAME", "KXNCAAWBGAME",
    "KXNFLANYTD", "KXNFLRECYDS", "KXNBA1HSPREAD", "KXATPCHALLENGERMATCH", "KXWTACHALLENGERMATCH",
]
TAPE_PAGES_PER_SERIES = 5
TAPE_WORKERS = 6


def _tape_rows(series, pages):
    """Read up to `pages` pages of one series tape with its own HTTP client (thread-safe)."""
    http = lib.Http()
    out, cursor = [], None
    for _ in range(max(1, pages)):
        params = {"limit": 100, "series_ticker": series}
        if cursor:
            params["cursor"] = cursor
        data = http.get(f"{lib.SOCIAL}/trades", params) or {}
        rows = data.get("trades") or []
        out.extend(rows)
        cursor = data.get("cursor")
        if not cursor or not rows:
            break
    return series, out, http.calls


def _trade_usd(tr):
    """(taker_usd, maker_usd) notional of one tape print."""
    try:
        cnt = float(tr.get("count_fp") or tr.get("count") or 0)
        px = float(tr.get("price_dollars") if tr.get("price_dollars") is not None else (float(tr.get("price") or 0) / 100.0))
    except (TypeError, ValueError):
        return 0.0, 0.0
    yes_cost, no_cost = cnt * px, cnt * (1.0 - px)
    if (tr.get("taker_side") or "").lower() == "yes":
        return yes_cost, no_cost
    return no_cost, yes_cost


def fetch_sports_tape_names(http, people, log=print, pages_per_series=1):
    """Add nicknames seen as maker/taker on public sports series tapes.

    Series are read in parallel (own HTTP client each). Each name also records the
    largest single print it was seen on (tapeUsd) so big bettors are reviewed first.
    """
    added = 0
    pages = 0
    results = []
    with ThreadPoolExecutor(max_workers=TAPE_WORKERS) as pool:
        for fut in [pool.submit(_tape_rows, series, pages_per_series) for series in TAPE_SERIES]:
            try:
                results.append(fut.result())
            except Exception as e:
                log("sports tape series failed: %s" % e)
    for series, rows, _calls in results:
        pages += max(1, (len(rows) + 99) // 100)
        for tr in rows:
            tk = tr.get("ticker") or ""
            if tk and not lib.is_sports_ticker(tk):
                continue
            tk_usd, mk_usd = _trade_usd(tr)
            for key, usd in (("maker_nickname", mk_usd), ("taker_nickname", tk_usd)):
                nick = nick_key(tr.get(key) or "")
                if not nick:
                    continue
                rec = people.setdefault(nick, {"nickname": nick, "ranks": {}, "pnl": {}, "sources": []})
                was_new = not rec.get("sources")
                src = "sports tape %s" % series
                if src not in (rec.get("sources") or []):
                    rec.setdefault("sources", []).append(src)
                if usd > (rec.get("tapeUsd") or 0):
                    rec["tapeUsd"] = round(usd, 2)
                if was_new:
                    added += 1
    log("sports tape: %d new names from %d pages across %d series (pool now %d)" % (
        added, pages, len(TAPE_SERIES), len(people)))
    return added


def fetch_combo_board_names(http, people, log=print):
    """Discovery only: names on the official Combos leaderboards (100 per window).

    They are added like tape names (no board ranks, no profit ranks), so no follow gate
    treats a Combos-board spot as a profit-board spot; every existing gate still decides.
    """
    added = 0
    for period in BOARD_PERIODS:
        for metric in BOARD_METRICS:
            data = http.get(f"{lib.SOCIAL}/leaderboard", {"metric_name": metric, "category": "Combos", "time_period": period, "limit": 100}) or {}
            for row in data.get("rank_list") or []:
                nick = nick_key(row.get("nickname") or "")
                if not nick:
                    continue
                rec = people.setdefault(nick, {"nickname": nick, "ranks": {}, "pnl": {}, "sources": []})
                was_new = not rec.get("sources")
                src = "combos board %s" % period
                if src not in (rec.get("sources") or []):
                    rec.setdefault("sources", []).append(src)
                rec["comboBoard"] = True
                if was_new:
                    added += 1
    log("combos boards: %d new names (pool now %d)" % (added, len(people)))
    return added


def sports_ranks(people, nick):
    return ((people.get(nick) or {}).get("ranks") or {}).get("Sports") or {}


def capper_tier(nick, people):
    r = sports_ranks(people, nick)
    at, mo = r.get("all_time") or 9999, r.get("monthly") or 9999
    if at <= 50 and mo <= 50:
        return "Core"
    if at <= 50 or mo <= 50:
        return "Top 50"
    if at <= 100 or mo <= 100 or (r.get("weekly") or 9999) <= 100 or (r.get("yearly") or 9999) <= 100:
        return "Board"
    return "Other"


def has_sports_activity(holdings, trades):
    for h in holdings or []:
        for mh in h.get("market_holdings") or []:
            if lib.is_sports_ticker(mh.get("market_ticker") or ""):
                return True
    for tr in trades or []:
        if lib.is_sports_ticker(tr.get("ticker") or ""):
            return True
    return False


def matchup_name(*titles):
    """Return a clean 'Team vs Team' from an event title, or empty if unknown."""
    import re
    for raw in titles:
        t = (raw or "").strip()
        if not t:
            continue
        head = t.split(":")[0].strip()
        if re.search(r"\bvs\.?\b", head, re.I) and 5 <= len(head) <= 90:
            return head
    return ""


def enrich_combo(http, info, ticker, now, mcache, ecache):
    """Hydrate each combo leg and set start_ts from the earliest leg kickoff."""
    info = info or {}
    raw = info.get("mve_selected_legs") or []
    if not (lib.is_combo_ticker(ticker) or raw):
        return info
    legs = []
    starts = []
    for leg in raw:
        if not isinstance(leg, dict):
            continue
        ltk = leg.get("market_ticker") or ""
        if not ltk:
            continue
        linfo = lib.hydrate_market(http, ltk, mcache, ecache)
        side = (leg.get("side") or "yes").lower()
        yes_no = "Yes" if side == "yes" else "No"
        start = linfo.get("start_ts") or ticker_date_ts(ltk) or 0
        if start:
            starts.append(int(start))
        ev_tk = linfo.get("event_ticker") or leg.get("event_ticker") or ""
        backing = (linfo.get("yes_sub_title") if yes_no == "Yes" else linfo.get("no_sub_title")) or linfo.get("title") or ltk
        ev_title = linfo.get("event_title") or linfo.get("title") or ev_tk or ltk
        legs.append({
            "ticker": ltk,
            "eventTicker": ev_tk,
            "yesNo": yes_no,
            "side": yes_no,
            "backing": backing,
            "game": ev_title,
            "marketTitle": linfo.get("event_title") or linfo.get("title") or "",
            "contractTitle": linfo.get("title") or "",
            "matchup": matchup_name(linfo.get("event_title"), linfo.get("title"), ev_title),
            "startTs": int(start or 0),
            "closeTs": linfo.get("close_ts") or 0,
            "league": lib.league_of(ltk, linfo.get("category")) or "Sports",
            "url": "https://kalshi.com/markets_by_ticker/" + ltk.upper(),
        })
    info["legs"] = legs
    if starts:
        # Legs carry the real (milestone) kickoff; the combo market's own occurrence time is an end time.
        info["start_ts"] = min(starts)
    ev = info.get("event_ticker") or ""
    if not ev and ticker and ticker.count("-"):
        ev = ticker.rsplit("-", 1)[0]
    info["combo_url"] = info.get("combo_url") or lib.combo_market_url(ticker)
    leagues = [x["league"] for x in legs if x.get("league") and x["league"] not in ("Sports", "Combo")]
    uniq = list(dict.fromkeys(leagues))
    info["league"] = (uniq[0] if len(uniq) == 1 else "Combo") if legs else (info.get("league") or "Combo")
    return info


def attach_combo_fields(pick, info):
    """Mark a pick as a combo and attach grouped legs + the one-click market URL."""
    if not pick:
        return pick
    tk = pick.get("ticker") or ""
    legs = (info or {}).get("legs") or pick.get("legs") or []
    if not (lib.is_combo_ticker(tk) or len(legs) >= 2):
        return pick
    pick["isCombo"] = True
    pick["bt"] = "Combo"
    pick["legs"] = legs
    pick["comboUrl"] = (info or {}).get("combo_url") or pick.get("comboUrl") or lib.combo_market_url(
        tk, (pick.get("yesNo") or "").lower()
    )
    if tk and not (pick.get("comboUrl") or "").startswith("https://kalshi.com/combos?marketTicker="):
        pick["comboUrl"] = lib.combo_market_url(tk, (pick.get("yesNo") or "").lower())
    if (info or {}).get("league"):
        pick["league"] = info["league"]
    elif not pick.get("league") or pick.get("league") == "Sports":
        pick["league"] = "Combo"
    px = pick.get("price")
    if px and px > 0:
        pick["payout"] = round(1.0 / min(float(px), 1.0), 2)
    n = len(legs)
    if n:
        pick["game"] = pick.get("game") or ("Combo · %d legs" % n)
        # Keep the Kalshi combo subtitle as the headline, and note the leg count.
        if pick.get("backing") and "·" not in (pick.get("label") or ""):
            pick["label"] = "%s · %d-leg combo" % (pick.get("backing"), n)
    return pick


def collect_picks(http, holdings, trades, inv_map, now, mcache, ecache, min_bet=MIN_BET, window_secs=WINDOW_SECS, max_entry=MAX_ENTRY):
    picks = []
    for h in holdings or []:
        ev_tk = h.get("event_ticker") or ""
        for mh in h.get("market_holdings") or []:
            tk = mh.get("market_ticker")
            if not tk:
                continue
            try:
                signed = float(mh.get("signed_open_position") or 0)
            except Exception:
                signed = 0.0
            if abs(signed) < 0.5:
                continue
            info = lib.hydrate_market(http, tk, mcache, ecache)
            if lib.is_combo_ticker(tk) or info.get("mve_selected_legs"):
                info = enrich_combo(http, info, tk, now, mcache, ecache)
            if not lib.is_sports_market(info, tk):
                continue
            league = info.get("league") or lib.league_of(tk, info.get("category")) or "Sports"
            done, _why = game_finished(info, now, league)
            if done:
                continue
            state = lib.open_state(info, now)
            if state == "final":
                continue
            start_ts = info.get("start_ts") or ticker_date_ts(tk) or 0
            if window_secs and start_ts and start_ts > now + window_secs:
                continue
            inv = inv_map.get(tk) if inv_map else None
            entry, cost = lib.pick_entry_and_cost(inv, signed)
            side = "yes" if signed > 0 else "no"
            ask = info.get("yes_ask") if side == "yes" else info.get("no_ask")
            if entry is None:
                # Prefer a real quote or last trade over a 50-cent guess.
                # Combo RFQ books often quote near 0, then flicker; a 0.5
                # fallback would turn falcon999's $931 9-leg (62,049
                # contracts at 1.5c) into a fake $31k stake.
                last_px = info.get("last_price")
                bid = info.get("yes_bid") if side == "yes" else info.get("no_bid")
                if ask is not None:
                    entry = ask
                elif last_px is not None:
                    entry = last_px
                elif bid is not None:
                    entry = bid
                elif not lib.is_combo_ticker(tk):
                    entry = 0.5
                if entry is not None:
                    cost = abs(signed) * entry
            if max_entry is not None and entry is not None and entry >= max_entry:
                continue
            floor = min_bet
            if min_bet and (lib.is_combo_ticker(tk) or info.get("mve_selected_legs")):
                floor = max(min_bet, MIN_BET_COMBO)
            if min_bet and (cost is None or cost < floor):
                continue
            if cost is None:
                cost = 0.0
            last_ts = (inv or {}).get("last_ts")
            if not last_ts:
                for tr in trades or []:
                    if tr.get("ticker") == tk:
                        tts = lib.iso_ts(tr.get("create_date"))
                        if tts and (not last_ts or tts > last_ts):
                            last_ts = tts
            backing = (info.get("yes_sub_title") if side == "yes" else info.get("no_sub_title")) or info.get("title") or tk
            game = info.get("event_title") or info.get("title") or ev_tk or tk
            slip = round((ask - entry) * 100, 1) if entry is not None and ask is not None else None
            px = ask if ask is not None else entry
            picks.append({
                "ticker": tk,
                "eventTicker": info.get("event_ticker") or ev_tk,
                "marketTitle": info.get("event_title") or info.get("title") or "",
                "contractTitle": info.get("title") or "",
                "backing": backing,
                "yesNo": "Yes" if side == "yes" else "No",
                "label": backing,
                "entry": round(entry, 4) if entry is not None else None,
                "price": round(px, 4) if px is not None else None,
                "yesAsk": info.get("yes_ask"), "noAsk": info.get("no_ask"), "yesBid": info.get("yes_bid"), "noBid": info.get("no_bid"),
                "cost": round(cost, 2),
                "contracts": round(abs(signed), 2),
                "lastTs": last_ts,
                "startTs": start_ts or 0,
                "state": "live" if (start_ts and start_ts <= now) else "upcoming",
                "league": league,
                "game": game,
                "bt": bet_type(tk, backing or info.get("title") or ""),
                "slip": slip,
                "status": info.get("status"),
                "result": info.get("result"),
                "closeTs": info.get("close_ts") or 0,
            })
            attach_combo_fields(picks[-1], info)
    return picks


def grade_from_trades(trades, nick, sports_only=True):
    """W-L from every settled public cycle (no dollar floor).

    sports_only=True is the display sports tape. Follow gates use sports_only=False
    so leaderboard names are graded across every category, not sports trades only.
    """
    cycles = lib.closed_cycles(trades, nick, sports_only=sports_only)
    use = lib.grade_big_bets(cycles, 0)
    return use if use and use.get("n") else None


def is_winning_grade(g):
    if not g:
        return False
    w, l = g.get("w") or 0, g.get("l") or 0
    n = g.get("n") or (w + l)
    return n > 0 and w > l


def is_losing_grade(g):
    """True only when a graded record exists and is not winning (W <= L). No record is not losing."""
    if not g:
        return False
    w, l = g.get("w") or 0, g.get("l") or 0
    n = g.get("n") or (w + l)
    return n > 0 and w <= l


def official_pnl(cap):
    """Kalshi profile all-time P&L in dollars, or None if the API did not return it."""
    if not cap:
        return None
    v = cap.get("pnl")
    if v is None:
        return None
    try:
        return float(v)
    except Exception:
        return None


def is_positive_profit(pnl):
    return pnl is not None and pnl > 0


def is_negative_profit(pnl):
    return pnl is not None and pnl < 0


def graded_wl(g):
    if not g:
        return 0, 0, 0
    w, l = g.get("w") or 0, g.get("l") or 0
    n = g.get("n") or (w + l)
    return w, l, n


def on_profit_leaderboard(cap, people=None):
    """True when this nickname is on an official projected-PnL leaderboard."""
    if not cap and not people:
        return False
    nick = nick_key((cap or {}).get("nickname") if isinstance(cap, dict) else cap)
    rec = (people or {}).get(nick) or {}
    raw = {}
    if isinstance(cap, dict):
        if cap.get("onProfitBoard"):
            return True
        raw = cap.get("profitRanks") or {}
        if any(cap.get(k) is not None for k in ("weeklyPnl", "monthlyPnl", "yearlyPnl")):
            return True
    raw = raw or rec.get("profitRanks") or {}
    if raw:
        # {category: {period: rank}} or a flat {period: rank}
        for v in raw.values():
            if isinstance(v, dict):
                if any(rank for rank in v.values() if rank):
                    return True
            elif v:
                return True
    if isinstance(rec.get("pnl"), dict) and any(v is not None for v in rec.get("pnl").values()):
        return True
    return False


def _grade_n(g):
    if not g:
        return 0
    return int(g.get("n") or 0) or (int(g.get("w") or 0) + int(g.get("l") or 0))


def follow_record(cap):
    """Prefer the fuller public W-L. A short follow-check tape must not beat a longer grade."""
    cap = cap or {}
    all_g = cap.get("gradedAll")
    sports = cap.get("graded")
    if _grade_n(all_g) >= _grade_n(sports) and _grade_n(all_g) > 0:
        return all_g
    if sports or all_g:
        return sports or all_g
    # Slim Best Cappers rows store closedW/closedL instead of a graded object.
    w, l = cap.get("closedW"), cap.get("closedL")
    if w is not None or l is not None:
        try:
            w, l = int(w or 0), int(l or 0)
        except (TypeError, ValueError):
            w, l = 0, 0
        n = int(cap.get("closedN") or 0) or (w + l)
        if n:
            return {"w": w, "l": l, "n": n, "formW": cap.get("formW"), "formL": cap.get("formL"), "roi": cap.get("roi")}
    return None


def merge_preserved_record(new_cap, old_cap):
    """Keep the longer W-L / sports tape when a short inspect would clobber it."""
    if not old_cap or not new_cap:
        return new_cap
    replaced_graded = False
    for key in ("graded", "gradedAll"):
        if _grade_n(old_cap.get(key)) > _grade_n(new_cap.get(key)):
            new_cap[key] = old_cap.get(key)
            if key == "graded":
                replaced_graded = True
    old_sports, new_sports = old_cap.get("sports") or {}, new_cap.get("sports") or {}
    old_sn = sum(_grade_n(v) if isinstance(v, dict) else 0 for v in old_sports.values())
    new_sn = sum(_grade_n(v) if isinstance(v, dict) else 0 for v in new_sports.values())
    if old_sn > new_sn:
        new_cap["sports"] = old_sports
        if old_cap.get("bestAt"):
            new_cap["bestAt"] = old_cap.get("bestAt")
    if replaced_graded and old_cap.get("recordLine"):
        new_cap["recordLine"] = old_cap.get("recordLine")
    for key in ("tape7d", "tape30d", "volumeUsd", "ageDays", "recordLine", "pnl", "pnlSource", "form20", "closedPnl30", "hedge"):
        if old_cap.get(key) is not None and new_cap.get(key) is None:
            new_cap[key] = old_cap.get(key)
    return new_cap


def is_combo_pick(p):
    p = p or {}
    if p.get("isCombo") or p.get("legs") or p.get("comboUrl"):
        return True
    if (p.get("bt") or "").lower() == "combo":
        return True
    tk = p.get("ticker") or ""
    return bool(tk) and lib.is_combo_ticker(tk)


def stake_ok(p, floor=None):
    """True when this capper's stake meets the $1,000 singles / combo minimum."""
    if floor is None:
        floor = MIN_BET_COMBO if is_combo_pick(p) else MIN_BET_SINGLE
    try:
        return float((p or {}).get("cost") or 0) >= float(floor)
    except (TypeError, ValueError):
        return False


QUALITY_SEVEN_SECS = 7 * 86400


def _quality_num(v):
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _quality_ts(v, now):
    try:
        t = float(v)
    except (TypeError, ValueError):
        return None
    if t > 1e12:
        t = t / 1000.0
    if t < 1e9 or (now is not None and t > float(now) + 86400):
        return None
    return t


def attach_capper_last_ts(cappers, now):
    """Copy the newest already-pulled trade/pick time onto each capper as lastTs."""
    for c in cappers or []:
        best = _quality_ts(c.get("lastTs"), now)
        for p in list(c.get("picks") or []) + list(c.get("followingPicks") or []):
            for key in ("lastTs", "lastSeenTs"):
                t = _quality_ts(p.get(key), now)
                if t is not None and (best is None or t > best):
                    best = t
        if best is not None:
            c["lastTs"] = best
    return cappers


def capper_quality_ok(cap, now, pick=None, stats=None):
    """Keep unless all-time or year dollar PnL is negative, month dollar PnL is not positive, or there are no bets in 7 days.

    If a needed field is missing, keep the capper and count them on stats['missing*'].
    """
    cap = cap or {}
    stats = stats if stats is not None else {}
    nick = nick_key(cap.get("nickname") or (pick or {}).get("nickname") or (pick or {}).get("name") or "")

    def miss(key):
        seen = stats.setdefault("_seen_" + key, set())
        if nick and nick.lower() in seen:
            return
        if nick:
            seen.add(nick.lower())
        stats[key] = stats.get(key, 0) + 1

    # Dollar PnL only — never W-L or graded-record profit.
    pnl = _quality_num(cap.get("pnl"))
    year = _quality_num(cap.get("yearlyPnl"))
    if pnl is None and year is None:
        miss("missingAllTime")
    else:
        if pnl is not None and pnl < 0:
            stats["dropped"] = stats.get("dropped", 0) + 1
            stats.setdefault("droppedNames", set()).add(nick)
            return False
        if year is not None and year < 0:
            stats["dropped"] = stats.get("dropped", 0) + 1
            stats.setdefault("droppedNames", set()).add(nick)
            return False

    month = _quality_num(cap.get("monthlyPnl"))
    if month is None:
        month = _quality_num(cap.get("tape30d"))
    if month is None:
        month = _quality_num(cap.get("closedPnl30"))
    if month is None:
        miss("missingMonth")
    elif month <= 0:
        stats["dropped"] = stats.get("dropped", 0) + 1
        stats.setdefault("droppedNames", set()).add(nick)
        return False

    last = _quality_ts((pick or {}).get("lastTs") or (pick or {}).get("lastSeenTs") or cap.get("lastTs"), now)
    if last is None:
        miss("missingLastBet")
    elif now is not None and last < float(now) - QUALITY_SEVEN_SECS:
        stats["dropped"] = stats.get("dropped", 0) + 1
        stats.setdefault("droppedNames", set()).add(nick)
        return False
    return True


LAST20_MIN_WINS = 6
LAST20_MIN_N = 6
SPORT_MIN_N = 5
MIN_PAYOUT = 1.2
MIN_PAYOUT_SHORT = 1.10  # 83-91¢ Best Capper favorites shown with a Short Price badge
_LAST20_CACHE = None


def last20_rec(cap, pick=None):
    global _LAST20_CACHE
    if _LAST20_CACHE is None:
        try:
            _LAST20_CACHE = last20_map() or {}
        except Exception:
            _LAST20_CACHE = {}
    nick = nick_key((cap or {}).get("nickname") or (pick or {}).get("nickname") or (pick or {}).get("name") or "")
    if not nick:
        return None
    rec = _LAST20_CACHE.get(nick) or _LAST20_CACHE.get(nick.lower())
    if rec:
        return rec
    for k, v in _LAST20_CACHE.items():
        if (k or "").lower() == nick.lower():
            return v
    return None


def capper_form_ok(cap, pick=None, stats=None):
    """Drop a capper with fewer than 6 wins in their last-20 settled picks. Missing last-20: keep."""
    if fsc.is_form_cold((cap or {}).get("form20")):
        if stats is not None:
            stats["droppedForm"] = stats.get("droppedForm", 0) + 1
            stats.setdefault("droppedNames", set()).add(nick_key((cap or {}).get("nickname") or (pick or {}).get("name") or ""))
        return False
    rec = last20_rec(cap, pick)
    if not rec or not rec.get("n"):
        return True
    if rec.get("n", 0) >= LAST20_MIN_N and rec.get("w", 0) < LAST20_MIN_WINS:
        if stats is not None:
            stats["droppedForm"] = stats.get("droppedForm", 0) + 1
            stats.setdefault("droppedNames", set()).add(nick_key((cap or {}).get("nickname") or (pick or {}).get("name") or ""))
        return False
    return True


def _sport_rec_for(cap, league):
    sports = (cap or {}).get("sports") or {}
    if not sports:
        return None, False
    fam = lib.sport_family(league or "") or (league or "")
    if not fam:
        return None, True
    rec = sports.get(fam) or sports.get((league or "").upper()) or sports.get(league or "")
    if rec:
        return rec, True
    for k, v in sports.items():
        if (k or "").lower() == fam.lower() or (k or "").lower() == (league or "").lower():
            return v, True
    return None, True


def capper_sport_ok(cap, pick=None, stats=None, league=None):
    """Keep only if this pick is in one of the capper's best sports (positive $ PnL, else W-L). Missing data: keep."""
    lg = league or (pick or {}).get("league") or (pick or {}).get("sport") or ""
    rec, has_map = _sport_rec_for(cap, lg)
    if not has_map:
        return True
    if rec is None:
        n = 0
    else:
        n = rec.get("n") or 0
    if n < SPORT_MIN_N:
        # No reasonable sample in this sport: keep if they have no other best-sport bar, else drop only when a sample exists and failed.
        return True if rec is None else True  # thin sample: keep
    profit = _quality_num(rec.get("profit"))
    if profit is not None:
        ok = profit > 0
    else:
        roi = _quality_num(rec.get("roi"))
        if roi is not None:
            ok = roi > 0
        else:
            ok = (rec.get("w") or 0) > (rec.get("l") or 0)
    if not ok and stats is not None:
        stats["droppedSport"] = stats.get("droppedSport", 0) + 1
        stats.setdefault("droppedNames", set()).add(nick_key((cap or {}).get("nickname") or (pick or {}).get("name") or ""))
    return ok


def is_hedge_book(cap):
    """Ladder / two-sided book (Noel Dec 2): never leads or backs a pick."""
    return bool(((cap or {}).get("hedge") or {}).get("flag"))


def capper_shown_ok(cap, now, pick=None, stats=None, league=None):
    """Quality + last-20 form + best-sport. Used wherever a capper is shown on a pick."""
    if is_hedge_book(cap):
        if stats is not None:
            stats["droppedHedge"] = stats.get("droppedHedge", 0) + 1
            stats.setdefault("droppedNames", set()).add(nick_key((cap or {}).get("nickname") or (pick or {}).get("name") or ""))
        return False
    if not capper_quality_ok(cap, now, pick, stats):
        return False
    if not capper_form_ok(cap, pick, stats):
        return False
    if not capper_sport_ok(cap, pick, stats, league=league or (pick or {}).get("league")):
        return False
    return True


def _pick_payout_value(p):
    if not p:
        return None
    pay = p.get("payout")
    try:
        if pay is not None and float(pay) > 0:
            return float(pay)
    except (TypeError, ValueError):
        pass
    view = p.get("view") or {}
    px = view.get("price")
    if px is None:
        px = p.get("price")
    if not isinstance(px, (int, float)) or not (px > 0):
        return None
    return 1.0 / px


def pick_payout_ok(p):
    """Keep 1.10x+ (83-91¢ is Short Price). Hide heavier favorites under 1.10x, including 100¢ (1.00x) locks. Missing price: keep."""
    if not p:
        return True
    pay = _pick_payout_value(p)
    if pay is None:
        return True
    return pay >= MIN_PAYOUT_SHORT - 1e-12


def is_short_price(p):
    pay = _pick_payout_value(p)
    return pay is not None and (MIN_PAYOUT_SHORT - 1e-12) <= pay < (MIN_PAYOUT - 1e-12)


def tag_short_price(p):
    if p is not None:
        p["shortPrice"] = bool(is_short_price(p))
    return p


def stale6c(p):
    """True when the pick's (already computed) slip is more than 6¢ worse than entry."""
    try:
        slip = p.get("slip")
        return slip is not None and float(slip) > 6
    except (TypeError, ValueError):
        return False


def apply_consistent_slip(p):
    """Set p['slip'] from the shared consistent_slip rule and return it."""
    p["slip"] = consistent_slip(p)
    return p


def classify_hidden_pick(c, p, now, stats=None, check_slip=True):
    """Return a dropReasons key or None if the pick should show."""
    if not is_near_term_pick(p, now):
        tk = (p.get("ticker") or "") + " " + (p.get("bt") or "") + " " + (p.get("league") or "")
        if "NEXTTEAM" in tk.upper() or (p.get("bt") or "") == "Other":
            return "futuresOrHorizon"
        lg = (p.get("league") or "").lower()
        if lg in ("esports", "cs2", "dota2", "lol", "val"):
            return "nonsports"
        return "futuresOrHorizon"
    if not stake_ok(p):
        return "sub1000"
    if check_slip and stale6c(p):
        return "stale6c"
    if not capper_shown_ok(c, now, p, stats):
        return "qualityOrForm"
    if not pick_payout_ok(p):
        return "payoutUnder1.10"
    return None


DROP_COV = {}

def bump_drop(cov, reason):
    cov = cov or DROP_COV
    if not cov:
        return
    reasons = cov.setdefault("dropReasons", {})
    key = reason or "other"
    reasons[key] = reasons.get(key, 0) + 1



def capper_map(cappers):
    out = {}
    for c in cappers or []:
        k = nick_key(c.get("nickname")).lower()
        if k:
            out[k] = c
    return out


def log_quality_stats(log, stats, now=None):
    dropped = stats.get("dropped", 0)
    names = sorted(stats.get("droppedNames") or [])
    miss_n = len(set().union(
        stats.get("_seen_missingAllTime") or [],
        stats.get("_seen_missingMonth") or [],
        stats.get("_seen_missingLastBet") or [],
    ))
    log("quality filter: dropped %d cappers, kept %d with a missing field (all-time/year %d, month %d, last bet %d)%s" % (
        len(names) or dropped,
        miss_n,
        stats.get("missingAllTime") or 0,
        stats.get("missingMonth") or 0,
        stats.get("missingLastBet") or 0,
        (": " + ", ".join(names[:20]) + ("…" if len(names) > 20 else "")) if names else "",
    ))


def follow_fail_reason(cap):
    """Why this capper must not be (or stay) in Best Cappers. None means every gate passed.

    Gates: must appear on an official Kalshi projected-PnL leaderboard
    (weekly, monthly, yearly, or all-time, including sport-specific boards).
    A name passes if they are on an official profit leaderboard, official
    all-time profit is positive, they have no losing reconstructed record,
    and their public trades or open sports picks can be found and tracked.
    Leaderboard earners with no public trades go to Watching — their picks
    cannot be copied. doNotPin is handled by the caller and never re-enters
    (the never-shrink guard also honors it).
    """
    if not is_trackable(cap):
        return "no public positions or posts to track"
    if is_hedge_book(cap):
        return "ladder / two-sided book"
    pnl = official_pnl(cap)
    if is_negative_profit(pnl):
        return "negative profit %s" % signed_k(pnl)
    if not is_positive_profit(pnl):
        return "no official profit"
    g = follow_record(cap) or {}
    w, l, n_raw = graded_wl(g)
    # Use settled W+L as the sample, not a possibly padded grade n.
    n = (w + l) if (w + l) > 0 else n_raw
    if n < MIN_FOLLOW_SAMPLE:
        # Elite model (Dec 1 2026): thin-record earner exception removed.
        return "thin record %d-%d (need n>=%d)" % (w, l, MIN_FOLLOW_SAMPLE)
    if w <= l:
        return "losing or even record %d-%d" % (w, l)
    wr = float(w) / float(n)
    wl = wilson_lower(w, n)
    if n >= MIN_FOLLOW_LARGE_N:
        if wr < MIN_FOLLOW_LARGE_WR:
            return "low-edge record %d-%d (%.1f%% of %d < %.1f%%)" % (w, l, 100 * wr, n, 100 * MIN_FOLLOW_LARGE_WR)
    elif wl < MIN_FOLLOW_WILSON:
        return "low-edge record %d-%d (Wilson %.3f < %.2f)" % (w, l, wl, MIN_FOLLOW_WILSON)
    fw = g.get("formW") if g.get("formW") is not None else cap.get("formW")
    fl = g.get("formL") if g.get("formL") is not None else cap.get("formL")
    try:
        fw_i, fl_i = int(fw or 0), int(fl or 0)
    except (TypeError, ValueError):
        fw_i, fl_i = 0, 0
    if fw is not None and fl is not None and (fw_i + fl_i) >= MIN_FOLLOW_FORM_N and fw_i < fl_i:
        return "recent form collapsing %d-%d" % (fw_i, fl_i)
    return None


def is_thin_proven_earner(cap, pnl, w, l, n):
    """Thin-record exception: official profit-board earner, big official profit, still winning."""
    try:
        big = pnl is not None and float(pnl) >= MIN_THIN_EARNER_PNL
    except (TypeError, ValueError):
        big = False
    return bool(n >= 1 and w > l and l <= MAX_THIN_EARNER_LOSSES and big and on_profit_leaderboard(cap))


def is_trackable(cap):
    """True when public positions or profile posts let us copy this capper's book."""
    if not cap:
        return False
    if cap.get("positionsVisible") or cap.get("postsVisible"):
        return True
    w, l, n = graded_wl(follow_record(cap) or cap.get("graded") or cap.get("gradedAll"))
    if n > 0:
        return True
    if cap.get("picks") or cap.get("followingPicks"):
        return True
    if (cap.get("pickCount") or 0) > 0 or (cap.get("followCount") or 0) > 0:
        return True
    return False


def can_follow(cap):
    return follow_fail_reason(cap) is None


def is_near_term_pick(p, now, horizon_secs=FOLLOW_HORIZON_SECS):
    """True for live or soon-starting sports; false for undated / months-out futures or finished markets."""
    if not p:
        return False
    start = p.get("startTs") or 0
    close = p.get("closeTs") or 0
    view = p.get("view") or {}
    info = {
        "status": p.get("status") or p.get("state") or "",
        "result": p.get("result") or "",
        "start_ts": start,
        "close_ts": close,
        "yes_ask": p.get("yesAsk") if p.get("yesAsk") is not None else view.get("yesAsk"), "yes_bid": p.get("yesBid") if p.get("yesBid") is not None else view.get("yesBid"), "no_bid": p.get("noBid") if p.get("noBid") is not None else view.get("noBid"),
        "no_ask": p.get("noAsk") if p.get("noAsk") is not None else view.get("noAsk"),
        "price": p.get("price") if p.get("price") is not None else view.get("price"),
        "ticker": p.get("ticker") or view.get("ticker"),
        "title": p.get("label") or p.get("backing") or p.get("big") or p.get("game") or "",
        "state": p.get("state") or "",
    }
    done, _why = game_finished(info, now, p.get("league") or "")
    if done:
        return False
    when = start or close or ticker_date_ts(p.get("ticker") or info.get("ticker") or "") or 0
    if not when:
        return False
    if when <= now:
        return True
    return when <= now + horizon_secs


def board_tier_for(cap, people=None):
    """Non-follow badge after an unpin, using stored ranks when the board map is empty."""
    people = dict(people or {})
    nick = nick_key((cap or {}).get("nickname") if isinstance(cap, dict) else cap)
    if isinstance(cap, dict) and nick and nick not in people:
        ranks = cap.get("ranks") or {}
        if ranks.get("Sports"):
            people[nick] = {"ranks": ranks}
        elif ranks:
            people[nick] = {"ranks": {"Sports": ranks}}
    return capper_tier(nick, people)


def clear_follow_flags(row, people=None):
    if not row:
        return row
    row["pinned"] = False
    if is_pin_tag(row.get("tag")):
        row["tag"] = ""
    if is_pin_tag(row.get("tier")):
        row["tier"] = board_tier_for(row, people)
    line = row.get("recordLine") or ""
    if line:
        row["recordLine"] = line.replace(" · My 40", "").replace(" · Top 10", "").replace(" · Following", "")
    return row


def consistent_slip(p):
    """t1146: one slip rule for every pick (live or upcoming, positions or posts).

    Slip = current price on the backed side minus the average entry of the
    backers still on the pick, in cents. Matches the site's Double entry calc,
    so the 6c stale gate applies the same way everywhere. Before, the pick took
    the first backer's slip (posts had none), so multi-capper and live picks
    were uneven.
    """
    px = (p.get("view") or {}).get("price")
    avgs = []
    for b in p.get("backers") or []:
        try:
            a = float(b.get("avg"))
        except (TypeError, ValueError):
            continue
        if a > 0:
            avgs.append(a)
    try:
        px = float(px)
    except (TypeError, ValueError):
        return p.get("slip")
    if not avgs:
        return p.get("slip")
    return round((px - sum(avgs) / len(avgs)) * 100, 1)


def tape_profit_since(trades, nick, now, days):
    """Realized sports-tape profit over a window, from settled public trades only. None if no cycles."""
    cycles = lib.closed_cycles(trades, nick)
    cutoff = int(now) - int(days) * 86400
    use = [c for c in cycles if (c.get("end") or c.get("ts") or 0) >= cutoff]
    if not use:
        return None
    return round(sum(c.get("profit") or 0 for c in use), 2)


def _board_pnl_dollars(rec, period):
    """Sports leaderboard projected_pnl values are already in dollars (not metrics 1/10000 units)."""
    v = (rec.get("pnl") or {}).get(period)
    if v is None:
        return None
    try:
        return round(float(v), 2)
    except Exception:
        return None


def build_capper_row(nick, people, prof, metrics, trades, holdings, picks, now, heavy=False):
    rec = people.get(nick) or {}
    metrics = metrics or {}
    pnl_source = None
    all_time_pnl = lib.usd_units(metrics.get("pnl"))
    if all_time_pnl is not None:
        pnl_source = "kalshi_profile_metrics"
    else:
        all_time_pnl = _board_pnl_dollars(rec, "all_time")
        if all_time_pnl is not None:
            pnl_source = "sports_leaderboard_projected"
    use = grade_from_trades(trades, nick, sports_only=True)
    use_all = grade_from_trades(trades, nick, sports_only=False)
    sports_map, best_at = lib.grade_sports(lib.closed_cycles(trades, nick, sports_only=True))
    tier = capper_tier(nick, people)
    pin = is_pinned(nick)
    if pin:
        tier = PINNED_TAG  # show as Best Cappers; board rank still lives in ranks{}
    age = lib.age_days((prof or {}).get("joined_at"), now)
    sports_ranks_flat = sports_ranks(people, nick)
    profit_ranks = (rec.get("profitRanks") or {})
    on_board = on_profit_leaderboard({"nickname": nick, "profitRanks": profit_ranks, "weeklyPnl": _board_pnl_dollars(rec, "weekly"), "monthlyPnl": _board_pnl_dollars(rec, "monthly"), "yearlyPnl": _board_pnl_dollars(rec, "yearly")}, people)
    volume_usd = lib.usd_units(metrics.get("dollars_traded"))
    return {
        "nickname": nick,
        "profileUrl": "https://kalshi.com/ideas/profiles/" + nick,
        "joinedAt": (prof or {}).get("joined_at") or "",
        "followers": (prof or {}).get("follower_count") or 0,
        "tier": tier,
        "pinned": pin,
        "tag": PINNED_TAG if pin else "",
        "heavy": bool(heavy),
        "ranks": sports_ranks_flat,
        "profitRanks": profit_ranks,
        "onProfitBoard": bool(on_board),
        "pnl": None if all_time_pnl is None else round(all_time_pnl, 2),
        "pnlSource": pnl_source,
        "weeklyPnl": _board_pnl_dollars(rec, "weekly"),
        "monthlyPnl": _board_pnl_dollars(rec, "monthly"),
        "yearlyPnl": _board_pnl_dollars(rec, "yearly"),
        "volumeUsd": None if volume_usd is None else round(volume_usd, 2),
        "tape7d": tape_profit_since(trades, nick, now, 7),
        "tape30d": tape_profit_since(trades, nick, now, 30),
        "ageDays": age,
        "graded": {
            "n": use.get("n") or 0,
            "w": use.get("w") or 0,
            "l": use.get("l") or 0,
            "roi": None if use.get("roi") is None else round(use["roi"], 1),
            "profit": round(use.get("profit") or 0, 2),
            "sample": "full" if (use.get("n") or 0) >= 10 else "small",
        } if use else None,
        "gradedAll": {
            "n": use_all.get("n") or 0,
            "w": use_all.get("w") or 0,
            "l": use_all.get("l") or 0,
            "roi": None if use_all.get("roi") is None else round(use_all["roi"], 1),
            "profit": round(use_all.get("profit") or 0, 2),
            "sample": "full" if (use_all.get("n") or 0) >= 10 else "small",
        } if use_all else None,
        "sports": sports_map or {},
        "bestAt": best_at,
        "recordLine": rec_line(nick, use, all_time_pnl, age, tier, best_at),
        "picks": picks,
        "addedAt": today_pt(now),
    }




_TICKER_DATE_RE = re.compile(r"(?:^|-)(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})(?=[A-Z-]|\b)", re.I)
_MONTH_NUM = {"JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,"JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12}

def ticker_date(tk):
    """Calendar date encoded in a YYMONDD ticker, or None."""
    m = _TICKER_DATE_RE.search(tk or "")
    if not m:
        return None
    try:
        return dt.date(2000 + int(m.group(1)), _MONTH_NUM[m.group(2).upper()], int(m.group(3)))
    except (ValueError, KeyError):
        return None

def ticker_date_ts(tk, hour=13):
    """PT timestamp for a dated ticker when Kalshi omits occurrence_datetime.

    1pm PT is a last-resort slate time (typical NFL window) so $500+ today
    positions are not dropped as undated. Do not invent a start in the past
    morning, which would let decided-price logic hide a pre-kickoff favorite.
    """
    day = ticker_date(tk)
    if not day:
        return None
    return int(dt.datetime(day.year, day.month, day.day, hour, 0, tzinfo=PT).timestamp())

def post_ticker_in_window(tk, now, slack_days=3, ahead_days=45):
    """Skip clearly stale dated tickers before we hydrate (finished weeks ago)."""
    day = ticker_date(tk)
    if not day:
        return True
    today = dt.datetime.fromtimestamp(int(now), PT).date()
    delta = (day - today).days
    return -slack_days <= delta <= ahead_days


def grade_from_closed_holdings(holdings, open_tickers=None):
    """W-L from public closed positions (PnL sign). ROI unknown without cost."""
    open_tickers = {t.lower() for t in (open_tickers or []) if t}
    w = l = n = 0
    profit = 0.0
    for h in holdings or []:
        for mh in h.get("market_holdings") or []:
            tk = (mh.get("market_ticker") or "").lower()
            if tk and tk in open_tickers:
                continue
            pnl = lib.usd_units(mh.get("pnl"))
            if pnl is None:
                continue
            n += 1
            profit += pnl
            if pnl > 0.5:
                w += 1
            elif pnl < -0.5:
                l += 1
    if not n:
        return None
    return {"n": n, "w": w, "l": l, "roi": None, "profit": round(profit, 2), "sample": "positions"}


def grade_from_posts(posts, now=None, form_days=14):
    """W-L and ROI from settled idea/roi profile posts, one row per ticker|side."""
    best = {}
    for p in posts or []:
        tk = p.get("market_ticker") or ""
        side = (p.get("side") or "").lower()
        if not tk or not lib.post_is_settled(p):
            continue
        if lib.is_esports(tk) or not (lib.is_sports_ticker(tk) or tk.upper().startswith("KXMVE")):
            # Keep traditional sports and sports combos; skip non-sports.
            if not (lib.is_sports_ticker(tk) or "SPORT" in (p.get("series_title") or "").upper()):
                if not lib.is_sports_market({}, tk):
                    continue
        key = tk + "|" + side
        prev = best.get(key)
        if not prev or lib.post_created_ts(p) >= lib.post_created_ts(prev):
            best[key] = p
    w = l = n = 0
    profit = 0.0
    cost_sum = 0.0
    form_w = form_l = 0
    cutoff = (int(now) - form_days * 86400) if now else 0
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
        if pnl is None:
            continue
        n += 1
        profit += float(pnl)
        cost_sum += cost
        win = float(pnl) > 0.5
        loss = float(pnl) < -0.5
        if win:
            w += 1
        elif loss:
            l += 1
        ts = lib.post_created_ts(p)
        if cutoff and ts >= cutoff:
            if win:
                form_w += 1
            elif loss:
                form_l += 1
    if not n:
        return None
    roi = (100.0 * profit / cost_sum) if cost_sum else None
    return {
        "n": n, "w": w, "l": l,
        "roi": round(roi, 1) if roi is not None else None,
        "profit": round(profit, 2),
        "sample": "posts",
        "formW": form_w, "formL": form_l,
    }


def picks_from_posts(http, posts, now, mcache, ecache, min_bet=MIN_BET):
    """Open $1,000+ singles / combo sports ideas from profile posts, newest post wins a ticker|side."""
    latest = {}
    for p in posts or []:
        tk = p.get("market_ticker") or ""
        if not tk or lib.post_is_settled(p):
            continue
        if lib.is_esports(tk):
            continue
        cost = lib.post_cost_dollars(p)
        floor = min_bet
        if min_bet and lib.is_combo_ticker(tk):
            floor = max(min_bet, MIN_BET_COMBO)
        if min_bet and (cost is None or cost < floor):
            continue
        if not post_ticker_in_window(tk, now) and not lib.is_combo_ticker(tk):
            continue
        ts = lib.post_created_ts(p)
        dated = bool(_TICKER_DATE_RE.search(tk or "")) or lib.is_combo_ticker(tk)
        if not dated and ts and int(now) - ts > 10 * 86400:
            continue
        side = "Yes" if (p.get("side") or "yes").lower() == "yes" else "No"
        key = tk + "|" + side
        if key not in latest or ts >= lib.post_created_ts(latest[key][0]):
            latest[key] = (p, cost, side)
    out = []
    ordered = sorted(latest.items(), key=lambda kv: -lib.post_created_ts(kv[1][0]))
    for key, (p, cost, side) in ordered[:40]:
        tk = p.get("market_ticker")
        info = lib.hydrate_market(http, tk, mcache, ecache)
        if lib.is_combo_ticker(tk) or info.get("mve_selected_legs"):
            info = enrich_combo(http, info, tk, now, mcache, ecache)
        if not lib.is_sports_market(info, tk):
            continue
        league = info.get("league") or lib.league_of(tk, info.get("category")) or "Sports"
        done, _why = game_finished(info, now, league)
        if done or lib.open_state(info, now) == "final":
            continue
        start_ts = info.get("start_ts") or ticker_date_ts(tk) or 0
        if not is_near_term_pick({"startTs": start_ts, "closeTs": info.get("close_ts") or 0, "league": league, "ticker": tk, "status": info.get("status")}, now):
            continue
        yes_no = side
        ask = info.get("yes_ask") if yes_no == "Yes" else info.get("no_ask")
        payout = p.get("payout_if_win_cents")
        try:
            contracts = float(payout) / 100.0 if payout else None
        except (TypeError, ValueError):
            contracts = None
        entry = (cost / contracts) if contracts else None
        backing = (info.get("yes_sub_title") if yes_no == "Yes" else info.get("no_sub_title")) or p.get("market_title") or info.get("title") or tk
        game = p.get("event_title") or info.get("event_title") or info.get("title") or p.get("event_ticker") or tk
        out.append({
            "ticker": tk,
            "eventTicker": info.get("event_ticker") or p.get("event_ticker") or "",
            "marketTitle": p.get("event_title") or info.get("event_title") or info.get("title") or "",
            "contractTitle": p.get("market_title") or info.get("title") or "",
            "backing": backing,
            "yesNo": yes_no,
            "label": backing,
            "entry": round(entry, 4) if entry is not None else None,
            "price": round(ask, 4) if ask is not None else (round(entry, 4) if entry is not None else None),
            "yesAsk": info.get("yes_ask"), "noAsk": info.get("no_ask"), "yesBid": info.get("yes_bid"), "noBid": info.get("no_bid"),
            "cost": round(cost or 0, 2),
            "contracts": round(contracts, 2) if contracts is not None else None,
            "lastTs": lib.post_created_ts(p) or None,
            "startTs": start_ts or 0,
            "state": "live" if (start_ts and start_ts <= now) else "upcoming",
            "league": league,
            "game": game,
            "bt": bet_type(tk, backing or p.get("market_title") or ""),
            "slip": None,
            "status": info.get("status"),
            "result": info.get("result"),
            "closeTs": info.get("close_ts") or 0,
            "source": "posts",
            "postId": p.get("id"),
        })
        attach_combo_fields(out[-1], info)
    return out


def merge_picks(*groups):
    """Dedupe by ticker|side; prefer positions cost when both sources have the pick."""
    by = {}
    for group, source in groups:
        for p in group or []:
            key = "%s|%s" % (p.get("ticker") or "", p.get("yesNo") or "")
            if not key.strip("|"):
                continue
            cur = by.get(key)
            incoming = dict(p)
            incoming.setdefault("source", source)
            if not cur:
                by[key] = incoming
                continue
            # Keep the larger stake; remember both sources.
            if (incoming.get("cost") or 0) > (cur.get("cost") or 0):
                srcs = sorted({cur.get("source"), incoming.get("source")} - {None})
                incoming["source"] = "+".join(srcs) if len(srcs) > 1 else (incoming.get("source") or cur.get("source"))
                by[key] = incoming
            else:
                srcs = sorted({cur.get("source"), incoming.get("source")} - {None})
                if len(srcs) > 1:
                    cur["source"] = "+".join(srcs)
    return list(by.values())


import threading
SETTLE_CACHE_PATH = os.path.join(DATA_DIR, "settle_cache.json")
SETTLE_CACHE_MAX = 20000
CLOSED_DEEP_PAGES = 30     # closed-position pages (100 each) for a full last-20 on followed cappers
CLOSED_SHALLOW_PAGES = 4
_SETTLE = None
_SETTLE_LOCK = threading.Lock()
_SETTLE_DIRTY = False


def _settle_cache():
    global _SETTLE
    with _SETTLE_LOCK:
        if _SETTLE is None:
            try:
                _SETTLE = load_json(SETTLE_CACHE_PATH, {}) or {}
            except Exception:
                _SETTLE = {}
        return _SETTLE


def settle_lookup(http, ticker):
    """(settle_ts, title) for a settled market; cached on disk because settled markets never change."""
    global _SETTLE_DIRTY
    cache = _settle_cache()
    hit = cache.get(ticker)
    if hit:
        return hit[0], hit[1]
    m = lib.market_quote(http, ticker, {}) or {}
    ts = lib.iso_ts(m.get("settlement_ts")) or lib.iso_ts(m.get("settled_time"))
    if not ts:
        return None
    title = (m.get("title") or m.get("yes_sub_title") or "")[:110]
    with _SETTLE_LOCK:
        cache[ticker] = [ts, title]
        _SETTLE_DIRTY = True
    return ts, title


def save_settle_cache():
    global _SETTLE_DIRTY
    if _SETTLE is None or not _SETTLE_DIRTY:
        return
    with _SETTLE_LOCK:
        items = _SETTLE
        if len(items) > SETTLE_CACHE_MAX:
            keep = sorted(items.items(), key=lambda kv: kv[1][0], reverse=True)[:SETTLE_CACHE_MAX]
            items = dict(keep)
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SETTLE_CACHE_PATH, "w") as f:
            json.dump(items, f, separators=(",", ":"))
            f.write("\n")
        _SETTLE_DIRTY = False


def inspect_visible(http, nick, now, mcache, ecache, people, log, trades_pages=80, old=None, need_tickers=None):
    """Return ('active', row) or ('rejected', reason, detail).

    Positions come from the public holdings endpoint. If that book is hidden,
    profile posts/ideas are used instead (falcon999). Both are used when available.
    """
    vis, _ = lib.holdings_visible(http, nick, limit=5)
    positions_hidden = vis == "hidden"
    if vis not in ("visible", "hidden", None, ""):
        # Empty/failed API response has no visibility_state — do not permanently reject.
        if vis is not None and vis != "":
            raise RuntimeError("holdings visibility unknown (%r)" % (vis,))
    if vis not in ("visible", "hidden"):
        # unknown: try as visible, but don't reject
        positions_hidden = False
    prof = (http.get(f"{lib.SOCIAL}/profile", {"nickname": nick}) or {}).get("social_profile") or {}
    metrics = (http.get(f"{lib.SOCIAL}/profile/metrics", {"nickname": nick}) or {}).get("metrics") or {}
    holdings, trades, closed_holdings = [], [], []
    _deep = False
    _closed_more = False
    if not positions_hidden:
        vis2, holdings = lib.paginate_holdings(http, nick)
        if vis2 == "hidden":
            positions_hidden = True
            holdings = []
        else:
            stop_ts = now - lib.RECORD_DAYS * 86400
            auto_need = need_tickers
            if auto_need is None and trades_pages is not None and trades_pages <= 20:
                auto_need = set()
                for h in holdings or []:
                    for mh in h.get("market_holdings") or []:
                        tk = mh.get("market_ticker")
                        try:
                            signed = float(mh.get("signed_open_position") or 0)
                        except Exception:
                            signed = 0.0
                        if tk and abs(signed) >= 0.5:
                            auto_need.add(tk)
                if not auto_need:
                    auto_need = None
            vis3, trades = lib.paginate_trades(http, nick, now, stop_ts, max_pages=trades_pages, need_tickers=auto_need)
            if vis3 == "hidden":
                trades = []
            # Closed positions for W-L / form. Kalshi returns them in NO chronological order,
            # so a true last-20 needs the whole history for followed cappers (Dec 3 2026);
            # light follow passes and rotating names keep 4 pages and merge with stored bets.
            _have_bets = bool(((old or {}).get("form20") or {}).get("bets"))
            _deep = is_pinned(nick) and (trades_pages is None or trades_pages > 20 or not _have_bets)
            closed_pages = CLOSED_DEEP_PAGES if _deep else CLOSED_SHALLOW_PAGES
            _cinfo = {}
            _cv, closed_holdings = lib.paginate_holdings(http, nick, closed=True, max_pages=closed_pages, info=_cinfo)
            _closed_more = bool(_cinfo.get("more"))
            if _cv == "hidden":
                closed_holdings = []
    # Profile posts always — this is how hidden books like falcon999 publish picks.
    posts = lib.paginate_timeline(http, nick, max_pages=5 if (trades_pages or 80) <= 20 else 8)
    posts_visible = any((p.get("market_ticker") and (lib.post_cost_dollars(p) or 0) > 0) for p in posts)
    pin = is_pinned(nick)
    if positions_hidden and not posts_visible and not pin:
        return "rejected", "hidden book", "hidden"
    hold_n = sum(len(h.get("market_holdings") or []) for h in holdings or [])
    is_mm, mm_why = lib.mm_flags(trades, nick) if trades else (False, [])
    if is_mm and hold_n >= 25 and not pin:
        return "rejected", "market-maker", "%s; open=%d trades=%d" % (", ".join(mm_why), hold_n, len(trades))
    if (not positions_hidden) and (not has_sports_activity(holdings, trades)) and (not posts_visible) and (not pin):
        return "rejected", "no sports activity", "open=%d trades=%d" % (hold_n, len(trades))
    heavy = bool(is_mm)
    if heavy:
        log("heavy trader kept %s: %s trades=%d open=%d" % (nick, ", ".join(mm_why), len(trades), hold_n))
    inv_map = lib.build_inventory(trades, nick) if trades else {}
    pos_picks = []
    if holdings:
        pos_picks = collect_picks(http, holdings, trades, inv_map, now, mcache, ecache)
        for p in pos_picks:
            p.setdefault("source", "positions")
    post_picks = picks_from_posts(http, posts, now, mcache, ecache, min_bet=MIN_BET) if posts else []
    picks = merge_picks((pos_picks, "positions"), (post_picks, "posts"))
    boardish = pin or on_profit_leaderboard({"nickname": nick, "profitRanks": (people.get(nick) or {}).get("profitRanks"), "pnl": (people.get(nick) or {}).get("pnl")})
    follow = []
    if boardish or pin or posts_visible or (not positions_hidden):
        follow_pos = []
        if holdings:
            follow_pos = collect_picks(http, holdings, trades, inv_map, now, mcache, ecache, min_bet=MIN_BET, window_secs=FOLLOW_HORIZON_SECS, max_entry=None)
            for p in follow_pos:
                p.setdefault("source", "positions")
        follow = merge_picks((follow_pos, "positions"), (post_picks, "posts"))
        follow = [p for p in follow if is_near_term_pick(p, now) and stake_ok(p)]
    row = build_capper_row(nick, people, prof, metrics, trades, holdings, picks, now, heavy=heavy)
    row = merge_preserved_record(row, old)
    # Prefer a fuller closed-position or posts grade when the public tape is thin/hidden.
    open_tks = [mh.get("market_ticker") for h in holdings or [] for mh in (h.get("market_holdings") or [])]
    pos_grade = grade_from_closed_holdings(closed_holdings, open_tks) if closed_holdings else None
    post_grade = grade_from_posts(posts, now=now)
    chosen = None
    if pos_grade and post_grade:
        # Use the larger sample. Do not copy ROI across sources — posts ROI
        # does not belong on a positions W-L (and vice versa).
        chosen = pos_grade if (pos_grade.get("n") or 0) >= (post_grade.get("n") or 0) else post_grade
    else:
        chosen = pos_grade or post_grade
    if chosen and (_grade_n(chosen) >= _grade_n(row.get("graded")) or not row.get("graded")):
        row["graded"] = chosen
        if not row.get("gradedAll") or _grade_n(chosen) >= _grade_n(row.get("gradedAll")):
            row["gradedAll"] = chosen
        extra = ""
        if chosen.get("roi") is not None:
            extra = "%s%.0f%%" % ("+" if chosen["roi"] >= 0 else "", chosen["roi"])
        row["recordLine"] = rec_line(nick, chosen, row.get("pnl"), None, extra, row.get("bestAt"))
    try:
        _keep = bool(pin or picks or follow)
        if _keep and closed_holdings and not _deep and len(closed_holdings) >= CLOSED_SHALLOW_PAGES * 90 \
                and not ((old or {}).get("form20") or {}).get("bets"):
            # a non-followed book that has a live pick: fetch its full history once so the dots are real
            _cinfo = {}
            _cv2, closed_holdings = lib.paginate_holdings(http, nick, closed=True, max_pages=CLOSED_DEEP_PAGES, info=_cinfo)
            _closed_more = bool(_cinfo.get("more"))
        old_bets = ((old or {}).get("form20") or {}).get("bets")
        fm = fsc.form_from_closed_holdings(closed_holdings, open_tks, now, lookup=lambda tk: settle_lookup(http, tk), old_bets=old_bets, keep_bets=_keep)
        if fm:
            if fm.get("form20"):
                row["form20"] = fm["form20"]
                # history longer than the page cap: the 20 shown are the newest of what we could read
                if _closed_more and (_deep or not old_bets):
                    row["form20"]["partial"] = True
                elif ((old or {}).get("form20") or {}).get("partial"):
                    row["form20"]["partial"] = True
            if fm.get("closedPnl30") is not None:
                row["closedPnl30"] = fm["closedPnl30"]
            if not row.get("sports") and fm.get("sports"):
                row["sports"] = fm["sports"]
        if not row.get("form20") and posts:
            pf = fsc.form_from_posts(posts, old_bets=old_bets, keep_bets=_keep)
            if pf:
                row["form20"] = pf
        if holdings or closed_holdings:
            row["hedge"] = fsc.hedge_profile(holdings, closed_holdings)
    except Exception as e:
        log("form/hedge profile failed %s: %s" % (nick, e))
    row["followingPicks"] = follow
    row["positionsVisible"] = not positions_hidden
    row["postsVisible"] = bool(posts_visible)
    row["openPositions"] = hold_n
    srcs = []
    if row["positionsVisible"]:
        srcs.append("positions")
    if row["postsVisible"]:
        srcs.append("posts")
    row["pickSource"] = "+".join(srcs) if srcs else ("hidden" if positions_hidden else "")
    if positions_hidden and posts_visible:
        row["rejectNote"] = None
        log("posts used for hidden book %s: %d posts, %d open $%d+ singles / $%d+ combos" % (nick, len(posts), len(follow), MIN_BET_SINGLE, MIN_BET_COMBO))
    try:
        import bet_size as _bsz
        _bsz.remember(nick, _bsz.collect_rows(nick=nick, trades=trades, picks=(picks or []) + (follow or []), closed=closed_holdings, posts=posts))
    except Exception:
        pass
    return "active", row, ""



def trial_grade(info, yes_no):
    """Grade a copied pick from Kalshi's official market result. None = still open."""
    result = (info.get("result") or "").strip().lower()
    status = (info.get("status") or "").strip().lower()
    if result in ("void", "scalar_void", "cancelled", "canceled", "refund") or status in ("cancelled", "canceled"):
        return "push"
    if result in ("yes", "no"):
        side = (yes_no or "").strip().lower()
        if side == result:
            return "win"
        if side in ("yes", "no"):
            return "loss"
    return None


def trial_id(nick, ticker, yes_no):
    return "%s|%s|%s" % (nick_key(nick), ticker or "", yes_no or "")



def enrich_follow_cappers(following, live_cappers):
    """Attach official profit, closed grade, and pick source to the Best Cappers roster."""
    by = {nick_key(c.get("nickname")): c for c in (live_cappers or []) if c.get("nickname")}
    for rec in following.get("cappers") or []:
        src = by.get(nick_key(rec.get("nickname")))
        if not src:
            continue
        rec["pnl"] = src.get("pnl")
        rec["pnlSource"] = src.get("pnlSource")
        rec["openPositions"] = src.get("openPositions") if src.get("openPositions") is not None else rec.get("open")
        rec["pickSource"] = src.get("pickSource") or ""
        rec["positionsVisible"] = bool(src.get("positionsVisible"))
        rec["postsVisible"] = bool(src.get("postsVisible"))
        g = src.get("graded") or {}
        rec["roi"] = g.get("roi")
        rec["closedW"] = g.get("w")
        rec["closedL"] = g.get("l")
        rec["closedN"] = g.get("n") or ((g.get("w") or 0) + (g.get("l") or 0))
        rec["formW"] = g.get("formW")
        rec["formL"] = g.get("formL")
        rec["recordLine"] = src.get("recordLine") or rec.get("recordLine")
        rec["profileUrl"] = src.get("profileUrl") or rec.get("profileUrl")
        if src.get("postsVisible") or src.get("positionsVisible") or rec.get("open"):
            rec["hidden"] = False
    def rank(r):
        n = r.get("closedN") or 0
        veteran = 0 if n >= 10 else (1 if n >= 5 else (2 if n else 3))
        wr = (r.get("closedW") or 0) / n if n else -1
        roi = r.get("roi")
        return (veteran, -wr, -n, 1e9 if roi is None else -float(roi), -(r.get("pnl") or 0), (r.get("nickname") or "").lower())
    following["cappers"] = sorted(following.get("cappers") or [], key=rank)
    return following


SCANNER_REC_PATH = os.path.join(DATA_DIR, "scanner_record.json")
COLD_MIN_N = 20  # K1 (Noel Nov 23): 20+ graded scanner picks and net negative -> sorted to the bottom
COLD_EXEMPT = ("falcon999", "bwmarkets")


def _rec_grade(http, row, mcache, log=print):
    """Grade one scanner-record row from Kalshi's official result. Combos lose as soon as a leg loses."""
    try:
        m = lib.market_quote(http, row["ticker"], mcache) or {}
    except Exception as e:
        log("scanner record grade skip %s: %s" % (row.get("ticker"), e))
        return None
    v = trial_grade(m, row.get("side"))
    if v or (row.get("side") or "").lower() != "yes":
        return v
    legs = m.get("mve_selected_legs") or []
    if not legs:
        return None
    done = True
    for lg in legs:
        try:
            lm = lib.market_quote(http, lg.get("market_ticker"), mcache) or {}
        except Exception:
            done = False
            continue
        r = (lm.get("result") or "").lower()
        if r in ("yes", "no"):
            if r != (lg.get("side") or "").lower():
                return "loss"
        else:
            done = False
    return "win" if done else None


REC_GRADE_AFTER_SECS = 9000


def update_scanner_record(http, games, now, mcache, ecache, log=print):
    """Record every $500+ pick the Ranked list can show (first price seen, pre-game only), grade it
    after the game, and keep a per-capper flat-$1 record. Feeds the cold-capper demotion (K1)."""
    led = load_json(SCANNER_REC_PATH, {"note": "", "picks": {}})
    rows = led.setdefault("picks", {})
    added = graded = 0
    for g in games or []:
        for p in g.get("picks") or []:
            st = p.get("startTs") or g.get("startTs") or 0
            if not st or st <= now:
                continue
            view = p.get("view") or {}
            px = view.get("price")
            side = view.get("yesNo") or (p.get("key") or "|").split("|")[-1]
            for b in p.get("backers") or []:
                if (b.get("cost") or 0) < 500 or not b.get("name"):  # grading floor stays $500
                    continue
                rid = "%s|%s" % (nick_key(b.get("name")), p.get("key"))
                if rid in rows:
                    continue
                price = px if isinstance(px, (int, float)) and 0 < px < 1 else b.get("avg")
                rows[rid] = {"capper": b.get("name"), "ticker": p.get("ticker"), "side": side, "price": price,
                             "startTs": st, "firstTs": now, "combo": bool(p.get("isCombo")), "status": "open",
                             "game": g.get("game") or p.get("sub") or "",
                             "label": (p.get("view") or {}).get("backing") or p.get("big") or "",
                             "league": g.get("league") or p.get("league") or ""}
                added += 1
    budget = 60
    # startTs is now the real kickoff (milestones), so wait ~2.5h before polling for a result, oldest first.
    for row in sorted(rows.values(), key=lambda r: r.get("startTs") or 0):
        if row.get("status") != "open" or (row.get("startTs") or 0) > now - REC_GRADE_AFTER_SECS or budget <= 0:
            continue
        budget -= 1
        v = _rec_grade(http, row, mcache, log)
        if v:
            row["status"] = v
            row["gradedTs"] = now
            graded += 1
    stats = {}
    for row in rows.values():
        if row.get("status") not in ("win", "loss"):
            continue
        k = nick_key(row.get("capper"))
        s = stats.setdefault(k, {"name": row.get("capper"), "n": 0, "w": 0, "l": 0, "units": 0.0})
        px = row.get("price") or 0
        s["n"] += 1
        if row["status"] == "win":
            s["w"] += 1
            s["units"] += (1.0 / px - 1.0) if 0 < px < 1 else 0.0
        else:
            s["l"] += 1
            s["units"] -= 1.0
    for k, s in stats.items():
        s["units"] = round(s["units"], 2)
        s["roi"] = round(100.0 * s["units"] / s["n"], 1) if s["n"] else None
        s["cold"] = bool(s["n"] >= COLD_MIN_N and s["units"] < 0 and k.lower() not in COLD_EXEMPT)
    led["note"] = ("Scanner-shown $500+ picks per capper (pre-game, first price seen), graded from official Kalshi results. "
                   "Flat $1 at the first shown price. A capper with %d+ graded picks and negative units is 'cold' and sorts to the bottom of Ranked Picks (falcon999 and BWmarkets exempt)." % COLD_MIN_N)
    led["updatedTs"] = now
    save_json(SCANNER_REC_PATH, led)
    log("scanner record: +%d new, graded %d, total %d, cold %d" % (added, graded, len(rows), sum(1 for s in stats.values() if s["cold"])))
    return {"minN": COLD_MIN_N, "updatedTs": now, "cappers": stats}

# Combo boost (Noel Nov 23): a capper's own settled Kalshi combo (KXMVE) record from public closed holdings.
# Only cappers with COMBO_MIN_N+ settled combos and positive combo $ get a combo boost in the app.
COMBO_REC_PATH = os.path.join(DATA_DIR, "combo_records.json")
COMBO_MIN_N = 30
COMBO_REC_TTL = 12 * 3600


def _combo_record_for(http, nick):
    vis, holds = lib.paginate_holdings(http, nick, closed=True, max_pages=30)
    if vis == "hidden":
        return {"hidden": True, "n": 0, "w": 0, "l": 0, "pnl": 0.0}
    w = l = 0
    pnl = 0.0
    for e in holds or []:
        for m in e.get("market_holdings") or []:
            tk = (m.get("market_ticker") or "").upper()
            if not tk.startswith("KXMVE"):
                continue
            v = (m.get("pnl") or 0) / 10000.0
            if v > 0:
                w += 1
            elif v < 0:
                l += 1
            else:
                continue
            pnl += v
    return {"n": w + l, "w": w, "l": l, "pnl": round(pnl, 2)}


def update_combo_records(http, games, pinned, now, budget=12, log=print):
    led = load_json(COMBO_REC_PATH, {"cappers": {}})
    recs = led.setdefault("cappers", {})
    names = {}
    for g in games or []:
        for p in g.get("picks") or []:
            if not (p.get("isCombo") or lib.is_combo_ticker(p.get("ticker") or "")):
                continue
            for b in p.get("backers") or []:
                if b.get("name"):
                    names[nick_key(b["name"]).lower()] = b["name"]
    for n in pinned_names(pinned):
        names.setdefault(nick_key(n).lower(), n)
    # On combo picks first, then stalest.
    def prio(k):
        r = recs.get(k) or {}
        return (0 if r else -1, r.get("ts") or 0)
    done = 0
    for k in sorted(names, key=prio):
        r = recs.get(k)
        if r and now - (r.get("ts") or 0) < COMBO_REC_TTL:
            continue
        if done >= budget:
            break
        try:
            rec = _combo_record_for(http, names[k])
        except Exception as e:
            log("combo record %s failed: %s" % (names[k], e))
            continue
        rec["name"] = names[k]
        rec["ts"] = now
        rec["boost"] = bool(rec["n"] >= COMBO_MIN_N and rec["pnl"] > 0)
        recs[k] = rec
        done += 1
    led["minN"] = COMBO_MIN_N
    led["updatedTs"] = now
    led["note"] = ("Each capper's settled Kalshi combo record from public closed holdings (W/L by realized P&L). "
                   "Combo boost only when %d+ settled combos and combo P&L is positive." % COMBO_MIN_N)
    save_json(COMBO_REC_PATH, led)
    log("combo records: refreshed %d, total %d, boost %d" % (done, len(recs), sum(1 for r in recs.values() if r.get("boost"))))
    return {"minN": COMBO_MIN_N, "updatedTs": now,
            "cappers": {k: {"name": r.get("name"), "n": r.get("n", 0), "w": r.get("w", 0), "l": r.get("l", 0), "pnl": r.get("pnl", 0), "boost": bool(r.get("boost"))} for k, r in recs.items()}}


def safe_combo_records(http, games, pinned, now, budget=12, log=print):
    try:
        return update_combo_records(http, games, pinned, now, budget, log)
    except Exception as e:
        log("combo records skipped: %s" % e)
        led = load_json(COMBO_REC_PATH, {"cappers": {}})
        return {"minN": COMBO_MIN_N, "updatedTs": led.get("updatedTs") or 0,
                "cappers": {k: {"name": r.get("name"), "n": r.get("n", 0), "w": r.get("w", 0), "l": r.get("l", 0), "pnl": r.get("pnl", 0), "boost": bool(r.get("boost"))} for k, r in (led.get("cappers") or {}).items()}}


def update_trial_ledger(http, open_picks, pinned, hidden, now, mcache, ecache, log=print):
    """Record each followed pick once; grade open ledger rows when Kalshi has a result."""
    ledger = load_json(TRIAL_PATH, {"startedAt": "", "startedTs": 0, "updatedAt": "", "picks": []})
    by_id = {row.get("id"): row for row in (ledger.get("picks") or []) if row.get("id")}
    pinset = {n.lower() for n in pinned_names(pinned)}
    added = 0
    for p in open_picks:
        if nick_key(p.get("nickname")).lower() not in pinset:
            continue
        if not is_near_term_pick(p, now):
            continue
        pid = trial_id(p.get("nickname"), p.get("ticker"), p.get("yesNo"))
        if not p.get("ticker") or pid in by_id:
            continue
        by_id[pid] = {
            "id": pid,
            "nickname": p.get("nickname"),
            "ticker": p.get("ticker"),
            "eventTicker": p.get("eventTicker") or "",
            "game": p.get("game") or "",
            "backing": p.get("backing") or p.get("label") or "",
            "yesNo": p.get("yesNo"),
            "entry": p.get("entry"),
            "price": p.get("price"),
            "cost": p.get("cost"),
            "contracts": p.get("contracts"),
            "startTs": p.get("startTs") or 0,
            "league": p.get("league") or "",
            "bt": p.get("bt") or "",
            "recordedAt": pt(now),
            "recordedTs": now,
            "status": "open",
            "result": None,
            "settledAt": None,
        }
        added += 1
        if not ledger.get("startedAt"):
            ledger["startedAt"] = pt(now)
            ledger["startedTs"] = now
    graded = 0
    for row in by_id.values():
        if (row.get("status") or "open") != "open":
            continue
        tk = row.get("ticker")
        if not tk:
            continue
        try:
            info = lib.hydrate_market(http, tk, mcache, ecache)
        except Exception as e:
            log("trial grade skip %s: %s" % (tk, e))
            continue
        verdict = trial_grade(info, row.get("yesNo"))
        if not verdict:
            continue
        row["status"] = verdict
        row["result"] = info.get("result") or info.get("status")
        row["settledAt"] = pt(now)
        graded += 1
    ledger["picks"] = sorted(by_id.values(), key=lambda r: (r.get("recordedTs") or 0, r.get("id") or ""))
    ledger["updatedAt"] = pt(now)
    save_json(TRIAL_PATH, ledger)
    log("trial ledger: +%d new, graded %d, total %d" % (added, graded, len(ledger["picks"])))

    stats = {}
    def slot(nick):
        k = nick_key(nick)
        if not k:
            return None
        rec = stats.get(k.lower())
        if rec is None:
            rec = {"nickname": k, "w": 0, "l": 0, "p": 0, "n": 0, "hitPct": None, "open": 0, "hidden": nick_key(nick).lower() in hidden}
            stats[k.lower()] = rec
        return rec
    for nick in pinned_names(pinned):
        slot(nick)
    for p in open_picks:
        if nick_key(p.get("nickname")).lower() not in pinset:
            continue
        rec = slot(p.get("nickname"))
        if rec:
            rec["open"] += 1
    # Ledger open rows for a still-followed capper with no current book pick
    # still count as open until graded. Unfollowed names stay in the ledger
    # for history but never re-enter the Best Cappers list.
    open_ids = {trial_id(p.get("nickname"), p.get("ticker"), p.get("yesNo")) for p in open_picks}
    for row in ledger["picks"]:
        if nick_key(row.get("nickname")).lower() not in pinset:
            continue
        rec = slot(row.get("nickname"))
        if not rec:
            continue
        st = row.get("status") or "open"
        if st == "win":
            rec["w"] += 1
        elif st == "loss":
            rec["l"] += 1
        elif st == "push":
            rec["p"] += 1
        elif st == "open" and row.get("id") not in open_ids:
            # Don't count months-out futures as an open Best Cappers pick.
            if is_near_term_pick(row, now):
                rec["open"] += 1
    out = []
    for rec in stats.values():
        rec["n"] = rec["w"] + rec["l"]
        rec["hitPct"] = None if not rec["n"] else round(100.0 * rec["w"] / rec["n"], 1)
        out.append(rec)
    out = [r for r in out if r["nickname"].lower() in pinset]
    out.sort(key=lambda r: (-(r["n"] or 0), -((r["hitPct"] or -1)), r["nickname"].lower()))
    near = [p for p in open_picks if nick_key(p.get("nickname")).lower() in pinset and is_near_term_pick(p, now)]
    open_sorted = sorted(near, key=lambda p: (0 if (p.get("startTs") and p["startTs"] <= now) else 1, p.get("startTs") or 10**12, p.get("nickname") or "", p.get("ticker") or ""))
    return {
        "startedAt": ledger.get("startedAt") or "",
        "startedTs": ledger.get("startedTs") or 0,
        "cappers": out,
        "picks": open_sorted,
        "recorded": len(ledger["picks"]),
        "graded": sum(1 for r in ledger["picks"] if (r.get("status") or "open") in ("win", "loss", "push")),
    }


def upsert_active(active, row):
    nick = row["nickname"]
    rows = active.setdefault("cappers", [])
    for i, existing in enumerate(rows):
        if nick_key(existing.get("nickname")) == nick_key(nick):
            row["addedAt"] = existing.get("addedAt") or row.get("addedAt")
            # Don't persist bulky picks inside the db; data.json carries them.
            stored = {k: v for k, v in row.items() if k not in ("picks", "followingPicks")}
            stored["pickCount"] = len(row.get("picks") or [])
            stored["followCount"] = len(row.get("followingPicks") or [])
            rows[i] = stored
            return
    stored = {k: v for k, v in row.items() if k not in ("picks", "followingPicks")}
    stored["pickCount"] = len(row.get("picks") or [])
    stored["followCount"] = len(row.get("followingPicks") or [])
    rows.append(stored)


def remove_nick(lst, nick):
    k = nick_key(nick)
    return [r for r in lst if nick_key(r.get("nickname")) != k]


def enqueue_new(queue, people, known, n, now, log=print, front=False):
    """Add up to n unseen leaderboard names to the queue. Prefer Sports, then better ranks."""
    def sort_key(nick):
        rec = people.get(nick) or {}
        profit = 0 if (rec.get("profitRanks") or rec.get("pnl")) else 1
        r = sports_ranks(people, nick)
        sports = 0 if r else 1
        best = min([r.get(p) or 9999 for p in BOARD_PERIODS] or [9999])
        # tape/combos names: biggest single print first (was alphabetical), so $1k+ bettors are reviewed first
        return (profit, sports, best, 0 if rec.get("comboBoard") else 1, -float(rec.get("tapeUsd") or 0), nick.lower())
    added, items = [], []
    for nick in sorted(people.keys(), key=sort_key):
        if len(added) >= n:
            break
        if nick in known:
            continue
        src = ", ".join(((people[nick].get("sources") or [])[:3]) or ["leaderboard"])
        items.append({
            "nickname": nick,
            "addedAt": today_pt(now),
            "source": src,
        })
        known.add(nick)
        added.append(nick)
    q = queue.setdefault("cappers", [])
    if front:
        queue["cappers"] = items + q
    else:
        q.extend(items)
    log("queued %d new cappers%s: %s" % (len(added), " (front of queue)" if front and added else "", ", ".join(added) if added else "(none)"))
    return added


def picks_for_slate(c, now=None):
    """Best Cappers public slate uses copyable followed picks ($500+ only) when present.

    Undated and months-out futures are left off — only near-term sports.
    """
    fol = list(c.get("followingPicks") or [])
    use = fol if fol else list(c.get("picks") or [])
    ts = now if now is not None else time.time()
    out = []
    for p in use:
        pp = dict(p)
        apply_consistent_slip(pp)
        if classify_hidden_pick(c, pp, ts):
            continue
        out.append(pp)
    return out


def followed_slate_cappers(cappers, pinned, now=None):
    pinset = {nick_key(n).lower() for n in pinned_names(pinned)}
    rows = []
    for c in cappers or []:
        nick = nick_key(c.get("nickname"))
        if not nick:
            continue
        # Best Cappers plus other official-board names so Ranked can show more qualifying $1,000+ picks.
        if nick.lower() not in pinset and not on_profit_leaderboard(c):
            continue
        rows.append(dict(c, picks=picks_for_slate(c, now=now)))
    return rows



def build_top_cappers_log(cappers, pinned, games, now, limit=100):
    """Top 100 Sports Cappers Log: Best Cappers first, then other sports-board names with official profit."""
    pinset = {nick_key(n).lower() for n in pinned_names(pinned)}
    opens = {}
    for g in games or []:
        for p in g.get("picks") or []:
            for b in p.get("backers") or []:
                n = nick_key(b.get("name") or "")
                if n:
                    opens[n.lower()] = opens.get(n.lower(), 0) + 1
    rows = []
    seen = set()
    def add(c, extra_tags=None):
        nick = nick_key(c.get("nickname"))
        if not nick or nick.lower() in seen:
            return
        seen.add(nick.lower())
        g = c.get("graded") or {}
        w, l = int(g.get("w") or 0), int(g.get("l") or 0)
        n = int(g.get("n") or (w + l) or 0)
        wr = (round(100.0 * w / n, 1) if n else None)
        pnl = c.get("pnl")
        roi = g.get("roi")
        tags = []
        if c.get("pinned") or nick.lower() in pinset or c.get("tier") == PINNED_TAG or c.get("tag") == PINNED_TAG:
            tags.append("Best Capper")
        tags.append("Top 100")
        if extra_tags:
            tags.extend(extra_tags)
        rows.append({
            "rank": 0,
            "nickname": nick,
            "tags": tags,
            "best": "Best Capper" in tags,
            "w": w, "l": l, "n": n,
            "wr": wr,
            "roi": None if roi is None else roi,
            "pnl": None if pnl is None else round(float(pnl), 2),
            "open": opens.get(nick.lower(), 0) or int(c.get("open") or c.get("openPositions") or 0),
            "profile": c.get("profileUrl") or ("https://kalshi.com/ideas/profiles/" + nick),
            "recordLine": c.get("recordLine") or "",
            "sport": (c.get("bestAt") or ""),
        })

    # Best Cappers first (veterans with 20+ graded ahead of thin samples, then PnL).
    best = [c for c in (cappers or []) if (c.get("pinned") or nick_key(c.get("nickname")).lower() in pinset or c.get("tier") == PINNED_TAG or c.get("tag") == PINNED_TAG)]
    def score(c):
        g = c.get("graded") or {}
        n = int(g.get("n") or 0)
        pnl = c.get("pnl") or 0
        return (1 if n >= 20 else 0, float(pnl or 0), n)
    for c in sorted(best, key=score, reverse=True):
        add(c)
    rest = [c for c in (cappers or []) if nick_key(c.get("nickname")).lower() not in seen]
    rest = [c for c in rest if (c.get("pnl") or 0) > 0 and (c.get("tier") in ("Board", "Top 50", PINNED_TAG, "Best Cappers") or on_profit_leaderboard(c))]
    for c in sorted(rest, key=score, reverse=True):
        if len(rows) >= limit:
            break
        add(c)
    rows = rows[:limit]
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return {"updatedAt": pt(now), "count": len(rows), "cappers": rows}


def group_games(cappers, now, log=print):
    by, order, dropped = {}, [], []
    qstats = {}
    attach_capper_last_ts(cappers, now)
    cmap = capper_map(cappers)
    for c in cappers:
        rec = c.get("graded")
        for p in c.get("picks") or []:
            why = classify_hidden_pick(c, p, now, qstats, check_slip=False)
            if why:
                bump_drop(getattr(group_games, "_cov", None), why)
                continue
            tag_short_price(p)
            gid = p.get("eventTicker") or (p.get("game") + "|" + str(p.get("startTs") or 0))
            if gid not in by:
                by[gid] = {
                    "id": gid, "game": p["game"], "league": p["league"],
                    "startTs": p["startTs"] or 0, "start": pt(p["startTs"]) if p["startTs"] else "",
                    "live": bool(p["startTs"] and p["startTs"] <= now), "state": p["state"], "picks": {},
                }
                order.append(gid)
            g = by[gid]
            if p["startTs"] and (not g["startTs"] or p["startTs"] < g["startTs"]):
                g["startTs"] = p["startTs"]
                g["start"] = pt(p["startTs"])
                g["live"] = p["startTs"] <= now
            key = p["ticker"] + "|" + p["yesNo"]
            slot = g["picks"].setdefault(key, {
                "key": key, "ticker": p["ticker"], "eventTicker": p.get("eventTicker") or gid,
                "mid": p["ticker"], "bt": p["bt"], "big": p["label"],
                "sub": p["game"] if p["label"] != p["game"] else p.get("contractTitle") or "",
                "view": {
                    "backing": p["backing"],
                    "marketTitle": p["marketTitle"] or p.get("contractTitle") or p["game"],
                    "outcome": p["backing"], "yesNo": p["yesNo"], "price": p["price"], "ticker": p["ticker"],
                },
                "backers": [], "total": 0, "tags": [], "slip": p.get("slip"),
                "startTs": p["startTs"], "state": p["state"], "status": p.get("status"),
                "result": p.get("result"), "closeTs": p.get("closeTs") or 0,
                "yesAsk": p.get("yesAsk"), "noAsk": p.get("noAsk"), "yesBid": p.get("yesBid"), "noBid": p.get("noBid"),
            })
            # games[] cards used to drop combo legs, which made the site show
            # "Combo · 0 legs" even when following.picks had the full ticket.
            if p.get("isCombo") or p.get("legs") or p.get("comboUrl") or lib.is_combo_ticker(p.get("ticker")):
                slot["isCombo"] = True
                if p.get("legs") and len(p.get("legs") or []) >= len(slot.get("legs") or []):
                    slot["legs"] = p.get("legs")
                if p.get("comboUrl"):
                    slot["comboUrl"] = p.get("comboUrl")
                    if isinstance(slot.get("view"), dict):
                        slot["view"]["comboUrl"] = p.get("comboUrl")
                if p.get("payout") is not None:
                    slot["payout"] = p.get("payout")
            sports = c.get("sports") or {}
            fam = lib.sport_family(p.get("league") or g.get("league") or "")
            srec = sports.get(fam) if fam else None
            slot["backers"].append({
                "name": c["nickname"], "cost": p["cost"], "avg": p.get("entry"),
                "line": rec_line(c["nickname"], rec, c.get("pnl"), None, c["tier"], c.get("bestAt")),
                "rec": {"w": rec["w"], "l": rec["l"], "n": rec["n"]} if rec else None,
                "sportRec": {"w": srec["w"], "l": srec["l"], "n": srec["n"]} if srec else None,
                "bestAt": c.get("bestAt"),
                "pnl": c.get("pnl"),
                "pinned": bool(c.get("pinned") or is_pin_tag(c.get("tier")) or is_pin_tag(c.get("tag"))),
                "lastTs": p.get("lastTs"), "tier": c["tier"],
            })
            slot["total"] = round(sum(b["cost"] for b in slot["backers"]), 2)
            tags = []
            for b in slot["backers"]:
                if b["tier"] not in tags:
                    tags.append(b["tier"])
            slot["tags"] = tags
    games = []
    for gid in order:
        g = by[gid]
        picks = list(g["picks"].values())
        kept = []
        for p in picks:
            info = {
                "status": p.get("status") or p.get("state") or "",
                "result": p.get("result") or "",
                "start_ts": p.get("startTs") or g["startTs"] or 0,
                "close_ts": p.get("closeTs") or 0,
                "yes_ask": p.get("yesAsk"),
                "no_ask": p.get("noAsk"),
                "price": (p.get("view") or {}).get("price"),
                "ticker": p.get("ticker"),
                "title": p.get("big") or g["game"],
                "state": p.get("state") or "",
            }
            done, why = game_finished(info, now, g["league"])
            if done:
                dropped.append("%s · %s (%s)" % (g["game"], p.get("big") or "", why))
                continue
            p["backers"] = [b for b in (p.get("backers") or []) if stake_ok({"cost": b.get("cost"), "isCombo": p.get("isCombo"), "legs": p.get("legs"), "ticker": p.get("ticker"), "bt": p.get("bt"), "comboUrl": p.get("comboUrl")}) and capper_shown_ok(cmap.get(nick_key(b.get("name")).lower()), now, b, qstats, league=g.get("league") or p.get("league"))]
            if not p["backers"] or not pick_payout_ok(p):
                continue
            p["backers"].sort(key=lambda b: -(b.get("cost") or 0))
            p["total"] = round(sum(b.get("cost") or 0 for b in p["backers"]), 2)
            apply_consistent_slip(p)
            if stale6c(p):
                bump_drop(getattr(group_games, "_cov", None), "stale6c")
                continue
            kept.append(p)
        if not kept:
            continue
        g["picks"] = kept
        closes = [p.get("closeTs") or 0 for p in kept if p.get("closeTs")]
        g["closeTs"] = min(closes) if closes else 0
        games.append(g)
    games.sort(key=lambda g: (0 if g["live"] else 1, g["startTs"] or 10**12, g["id"]))
    if dropped:
        log("finished games removed: %d: %s" % (len(dropped), "; ".join(dropped[:12])))
    log_quality_stats(log, qstats, now)
    return games, dropped


def review_queue(http, queue, active, rejected, live_cappers, people, now, mcache, ecache, cov, log=print, limit=None):
    """Move queued names to active or rejected. Returns how many were reviewed this call.

    `limit` caps actual inspects (not cheap already-known skips) so an hourly run can
    review a bounded batch, with leftover names staying on the queue for later hours.
    """
    pending = list(queue.get("cappers") or [])
    leftover = []
    reviewed = 0
    inspected = 0
    for i, item in enumerate(pending):
        if limit is not None and inspected >= limit:
            leftover.extend(pending[i:])
            break
        nick = nick_key(item.get("nickname"))
        if not nick:
            continue
        if nick in rejected_set(rejected) or any(nick_key(r.get("nickname")) == nick for r in active.get("cappers") or []):
            cov["queueReviewed"] += 1
            reviewed += 1
            continue
        try:
            inspected += 1
            verdict = inspect_visible(http, nick, now, mcache, ecache, people, log, trades_pages=80)
        except Exception as e:
            log("queue review failed %s: %s — leaving in queue" % (nick, e))
            leftover.append(item)
            continue
        cov["queueReviewed"] += 1
        reviewed += 1
        if verdict[0] == "rejected":
            _v, reason, detail = verdict
            if is_pinned(nick):
                log("pinned kept (from queue) despite %s (%s): %s" % (reason, nick, detail))
                kept = {"nickname": nick, "pinned": True, "tag": PINNED_TAG, "tier": PINNED_TAG, "addedAt": today_pt(now), "picks": [], "pickCount": 0, "recordLine": nick + " · " + PINNED_TAG}
                upsert_active(active, kept)
                live_cappers.append(kept)
                continue
            reject(rejected, nick, reason, detail, now)
            cov["queueRejected"] += 1
            if reason == "hidden book":
                cov["hiddenRejected"] += 1
            elif reason == "market-maker":
                cov["mmDropped"] += 1
            elif reason == "no sports activity":
                cov["noSportsRejected"] += 1
            log("queue → rejected %s (%s: %s)" % (nick, reason, detail))
            continue
        _v, cap, _ = verdict
        cap["lastChecked"] = int(now)
        upsert_active(active, cap)
        live_cappers.append(cap)
        cov["queueToActive"] += 1
        log("queue → active %s picks=%d" % (nick, len(cap.get("picks") or [])))
    queue["cappers"] = leftover
    cov["queueInspected"] = (cov.get("queueInspected") or 0) + inspected
    return reviewed



def load_previous_payload():
    prev = load_json(DATA_JSON_PATH, {})
    games = prev.get("games") or []
    used_seed = False
    if not games and os.path.exists(CARRY_SEED_PATH):
        seed = load_json(CARRY_SEED_PATH, {})
        # Recover picks wiped by a later empty scan. Only if published data is newer than the seed snapshot.
        if (prev.get("ts") or 0) >= (seed.get("ts") or 0) and (seed.get("games") or seed.get("followingPicks")):
            prev = {
                "scannedAt": seed.get("scannedAt") or prev.get("scannedAt") or "",
                "ts": seed.get("ts") or prev.get("ts") or 0,
                "games": seed.get("games") or [],
                "following": {"picks": seed.get("followingPicks") or [], "cappers": (prev.get("following") or {}).get("cappers") or []},
            }
            used_seed = True
    return prev, used_seed


def finish_info_for_pick(p, http=None, mcache=None, ecache=None):
    view = p.get("view") or {}
    ticker = p.get("ticker") or view.get("ticker")
    yes_no = view.get("yesNo") or p.get("yesNo")
    info = {
        "status": p.get("status") or "",
        "result": p.get("result") or "",
        "start_ts": p.get("startTs") or 0,
        "close_ts": p.get("closeTs") or 0,
        "yes_ask": p.get("yesAsk"),
        "no_ask": p.get("noAsk"),
        "ticker": ticker,
        "title": p.get("big") or p.get("backing") or p.get("label") or p.get("game") or view.get("backing") or "",
    }
    if info["yes_ask"] is None and yes_no == "Yes" and view.get("price") is not None:
        info["yes_ask"] = view.get("price")
    if info["no_ask"] is None and yes_no == "No" and view.get("price") is not None:
        info["no_ask"] = view.get("price")
    if http and ticker:
        try:
            fresh = lib.hydrate_market(http, ticker, mcache if mcache is not None else {}, ecache if ecache is not None else {})
        except Exception:
            fresh = None
        if fresh:
            info["status"] = fresh.get("status") or info["status"]
            info["result"] = fresh.get("result") if fresh.get("result") not in (None, "") else info["result"]
            info["start_ts"] = fresh.get("start_ts") or info["start_ts"]
            info["close_ts"] = fresh.get("close_ts") or info["close_ts"]
            if fresh.get("yes_ask") is not None:
                info["yes_ask"] = fresh.get("yes_ask")
            if fresh.get("no_ask") is not None:
                info["no_ask"] = fresh.get("no_ask")
            info["title"] = fresh.get("title") or info["title"]
            info["_fresh"] = fresh
    return info


def pick_is_finished(p, now, league, http=None, mcache=None, ecache=None):
    info = finish_info_for_pick(p, http, mcache, ecache)
    done, why = game_finished(info, now, league or p.get("league") or "")
    return done, why, info


def _backer_key(name, ticker, yes_no):
    return ((name or "").lower(), ticker or "", yes_no or "")


def _flatten_game_positions(games):
    out = []
    for g in games or []:
        for p in g.get("picks") or []:
            yes_no = (p.get("view") or {}).get("yesNo") or p.get("yesNo") or ""
            ticker = p.get("ticker") or (p.get("view") or {}).get("ticker") or ""
            for b in p.get("backers") or []:
                out.append((g, p, b, _backer_key(b.get("name"), ticker, yes_no)))
    return out


def carry_forward_games(new_games, prev, now, http, mcache, ecache, log=print, pinned=None):
    """Keep still-open picks from the previous (or recovered) data.json.

    Fresh rows from this scan win. Positions no longer visible stay, marked
    Last seen <time> PT, until the usual finished-game rules drop them.
    When pinned is provided, only Best Cappers backers are carried — tape-only names stay off the slate.
    """
    pinset = {nick_key(n).lower() for n in pinned_names(pinned)} if pinned is not None else None
    seen = set()
    for g, p, b, key in _flatten_game_positions(new_games):
        seen.add(key)
    carried = 0
    dropped = []
    by_id = {g.get("id"): g for g in new_games}
    order = [g.get("id") for g in new_games]
    prev_at = prev.get("scannedAt") or ""
    for g, p, b, key in _flatten_game_positions(prev.get("games") or []):
        if pinset is not None and nick_key(b.get("name") or "").lower() not in pinset:
            continue
        if key in seen:
            continue
        league = g.get("league") or p.get("league") or ""
        start_ts = p.get("startTs") or g.get("startTs") or 0
        if start_ts and start_ts > now + WINDOW_SECS:
            continue
        done, why, info = pick_is_finished(p, now, league, http, mcache, ecache)
        if done:
            dropped.append("%s / %s (%s)" % (g.get("game") or p.get("ticker"), b.get("name") or "", why))
            continue
        bb = dict(b)
        if not bb.get("lastSeen"):
            bb["lastSeen"] = prev_at or pt(prev.get("ts") or now)
            if prev.get("ts"):
                bb["lastSeenTs"] = prev.get("ts")
        # refresh start/live/price on the pick slot from hydrate when we have it
        pp = dict(p)
        if info.get("start_ts"):
            pp["startTs"] = info["start_ts"]
        if info.get("_fresh") and (pp.get("view") or {}).get("yesNo") == "Yes" and info.get("yes_ask") is not None:
            view = dict(pp.get("view") or {})
            view["price"] = info["yes_ask"]
            pp["view"] = view
        elif info.get("_fresh") and (pp.get("view") or {}).get("yesNo") == "No" and info.get("no_ask") is not None:
            view = dict(pp.get("view") or {})
            view["price"] = info["no_ask"]
            pp["view"] = view
        if start_ts and start_ts <= now:
            pp["state"] = "live"
        gid = g.get("id") or (pp.get("eventTicker") or (g.get("game") + "|" + str(start_ts or 0)))
        if gid not in by_id:
            ng = {
                "id": gid,
                "game": g.get("game") or pp.get("game") or gid,
                "league": league or "Sports",
                "startTs": start_ts or 0,
                "start": g.get("start") or (pt(start_ts) if start_ts else ""),
                "live": bool(start_ts and start_ts <= now),
                "state": "live" if (start_ts and start_ts <= now) else (g.get("state") or "upcoming"),
                "picks": [],
            }
            by_id[gid] = ng
            order.append(gid)
        host = by_id[gid]
        if start_ts and start_ts <= now:
            host["live"] = True
            host["state"] = "live"
        pkey = pp.get("key") or ("%s|%s" % (pp.get("ticker") or "", (pp.get("view") or {}).get("yesNo") or ""))
        slot = None
        for existing in host["picks"]:
            if existing.get("key") == pkey:
                slot = existing
                break
        if slot is None:
            slot = {k: v for k, v in pp.items() if k != "backers"}
            slot["backers"] = []
            slot["key"] = pkey
            host["picks"].append(slot)
        slot["backers"].append(bb)
        slot["total"] = round(sum((x.get("cost") or 0) for x in slot["backers"]), 2)
        tags = []
        for x in slot["backers"]:
            if x.get("tier") and x["tier"] not in tags:
                tags.append(x["tier"])
        slot["tags"] = tags
        seen.add(key)
        carried += 1
    games = [by_id[i] for i in order if i in by_id and (by_id[i].get("picks") or [])]
    games.sort(key=lambda g: (0 if g.get("live") else 1, g.get("startTs") or 10**12, g.get("id") or ""))
    if carried or dropped:
        log("carry-forward: kept %d hidden/prior positions, dropped %d finished%s" % (
            carried, len(dropped), (": " + "; ".join(dropped[:8])) if dropped else ""))
    return games, carried, dropped


def carry_forward_following(new_picks, prev, now, http, mcache, ecache, log=print, pinned=None):
    """Same carry rules for Best Cappers display picks. Does not write the trial ledger.

    Only still-followed, near-term sports picks are kept. Unfollowed books and
    months-out futures are dropped from the display list.
    """
    def fid(p):
        return _backer_key(p.get("nickname"), p.get("ticker"), p.get("yesNo"))
    pinset = {n.lower() for n in pinned_names(pinned)} if pinned is not None else None
    prev_caps = capper_map(((prev or {}).get("cappers") if isinstance(prev, dict) else None) or [])
    def allowed(p):
        if pinset is not None and nick_key(p.get("nickname")).lower() not in pinset:
            return False
        pp = dict(p)
        apply_consistent_slip(pp)
        cap = prev_caps.get(nick_key(p.get("nickname")).lower())
        why = classify_hidden_pick(cap, pp, now) if cap is not None else (
            "sub1000" if not stake_ok(pp) else ("futuresOrHorizon" if not is_near_term_pick(pp, now) else ("stale6c" if stale6c(pp) else None))
        )
        if cap is None:
            # Still-followed books not in prev capper map: keep the prior near-term + stake + 6¢ checks.
            if why:
                return False
            return True
        return why is None
    seen = {fid(p) for p in (new_picks or []) if allowed(p)}
    out = [p for p in (new_picks or []) if allowed(p)]
    carried = 0
    dropped = 0
    prev_at = prev.get("scannedAt") or ""
    for p in (prev.get("following") or {}).get("picks") or []:
        if fid(p) in seen:
            continue
        if not allowed(p):
            dropped += 1
            continue
        start_ts = p.get("startTs") or 0
        done, why, info = pick_is_finished(p, now, p.get("league") or "", http, mcache, ecache)
        if done:
            dropped += 1
            continue
        if not is_near_term_pick({**p, "startTs": info.get("start_ts") or p.get("startTs") or 0, "closeTs": info.get("close_ts") or p.get("closeTs") or 0}, now):
            dropped += 1
            continue
        pp = dict(p)
        if not pp.get("lastSeen"):
            pp["lastSeen"] = prev_at or pt(prev.get("ts") or now)
            if prev.get("ts"):
                pp["lastSeenTs"] = prev.get("ts")
        if info.get("start_ts"):
            pp["startTs"] = info["start_ts"]
        if info.get("_fresh"):
            if pp.get("yesNo") == "Yes" and info.get("yes_ask") is not None:
                pp["price"] = info["yes_ask"]
                pp["yesAsk"] = info["yes_ask"]
            if info.get("yes_bid") is not None:
                pp["yesBid"] = info.get("yes_bid")
            if info.get("no_bid") is not None:
                pp["noBid"] = info.get("no_bid")
            if info.get("no_ask") is not None:
                pp["noAsk"] = info.get("no_ask")
            if pp.get("yesNo") == "No" and info.get("no_ask") is not None:
                pp["price"] = info["no_ask"]
                pp["noAsk"] = info["no_ask"]
        if (pp.get("startTs") or 0) and pp["startTs"] <= now:
            pp["state"] = "live"
        out.append(pp)
        seen.add(fid(pp))
        carried += 1
    out.sort(key=lambda p: (0 if (p.get("startTs") and p["startTs"] <= now) else 1, p.get("startTs") or 10**12, p.get("nickname") or "", p.get("ticker") or ""))
    if carried or dropped:
        log("carry-forward following: kept %d, dropped %d finished" % (carried, dropped))
    return out, carried, dropped


def collect_pick_ids(games, following_picks=None):
    ids, seen = [], set()
    for g in games or []:
        for p in g.get("picks") or []:
            pid = p.get("key") or "%s|%s" % (p.get("ticker") or "", (p.get("view") or {}).get("yesNo") or "")
            if pid and pid not in seen:
                seen.add(pid)
                ids.append(pid)
    for p in following_picks or []:
        gpid = "%s|%s" % (p.get("ticker") or "", p.get("yesNo") or "")
        pid = "%s|%s|%s" % (p.get("nickname") or "", p.get("ticker") or "", p.get("yesNo") or "")
        if gpid in seen or pid in seen:
            continue
        if pid.strip("|"):
            seen.add(pid)
            ids.append(pid)
    return ids


def record_scan_history(now, cov, games, following, prev):
    history = load_json(HISTORY_PATH, {"updatedAt": "", "scans": []})
    scans = list(history.get("scans") or [])
    prev_fol = [c.get("nickname") for c in ((prev.get("following") or {}).get("cappers") or []) if c.get("nickname")]
    # Prefer this scan's follow list (after reconcile), not the carried-display-only names.
    fol = [c.get("nickname") for c in (following.get("cappers") or []) if c.get("nickname")]
    new_follows = [n for n in fol if n not in prev_fol]
    open_picks = sum(len(g.get("picks") or []) for g in (games or []))
    entry = {
        "ts": now,
        "at": pt(now),
        "names": cov.get("namesChecked") or 0,
        "newFollows": new_follows,
        "followed": len(fol),
        "target": TARGET_FOLLOW,
        "openPicks": open_picks,
        "ids": collect_pick_ids(games, following.get("picks") or []),
    }
    # Replace an entry with the same ts if the job retried; otherwise prepend.
    scans = [x for x in scans if (x.get("ts") or 0) != now]
    scans.insert(0, entry)
    scans = scans[:HISTORY_KEEP]
    history = {"updatedAt": entry["at"], "scans": scans}
    save_json(HISTORY_PATH, history)
    return scans



def best_capper_nicks(pinned, active=None):
    """Best Cappers: pinned file names, last good follows, and currently pinned active rows."""
    names, seen = [], set()
    def add(n):
        k = nick_key(n)
        kl = k.lower()
        if k and kl not in seen:
            seen.add(kl)
            names.append(k)
    for n in pinned_names(pinned):
        add(n)
    if isinstance(pinned, dict):
        for n in (pinned.get("lastGoodFollows") or []):
            add(n)
    if active:
        for r in active.get("cappers") or []:
            if r.get("pinned") or is_pin_tag(r.get("tag")) or is_pin_tag(r.get("tier")):
                add(r.get("nickname"))
    return names


def _apply_active_verdict(nick, row, verdict, err, now, log, rejected, pinned_hidden, live_cappers, cov):
    """Apply one inspect_visible result. Returns ('keep', stored, live_cap) or ('drop', None, None)."""
    if err is not None:
        log("active refresh failed %s: %s — keeping in active" % (nick, err))
        if is_pinned(nick):
            row = dict(row, pinned=True, tag=PINNED_TAG, tier=row.get("tier") or PINNED_TAG)
        live_cappers.append(dict(row, picks=row.get("picks") or []))
        return "keep", row, None
    if verdict[0] == "rejected":
        _v, reason, detail = verdict
        if is_pinned(nick):
            log("pinned kept in active despite %s (%s): %s" % (reason, nick, detail))
            if reason == "hidden book":
                pinned_hidden.add(nick.lower())
            kept = dict(row, pinned=True, tag=PINNED_TAG, tier=PINNED_TAG, rejectNote="%s: %s" % (reason, detail), picks=[], followingPicks=[], lastChecked=int(now))
            stored = {k: v for k, v in kept.items() if k not in ("picks", "followingPicks")} | {"pickCount": 0, "followCount": 0, "lastChecked": int(now)}
            live_cappers.append(kept)
            return "keep", stored, kept
        reject(rejected, nick, reason, detail, now)
        if reason == "hidden book":
            cov["hiddenRejected"] += 1
        elif reason == "market-maker":
            cov["mmDropped"] += 1
        elif reason == "no sports activity":
            cov["noSportsRejected"] += 1
        log("active → rejected %s (%s: %s)" % (nick, reason, detail))
        return "drop", None, None
    _v, cap, _ = verdict
    cap["addedAt"] = row.get("addedAt") or cap.get("addedAt")
    cap["lastChecked"] = int(now)
    stored = {k: v for k, v in cap.items() if k != "picks"}
    stored["pickCount"] = len(cap.get("picks") or [])
    stored["lastChecked"] = int(now)
    live_cappers.append(cap)
    cov["activeRefreshed"] += 1
    return "keep", stored, cap


def refresh_active_row(http, row, people, now, mcache, ecache, log, rejected, pinned_hidden, live_cappers, cov):
    """Refresh one active-db row. Returns ('keep', stored, live_cap) or ('drop', None, None)."""
    nick = nick_key(row.get("nickname"))
    if not nick:
        return "skip", None, None
    if nick in rejected_set(rejected) and not is_pinned(nick):
        return "drop", None, None
    try:
        pages = 80 if is_pinned(nick) else 20
        verdict = inspect_visible(http, nick, now, mcache, ecache, people, log, trades_pages=pages, old=row)
        err = None
    except Exception as e:
        verdict, err = None, e
    return _apply_active_verdict(nick, row, verdict, err, now, log, rejected, pinned_hidden, live_cappers, cov)


def refresh_active_rows(rows, people, now, log, rejected, pinned_hidden, live_cappers, cov, workers=None):
    """Refresh many active-db rows. Inspects in parallel; applies keep/drop on this thread."""
    prepared = []
    for row in rows:
        nick = nick_key(row.get("nickname"))
        if not nick:
            continue
        if nick in rejected_set(rejected) and not is_pinned(nick):
            continue
        prepared.append(row)
    if not prepared:
        return []
    workers = min(max(1, workers if workers is not None else SCAN_WORKERS), len(prepared))

    def _inspect(row):
        nick = nick_key(row.get("nickname"))
        local_http = lib.Http()
        pages = 80 if is_pinned(nick) else 20
        try:
            verdict = inspect_visible(local_http, nick, now, {}, {}, people, log, trades_pages=pages, old=row)
            return nick, row, verdict, None, local_http.calls, local_http.retries_429
        except Exception as e:
            return nick, row, None, e, local_http.calls, local_http.retries_429

    if workers <= 1 or len(prepared) == 1:
        results = [_inspect(row) for row in prepared]
    else:
        results = [None] * len(prepared)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_inspect, row): i for i, row in enumerate(prepared)}
            for fut in as_completed(futs):
                results[futs[fut]] = fut.result()

    out = []
    for nick, row, verdict, err, calls, retries in results:
        cov["calls"] = (cov.get("calls") or 0) + (calls or 0)
        cov["retries429"] = (cov.get("retries429") or 0) + (retries or 0)
        status, stored, cap = _apply_active_verdict(nick, row, verdict, err, now, log, rejected, pinned_hidden, live_cappers, cov)
        out.append((nick, status, stored, cap))
    return out


def build(now=None, log=print):
    now = int(now or time.time())
    t0 = time.time()
    prev, used_carry_seed = load_previous_payload()
    http = lib.Http()
    active, queue, rejected = load_dbs()
    pinned = load_pinned_file()
    merge_dropin_pins(pinned, log)
    apply_pins(active, queue, rejected, pinned, now, log)
    save_pinned_file(pinned, now)
    save_dbs(active, queue, rejected, now)
    people, board_cov = fetch_all_boards(http, log)
    tape_new = fetch_sports_tape_names(http, people, log, pages_per_series=TAPE_PAGES_PER_SERIES)
    tape_new += fetch_combo_board_names(http, people, log)
    mcache, ecache = {}, {}
    cov = {
        "boards": {k: v for k, v in board_cov.items() if v},
        "leaderboardNames": len(people),
        "tapeNewNames": tape_new,
        "activeRefreshed": 0,
        "queueReviewed": 0,
        "queueToActive": 0,
        "queueRejected": 0,
        "queuedNew": 0,
        "mmDropped": 0,
        "hiddenRejected": 0,
        "noSportsRejected": 0,
        "shown": 0,
        "picks": 0,
        "games": 0,
        "dropReasons": {
            "sub1000": 0,
            "futuresOrHorizon": 0,
            "nonsports": 0,
            "payoutUnder1.10": 0,
            "stale6c": 0,
            "qualityOrForm": 0,
            "other": 0,
        },
        "finishedDropped": 0,
        "finishedNames": [],
        "calls": 0,
        "retries429": 0,
        "secs": 0,
        "minBet": MIN_BET_SINGLE,
        "minBetCombo": MIN_BET_COMBO,
    }
    live_cappers = []
    pinned_hidden = set()
    global DROP_COV
    DROP_COV = cov

    # Full scan: always refresh Best Cappers, then spend a
    # bounded candidate batch on NEW / unreviewed official-board + sports-tape names first,
    # then leftover queue, then the oldest-checked non-followed actives. Unrefreshed actives
    # are carried forward. Target ~5–15 min instead of refreshing all ~992 actives (~54 min).
    still_by = {}
    for row in list(active.get("cappers") or []):
        nick = nick_key(row.get("nickname"))
        if not nick:
            continue
        if nick in rejected_set(rejected) and not is_pinned(nick):
            continue
        still_by[nick_key(nick)] = row

    best_nicks = best_capper_nicks(pinned, active)
    best_set = {nick_key(n).lower() for n in best_nicks}
    for nick in best_nicks:
        k = nick_key(nick)
        if k not in still_by:
            still_by[k] = {"nickname": nick, "pinned": True, "tag": PINNED_TAG, "tier": PINNED_TAG, "addedAt": today_pt(now)}

    # 1) Always refresh Best Cappers (parallel; the 5-min follow-check path is unchanged).
    phase1_rows = [still_by.get(nick_key(nick)) or {"nickname": nick} for nick in best_nicks]
    for nick, status, stored, _cap in refresh_active_rows(phase1_rows, people, now, log, rejected, pinned_hidden, live_cappers, cov):
        k = nick_key(nick)
        if status == "keep" and stored is not None:
            still_by[k] = stored
        elif status == "drop":
            still_by.pop(k, None)
    active["cappers"] = list(still_by.values())
    save_dbs(active, queue, rejected, now)
    log("phase 1: refreshed %d Best Cappers (activeRefreshed=%d)" % (len(best_nicks), cov["activeRefreshed"]))

    # 2) Discover first: enqueue new official-board / tape names at the FRONT of the queue
    # so they are reviewed this scan, ahead of leftover older queue names and rotating actives.
    known = known_nicks(active, queue, rejected)
    added = enqueue_new(queue, people, known, NEW_PER_SCAN, now, log, front=True)
    cov["queuedNew"] = len(added)
    save_dbs(active, queue, rejected, now)

    batch = HOURLY_CANDIDATE_BATCH
    review_queue(http, queue, active, rejected, live_cappers, people, now, mcache, ecache, cov, log, limit=batch)
    save_dbs(active, queue, rejected, now)
    queue_inspected = cov.get("queueInspected") or 0
    log("phase 2: reviewed %d queue (%d inspected, %d active, %d rejected); %d new names were queued first" % (
        cov["queueReviewed"], queue_inspected, cov["queueToActive"], cov["queueRejected"], len(added)))

    # Sync actives created by queue review, then spend leftover batch on oldest-checked non-followed actives.
    for row in active.get("cappers") or []:
        n = nick_key(row.get("nickname"))
        if n:
            still_by[n] = row
    # Drop rejected (non-pinned) that review/refresh may have moved out.
    rej = rejected_set(rejected)
    for n in list(still_by):
        if n in rej and not is_pinned(n):
            still_by.pop(n, None)

    rotate_budget = max(0, batch - queue_inspected)
    cov["candidateBatch"] = batch
    cov["queueInspected"] = queue_inspected
    cov["rotateBudget"] = rotate_budget
    rotated = 0
    if rotate_budget:
        rot_candidates = []
        for row in still_by.values():
            n = nick_key(row.get("nickname"))
            if not n or n.lower() in best_set:
                continue
            if (row.get("lastChecked") or 0) == int(now):
                continue
            rot_candidates.append(row)
        rot_candidates.sort(key=lambda r: (r.get("lastChecked") or 0, (r.get("nickname") or "").lower()))
        rot_rows = rot_candidates[:rotate_budget]
        for nick, status, stored, _cap in refresh_active_rows(rot_rows, people, now, log, rejected, pinned_hidden, live_cappers, cov):
            k = nick_key(nick)
            if status == "keep" and stored is not None:
                still_by[k] = stored
            elif status == "drop":
                still_by.pop(k, None)
            rotated += 1
        # Re-drop any newly rejected
        rej = rejected_set(rejected)
        for n in list(still_by):
            if n in rej and not is_pinned(n):
                still_by.pop(n, None)
    cov["rotatedActives"] = rotated
    active["cappers"] = list(still_by.values())
    save_dbs(active, queue, rejected, now)
    carried = sum(1 for r in still_by.values() if (r.get("lastChecked") or 0) != int(now))
    cov["carriedUnrefreshed"] = carried
    cov["fillRounds"] = 0
    cov["namesChecked"] = (cov.get("activeRefreshed") or 0) + (cov.get("queueInspected") or 0)
    cov["newPerScan"] = NEW_PER_SCAN
    cov["reviewNew"] = bool(REVIEW_NEW)
    log("scan batch: Best Cappers %d, new/queue inspected %d (queued new %d), rotated actives %d, carried unrefreshed %d (budget %d)" % (
        len(best_nicks), queue_inspected, len(added), rotated, carried, batch))

    # Manual REVIEW_NEW=1 can finish the rest of the queue in this run (not used by the scheduled cron).
    if REVIEW_NEW and (queue.get("cappers") or []):
        log("REVIEW_NEW: reviewing remaining %d queued names in this run" % len(queue.get("cappers") or []))
        review_queue(http, queue, active, rejected, live_cappers, people, now, mcache, ecache, cov, log, limit=None)
        save_dbs(active, queue, rejected, now)
        for row in active.get("cappers") or []:
            n = nick_key(row.get("nickname"))
            if n:
                still_by[n] = row
        active["cappers"] = list(still_by.values())
        save_dbs(active, queue, rejected, now)
        known = known_nicks(active, queue, rejected)
        leftover = enqueue_new(queue, people, known, NEW_PER_SCAN_DEFAULT, now, log, front=False)
        cov["queuedNextHour"] = len(leftover)
        save_dbs(active, queue, rejected, now)
        cov["namesChecked"] = (cov.get("activeRefreshed") or 0) + (cov.get("queueInspected") or 0)

    # Dedup live cappers (active refresh + newly activated)
    byn = {}
    for c in live_cappers:
        byn[nick_key(c["nickname"])] = c
    # Any active db member we failed to refresh still appears on the Cappers tab, no invented picks.
    # Keep their last published following picks so a missed refresh cannot wipe $500+ copies.
    live_names = set(byn)
    prev_follow = {}
    for p in ((prev.get("following") or {}).get("picks") or []):
        nk = nick_key(p.get("nickname"))
        if nk:
            prev_follow.setdefault(nk, []).append(p)
    for row in active.get("cappers") or []:
        n = nick_key(row.get("nickname"))
        if n and n not in live_names:
            byn[n] = dict(row, picks=[], followingPicks=list(prev_follow.get(n) or []))
    cappers = list(byn.values())

    # Ranked / Coming Up are built after reconcile so they only include Best Cappers picks.
    games, dropped = [], []
    cov["calls"] = (cov.get("calls") or 0) + http.calls
    cov["retries429"] = (cov.get("retries429") or 0) + http.retries_429
    cov["secs"] = round(time.time() - t0, 1)
    cov["dbActive"] = len(active.get("cappers") or [])
    cov["dbQueue"] = len(queue.get("cappers") or [])
    cov["dbRejected"] = len(rejected.get("cappers") or [])
    cov["dbPinned"] = sum(1 for r in (active.get("cappers") or []) if r.get("pinned") or is_pin_tag(r.get("tag")) or is_pin_tag(r.get("tier")))

    def cap_key(c):
        pin_n = 0 if (c.get("pinned") or is_pin_tag(c.get("tier"))) else 1
        g = c.get("graded") or {"w": 0, "l": 0, "n": 0}
        n = (g.get("w") or 0) + (g.get("l") or 0) or (g.get("n") or 0)
        wr = (g.get("w") or 0) / n if n else -1
        veteran = 0 if n >= 10 else (1 if n >= 5 else (2 if n else 3))
        roi = g.get("roi")
        roi_n = -(float(roi)) if roi is not None else 1e9
        return (pin_n, veteran, -wr, -n, roi_n, -(c.get("pnl") or 0), (c.get("nickname") or "").lower())
    # Refresh the follow list from this scan's full W-L, then copy their open picks.
    # Discovery (queue + NEW_PER_SCAN new) already ran above and never stops at TARGET_FOLLOW.
    pinned = reconcile_follow_list(active, pinned, cappers, people, now, log, rotate=bool(people))
    save_dbs(active, queue, rejected, now)
    games, dropped = group_games(followed_slate_cappers(cappers, pinned), now, log)
    games, carried_n, carried_dropped = carry_forward_games(games, prev, now, http, mcache, ecache, log, pinned=pinned)
    dropped = list(dropped) + list(carried_dropped)
    cov["carriedPicks"] = carried_n
    cov["carriedDropped"] = len(carried_dropped)
    cov["finishedDropped"] = len(dropped)
    cov["finishedNames"] = dropped
    cov["shown"] = sum(1 for c in followed_slate_cappers(cappers, pinned) if c.get("picks"))
    cov["picks"] = sum(len(g["picks"]) for g in games)
    cov["games"] = len(games)
    following_open = []
    for c in cappers:
        if not (c.get("pinned") or is_pinned(c.get("nickname"), pinned)):
            continue
        for p in c.get("followingPicks") or []:
            why = classify_hidden_pick(c, p, now)
            if why:
                bump_drop(None, why)
                continue
            tag_short_price(p)
            following_open.append(dict(p, nickname=c.get("nickname"), recordLine=c.get("recordLine") or c.get("nickname"), tier=c.get("tier") or PINNED_TAG, source=p.get("source")))
    following = update_trial_ledger(http, following_open, pinned, pinned_hidden, now, mcache, ecache, log)
    following = enrich_follow_cappers(following, cappers)
    following = attach_capper_database(following, cappers, pinned, now)
    # Carry previous Best Cappers *display* picks only. The trial ledger is already persisted and was
    # updated solely from this scan's visible followed positions.
    follow_picks, carried_follow, dropped_follow = carry_forward_following(following.get("picks") or [], prev, now, http, mcache, ecache, log, pinned=pinned)
    following["picks"] = follow_picks
    cov["carriedFollowPicks"] = carried_follow
    cov["carriedFollowDropped"] = dropped_follow
    cov["followingOpen"] = len(following.get("picks") or [])
    cov["followingCappers"] = len(following.get("cappers") or [])
    cov["trialRecorded"] = following.get("recorded") or 0
    cov["trialGraded"] = following.get("graded") or 0

    pub_cappers = []
    for c in cappers:
        if not (c.get("pinned") or is_pinned(c.get("nickname"), pinned) or is_trackable(c)):
            continue
        pub_cappers.append({k: v for k, v in c.items() if k not in ("picks", "followingPicks")} | {"pickCount": len(c.get("picks") or []), "followCount": len(c.get("followingPicks") or [])})
    pub_cappers.sort(key=cap_key)

    payload = {
        "scannedAt": pt(now),
        "ts": now,
        "source": {
            "note": "Kalshi public social + trade APIs. No official profit time series and no 30-day leaderboard exist; monthly Sports projected P&L is the stand-in for a 30-day window, weekly for 7 days. All-time profit is the profile metrics PnL (never invented). 7d/30d sports-tape profit is reconstructed only from settled public sports trades. Names come from Sports, Politics, Economics, Crypto and Mentions boards (all-time, monthly, weekly, yearly; projected PnL and volume, top 100) plus traders seen on active traditional-sports series tapes. Picks are traditional sports singles and sports combos only — esports is excluded. Hidden books, market makers, and traders with no traditional-sports activity are rejected and never rechecked, except followed Best Cappers, who stay in the active db. Visible sports traders stay in the active db even with no open pick today. Open picks come from public positions and, when the book is hidden, from public profile posts/ideas. Closed-position or settled-post W–L, ROI, and official profile-metrics profit are shown. The page lists only cappers whose positions or posts we can actually view — the watching pool is not displayed. Best Cappers is a persistent good-only database (target 200), reranked about every 5 minutes by closed-position grade, veterans first. If fewer than 200 qualify, the true count is shown. Near-term traditional-sports picks (starting within 30 days; long-dated futures are excluded) are copied when that capper’s total stake on that side of that market is at least $1,000 for a single or a combo. They are graded from official Kalshi results after settlement. New viewable cappers are still discovered every half hour. Negative official profit is added to doNotPin and can never re-enter. W-L is never invented.",
            "periodUsed": "monthly (no 30-day board exists)",
            "coverage": cov,
            "db": {
                "active": cov["dbActive"],
                "queue": cov["dbQueue"],
                "rejected": cov["dbRejected"],
                "pinned": cov["dbPinned"],
            },
        },
        "cappers": pub_cappers,
        "games": games,
        "following": following,
        "topCappers": build_top_cappers_log(cappers, pinned, games, now),
        "scanHistory": record_scan_history(now, cov, games, following, prev),
        "scannerRecord": update_scanner_record(http, games, now, mcache, ecache, log),
        "comboRecords": safe_combo_records(http, games, pinned, now, 12, log),
    }
    if used_carry_seed and os.path.exists(CARRY_SEED_PATH):
        try:
            os.remove(CARRY_SEED_PATH)
            log("removed one-shot carry_seed.json after recovery")
        except OSError as e:
            log("could not remove carry_seed.json: %s" % e)
    log(
        "scan active {dbActive} queue {dbQueue} rejected {dbRejected} shown {shown} "
        "picks {picks} games {games} follow {followingOpen} trial {trialRecorded} "
        "finished {finishedDropped} calls {calls} 429s {retries429} secs {secs}".format(**cov)
    )
    return payload




def significant_trial():
    """Ledger identity + grades only. Ignore updatedAt, which is rewritten every run."""
    ledger = load_json(TRIAL_PATH, {"picks": []})
    return tuple(sorted(
        (
            r.get("id") or "",
            r.get("status") or "",
            r.get("result") or "",
            r.get("settledAt") or "",
            r.get("recordedTs") or 0,
        )
        for r in (ledger.get("picks") or [])
    ))


def significant_state(data):
    """Compare picks, lastTs, follows, and the trial ledger — ignore live prices and clock fields."""
    rows = []
    for g in data.get("games") or []:
        for p in g.get("picks") or []:
            backs = tuple(sorted(
                (
                    (b.get("name") or ""),
                    b.get("lastTs"),
                    b.get("lastSeen") or "",
                    round(float(b.get("cost") or 0), 2),
                    None if b.get("avg") is None else round(float(b["avg"]), 4),
                )
                for b in (p.get("backers") or [])
            ))
            rows.append((p.get("key") or "", p.get("startTs") or 0, p.get("state") or "", backs))
    fol = tuple(sorted(
        (
            (p.get("nickname") or ""),
            p.get("ticker") or "",
            p.get("yesNo") or "",
            p.get("lastTs"),
            p.get("lastSeen") or "",
            p.get("startTs") or 0,
        )
        for p in ((data.get("following") or {}).get("picks") or [])
    ))
    followed = tuple(sorted((c.get("nickname") or "") for c in ((data.get("following") or {}).get("cappers") or [])))
    rec = ((data.get("following") or {}).get("recorded") or 0, (data.get("following") or {}).get("graded") or 0)
    return (tuple(sorted(rows)), fol, followed, rec)


def _row_record(cap):
    best = (0, 0, 0.0)
    for key in ("gradedAll", "graded"):
        g = (cap or {}).get(key) or {}
        w, l = int(g.get("w") or 0), int(g.get("l") or 0)
        if w + l >= best[0] + best[1]:
            best = (w, l, g.get("profit"))
    return best


def is_elite_row(cap):
    """Same elite rule as the page (split_policy.is_elite), minus hot/ladder which only ever remove."""
    w, l, profit = _row_record(cap)
    pnl = (cap or {}).get("pnl")
    try:
        return split_policy.is_elite(w, l, pnl, profit)
    except Exception:
        return False


def light_follow_names(names, prev_caps, active, prev=None):
    """Elite followed cappers plus any followed book with an open pick in the last payload.

    The page only shows a pick when an elite capper backs it, so a non-elite book
    with no open pick cannot change what is shown. Full scans refresh everyone.
    """
    by_active = {nick_key(r.get("nickname")): r for r in (active.get("cappers") or [])}
    open_names = set()
    for fp in ((prev or {}).get("following") or {}).get("picks") or []:
        open_names.add(nick_key(fp.get("nickname")).lower())
    for g in (prev or {}).get("games") or []:
        for pk in g.get("picks") or []:
            for b in pk.get("backers") or []:
                open_names.add(nick_key(b.get("name")).lower())
    out = []
    for n in names:
        k = nick_key(n)
        row = prev_caps.get(k) or by_active.get(k) or {}
        if (n.lower() in open_names or is_elite_row(row)
                or (row.get("pickCount") or 0) > 0 or (row.get("followCount") or 0) > 0
                or not row):
            if not is_hedge_book(row):
                out.append(n)
    return out


def build_follow_check(now=None, log=print):
    """Refresh only followed (pinned) cappers' public books. No board crawl, queue, or new names."""
    now = int(now or time.time())
    t0 = time.time()
    prev, _used_seed = load_previous_payload()
    # Previous payload may be AES-wrapped on disk; load_previous_payload reads data.json.
    # If encrypted, games would be missing — decrypt is a workflow concern. When this
    # function runs in Actions, data.json has just been checked out; after the first
    # encrypted commit the runner must decrypt before scan.py. We handle that in main().
    http = lib.Http()
    active, queue, rejected = load_dbs()
    pinned = load_pinned_file()
    mcache, ecache = {}, {}
    cov = {
        "followCheck": True,
        "boards": {},
        "leaderboardNames": 0,
        "activeRefreshed": 0,
        "queueReviewed": 0,
        "queueToActive": 0,
        "queueRejected": 0,
        "queuedNew": 0,
        "mmDropped": 0,
        "hiddenRejected": 0,
        "noSportsRejected": 0,
        "shown": 0,
        "picks": 0,
        "games": 0,
        "finishedDropped": 0,
        "finishedNames": [],
        "calls": 0,
        "retries429": 0,
        "secs": 0,
        "minBet": MIN_BET_SINGLE,
        "minBetCombo": MIN_BET_COMBO,
        "namesChecked": 0,
    }
    live_cappers = []
    pinned_hidden = set()
    names = pinned_names(pinned)
    prev_caps = {nick_key(c.get("nickname")): c for c in (prev.get("cappers") or [])}
    if FOLLOW_LIGHT:
        all_n = len(names)
        names = light_follow_names(names, prev_caps, active, prev)
        log("follow-check LIGHT: %d of %d pinned (elite cappers + books with open picks)" % (len(names), all_n))
        cov["lightNames"] = len(names)
    log("follow-check: refreshing %d pinned cappers (all books, $%d+ singles / $%d+ combo stakes, %d workers)" % (len(names), MIN_BET_SINGLE, MIN_BET_COMBO, FOLLOW_WORKERS))

    def _inspect_one(nick):
        local_http = lib.Http()
        old_row = prev_caps.get(nick_key(nick)) or next((r for r in (active.get("cappers") or []) if nick_key(r.get("nickname")) == nick_key(nick)), None)
        verdict = inspect_visible(local_http, nick, now, {}, {}, {}, log, trades_pages=20, old=old_row)
        return nick, verdict, local_http.calls, local_http.retries_429

    inspected = []
    workers = min(FOLLOW_WORKERS, max(1, len(names)))
    if names:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_inspect_one, nick): nick for nick in names}
            for fut in as_completed(futs):
                nick = futs[fut]
                try:
                    inspected.append(fut.result())
                except Exception as e:
                    log("follow-check failed %s: %s — keeping previous picks" % (nick, e))
                    cov["namesChecked"] += 1
                    cov["retries429"] = (cov.get("retries429") or 0)
    else:
        inspected = []

    for nick, verdict, calls, retries in inspected:
        cov["namesChecked"] += 1
        cov["calls"] = (cov.get("calls") or 0) + (calls or 0)
        cov["retries429"] = (cov.get("retries429") or 0) + (retries or 0)
        if verdict[0] == "rejected":
            _v, reason, detail = verdict
            log("follow-check pinned kept despite %s (%s): %s" % (reason, nick, detail))
            if reason == "hidden book":
                pinned_hidden.add(nick.lower())
            kept = {
                "nickname": nick, "pinned": True, "tag": PINNED_TAG, "tier": PINNED_TAG,
                "rejectNote": "%s: %s" % (reason, detail), "picks": [], "followingPicks": [],
            }
            old = prev_caps.get(nick_key(nick)) or {}
            for k in ("profileUrl", "ranks", "profitRanks", "onProfitBoard", "pnl", "weeklyPnl", "monthlyPnl", "yearlyPnl", "tape7d", "tape30d", "volumeUsd", "graded", "gradedAll", "sports", "bestAt", "recordLine", "ageDays", "form20", "closedPnl30", "hedge"):
                if old.get(k) is not None and not kept.get(k):
                    kept[k] = old[k]
            live_cappers.append(kept)
            continue
        _v, cap, _ = verdict
        old = prev_caps.get(nick_key(nick)) or {}
        if not cap.get("ranks") and old.get("ranks"):
            cap["ranks"] = old.get("ranks")
        if not cap.get("profitRanks") and old.get("profitRanks"):
            cap["profitRanks"] = old.get("profitRanks")
        if cap.get("onProfitBoard") is None and old.get("onProfitBoard") is not None:
            cap["onProfitBoard"] = old.get("onProfitBoard")
        if cap.get("weeklyPnl") is None and old.get("weeklyPnl") is not None:
            cap["weeklyPnl"] = old.get("weeklyPnl")
        if cap.get("monthlyPnl") is None and old.get("monthlyPnl") is not None:
            cap["monthlyPnl"] = old.get("monthlyPnl")
        if cap.get("yearlyPnl") is None and old.get("yearlyPnl") is not None:
            cap["yearlyPnl"] = old.get("yearlyPnl")
        cap["onProfitBoard"] = on_profit_leaderboard(cap)
        cap["addedAt"] = old.get("addedAt") or cap.get("addedAt")
        live_cappers.append(cap)
        cov["activeRefreshed"] += 1
        # Update pick counts on the active db row without dropping other actives.
        for row in (active.get("cappers") or []):
            if nick_key(row.get("nickname")) == nick_key(nick):
                row["pickCount"] = len(cap.get("picks") or [])
                row["followCount"] = len(cap.get("followingPicks") or [])
                if cap.get("graded") is not None:
                    row["graded"] = cap.get("graded")
                if cap.get("gradedAll") is not None:
                    row["gradedAll"] = cap.get("gradedAll")
                if cap.get("sports") is not None:
                    row["sports"] = cap.get("sports")
                if cap.get("bestAt") is not None:
                    row["bestAt"] = cap.get("bestAt")
                for fld in ("form20", "closedPnl30", "hedge"):
                    if cap.get(fld) is not None:
                        row[fld] = cap.get(fld)
                if cap.get("pnl") is not None:
                    row["pnl"] = cap.get("pnl")
                for fld in ("positionsVisible", "postsVisible", "pickSource", "openPositions", "recordLine", "pnlSource"):
                    if cap.get(fld) is not None:
                        row[fld] = cap.get(fld)
                break
    # Reconcile follows immediately: drop negative-profit or losing followed names
    # and swap from the previously evaluated pool when a better capper is already known.
    pool = {nick_key(c.get("nickname")): c for c in live_cappers if c.get("nickname")}
    for c in (prev.get("cappers") or []):
        k = nick_key(c.get("nickname"))
        if k and k not in pool:
            pool[k] = dict(c, picks=c.get("picks") or [], followingPicks=c.get("followingPicks") or [])
    # Include the persistent active db so a follow-check can lift stale
    # doNotPin names (e.g. WorkerTrader) and top up toward the target of 100.
    for row in (active.get("cappers") or []):
        k = nick_key(row.get("nickname"))
        if k and k not in pool:
            pool[k] = dict(row)
    pinned = reconcile_follow_list(active, pinned, list(pool.values()), {}, now, log, rotate=False)
    # Newly admitted books should appear this cycle with their last known record.
    pinset = {n.lower() for n in pinned_names(pinned)}
    have_live = {nick_key(c.get("nickname")).lower() for c in live_cappers if c.get("nickname")}
    for cap in pool.values():
        k = nick_key(cap.get("nickname")).lower()
        if k and k in pinset and k not in have_live:
            live_cappers.append(dict(cap, picks=cap.get("picks") or [], followingPicks=cap.get("followingPicks") or []))
            have_live.add(k)
    # Keep only still-followed in the live inspect list for Best Cappers picks.
    live_cappers = [
        c for c in live_cappers
        if c.get("pinned") or is_pinned(c.get("nickname"), pinned)
    ]
    save_dbs(active, queue, rejected, now)

    games, dropped = group_games(followed_slate_cappers(live_cappers, pinned), now, log)
    games, carried_n, carried_dropped = carry_forward_games(games, prev, now, http, mcache, ecache, log, pinned=pinned)
    dropped = list(dropped) + list(carried_dropped)
    cov["carriedPicks"] = carried_n
    cov["carriedDropped"] = len(carried_dropped)
    cov["finishedDropped"] = len(dropped)
    cov["finishedNames"] = dropped
    cov["shown"] = sum(1 for c in live_cappers if c.get("picks"))
    cov["picks"] = sum(len(g["picks"]) for g in games)
    cov["games"] = len(games)

    following_open = []
    for c in live_cappers:
        if not (c.get("pinned") or is_pinned(c.get("nickname"), pinned)):
            continue
        for p in c.get("followingPicks") or []:
            why = classify_hidden_pick(c, p, now)
            if why:
                bump_drop(None, why)
                continue
            tag_short_price(p)
            following_open.append(dict(p, nickname=c.get("nickname"), recordLine=c.get("recordLine") or c.get("nickname"), tier=c.get("tier") or PINNED_TAG, source=p.get("source")))
    following = update_trial_ledger(http, following_open, pinned, pinned_hidden, now, mcache, ecache, log)
    following = enrich_follow_cappers(following, live_cappers)
    following = attach_capper_database(following, live_cappers, pinned, now)
    follow_picks, carried_follow, dropped_follow = carry_forward_following(following.get("picks") or [], prev, now, http, mcache, ecache, log, pinned=pinned)
    following["picks"] = follow_picks
    cov["carriedFollowPicks"] = carried_follow
    cov["carriedFollowDropped"] = dropped_follow
    cov["followingOpen"] = len(following.get("picks") or [])
    cov["followingCappers"] = len(following.get("cappers") or [])
    cov["trialRecorded"] = following.get("recorded") or 0
    cov["trialGraded"] = following.get("graded") or 0
    cov["calls"] = (cov.get("calls") or 0) + http.calls
    cov["retries429"] = (cov.get("retries429") or 0) + http.retries_429
    cov["secs"] = round(time.time() - t0, 1)
    cov["dbActive"] = len(active.get("cappers") or [])
    cov["dbQueue"] = len(queue.get("cappers") or [])
    cov["dbRejected"] = len(rejected.get("cappers") or [])
    cov["dbPinned"] = sum(1 for r in (active.get("cappers") or []) if r.get("pinned") or is_pin_tag(r.get("tag")) or is_pin_tag(r.get("tier")))

    # Publish every evaluated book, but follow flags always come from the
    # post-reconcile pin list — never stale pinned=True / "Best Cappers" or "My 40" tiers from prev.
    pinset = {n.lower() for n in pinned_names(pinned)}
    pub_cappers = []
    seen = set()
    def publish(c, counts_from_lists=False):
        k = nick_key((c or {}).get("nickname"))
        if not k or k in seen:
            return
        row = {k2: v for k2, v in c.items() if k2 not in ("picks", "followingPicks")}
        if counts_from_lists or "picks" in c:
            row["pickCount"] = len(c.get("picks") or [])
            row["followCount"] = len(c.get("followingPicks") or [])
        else:
            row.setdefault("pickCount", c.get("pickCount") or 0)
            row.setdefault("followCount", c.get("followCount") or 0)
        if k.lower() in pinset:
            row["pinned"] = True
            row["tag"] = PINNED_TAG
            row["tier"] = PINNED_TAG
        else:
            clear_follow_flags(row)
        pub_cappers.append(row)
        seen.add(k)
    for c in live_cappers:
        publish(c, counts_from_lists=True)
    # Display only cappers we can actually track (positions or posts). Do not
    # republish the watching 100+ pool onto the page.

    payload = {
        "scannedAt": prev.get("scannedAt") or pt(now),
        "ts": prev.get("ts") or now,
        "followCheckedAt": pt(now),
        "source": (prev.get("source") or {}) | {
            "coverage": {**((prev.get("source") or {}).get("coverage") or {}), **cov},
            "db": {
                "active": cov["dbActive"],
                "queue": cov["dbQueue"],
                "rejected": cov["dbRejected"],
                "pinned": cov["dbPinned"],
            },
        },
        "cappers": pub_cappers,
        "games": games,
        "following": following,
        "scanHistory": prev.get("scanHistory") or load_json(HISTORY_PATH, {"scans": []}).get("scans") or [],
        "scannerRecord": update_scanner_record(http, games, now, mcache, ecache, log),
        "comboRecords": safe_combo_records(http, games, pinned, now, 2, log),
    }
    log(
        "follow-check refreshed {activeRefreshed}/{namesChecked} carried {carriedPicks} "
        "picks {picks} games {games} follow {followingOpen} trial {trialRecorded} "
        "finished {finishedDropped} calls {calls} 429s {retries429} secs {secs}".format(**cov)
    )
    return payload


FIRST_SEEN_PATH = os.path.join(DATA_DIR, "first_seen.json")
FIRST_SEEN_KEEP_SECS = 21 * 24 * 3600


def _added_key(name, ticker, yes_no):
    return "%s|%s|%s" % ((name or "").lower(), (ticker or "").upper(), (yes_no or "").capitalize())


def stamp_added_times(data, prev, now=None, log=print):
    """Stable 'Added <time> PT' per capper + market/combo ticker + side.

    First-seen time persists in data/first_seen.json (and in data.json via
    addedTs) and is never moved later. Backfill order for keys we have not
    stored yet: the trial ledger's recordedTs (when the scanner first logged
    the pick), else the capper's trade time (lastTs), else this scan's time.
    addedLastTs is set when the capper's latest trade on that position is
    clearly after the first-seen time (they added to it).
    """
    now = int(now or time.time())
    store = load_json(FIRST_SEEN_PATH, {}) or {}
    if not isinstance(store, dict):
        store = {}
    seeds = {}
    try:
        for t in (load_json(TRIAL_PATH, {}) or {}).get("picks") or []:
            ts = t.get("recordedTs")
            if ts:
                k = _added_key(t.get("nickname"), t.get("ticker"), t.get("yesNo"))
                seeds[k] = min(int(ts), seeds.get(k, int(ts)))
    except Exception:
        pass
    for g, p, b, _k in _flatten_game_positions((prev or {}).get("games") or []):
        if b.get("addedTs"):
            k = _added_key(b.get("name"), p.get("ticker") or (p.get("view") or {}).get("ticker"), (p.get("view") or {}).get("yesNo") or p.get("yesNo"))
            seeds[k] = min(int(b["addedTs"]), seeds.get(k, int(b["addedTs"])))
    for fp in ((prev or {}).get("following") or {}).get("picks") or []:
        if fp.get("addedTs"):
            k = _added_key(fp.get("nickname"), fp.get("ticker"), fp.get("yesNo"))
            seeds[k] = min(int(fp["addedTs"]), seeds.get(k, int(fp["addedTs"])))

    def first_seen(k, last_ts):
        ent = store.get(k) or {}
        cands = [x for x in (ent.get("ts"), seeds.get(k)) if x]
        if not cands and last_ts and int(last_ts) <= now:
            cands = [int(last_ts)]
        ts = int(min(cands)) if cands else now
        store[k] = {"ts": ts, "seen": now}
        return ts

    def stamp(obj, k):
        last_ts = obj.get("lastTs")
        ts = first_seen(k, last_ts)
        obj["addedTs"] = ts
        if last_ts and int(last_ts) > ts + 300:
            obj["addedLastTs"] = int(last_ts)
        else:
            obj.pop("addedLastTs", None)

    n = 0
    for g, p, b, _k in _flatten_game_positions(data.get("games") or []):
        stamp(b, _added_key(b.get("name"), p.get("ticker") or (p.get("view") or {}).get("ticker"), (p.get("view") or {}).get("yesNo") or p.get("yesNo")))
        n += 1
    for fp in (data.get("following") or {}).get("picks") or []:
        stamp(fp, _added_key(fp.get("nickname"), fp.get("ticker"), fp.get("yesNo")))
        n += 1
    cutoff = now - FIRST_SEEN_KEEP_SECS
    store = {k: v for k, v in store.items() if (v or {}).get("seen", 0) >= cutoff}
    # Only rewrite when the first-seen times change, so quiet checks stay quiet.
    old = load_json(FIRST_SEEN_PATH, {}) or {}
    if {k: (v or {}).get("ts") for k, v in store.items()} != {k: (v or {}).get("ts") for k, v in (old if isinstance(old, dict) else {}).items()}:
        save_json(FIRST_SEEN_PATH, store)
    log("added-times: stamped %d picks, %d keys stored" % (n, len(store)))
    return data


def _maybe_decrypt_data_json(log=print):
    """If data.json is AES-wrapped (after the passcode gate landed), unwrap for this process."""
    path = os.path.join(ROOT, "data.json")
    if not os.path.exists(path):
        return
    try:
        obj = json.load(open(path))
    except Exception:
        return
    if not (isinstance(obj, dict) and obj.get("enc") == 1):
        return
    try:
        from gate_crypto import decrypt_obj
        plain = decrypt_obj(obj)
    except Exception as e:
        log("data.json is encrypted but could not be unwrapped: %s" % e)
        raise
    json.dump(plain, open(path, "w"), indent=2)
    open(path, "a").write(chr(10))
    log("unwrapped encrypted data.json for this scan")


def main():
    _maybe_decrypt_data_json()
    follow = SCAN_MODE in ("follow", "follow-check", "follow_check")
    trial_before = significant_trial()
    prev, _ = load_previous_payload()
    data = build_follow_check() if follow else build()
    try:
        stamp_added_times(data, prev)
    except Exception as e:
        print("added-times skipped: %s" % e)
    try:
        save_settle_cache()
        lib.save_milestone_starts()
    except Exception as e:
        print("milestone cache save skipped: %s" % e)
    try:
        import bet_size as _bsz
        _bsz.annotate_payload(data, now=data.get("ts"))

        try:
            import best_double as _bd
            data["bestDouble"] = _bd.build_from_kalshi_payload(data, now=data.get("ts")) or _bd.empty_state()
            try:
                print("double-grade count (display only, nothing hidden):", json.dumps(_bd.gate_summary_kalshi(data, now=data.get("ts"))), flush=True)
            except Exception as _e:
                print("quality gate summary failed:", _e, flush=True)
        except Exception as _e:
            print("bestDouble failed:", _e, flush=True)
    except Exception as _e:
        print("bet size labels failed:", _e)
    try:
        import cashout_help as _co
        bag = []
        for g in data.get("games") or []:
            bag.extend(g.get("picks") or [])
        bag.extend(((data.get("following") or {}).get("picks") or []))
        peaks = _co.update_peaks(bag, now=data.get("ts"), peaks=data.get("cashoutPeaks") or None)
        data["cashoutPeaks"] = peaks
        for p in bag:
            _co.attach(p, peaks=peaks)
        n_sell = sum(1 for p in bag if (p.get("cashout") or {}).get("signal") == "Sell now")
        print("cashout helper (display only): %d picks, %d sell-now" % (len(bag), n_sell), flush=True)
    except Exception as _e:
        print("cashout helper failed:", _e, flush=True)
    out = os.path.join(ROOT, "data.json")
    json.dump(data, open(out, "w"), indent=2)
    open(out, "a").write(chr(10))
    print("wrote", out, "games", len(data["games"]), "cappers", len(data["cappers"]),
          "following", len((data.get("following") or {}).get("picks") or []),
          "db", data["source"]["db"])
    try:
        from public_slate import write_from_data as write_public_slate
        write_public_slate(data)
    except Exception as e:
        print("public_slate skipped: %s" % e)
    if follow:
        trial_after = significant_trial()
        changed = significant_state(data) != significant_state(prev) or trial_before != trial_after
        print("FOLLOW_CHECK_CHANGED=%s" % ("1" if changed else "0"))
        flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".follow_changed")
        with open(flag, "w", encoding="utf-8") as f:
            f.write(("1" if changed else "0") + chr(10))


if __name__ == "__main__":
    main()
