#!/usr/bin/env python3
"""Build + publish the Jason-claim tracker webpage data to GitHub.

Imports the monitor, fetches a live snapshot, emits `data.json` (self-contained:
scoreboard, bets, record-high / 57k / CPI, and a since-tweet daily chart) into the
repo checkout, then commits and pushes. Called daily by cron via
jason_web_publish.sh. The static `index.html` renders everything client-side from
data.json, so "updates daily" == a fresh data.json pushed each day.

Env:
  DRY_RUN=1        build data.json only (no commit / push)
  GH_TOKEN         overrides /opt/data/.env (never printed)
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jason_claim_monitor as jm   # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REF_URL = "https://x.com/AlexesNakamoto/status/2115053956355231814"  # "11 years"
TOTAL_DAYS = 1095
CLOSES_CACHE = "closes.json"


def _cache_load(checkout: str) -> dict:
    """Last published per-symbol closes, committed with the page (the repo is the cache)."""
    try:
        with open(os.path.join(checkout, CLOSES_CACHE), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:                                   # noqa: BLE001
        return {}


def _cache_merge(snap: dict, cache: dict) -> dict:
    """Fill dates this run's feed did not deliver from the last published closes.

    Why (2026-11-25): api.nasdaq.com returned HTTP 200 with
    {"bCodeMessage": "Error while calling vendor"} and an empty table for GOOGL only. The AI line
    needs every basket name on every date, so 46 points became 0 and the publish was blocked.
    The feed gap is temporary, the history is not lost: carrying the last published close for the
    missing dates keeps the line continuous and truthful, and the payload says which symbols were
    carried. Returns {sym: number_of_carried_dates}.
    """
    series = snap.get("series")
    if not series:
        # `snap.get("series") or {}` silently dropped the carry: when the feed delivered
        # nothing (2026-12-18, api.nasdaq.com timing out) the snapshot's series is an EMPTY
        # dict, the `or {}` made a fresh local dict, the cache filled that, and the snapshot
        # was left with no closes while the log said closes were carried for 12 symbols.
        # Re-attach the dict we mutate so the carry actually reaches the snapshot.
        series = {}
        snap["series"] = series
    filled = {}
    for s, old in (cache or {}).items():
        if not isinstance(old, dict):
            continue
        ser = series.setdefault(s, {})
        gap = {d: px for d, px in old.items()
               if d >= jm.TWEET_DATE and d not in ser and isinstance(px, (int, float))}
        if gap:
            ser.update(gap)
            filled[s] = len(gap)
    if filled:
        snap["equities"] = jm.equity_rets(series, snap.get("divs") or {}, [])
        snap["ai_ret"], snap["ai_parts"] = jm.basket_ret(snap["equities"], jm.AI_BASKET)
    return filled


def _cache_save(checkout: str, series: dict) -> None:
    out = {s: {d: px for d, px in ser.items() if d >= jm.TWEET_DATE}
           for s, ser in (series or {}).items() if ser}
    if not out:
        return
    try:
        with open(os.path.join(checkout, CLOSES_CACHE), "w", encoding="utf-8") as f:
            json.dump(out, f, indent=0, sort_keys=True)
    except OSError:
        pass


def _gh_token() -> str:
    tok = os.environ.get("GH_TOKEN")
    if tok:
        return tok
    try:
        for line in open("/opt/data/.env", encoding="utf-8"):
            line = line.strip()
            if line.startswith("GH_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _behind(v, btc_ret):
    return round(v - btc_ret, 2) if (v is not None and btc_ret is not None) else None


def _standing(qqq_ret, ai_ret, btc_ret):
    if qqq_ret is None or ai_ret is None or btc_ret is None:
        return "no close data yet"
    gq, ga = qqq_ret - btc_ret, ai_ret - btc_ret
    if gq > 0 and ga > 0:
        return "both ahead of BTC"
    if gq <= 0 and ga <= 0:
        return "both behind BTC"
    return "split"


def _chart(snap, btc_series, today_d):
    qqq_series = snap["series"].get(jm.QQQ, {})
    # Per-symbol closes relative to the baseline, then forward-filled over missing dates inside
    # the loop below: one vendor gap on one ticker must not null the whole composite for every
    # date (2026-11-25, GOOGL history returned an empty table and the AI line went blank).
    per_sym = {}
    for s in jm.AI_BASKET:
        ser = {d: px for d, px in (snap["series"].get(s) or {}).items()
               if d >= jm.TWEET_DATE and s in jm.BASE}
        if ser:
            per_sym[s] = {d: px / jm.BASE[s] for d, px in ser.items()}
    # Session dates only. BTC prints 7 days a week while the equity legs only close on a trading
    # session, so a union axis drew orange points on weekends and holidays where QQQ/AI had nulls
    # and, whenever the equity feed lagged a session, let the orange line run to the right-hand
    # edge on its own (2026-12-01: BTC 71 points to 11/30, QQQ/AI 48 points to 11/25, and the page
    # read as though bitcoin were "further ahead"). Compare the legs on the closes they share.
    trading = set()
    for ser in per_sym.values():
        trading |= set(ser)
    trading |= set(qqq_series)
    btc_dates = {d for d in btc_series if d >= jm.TWEET_DATE}
    dates = sorted(d for d in trading if d in btc_dates)
    if not dates:            # one leg has no data at all: keep a union so a line still renders
        dates = sorted(trading | btc_dates)
    if not dates:
        return {"dates": [], "btc": [], "qqq": [], "ai": []}
    btc, qqq, ai = [], [], []
    last, last_btc, last_qqq = {}, None, None
    for d in dates:
        b = btc_series.get(d)
        if b is None:
            b = last_btc          # interior gap only: carry the last print, never invent one
        else:
            last_btc = b
        btc.append(None if b is None else round((b / jm.BASE_BTC - 1.0) * 100.0, 3))
        q = qqq_series.get(d)
        if q is None:
            q = last_qqq
        else:
            last_qqq = q
        qqq.append(None if q is None else round((q / jm.BASE[jm.QQQ] - 1.0) * 100.0, 3))
        for s, ser in per_sym.items():
            if d in ser:
                last[s] = ser[d]
        parts = dict(last)
        if parts and len(parts) == len(jm.AI_BASKET):
            acc = 1.0
            for f in parts.values():
                acc *= f
            ai.append(round((acc ** (1.0 / len(jm.AI_BASKET)) - 1.0) * 100.0, 3))
        else:
            ai.append(None)
    return {"dates": dates, "btc": btc, "qqq": qqq, "ai": ai}


def _series_tail(ser, before: str | None = None) -> str | None:
    """Latest date with a value in the claim window, optionally strictly before `before`."""
    ds = [d for d in (ser or {}) if d >= jm.TWEET_DATE and (before is None or d < before)]
    return max(ds) if ds else None


def _data_tail(snap: dict, btc_series: dict, today_d: dt.date | None = None) -> dict:
    """How far each leg's closes actually reach, and how far behind the equity legs are.

    BTC prints 7 days a week and the crypto feed already carries a partial candle for today, so
    the BTC tail is taken from *closed* days only: on any normal morning equities' last close is
    yesterday and so is BTC's, which is not a lag. A lag means the equity feed skipped sessions it
    should have (2026-11-25 to 11-30: QQQ/AI stuck at 11/25 while BTC closed through 11/30), and
    that is what guard_payload blocks on.
    """
    day = (today_d or jm.today()).isoformat()
    ai_tails = [_series_tail(snap["series"].get(s), day) for s in jm.AI_BASKET]
    ai_tails = [d for d in ai_tails if d]
    tail: dict = {"btc": _series_tail(btc_series, day),
            "qqq": _series_tail(snap["series"].get(jm.QQQ), day),
            "ai": min(ai_tails) if ai_tails else None}
    lag = None
    if tail["btc"] and (tail["qqq"] or tail["ai"]):
        oldest = min(d for d in (tail["qqq"], tail["ai"]) if d)
        lag = jm.days_between(dt.date.fromisoformat(oldest), dt.date.fromisoformat(tail["btc"]))
    tail["equity_lag_days"] = lag
    return tail


def _tail_repair(snap: dict, btc_series: dict, t: dt.date, tries: int = 2) -> int:
    """Re-fetch the last three weeks of equity closes when the feed's tail lags BTC's.

    Why (2026-12-01): over Thanksgiving week the Nasdaq historical table stopped at 11/25 while
    BTC closed through 11/30. Nothing failed, the guard only counted points, so the page shipped
    with QQQ/AI ending five days before the orange line. A narrow re-fetch is the repair; if the
    tail still lags with sessions it should have, guard_payload blocks the publish instead of
    drawing a chart that ends unevenly.
    Returns the number of close points added.
    """
    series = snap.get("series") or {}
    syms = [s for s in series if series.get(s)]
    btc_tail = _data_tail(snap, btc_series, t)["btc"]
    if not syms or not btc_tail:
        return 0
    added = 0
    for attempt in range(1, tries + 1):
        equity_tail = _data_tail(snap, btc_series, t)["qqq"]
        if equity_tail and equity_tail >= btc_tail:
            break
        fresh = jm.nasdaq_closes(syms, t - dt.timedelta(days=21), t)
        for s, ser in fresh.items():
            cur = series.setdefault(s, {})
            for d, px in ser.items():
                if d >= jm.TWEET_DATE and d not in cur:
                    cur[d] = px
                    added += 1
        if added:
            snap["equities"] = jm.equity_rets(series, snap.get("divs") or {}, [])
            snap["ai_ret"], snap["ai_parts"] = jm.basket_ret(snap["equities"], jm.AI_BASKET)
        equity_tail = _data_tail(snap, btc_series, t)["qqq"]
        if equity_tail and equity_tail >= btc_tail:
            break
        if attempt < tries:
            time.sleep(20)
    # Nasdaq can return a *stale but non-empty* table (2026-12-26: QQQ stopped at
    # 12-18). nasdaq_closes now merges Yahoo, but a host breaker from the snapshot
    # fetch can skip that fill. Clear the Yahoo circuits and merge once more.
    still = jm.history_tail_stale(series.get(jm.QQQ) or {}, t) or any(
        jm.history_tail_stale(series.get(s) or {}, t) for s in jm.AI_BASKET)
    if still:
        for h in list(jm.HOST_DOWN_UNTIL):
            if "yahoo" in h:
                jm.HOST_DOWN_UNTIL.pop(h, None)
                jm.HOST_FAILS[h] = 0
        y = jm.yahoo_spark_closes(syms, rng="1mo")
        for s, ser in (y or {}).items():
            cur = series.setdefault(s, {})
            for d, px in ser.items():
                if d >= jm.TWEET_DATE and d not in cur:
                    cur[d] = px
                    added += 1
        if added:
            snap["equities"] = jm.equity_rets(series, snap.get("divs") or {}, [])
            snap["ai_ret"], snap["ai_parts"] = jm.basket_ret(snap["equities"], jm.AI_BASKET)
            print(f"publish: yahoo fill added {added} close points after stale Nasdaq tail",
                  file=sys.stderr)
    return added


def build_payload(snap, legs, bets_, today_d, infl, btc_series) -> dict:
    day_of = jm.days_between(dt.date.fromisoformat(jm.TWEET_DATE), today_d)
    btc_ret = snap["btc_ret"]
    btc_spot = snap["btc_spot"]

    qqq_t = snap["equities"].get(jm.QQQ)
    qqq_ret = qqq_t[2] if qqq_t else None
    qqq_price = qqq_t[1] if qqq_t else None
    ai_ret = snap["ai_ret"]
    mags_t = snap["equities"].get(jm.MAGS)
    mags_ret = mags_t[2] if mags_t else None
    mags_price = mags_t[1] if mags_t else None

    ai_parts = {}
    for s in jm.AI_BASKET:
        r = snap["equities"].get(s)
        if r:
            ai_parts[s] = round(r[2], 3)

    # record high (claim B)
    below_pct = round(abs(btc_spot / jm.BTC_ATH - 1.0) * 100.0, 2) if btc_spot else None
    peak = snap.get("btc_peak_since") or {}
    days_b = jm.days_between(today_d, dt.date.fromisoformat(jm.WINDOW_END_B))
    # test 57k (claim C)
    above_pct = round((btc_spot / jm.CLAIM_C_57K - 1.0) * 100.0, 1) if btc_spot else None
    days_c = jm.days_between(today_d, dt.date.fromisoformat(jm.WINDOW_END_C))

    cpi = None
    if infl and not infl.get("error"):
        cpi = {"yoy_pct": round(infl.get("yoy_pct", 0), 2),
               "cum_pct": round(infl.get("cum_pct", 0), 2),
               "source": infl.get("source"),
               "latest_month": infl.get("latest_month")}

    notes = list(snap.get("btc_problems") or [])
    qqq_series = snap["series"].get(jm.QQQ, {})
    if qqq_series and len(qqq_series) == 1 and today_d.isoformat() in qqq_series:
        notes.append("QQQ price is a real-time quote (Nasdaq historical feed was "
                     "down on this run).")
    data_tail = _data_tail(snap, btc_series, today_d)

    return {
        "meta": {
            "title": "Jason's tweet claim, tracked in the open",
            "claim_posted": jm.TWEET_DATE,
            "tweet_url": jm.TWEET_URL,
            "tweet2_url": jm.TWEET2_URL,
            "ref_url": REF_URL,
            "as_of": today_d.isoformat(),
            "day_of": day_of,
            "total_days": TOTAL_DAYS,
            "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "baselines": {
                "QQQ": jm.BASE[jm.QQQ], "BTC": jm.BASE_BTC,
                "record_high": jm.BTC_ATH, "ath_date": jm.BTC_ATH_DATE,
                "btc_ath_alt": jm.BTC_ATH_ALT,
                "note": "closes frozen at the 2026-09-21 close.",
            },
            "data_tail": data_tail,
        },
        "standing": _standing(qqq_ret, ai_ret, btc_ret),
        "scoreboard": {
            "btc": {"price": btc_spot, "ret_pct": round(btc_ret, 2) if btc_ret is not None else None},
            "qqq": {"price": qqq_price, "ret_pct": round(qqq_ret, 2) if qqq_ret is not None else None,
                    "behind_btc_pct": _behind(qqq_ret, btc_ret)},
            "ai": {"ret_pct": round(ai_ret, 2) if ai_ret is not None else None,
                   "behind_btc_pct": _behind(ai_ret, btc_ret),
                   "basket": list(jm.AI_BASKET), "parts": ai_parts},
            "mags": {"price": mags_price, "ret_pct": round(mags_ret, 2) if mags_ret is not None else None,
                     "behind_btc_pct": _behind(mags_ret, btc_ret)},
        },
        "bets": {
            "counts": bets_.get("counts", {}),
            "headline": bets_.get("headline", ""),
            "rows": bets_.get("rows", []),
        },
        "record_high": {
            "ath": jm.BTC_ATH, "btc": btc_spot, "below_pct": below_pct,
            "below_usd": round(jm.BTC_ATH - btc_spot, 0) if btc_spot else None,
            "peak_since": {"date": peak.get("date"), "high": peak.get("high")},
            "days_left": days_b,
        },
        "test_57k": {
            "threshold": jm.CLAIM_C_57K, "btc": btc_spot, "above_pct": above_pct,
            "days_left": days_c,
        },
        "cpi": cpi,
        "chart": _chart(snap, btc_series, today_d),
        "notes": notes,
        "disclaimer": ("Tracked in the open. Equity legs are "
                       "total return (dividends reinvested); verdicts stay nominal."),
    }


def _coverage(chart: dict) -> tuple[dict, int]:
    """Non-null points per series, and the number of dates."""
    dates = chart.get("dates") or []
    return ({k: sum(1 for v in (chart.get(k) or []) if v is not None)
             for k in ("btc", "qqq", "ai")}, len(dates))


def guard_payload(payload: dict, prev_path: str, basket_pts: dict | None = None) -> list:
    """Reasons this payload must NOT be published. Empty list means it is safe.

    Why (2026-11-11): api.nasdaq.com began answering urllib with 403. `nasdaq_closes` swallowed it,
    the equity series came back empty, and the publisher pushed a page whose QQQ and AI chart lines
    and entire scoreboard were null for **every** date, with `standing: "no close data yet"`. Nothing
    failed; the page simply got worse. A publisher needs a floor, not just a happy path: a quarter
    whose data does not arrive must leave yesterday's truthful page in place and say so.
    """
    problems = []
    cov, ndates = _coverage(payload.get("chart") or {})
    if ndates == 0:
        problems.append("chart has no dates")
    if cov["btc"] == 0:
        problems.append("BTC series is empty")
    sb = payload.get("scoreboard") or {}
    if (sb.get("qqq") or {}).get("price") is None:
        problems.append("QQQ scoreboard price is null")
    if (sb.get("ai") or {}).get("ret_pct") is None:
        problems.append("AI scoreboard return is null")
    # An equity feed that skipped sessions draws the orange line past the end of the others and
    # leaves the chart's last point contradicting the scoreboard above it (2026-12-01: QQQ/AI
    # stuck at 11/25 while BTC closed through 11/30). A weekend or one holiday is normal, so the
    # floor is four calendar days of lag.
    tail = (payload.get("meta") or {}).get("data_tail") or {}
    lag = tail.get("equity_lag_days")
    if lag is not None and lag > 3:
        problems.append(f"equity closes are {lag} days behind BTC (QQQ {tail.get('qqq')}, "
                        f"AI {tail.get('ai')}, BTC {tail.get('btc')}): the chart lines would "
                        f"not end together")
    prev = None
    try:
        with open(prev_path, encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:                                   # noqa: BLE001
        prev = None
    if prev:
        pcov, _ = _coverage(prev.get("chart") or {})
        for k in ("qqq", "ai"):
            # A regression, not a level: a short window legitimately has few points, but losing
            # more than 40 percent of the points we had yesterday is a broken feed, not news.
            if pcov[k] >= 5 and cov[k] < max(3, int(pcov[k] * 0.6)):
                why = ""
                if k == "ai" and basket_pts:
                    short = {s: n for s, n in basket_pts.items() if n < 3}
                    if short:
                        why = (" (basket history missing: "
                               + ", ".join(f"{s} {n}" for s, n in sorted(short.items())) + ")")
                problems.append(f"{k} chart coverage fell {pcov[k]} -> {cov[k]} points{why}")
    return problems


def _run(cmd, env, cwd):
    return subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=cwd, timeout=120)


def main() -> int:
    checkout = sys.argv[1] if len(sys.argv) > 1 else REPO
    dry = bool(os.environ.get("DRY_RUN"))
    t = jm.today()
    carried = {}
    repaired = 0
    try:
        snap = jm.build_snapshot(t)                    # total-return snapshot
        # Fill any dates this run's feed missed from the last published closes before anything is
        # derived from them (returns, legs, chart). A one-symbol vendor gap must not blank a line.
        carried = _cache_merge(snap, _cache_load(checkout))
        if carried:
            print("publish: carried closes from the last publish for "
                  + ", ".join(f"{s} ({n})" for s, n in sorted(carried.items())),
                  file=sys.stderr)
        btc_series = jm.btc_daily(max(40, jm.days_between(dt.date.fromisoformat(jm.TWEET_DATE), t) + 3))
        # The equity table can lag BTC by a session or more (Thanksgiving week 2026). Re-fetch the
        # recent window before charting so all three lines end on the same close.
        repaired = _tail_repair(snap, btc_series, t)
        if repaired:
            print(f"publish: equity tail lagged BTC, re-fetched {repaired} close points",
                  file=sys.stderr)
        legs = jm.milestone_positions(snap, t)
        b = jm.bets(snap, legs, t)
    except Exception as e:                              # noqa: BLE001
        print(f"PUBLISH FAILED: fetch error {repr(e)[:240]}", file=sys.stderr)
        return 1
    infl = None
    try:
        infl = jm.inflation_block()
    except Exception as e:                              # noqa: BLE001
        print(f"publish: CPI unavailable ({repr(e)[:120]}), omitting", file=sys.stderr)

    payload = build_payload(snap, legs, b, t, infl, btc_series)
    if repaired:
        payload["notes"].append(
            f"Equity feed lagged BTC on this run: {repaired} recent closes re-fetched so all "
            "three chart lines end on the same session.")
    if carried:
        payload["notes"].append(
            "Vendor gap on this run: closes carried from the previous publish for "
            + ", ".join(f"{s} ({n} dates)" for s, n in sorted(carried.items()))
            + ".")
    basket_pts = {s: sum(1 for d in (snap["series"].get(s) or {}) if d >= jm.TWEET_DATE)
                  for s in jm.AI_BASKET}
    os.makedirs(checkout, exist_ok=True)
    out = os.path.join(checkout, "data.json")

    # THE FLOOR. Refuse to overwrite a good page with a degraded one, and say why in a place a
    # person will look. FORCE_PUBLISH=1 is for a deliberate, hand-checked publish only.
    problems = guard_payload(payload, out, basket_pts)
    status_path = os.environ.get("PUBLISH_GUARD_STATUS",
                                 "/opt/data/reports/jason-claim/publish-guard.json")
    cov, ndates = _coverage(payload.get("chart") or {})
    status = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
              "as_of": payload["meta"]["as_of"], "dates": ndates, "coverage": cov,
              "standing": payload.get("standing"), "blocked": bool(problems),
              "problems": problems, "forced": bool(os.environ.get("FORCE_PUBLISH")),
              "ai_basket_points": basket_pts, "carried": carried, "repaired": repaired,
              "data_tail": (payload.get("meta") or {}).get("data_tail")}
    try:
        os.makedirs(os.path.dirname(status_path), exist_ok=True)
        with open(status_path, "w", encoding="utf-8") as f:
            json.dump(status, f, indent=1)
    except OSError:
        pass

    if problems and not os.environ.get("FORCE_PUBLISH"):
        print("PUBLISH BLOCKED, payload is degraded, data.json left untouched:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        print(f"  guard status: {status_path}", file=sys.stderr)
        return 2

    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    # The closes that just shipped are the cache the next run falls back on.
    _cache_save(checkout, snap["series"])
    print(f"wrote {out} (as_of {payload['meta']['as_of']}, "
          f"day {payload['meta']['day_of']}, QQQ {payload['scoreboard']['qqq']['ret_pct']}%, "
          f"AI {payload['scoreboard']['ai']['ret_pct']}%, "
          f"BTC {payload['scoreboard']['btc']['ret_pct']}%)")

    # The data can be fine and the page still draw the wrong thing, so verify the RENDER, not just
    # the payload: index.html's own drawChart() is executed against data.json and every series must
    # produce a line. This is the check that would have caught 2026-11-11 at the source instead of
    # on Rune's screen.
    check = os.path.join(checkout, "scripts", "chart_render_check.js")
    if os.path.exists(check):
        try:
            r = subprocess.run(["node", check, checkout], capture_output=True, text=True, timeout=60)
            print((r.stdout or "").strip())
            if r.returncode != 0:
                print("PUBLISH BLOCKED, chart render check failed: "
                      f"{(r.stderr or r.stdout).strip()[:200]}", file=sys.stderr)
                _run(["git", "checkout", "--", "data.json"], os.environ, checkout)
                return 3
        except Exception as e:                              # noqa: BLE001
            print(f"publish: render check could not run ({repr(e)[:120]})", file=sys.stderr)

    # The OG card is what X/iMessage/Slack preview when the link is shared, so it has to track
    # the data, a stale preview is worse than none. Failure here must not block the publish:
    # yesterday's og.png is still a truthful card for yesterday, and data.json is the payload
    # that matters. (Rune, 2026-11-02.)
    og = os.path.join(checkout, "scripts", "og.py")
    try:
        r = subprocess.run([sys.executable, og], capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            print(f"publish: og.png render failed ({(r.stderr or r.stdout).strip()[:200]}), "
                  f"keeping the previous card", file=sys.stderr)
        else:
            print((r.stdout or "").strip())
    except Exception as e:                              # noqa: BLE001
        print(f"publish: og.png render errored ({repr(e)[:160]}), keeping the previous card",
              file=sys.stderr)

    if dry:
        print("DRY RUN, data.json written, no commit/push")
        return 0

    tok = _gh_token()
    if not tok:
        print("PUBLISH FAILED: no GH_TOKEN", file=sys.stderr)
        return 1
    env = {**os.environ, "GH_TOKEN": tok,
           "GIT_AUTHOR_NAME": "Alfred", "GIT_AUTHOR_EMAIL": "alfred@rtk-cv.dk",
           "GIT_COMMITTER_NAME": "Alfred", "GIT_COMMITTER_EMAIL": "alfred@rtk-cv.dk"}
    r = _run(["git", "add", "-A"], env, checkout)
    r = _run(["git", "diff", "--cached", "--quiet"], env, checkout)
    if r.returncode == 0:
        print("no data change, nothing to push")
        return 0
    r = _run(["git", "commit", "-m", f"data: standing {payload['meta']['as_of']} (day {payload['meta']['day_of']})"],
              env, checkout)
    if r.returncode != 0:
        print(f"commit failed: {r.stderr.strip()[:300]}", file=sys.stderr)
        return 1
    r = _run(["git", "push", "origin", "HEAD:main"], env, checkout)
    if r.returncode != 0:
        # The GitHub schedule publishes this same page on its own clock, so a push can lose the
        # race and be rejected as non-fast-forward. Before 2026-11-25 that rejection left the
        # local checkout 14 commits ahead and 13 behind while the live page silently stayed a day
        # stale. Re-base our tree onto whatever landed and retry once.
        out = (r.stderr or "") + (r.stdout or "")
        if any(k in out for k in ("non-fast-forward", "fetch first", "rejected", "behind")):
            print("push rejected, rewriting onto origin/main and retrying", file=sys.stderr)
            _run(["git", "fetch", "origin"], env, checkout)
            rr = _run(["git", "reset", "--soft", "origin/main"], env, checkout)
            if rr.returncode == 0:
                _run(["git", "commit", "-m",
                      f"data: standing {payload['meta']['as_of']} "
                      f"(day {payload['meta']['day_of']})"], env, checkout)
                r = _run(["git", "push", "origin", "HEAD:main"], env, checkout)
    if r.returncode != 0:
        print(f"push failed: {(r.stderr or r.stdout).strip()[:300]}", file=sys.stderr)
        return 1
    print("pushed to origin")
    return 0


if __name__ == "__main__":
    sys.exit(main())
