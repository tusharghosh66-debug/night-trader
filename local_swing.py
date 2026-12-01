"""Local swing audit on a FIXED blue-chip list (no hindsight pick of today movers).

Why fixed: the server replay picks whoever has the biggest turnover today, so it
backtests two years on names already known to have won. This list is the large
caps an ordinary investor would name first, chosen before looking at any result.
Data comes from Yahoo here because the Upstox history quota is spent; daily bars
are the one place Yahoo is still honest enough for a rule test.
"""
import json, os, sys, time
import arena

FIXED = ["RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS",
         "SBIN.NS", "BHARTIARTL.NS", "ITC.NS", "LT.NS", "KOTAKBANK.NS",
         "AXISBANK.NS", "HINDUNILVR.NS", "MARUTI.NS", "BAJFINANCE.NS",
         "ASIANPAINT.NS", "SUNPHARMA.NS", "TITAN.NS", "WIPRO.NS",
         "HCLTECH.NS", "TATAMOTORS.NS", "POWERGRID.NS", "NTPC.NS",
         "ULTRACEMCO.NS", "JSWSTEEL.NS", "TATASTEEL.NS", "ADANIENT.NS",
         "ONGC.NS", "COALINDIA.NS", "DRREDDY.NS", "CIPLA.NS"]

CACHE = os.path.join(arena.BASE, "cache", "local_swing_1d.json")

VARIANTS = [
    ("A 200d breakout 3R", {"lb": 200, "atr_k": 2.0, "rr": 3.0, "max_hold": 20}),
    ("B 100d breakout 2R", {"lb": 100, "atr_k": 2.0, "rr": 2.0, "max_hold": 20}),
    ("C 200d wide stop 4R", {"lb": 200, "atr_k": 3.0, "rr": 4.0, "max_hold": 20}),
    ("D 50d quick 2R", {"lb": 50, "atr_k": 2.0, "rr": 2.0, "max_hold": 10}),
    ("F coin-toss control", {"lb": 200, "atr_k": 2.0, "rr": 3.0, "max_hold": 20,
                             "random_entry": True, "rand_p": 0.01}),
]

def load(force=False):
    if not force and os.path.exists(CACHE):
        with open(CACHE, "r", encoding="utf-8") as f:
            blob = json.load(f)
        if time.time() - blob.get("t", 0) < 12 * 3600 and blob.get("series"):
            print("cache: %d symbols" % len(blob["series"]))
            return blob["series"]
    out, miss = {}, []
    for s in FIXED:
        try:
            kl = arena.get_candles(s, "1d", "2y")
        except Exception as e:
            kl = []
            print("  %-14s %s" % (s, str(e)[:60]))
        if len(kl) >= 260:
            out[s] = kl
        else:
            miss.append("%s:%d" % (s, len(kl)))
        print("  %-14s %d bars" % (s, len(kl)))
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump({"t": time.time(), "series": out, "miss": miss}, f)
    return out

if __name__ == "__main__":
    series = load(force="--force" in sys.argv)
    print("usable %d/%d, bars %d" % (len(series), len(FIXED),
                                     sum(len(k) for k in series.values())))
    rows = []
    for name, kw in VARIANTS:
        r = arena.swing_report(series, eq0=100000.0, **kw)
        rows.append(dict(name=name, **{k: r[k] for k in
                    ("trades", "win_pct", "gross_pct", "fees", "net", "avg_notional")}))
        print("%-22s trades=%4d win=%5.1f%% gross%%=%7.4f fees=%9.2f net=%10.2f" % (
            name, r["trades"], r["win_pct"], r["gross_pct"], r["fees"], r["net"]))
    with open(os.path.join(arena.BASE, "cache", "local_swing_out.json"), "w", encoding="utf-8") as f:
        json.dump({"symbols": len(series), "rows": rows}, f, indent=1)