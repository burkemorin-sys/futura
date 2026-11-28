#!/usr/bin/env python3
"""Maintain data/track-record.json: how the Growth, Risk It, Early Inflection and Experiment Screener picks perform vs QQQ (and SPY).
Also tracks the Early Inflection shadow test (data["shadow"]) and the paper-test screeners QTRX, QGT and CQC-D
(data["paper"], from data/paper-*.json); neither ever mixes with the live lists.

A list that is added later (Early Inflection joined on Oct 8, 2026) starts at 100 on the latest stored close
when it first appears (no backfill); its benchmark comparison and hit rate run from its own start.

Model: each list is an equal-weight portfolio of its current 12 picks. Between pick changes it is
buy-and-hold (weights drift); whenever the picks change it is rebalanced back to equal weight at
that day's close. Value starts at 100 on the base close (Oct 6, 2026; tracking began Oct 7, 2026).

What a run does (idempotent, stdlib only, no keys):
  1. Fetches real daily closes from Nasdaq's public historical endpoint for every held ticker,
     every current pick, QQQ and SPY, and appends any trading days newer than the last stored date.
     It never invents prices: a day is only added when QQQ, SPY and every holding have a real close.
  2. Compares the current `picks` in data/growth-picks.json and data/risk-it.json with the holdings.
     Removed picks are closed at the latest stored close; new picks are opened at that same close;
     every change is logged with date and price, then the list is rebalanced to equal weight.
  3. Recomputes the value series, per-pick returns, the benchmark returns over each pick's holding
     period, and the hit rate (share of picks beating QQQ over the same period).

Usage:
  python3 scripts/update_track_record.py          # normal daily run
  python3 scripts/update_track_record.py --init   # create the file from today's picks (first run only)
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRACK = os.path.join(ROOT, "data", "track-record.json")
LISTS = {
    "growth": {"file": os.path.join(ROOT, "data", "growth-picks.json"), "label": "Growth"},
    "riskit": {"file": os.path.join(ROOT, "data", "risk-it.json"), "label": "Risk It"},
    "early": {"file": os.path.join(ROOT, "data", "early-inflection.json"), "label": "Early Inflection"},
    "experiment": {"file": os.path.join(ROOT, "data", "experiment-screener.json"), "label": "Experiment Screener"},
    "piotroski": {"file": os.path.join(ROOT, "data", "piotroski.json"), "label": "Piotroski"},
    "magic": {"file": os.path.join(ROOT, "data", "magic-formula.json"), "label": "Magic Formula"},
    "insider": {"file": os.path.join(ROOT, "data", "insider-clusters.json"), "label": "Insider Buys"},
}
BENCH = ["QQQ", "SPY"]
# Paper-only shadow test of Early Inflection rule tweaks (user-approved Nov 16, 2026). Stored under data["shadow"],
# separate from data["lists"], so it never mixes with the live lists, their charts or their hit rates.
SHADOW_FILE = os.path.join(ROOT, "data", "early-inflection-shadow.json")
SHADOW_KEYS = {"A": "eiShadowA", "B": "eiShadowB"}
# Paper-test screeners (user-approved Nov 23, 2026; scripts/update_paper_screeners.py). Stored under data["paper"],
# separate from data["lists"] and data["shadow"]. Each starts at 100 on the close its first list was screened on
# (the file's priceDate) once that close is stored; it never starts on an earlier close.
PAPER = {"paperQTRX": os.path.join(ROOT, "data", "paper-qtrx.json"), "paperQGT": os.path.join(ROOT, "data", "paper-qgt.json"),
         "paperCQCD": os.path.join(ROOT, "data", "paper-cqcd.json")}
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"


def nasdaq_closes(ticker, since):
    """{iso_date: close} for trading days >= since (real closes only)."""
    to = dt.date.today()
    fr = dt.date.fromisoformat(since) - dt.timedelta(days=3)
    for assetclass in (("etf", "stocks") if ticker in BENCH else ("stocks", "etf")):
        url = (f"https://api.nasdaq.com/api/quote/{ticker}/historical?assetclass={assetclass}"
               f"&fromdate={fr.isoformat()}&todate={to.isoformat()}&limit=9999")
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    d = json.loads(r.read().decode("utf-8", "replace"))
                rows = (((d or {}).get("data") or {}).get("tradesTable") or {}).get("rows") or []
                out = {}
                for row in rows:
                    try:
                        day = dt.datetime.strptime(row["date"], "%m/%d/%Y").date().isoformat()
                        out[day] = round(float(str(row["close"]).replace(",", "").replace("$", "")), 4)
                    except Exception:  # noqa: BLE001
                        pass
                if out:
                    return {k: v for k, v in out.items() if k >= since}
                break
            except Exception:  # noqa: BLE001
                time.sleep(1.5 * (attempt + 1))
        time.sleep(0.3)
    return {}


# Symbol changes from mergers: a holding whose old ticker stops trading keeps being priced from the successor
# listing, plus any cash paid per old share (added back from its ex-date, so a special dividend is not counted
# as a loss). Values come from the successor's real Nasdaq closes; nothing is estimated.
SYMBOL_CHANGES = {
    "INDV": {"successor": "SUPN", "effective": "2026-11-02", "cash": [("2026-11-03", 8.13)],
             "note": "Indivior merged with Supernus Pharmaceuticals on Nov 2, 2026; the combined Supernus, Inc. trades as SUPN "
                     "from Nov 3 and INDV holders got a special cash dividend of $8.13 a share (ex-date Nov 3)",
             "source": ["https://ir.supernus.com/news-releases/news-release-details/supernus-and-indivior-complete-merger-creating-diversified-cns",
                        "https://infomemo.theocc.com/infomemos?number=60119"]},
}


def holding_closes(ticker, since):
    """nasdaq_closes(), following SYMBOL_CHANGES for tickers retired by a merger."""
    out = nasdaq_closes(ticker, since)
    sc = SYMBOL_CHANGES.get(ticker)
    if sc:
        for d, v in nasdaq_closes(sc["successor"], since).items():
            if d >= sc["effective"] and d not in out:
                out[d] = round(v + sum(c for ex, c in sc.get("cash", []) if d >= ex), 4)
    return out


def load_picks(key):
    if not os.path.exists(LISTS[key]["file"]):
        return []
    with open(LISTS[key]["file"]) as f:
        d = json.load(f)
    return [p for p in d.get("picks") or [] if p.get("ticker")]


def load_shadow():
    """{list_key: (label, rule, picks)} from data/early-inflection-shadow.json (empty if absent)."""
    if not os.path.exists(SHADOW_FILE):
        return {}, {}
    with open(SHADOW_FILE) as f:
        d = json.load(f)
    out = {}
    for v, k in SHADOW_KEYS.items():
        V = (d.get("variants") or {}).get(v)
        if V:
            out[k] = {"label": V.get("label", k), "rule": V.get("rule", ""), "picks": [p for p in V.get("picks") or [] if p.get("ticker")]}
    return out, d


def load_paper():
    """{list_key: {label, rule, picks, priceDate}} from the paper-test files (missing files are skipped)."""
    out = {}
    for k, path in PAPER.items():
        if not os.path.exists(path):
            continue
        with open(path) as f:
            d = json.load(f)
        # Start on the formation close (portfolio.formedPriceDate), not the weekly refresh priceDate.
        sd = (d.get("portfolio") or {}).get("formedPriceDate") or d.get("priceDate")
        out[k] = {"label": d.get("title", k), "code": d.get("code", k), "rule": d.get("method", ""), "priceDate": sd,
                  "picks": [p for p in d.get("picks") or [] if p.get("ticker")]}
    return out


def init():
    picks = {k: load_picks(k) for k in ("growth", "riskit")}
    base = sorted({p.get("priceDate") for k in picks for p in picks[k] if p.get("priceDate")})
    if len(base) != 1:
        sys.exit(f"expected one shared priceDate across picks, got {base}")
    base = base[0]
    bench = {t: nasdaq_closes(t, base).get(base) for t in BENCH}
    if None in bench.values():
        sys.exit(f"missing benchmark close for {base}: {bench}")
    prices = {t: bench[t] for t in BENCH}
    lists = {}
    for k, ps in picks.items():
        for p in ps:
            prices[p["ticker"]] = float(p["price"])
        lists[k] = {
            "label": LISTS[k]["label"],
            "holdings": [{"ticker": p["ticker"], "company": p.get("company", ""), "entryDate": "2026-10-07",
                          "entryPriceDate": base, "entryPrice": float(p["price"])} for p in ps],
            "closed": [],
            "segments": [{"start": base, "startValue": 100.0, "tickers": [p["ticker"] for p in ps]}],
            "log": [{"date": "2026-10-07", "priceDate": base, "action": "start",
                     "note": f"Tracking began with the 12 published {LISTS[k]['label']} picks at the {base} close",
                     "tickers": [p["ticker"] for p in ps]}],
        }
    data = {
        "schemaVersion": 1,
        "trackingStart": "2026-10-07",
        "baseDate": base,
        "lastUpdated": dt.date.today().isoformat(),
        "method": ("Each list is treated as an equal-weight portfolio of its current picks, starting at 100 on the "
                   f"{base} close (the prices the Oct 7, 2026 picks were published with). It is buy-and-hold between "
                   "changes and rebalanced to equal weight at the close whenever a pick is added or removed. Price "
                   "returns only (dividends excluded), no trading costs or taxes. Benchmarks QQQ and SPY are indexed "
                   "to 100 on the same date. Hit rate = share of picks whose price return beat QQQ over the same "
                   "holding period. Closes come from Nasdaq's public historical quotes, added by the daily refresh."),
        "benchmarks": {"QQQ": "Invesco QQQ Trust (Nasdaq-100)", "SPY": "SPDR S&P 500 ETF"},
        "prices": {base: prices},
        "lists": lists,
    }
    return data


def value_on(prices, seg, day):
    p0, p1 = prices[seg["start"]], prices[day]
    if not seg["tickers"]:  # a strict screen can have no passers: hold cash at the last value
        return seg["startValue"]
    rels = [p1[t] / p0[t] for t in seg["tickers"]]
    return seg["startValue"] * sum(rels) / len(rels)


def recompute(data):
    prices = data["prices"]
    days = sorted(prices)
    base = data["baseDate"]
    latest = days[-1]
    data["latestDate"] = latest
    data["benchSeries"] = {t: [[d, round(prices[d][t] / prices[base][t] * 100, 3)] for d in days] for t in BENCH}
    shadow_lists = (data.get("shadow") or {}).get("lists") or {}
    paper_lists = (data.get("paper") or {}).get("lists") or {}
    for k, L in {**data["lists"], **shadow_lists, **paper_lists}.items():
        segs = L["segments"]
        start = segs[0]["start"]
        L.setdefault("startDate", data["trackingStart"])
        L.setdefault("startPriceDate", start)
        series = []
        for d in days:
            if d < start:
                continue
            seg = [s for s in segs if s["start"] <= d][-1]
            series.append([d, round(value_on(prices, seg, d), 3)])
        L["series"] = series
        L["returnPct"] = round(series[-1][1] - 100, 2)
        for b in BENCH:
            bret = (prices[latest][b] / prices[start][b] - 1) * 100
            L[f"vs{b}Pct"] = round(L["returnPct"] - bret, 2)
        rows = []
        for h in L["holdings"]:
            end = prices[latest].get(h["ticker"])
            rows.append((h, end, latest, True))
        for c in L["closed"]:
            rows.append((c, c["exitPrice"], c["exitPriceDate"], False))
        beat = n = beat_open = n_open = 0
        for h, end, end_day, is_open in rows:
            if end is None:
                continue
            r = (end / h["entryPrice"] - 1) * 100
            q = (prices[end_day]["QQQ"] / prices[h["entryPriceDate"]]["QQQ"] - 1) * 100
            s = (prices[end_day]["SPY"] / prices[h["entryPriceDate"]]["SPY"] - 1) * 100
            h["lastPrice" if is_open else "exitPrice"] = end
            h["lastPriceDate" if is_open else "exitPriceDate"] = end_day
            h["returnPct"], h["qqqPct"], h["spyPct"] = round(r, 2), round(q, 2), round(s, 2)
            h["beatQQQ"] = r > q
            if end_day != h["entryPriceDate"]:
                n += 1
                beat += r > q
                if is_open:
                    n_open += 1
                    beat_open += r > q
        L["hitRate"] = {"beat": beat, "of": n, "openBeat": beat_open, "openOf": n_open}
    if shadow_lists:
        recompute_shadow(data)
    if paper_lists:
        recompute_paper(data)
    data["lastUpdated"] = dt.date.today().isoformat()


def recompute_shadow(data):
    """Side-by-side numbers for the shadow test: each variant vs live Early Inflection vs QQQ/SPY from the shadow start."""
    prices, sh = data["prices"], data["shadow"]
    latest = data["latestDate"]
    starts = sorted({L["startPriceDate"] for L in sh["lists"].values()})
    start = starts[0]
    sh["startPriceDate"] = start
    sh["startDate"] = min(L["startDate"] for L in sh["lists"].values())
    sh["status"] = "Shadow test, not a live list"
    sh["latestDate"] = latest
    rows = []
    E = data["lists"].get("early")
    if E:
        ser = dict(E["series"])
        if start in ser:
            rows.append({"key": "early", "label": "Early Inflection (live)", "live": True,
                         "returnPct": round((ser[latest] / ser[start] - 1) * 100, 2)})
    for k, L in sh["lists"].items():
        ser = dict(L["series"])
        rows.append({"key": k, "label": L["label"], "rule": L.get("rule", ""), "live": False,
                     "returnPct": round((ser[latest] / ser[L["startPriceDate"]] - 1) * 100, 2),
                     "picks": [h["ticker"] for h in L["holdings"]], "hitRate": L["hitRate"]})
    for b in BENCH:
        rows.append({"key": b, "label": b, "benchmark": True, "returnPct": round((prices[latest][b] / prices[start][b] - 1) * 100, 2)})
    q = next(r["returnPct"] for r in rows if r["key"] == "QQQ")
    for r in rows:
        if not r.get("benchmark"):
            r["vsQQQPct"] = round(r["returnPct"] - q, 2)
    sh["comparison"] = rows
    sh["series"] = {k: [[d, v] for d, v in L["series"] if d >= start] for k, L in sh["lists"].items()}
    if E:
        s0 = dict(E["series"]).get(start)
        if s0:
            sh["series"]["early"] = [[d, round(v / s0 * 100, 3)] for d, v in E["series"] if d >= start]
    sh["series"]["QQQ"] = [[d, round(prices[d]["QQQ"] / prices[start]["QQQ"] * 100, 3)] for d in sorted(prices) if d >= start]


def recompute_paper(data):
    """Paper-test comparison: each paper list vs QQQ/SPY from the paper start (the same close for all three)."""
    prices, P = data["prices"], data["paper"]
    latest = data["latestDate"]
    start = min(L["startPriceDate"] for L in P["lists"].values())
    P.update(startPriceDate=start, startDate=min(L["startDate"] for L in P["lists"].values()),
             status="Paper test, not a live list", latestDate=latest)
    rows = []
    for k, L in P["lists"].items():
        ser = dict(L["series"])
        rows.append({"key": k, "label": L["label"], "code": L.get("code", k), "returnPct": round((ser[latest] / ser[L["startPriceDate"]] - 1) * 100, 2),
                     "picks": [h["ticker"] for h in L["holdings"]], "hitRate": L["hitRate"]})
    for b in BENCH:
        rows.append({"key": b, "label": b, "benchmark": True, "returnPct": round((prices[latest][b] / prices[start][b] - 1) * 100, 2)})
    q = next(r["returnPct"] for r in rows if r["key"] == "QQQ")
    s = next(r["returnPct"] for r in rows if r["key"] == "SPY")
    for r in rows:
        if not r.get("benchmark"):
            r["vsQQQPct"], r["vsSPYPct"] = round(r["returnPct"] - q, 2), round(r["returnPct"] - s, 2)
    P["comparison"] = rows
    P["series"] = {k: [[d, v] for d, v in L["series"] if d >= start] for k, L in P["lists"].items()}
    for b in BENCH:
        P["series"][b] = [[d, round(prices[d][b] / prices[start][b] * 100, 3)] for d in sorted(prices) if d >= start]


def main():
    if "--init" in sys.argv or not os.path.exists(TRACK):
        if os.path.exists(TRACK) and "--force" not in sys.argv:
            sys.exit("track-record.json exists; refusing to re-init (use --init --force to overwrite)")
        data = init()
    else:
        with open(TRACK) as f:
            data = json.load(f)
    prices = data["prices"]
    last = max(prices)
    current = {k: load_picks(k) for k in LISTS}
    shadow_cur, shadow_meta = load_shadow()
    data.setdefault("shadow", {"lists": {}}) if shadow_cur else None
    shadow_lists = (data.get("shadow") or {}).get("lists") or {}
    for k, v in shadow_cur.items():
        current[k] = v["picks"]
    paper_cur = load_paper()
    if paper_cur:
        data.setdefault("paper", {"lists": {}})
    paper_lists = (data.get("paper") or {}).get("lists") or {}
    for k, v in paper_cur.items():
        current[k] = v["picks"]

    # 1) Append new trading days with real closes for every holding + every current pick + benchmarks.
    need = set(BENCH)
    all_lists = {**data["lists"], **shadow_lists, **paper_lists}
    for k, L in all_lists.items():
        need |= {h["ticker"] for h in L["holdings"]}
        need |= {p["ticker"] for p in current.get(k, [])}
    for k in list(shadow_cur) + list(paper_cur):
        need |= {p["ticker"] for p in current[k]}
    fetched = {t: holding_closes(t, last) for t in sorted(need)}
    held = set(BENCH) | {h["ticker"] for L in all_lists.values() for h in L["holdings"]}
    new_days = sorted({d for t in BENCH for d in fetched[t] if d > last})
    for d in new_days:
        missing = [t for t in held if d not in fetched[t]]
        if missing:
            print(f"skip {d}: no close yet for {missing}")
            break
        prices[d] = {t: fetched[t][d] for t in need if d in fetched[t]}
    latest = max(prices)
    # 1b) Lists that are new to the file start at 100 on the latest stored close (no backfill).
    today_iso = dt.date.today().isoformat()
    for k in LISTS:
        if k in data["lists"] or not current.get(k):
            continue
        ps = current[k]
        closes = {p["ticker"]: nasdaq_closes(p["ticker"], latest).get(latest) for p in ps}
        missing = [t for t, v in closes.items() if v is None]
        if missing:
            print(f"{k}: can't start yet, no {latest} close for {missing}")
            continue
        for t, v in closes.items():
            prices[latest][t] = v
        data["lists"][k] = {
            "label": LISTS[k]["label"], "startDate": today_iso, "startPriceDate": latest,
            "holdings": [{"ticker": p["ticker"], "company": p.get("company", ""), "entryDate": today_iso,
                          "entryPriceDate": latest, "entryPrice": closes[p["ticker"]]} for p in ps],
            "closed": [],
            "segments": [{"start": latest, "startValue": 100.0, "tickers": [p["ticker"] for p in ps]}],
            "log": [{"date": today_iso, "priceDate": latest, "action": "start",
                     "note": f"Tracking began with the {len(ps)} published {LISTS[k]['label']} picks at the {latest} close",
                     "tickers": [p["ticker"] for p in ps]}],
        }
        print(f"{k}: started tracking {len(ps)} picks at the {latest} close")
    # 1c) Shadow lists start at the close their first picks were screened on (the shadow file's priceDate), if that
    #     close is stored; otherwise at the latest stored close. Real Nasdaq closes only.
    for k, v in shadow_cur.items():
        if k in shadow_lists or not v["picks"]:
            continue
        sd = shadow_meta.get("priceDate")
        sd = sd if sd in prices else latest
        ps = v["picks"]
        closes = {p["ticker"]: (prices[sd].get(p["ticker"]) or nasdaq_closes(p["ticker"], sd).get(sd)) for p in ps}
        missing = [t for t, c in closes.items() if c is None]
        if missing:
            print(f"{k}: can't start yet, no {sd} close for {missing}")
            continue
        for t, c in closes.items():
            prices[sd][t] = c
        shadow_lists[k] = {
            "label": v["label"], "rule": v["rule"], "shadow": True, "startDate": shadow_meta.get("startDate") or today_iso, "startPriceDate": sd,
            "holdings": [{"ticker": p["ticker"], "company": p.get("company", ""), "entryDate": shadow_meta.get("startDate") or today_iso,
                          "entryPriceDate": sd, "entryPrice": closes[p["ticker"]]} for p in ps],
            "closed": [],
            "segments": [{"start": sd, "startValue": 100.0, "tickers": [p["ticker"] for p in ps]}],
            "log": [{"date": today_iso, "priceDate": sd, "action": "start",
                     "note": f"Shadow test began with {len(ps)} paper picks at the {sd} close", "tickers": [p["ticker"] for p in ps]}],
        }
        # closes for later stored days (if the start is before the latest stored close)
        for d in sorted(x for x in prices if x > sd):
            for p in ps:
                if p["ticker"] not in prices[d]:
                    c = fetched.get(p["ticker"], {}).get(d) or nasdaq_closes(p["ticker"], sd).get(d)
                    if c is not None:
                        prices[d][p["ticker"]] = c
        print(f"{k}: shadow started with {len(ps)} picks at the {sd} close")
    if shadow_lists:
        data["shadow"]["lists"] = shadow_lists
    # 1d) Paper-test lists start at 100 on the formation close (portfolio.formedPriceDate), only once it is stored.
    for k, v in paper_cur.items():
        if k in paper_lists or not v["picks"]:
            continue
        sd = v["priceDate"]
        if sd not in prices:
            print(f"{k}: paper test waits for the {sd} close (latest stored close is {max(prices)})")
            continue
        ps = v["picks"]
        closes = {p["ticker"]: (prices[sd].get(p["ticker"]) or fetched.get(p["ticker"], {}).get(sd) or nasdaq_closes(p["ticker"], sd).get(sd)) for p in ps}
        later = {p["ticker"]: {d: (prices[d].get(p["ticker"]) or fetched.get(p["ticker"], {}).get(d)) for d in prices if d > sd} for p in ps}
        missing = [t for t, c in closes.items() if c is None] + [t for t, m in later.items() if None in m.values()]
        if missing:
            print(f"{k}: can't start yet, missing closes for {sorted(set(missing))}")
            continue
        for t, c in closes.items():
            prices[sd][t] = c
            for d, c2 in later[t].items():
                prices[d][t] = c2
        paper_lists[k] = {
            "label": v["label"], "code": v["code"], "paper": True, "startDate": today_iso, "startPriceDate": sd,
            "holdings": [{"ticker": p["ticker"], "company": p.get("company", ""), "entryDate": today_iso,
                          "entryPriceDate": sd, "entryPrice": closes[p["ticker"]]} for p in ps],
            "closed": [],
            "segments": [{"start": sd, "startValue": 100.0, "tickers": [p["ticker"] for p in ps]}],
            "log": [{"date": today_iso, "priceDate": sd, "action": "start",
                     "note": f"Paper test began with {len(ps)} picks at the {sd} close", "tickers": [p["ticker"] for p in ps]}],
        }
        print(f"{k}: paper test started with {len(ps)} picks at the {sd} close")
    if paper_lists:
        data["paper"]["lists"] = paper_lists
    # Make sure every current pick has a close on the latest day (it may enter today).
    for t in need:
        if t not in prices[latest] and latest in fetched.get(t, {}):
            prices[latest][t] = fetched[t][latest]

    # 2) Pick changes -> close / open at the latest close, then rebalance.
    today = dt.date.today().isoformat()
    for k, L in {**data["lists"], **shadow_lists, **paper_lists}.items():
        if k in SHADOW_KEYS.values() and k not in shadow_cur:
            continue  # shadow file missing: leave the shadow holdings as they are
        if k in PAPER and k not in paper_cur:
            continue  # paper file missing: leave the paper holdings as they are
        cur = {p["ticker"]: p for p in current[k]}
        held_now = {h["ticker"] for h in L["holdings"]}
        removed = [h for h in L["holdings"] if h["ticker"] not in cur]
        added = [cur[t] for t in cur if t not in held_now]
        if not removed and not added:
            continue
        unpriced = [p["ticker"] for p in added if p["ticker"] not in prices[latest]]
        if unpriced:
            print(f"{k}: can't open {unpriced} (no {latest} close); will retry next run")
            added = [p for p in added if p["ticker"] not in unpriced]
            if not removed and not added:
                continue
        for h in removed:
            px = prices[latest][h["ticker"]]
            L["closed"].append({**{k: v for k, v in h.items() if not k.startswith("lastPrice")}, "exitDate": today, "exitPriceDate": latest, "exitPrice": px})
            L["log"].append({"date": today, "priceDate": latest, "action": "remove", "ticker": h["ticker"],
                             "company": h.get("company", ""), "price": px})
        L["holdings"] = [h for h in L["holdings"] if h["ticker"] in cur]
        for p in added:
            px = prices[latest][p["ticker"]]
            L["holdings"].append({"ticker": p["ticker"], "company": p.get("company", ""), "entryDate": today,
                                  "entryPriceDate": latest, "entryPrice": px})
            L["log"].append({"date": today, "priceDate": latest, "action": "add", "ticker": p["ticker"],
                             "company": p.get("company", ""), "price": px})
        start_val = value_on(prices, L["segments"][-1], latest)
        tickers = [h["ticker"] for h in L["holdings"]]
        if L["segments"][-1]["start"] == latest:
            L["segments"][-1]["tickers"] = tickers  # second change on the same close: replace, don't stack
        else:
            L["segments"].append({"start": latest, "startValue": round(start_val, 6), "tickers": tickers})
        L["log"].append({"date": today, "priceDate": latest, "action": "rebalance",
                         "note": f"Rebalanced to equal weight across {len(tickers)} picks"})
        print(f"{k}: removed {[h['ticker'] for h in removed]}, added {[p['ticker'] for p in added]}")

    if "early" in data["lists"] and "Early Inflection" not in data.get("method", ""):
        data["method"] += (" Early Inflection was added on Oct 8, 2026: it starts at 100 on the "
                           f"{data['lists']['early']['startPriceDate']} close (no backfill), and its QQQ/SPY comparison and hit rate run from that start.")
    if "experiment" in data["lists"] and "Experiment Screener" not in data.get("method", ""):
        data["method"] += (" Experiment Screener was added on Oct 10, 2026: it starts at 100 on the "
                           f"{data['lists']['experiment']['startPriceDate']} close (no backfill) and holds however many stocks pass all eight rules (up to 12).")
    for k, nm in (("piotroski", "Piotroski"), ("magic", "Magic Formula")):
        if k in data["lists"] and f"{nm} was added" not in data.get("method", ""):
            data["method"] += f" {nm} was added on Oct 10, 2026, starting at 100 on the {data['lists'][k]['startPriceDate']} close (no backfill)."
    if "insider" in data["lists"] and "Insider Buys was added" not in data.get("method", ""):
        data["method"] += f" Insider Buys was added on Oct 14, 2026, starting at 100 on the {data['lists']['insider']['startPriceDate']} close (no backfill)."
    recompute(data)
    with open(TRACK, "w") as f:
        json.dump(data, f, indent=1)
        f.write("\n")
    for k, L in data["lists"].items():
        print(f"{L['label']}: {L['returnPct']:+.2f}% (vs QQQ {L['vsQQQPct']:+.2f} pts) hit {L['hitRate']}")
    for r in (data.get("paper") or {}).get("comparison") or []:
        print(f"  paper test since {data['paper']['startPriceDate']}: {r['label']}: {r['returnPct']:+.2f}%")
    for r in (data.get("shadow") or {}).get("comparison") or []:
        print(f"  shadow test since {data['shadow']['startPriceDate']}: {r['label']}: {r['returnPct']:+.2f}%")
    print("latest close", data["latestDate"], "QQQ", data["benchSeries"]["QQQ"][-1], "SPY", data["benchSeries"]["SPY"][-1])


if __name__ == "__main__":
    main()
