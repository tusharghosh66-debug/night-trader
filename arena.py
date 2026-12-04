"""
Strategy Arena — 13 autonomous PAPER-trading bots, one per proven strategy.
Each bot starts with Rs 10,000 (total Rs 1,30,000). No real money, no keys.
Data: Yahoo v8 chart API (works from India + GitHub runners, no keys).
All P&L in INR (USD symbols converted via live USDINR).
Fees: NSE cash trades pay real Upstox delivery charges (Rs 20/order + 0.1% STT +
stamp + exchange + IPFT + SEBI + Rs 20 DP on sell + 18% GST, see fees_in.py);
US and crypto keep the flat 0.1%/side model. s02/s03/s05 stay on the old model.

The 10 bots (from the data-backed top-10 research):
  s01  St. Gallen Opening-Range Noise-Band Breakout   (30m, NQ=F, long+short)
  s02  Trend-Filtered Mean Reversion 200SMA+BB2.5     (daily, big US stocks)
  s03  Multi-Asset ETF Dual Momentum Rotation         (monthly, SPY/GLD/TLT/DBC)
  s04  Multi-Market Trend Following (Donchian+ATR)    (daily, multi-asset, L+S)
  s05  Larry Connors RSI(2) Pullback                  (daily, index ETFs)
  s06  Previous-Day High/Low Break & Retest           (15m, QQQ+stocks)
  s07  First-Candle ORB 15m Break & Retest            (15m, NY open)
  s08  Pre-Market High/Low Breakout & Retest          (15m, liquid stocks)
  s09  Statistical Arbitrage / Pairs Trading          (daily, cointegrated pairs)
  s10  Overnight Edge + Turnaround Tuesday            (daily, SPY)
  s11  Spike & VWAP Rejection Short                   (5m, top movers, Pine port)
  s12  OHL (Open=High) + CPR Breakdown Short          (5m, top movers, Pine port)
  s13  Afternoon Sell-the-Rip Short, 1h bear regime   (5m, top movers, Pine port)

Modes:  python arena.py once | run | backtest | report | dashboard
"""
import json, csv, time, sys, os, re, math, random, traceback
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from urllib.request import urlopen, Request
from urllib.parse import quote_plus

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_F = os.path.join(BASE, "arena_state.json")
TRADES_F = os.path.join(BASE, "arena_trades.csv")
LOG_F = os.path.join(BASE, "arena.log")
REPORT_F = os.path.join(BASE, "arena_report.md")
DASH_F = os.path.join(BASE, "arena_dashboard.html")

IST = timezone(timedelta(hours=5, minutes=30))
ET = ZoneInfo("America/New_York")
FEE = 0.001            # 0.1% per side (crypto: genuinely that cheap)
# US equities from India, priced off the broker's own published schedule
# (interactivebrokers.co.in, checked 28 Nov 2026):
#   shares  USD 0.0035/share, MINIMUM USD 0.35/order, 18% GST on the commission
#   currency  0.20 basis point (0.002%), MINIMUM USD 2.00 PER CONVERSION
# The USD 2 minimum is the cost that actually hurts: a Rs 7,000 ticket would pay
# ~3%/side if every trade converted cash. A funded USD float converts once per
# quarter instead, so US_PRECONVERTED=True is the default; set it False to price
# every trade as a fresh conversion.
US_COMM_MIN = 0.35
US_COMM_PS = 0.0035
US_GST = 0.18
US_FX_MIN = 2.0
US_FX_BPS = 0.00002
# 2 Dec 2026, owner clarification: the flat/unlimited plan is for the INDIAN
# market only. A US order still pays IBKR, so the commission is charged here
# again: USD 0.35 minimum or USD 0.0035/share, +18% GST, plus the regulator's
# fees on the SELL side, which is where US rules put them:
#   SEC Section 31   0.00278% of principal on sales
#   FINRA TAF        USD 0.000166 per share on sales, capped USD 8.30
# A Rs 25k round trip therefore costs about Rs 79 (0.31%), not Rs 1.20. Set
# US_PLATFORM_FEE=0 only if the account really is flat-fee in the US too.
US_PLATFORM_FEE_ON = os.environ.get("US_PLATFORM_FEE", "1").strip() in ("1", "true", "True")
US_SEC = 0.0000278
US_TAF_PS = 0.000166
US_TAF_MAX = 8.30
# Decision (28 Nov 2026): a funded USD float is assumed, because a Rs 15k-30k
# ticket converting cash every trade pays the USD 2 minimum (0.7-1.3%/side) and
# would have to be lifted to Rs 45k, i.e. 45% of a bot's book in one name.
# Flip it on Render with env US_PRECONVERTED=0 and the ticket floor follows.
US_PRECONVERTED = os.environ.get("US_PRECONVERTED", "1").strip() not in ("0", "false", "False")
USDINR_FALLBACK = 93.0
_FX = USDINR_FALLBACK
import fees_in          # Upstox delivery charges for NSE cash trades
CAPITAL = 100000.0     # per bot -- season 2: a Rs 10k book cannot pay Upstox fees
CYCLE_SEC = 5 * 60
VERSION = 1

# ---------------- logging / http ----------------
def log(msg):
    line = f"[{datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S IST')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_F, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

def http_json(url, timeout=25):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0 (strategy-arena)"})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

# ---------------- data ----------------
# Yahoo's free API has no burst allowance on a shared Render IP: fifteen calls in
# two seconds (a cold boot) answered 429 for every one of them. One call at a time,
# never closer than 0.9s, makes a burst impossible even when the cache is cold.
_YAHOO_GATE = {"t": 0.0, "cool": 0.0}
YAHOO_GAP = float(os.environ.get("ARENA_YAHOO_GAP", "0.9"))
YAHOO_COOL = float(os.environ.get("ARENA_YAHOO_COOL", "180"))

def _yahoo_turn():
    left = _YAHOO_GATE["cool"] - time.time()
    if left > 0:
        raise RuntimeError(f"yahoo resting {int(left)}s after a 429")
    wait = _YAHOO_GATE["t"] + YAHOO_GAP - time.time()
    if wait > 0:
        time.sleep(min(wait, 4.0))
    _YAHOO_GATE["t"] = time.time()

def _yahoo_rest():
    """Yahoo answered 429, so stop calling it for a while. Sleeping a second
    between calls was not enough on the shared Render IP: twenty-five US symbols
    still came back 429 and the cycle spent minutes retrying. A three minute rest
    plus the last good copy keeps the cycle whole and the log quiet."""
    was = _YAHOO_GATE["cool"]
    _YAHOO_GATE["cool"] = time.time() + YAHOO_COOL
    if was < time.time():
        log(f"YAHOO busy (429): resting {int(YAHOO_COOL)}s, serving the last good copy")

def _yahoo_resting():
    return _YAHOO_GATE["cool"] > time.time()


def _stale_ttl(interval):
    """A stale copy is still tradeable data, but only for so long: a five-minute
    bar from three hours ago is a different session."""
    return 6 * 3600 if interval.endswith("d") else 3600


def get_candles(symbol, interval="1d", rng="1y", prepost=False, drop_last=True):
    """OHLC candles oldest first. interval: 1m,5m,15m,30m,60m,1d. drop_last removes open bar."""
    _yahoo_turn()
    sym = symbol.replace("^", "%5E").replace("&", "%26")
    pp = "&includePrePost=true" if prepost else ""
    try:
        d = http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={interval}&range={rng}{pp}")
    except Exception as e:
        if "429" in str(e):
            _yahoo_rest()
        raise
    res = d["chart"]["result"][0]
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(ts):
        c = q["close"][i]
        if c is None:
            continue
        out.append({"t": int(t) * 1000, "o": q["open"][i] or c, "h": q["high"][i] or c,
                    "l": q["low"][i] or c, "c": float(c), "v": float(q["volume"][i] or 0)})
    if drop_last and out:
        out = out[:-1]
    return out

def get_live_price(symbol, fx=1.0):
    sym = symbol.replace("^", "%5E").replace("&", "%26")
    d = http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=1d")
    return float(d["chart"]["result"][0]["meta"]["regularMarketPrice"]) * fx

_FX_CACHE = {"t": 0.0, "v": None}

def get_usdinr(st=None):
    # Upstox first: the front-month USDINR future is a real traded INR rate and
    # saves a Yahoo call every cycle (Yahoo answers 429 on the shared IP).
    if upstox is not None and DATA_MODE != "yahoo":
        try:
            if upstox.enabled() and time.time() - _FX_CACHE["t"] > 900:
                px = upstox.usdinr()
                if px and 60 < px < 150:
                    _FX_CACHE.update({"t": time.time(), "v": px})
        except Exception:
            pass
        if _FX_CACHE["v"]:
            if st is not None:
                st["usdinr"] = _FX_CACHE["v"]
            return _FX_CACHE["v"]
    try:
        d = http_json("https://query1.finance.yahoo.com/v8/finance/chart/INR=X?interval=1d&range=1d")
        fx = float(d["chart"]["result"][0]["meta"]["regularMarketPrice"])
        if fx > 0:
            if st is not None:
                st["usdinr"] = fx
            return fx
    except Exception as e:
        log(f"USDINR fetch failed: {e}")
    return (st or {}).get("usdinr", 88.0)

def to_inr(kl, fx):
    for x in kl:
        for k in ("o", "h", "l", "c"):
            x[k] *= fx
    return kl

def is_usd(symbol):
    return not symbol.endswith(".NS")

# ---------------- indicators ----------------
def sma(vals, n):
    out = [None] * len(vals)
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out

def ema(vals, n):
    if len(vals) < n:
        return [None] * len(vals)
    k = 2 / (n + 1)
    out = [None] * (n - 1)
    e = sum(vals[:n]) / n
    out.append(e)
    for v in vals[n:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out

def rsi(closes, n=14):
    if len(closes) < n + 1:
        return [None] * len(closes)
    out = [None] * n
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0)); losses.append(max(-d, 0))
    ag = sum(gains[:n]) / n; al = sum(losses[:n]) / n
    out.append(100.0 if al == 0 else 100 - 100 / (1 + ag / al))
    for i in range(n, len(gains)):
        ag = (ag * (n - 1) + gains[i]) / n
        al = (al * (n - 1) + losses[i]) / n
        out.append(100.0 if al == 0 else 100 - 100 / (1 + ag / al))
    return out

def atr(kl, n=14):
    if len(kl) < n + 1:
        return [None] * len(kl)
    trs = [kl[0]["h"] - kl[0]["l"]]
    for i in range(1, len(kl)):
        h, l, pc = kl[i]["h"], kl[i]["l"], kl[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    out = [None] * (n - 1)
    a = sum(trs[:n]) / n
    out.append(a)
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
        out.append(a)
    return out

def stdev(vals, n):
    out = [None] * len(vals)
    for i in range(n - 1, len(vals)):
        w = vals[i - n + 1:i + 1]
        m = sum(w) / n
        out[i] = math.sqrt(sum((x - m) ** 2 for x in w) / n)
    return out

def bollinger(closes, n=20, k=2.5):
    mid = sma(closes, n)
    sd = stdev(closes, n)
    lower = [None if m is None or s is None else m - k * s for m, s in zip(mid, sd)]
    upper = [None if m is None or s is None else m + k * s for m, s in zip(mid, sd)]
    return mid, lower, upper

def roc(closes, n):
    out = [None] * len(closes)
    for i in range(n, len(closes)):
        if closes[i - n]:
            out[i] = (closes[i] / closes[i - n] - 1) * 100
    return out

def zscore(vals, n):
    out = [None] * len(vals)
    for i in range(n - 1, len(vals)):
        w = vals[i - n + 1:i + 1]
        m = sum(w) / n
        s = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        out[i] = (vals[i] - m) / s if s > 0 else 0.0
    return out

def day_of(t_ms):
    return datetime.fromtimestamp(t_ms / 1000, ET).strftime("%Y-%m-%d")

def et_hm(t_ms):
    d = datetime.fromtimestamp(t_ms / 1000, ET)
    return d.hour * 60 + d.minute

def weekday_et(t_ms):
    return datetime.fromtimestamp(t_ms / 1000, ET).weekday()

# ---------------- per-market session helpers (US / India / crypto) ----------------
def is_india(sym):
    return sym.endswith(".NS") or sym.endswith(".BO")

def is_crypto(sym):
    return sym.endswith("-USD")

def mkt_tz(sym):
    if is_india(sym):
        return IST
    if is_crypto(sym):
        return timezone.utc
    return ET

def mkt_open(sym):
    if is_crypto(sym):
        return True   # 24x7
    n = datetime.now(mkt_tz(sym))
    if n.weekday() >= 5:
        return False
    hm = (n.hour, n.minute)
    if is_india(sym):
        return (9, 15) <= hm < (15, 30)
    return (9, 30) <= hm < (16, 0)

def mkt_day(t_ms, sym):
    return datetime.fromtimestamp(t_ms / 1000, mkt_tz(sym)).strftime("%Y-%m-%d")

def mkt_hm(t_ms, sym):
    d = datetime.fromtimestamp(t_ms / 1000, mkt_tz(sym))
    return d.hour * 60 + d.minute

def mkt_eod_min(sym):
    """minutes-from-midnight for end-of-day exit; None for 24x7 crypto"""
    if is_india(sym):
        return 15 * 60 + 15
    if is_crypto(sym):
        return None
    return 15 * 60 + 45

def mkt_entry_cutoff_min(sym):
    """minutes-from-midnight after which NO new position can be entered.
    Prevents entering right before or during EOD square-off (e.g. 15:00 IST for 15:15 EOD)."""
    em = mkt_eod_min(sym)
    if em is None:
        return None
    return em - 15

def mkt_orb_cutoff(sym):
    """ORB entry window ends (minutes from midnight, market tz)

    60 min, not 90: on 60 sessions of 15m bars the breaks that happen late in
    the window have no follow-through left to pay the 0.2% round-trip fee
    (s07 backtest: 11:00 cut -879 vs 10:30 cut +246)."""
    if is_india(sym):
        return 10 * 60 + 15   # first 60 min after 9:15
    if is_crypto(sym):
        return 60             # first 60 min of UTC day
    return 10 * 60 + 30       # first 60 min after 9:30 ET

# ---------------- market hours ----------------
def us_open():
    n = datetime.now(ET)
    return n.weekday() < 5 and (9, 30) <= (n.hour, n.minute) < (16, 0)

def us_prepost_open():
    n = datetime.now(ET)
    return n.weekday() < 5 and (4, 0) <= (n.hour, n.minute) < (20, 0)

# ---------------- state ----------------
def new_bot_state():
    return {"cash": CAPITAL, "start_equity": CAPITAL, "positions": {},
            "closed_trades": [], "cycles": 0, "last_prices": {}, "meta": {}}

def new_state():
    return {"created": datetime.now(IST).isoformat(), "version": VERSION,
            "usdinr": 88.0, "bots": {b["id"]: new_bot_state() for b in BOTS},
            "equity_history": []}

# ---- one-off clean book ----
# On/after FRESH_START (IST) every bot starts again at CAPITAL. The old trade log is
# ARCHIVED, not deleted, and any paper position still open is closed into it at the
# last known price first, so the archived history stays honest.
FRESH_START = "2026-11-27"   # season 2: Rs 1,00,000 per bot, fee-aware gates

def fresh_start_if_due(st):
    """Reset the arena book once, mutating st in place. No-op before FRESH_START."""
    if not FRESH_START or datetime.now(IST).strftime("%Y-%m-%d") < FRESH_START:
        return False
    if (st.get("created") or "")[:10] >= FRESH_START:
        return False                      # already a fresh book
    now = datetime.now(IST).isoformat()
    npos = 0
    for bid, bs in st["bots"].items():
        for sym in list(bs["positions"].keys()):
            px = bs["last_prices"].get(sym, bs["positions"][sym]["entry"])
            try:
                row = close_position(bs, sym, px, "reset", now)
                record_trade(bid, bs, row)
                npos += 1
            except Exception as e:
                log(f"reset: could not close {bid} {sym}: {e}")
    if os.path.exists(TRADES_F):
        arch = os.path.join(BASE, "arena_trades_archive.csv")
        try:
            os.replace(TRADES_F, arch)
            # serve_all.py commits arena_trades.csv every cycle, so recreate it empty
            # (header only) right away instead of letting a missing file break sync.
            with open(TRADES_F, "w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(TRADE_HEADER)
        except Exception as e:
            log(f"reset: could not archive trades: {e}")
    st.clear()
    st.update(new_state())
    st["fresh_start"] = FRESH_START
    log(f"FRESH START {FRESH_START}: book reset to Rs {CAPITAL:.0f}/bot, "
        f"{npos} open positions closed into arena_trades_archive.csv")
    return True

def _state_prev():
    """The copy written just before the latest save (see save_state)."""
    return STATE_F + ".prev"

def load_state():
    try:
        with open(STATE_F, encoding="utf-8-sig") as f:
            raw = f.read()
        st = json.loads(raw)
        if st.get("version") != VERSION:
            st = new_state(); save_state(st); return st
        for b in BOTS:
            st["bots"].setdefault(b["id"], new_bot_state())
            st["bots"][b["id"]]["id"] = b["id"]
        # a bot removed from BOTS must not live on in the book: its equity would
        # keep being summed by older code paths and it would still show in the
        # website groups. Drop the book and its history columns on every load.
        ids = {b["id"] for b in BOTS}
        st["bots"] = {k: v for k, v in st["bots"].items() if k in ids}
        for row in st.get("equity_history", []):
            for k in [k for k in row if k not in ids and k not in ("t", "total")]:
                row.pop(k, None)
        return st
    except Exception as e:
        # never wipe silently: a half-finished git rebase leaves '<<<<<<<' markers
        # in the JSON, which used to reset the whole arena without a trace.
        try:
            os.replace(STATE_F, STATE_F + ".broken-" + datetime.now(IST).strftime("%Y%m%d%H%M%S"))
        except Exception:
            pass
        log(f"STATE LOAD FAILED ({e}) -> bad file kept as *.broken-*")
        # A git rebase/autostash can drop conflict markers straight into this JSON.
        # The previous save is one cycle old and complete, so it beats starting the
        # whole arena over at Rs 1,00,000 a bot: recover, then carry on.
        try:
            with open(_state_prev(), encoding="utf-8-sig") as f:
                st = json.load(f)
            log("  recovered the previous save instead of resetting the book")
            save_state(st)
            return st
        except Exception as e2:
            log(f"  previous save also unusable ({e2}) -> fresh arena state")
            return new_state()

def save_state(st):
    # keep one complete copy behind us: a corrupted state file is then a one-cycle
    # hiccup, not a wiped season
    try:
        if os.path.exists(STATE_F):
            with open(STATE_F, "rb") as src:
                data = src.read()
            json.loads(data)                      # only keep a copy that is valid JSON
            with open(_state_prev(), "wb") as dst:
                dst.write(data)
    except Exception:
        pass
    tmp = STATE_F + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_F)

def bot_equity(bs):
    e = bs["cash"]
    for sym, p in bs["positions"].items():
        px = bs["last_prices"].get(sym, p["entry"])
        e += p["side"] * p["qty"] * (px - p["entry"])
    return e


def live_equity(bs):
    """bot_equity, or None for a paused bot.

    Owner rule: a paused bot is not part of the portfolio, so neither its cash nor
    its open book is added to the total or to any equity-history point. It is
    still cycled, so anything open is still managed to its stop - it just stops
    counting as money we are running.
    """
    if bot_id_of(bs) in PAUSED_BOTS:
        return None
    return bot_equity(bs)


def bot_id_of(bs):
    return bs.get("id") or _ACTIVE_BOT

TRADE_HEADER = ["time", "bot", "symbol", "side", "qty", "entry", "exit", "pnl", "reason", "equity_after"]

def record_trade(bot_id, bs, row):
    actual_id = bs.get("id") or bot_id
    row[1] = actual_id
    bs["closed_trades"].append(row)
    new = not os.path.exists(TRADES_F)
    with open(TRADES_F, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(TRADE_HEADER)
        w.writerow(row)

_CLOSED_THIS_CYCLE = set()   # symbols closed since this cycle started
_ACTIVE_BOT = None           # bot id currently running (set by run_cycle)

# Measured on the live book 27 Nov - 1 Dec: eleven shorts, two winners,
# -2,225 rupees. Six longs, five winners, -11 rupees. The shorts were not
# unlucky, they were aimed: RELIANCE, TCS and AAPL were all above their 200-day
# average when we sold them. A short into an uptrend is a bet against the thing
# that has been paying everyone else.
SHORT_TREND_GATE = os.environ.get("ARENA_SHORT_TREND", "1") != "0"

def sma200_of(ctx, sym):
    """200-day average from the same cached daily bars every bot already reads."""
    if ctx is None:
        return None
    try:
        kl = ctx.candles(sym, "1d", "2y")
    except Exception:
        return None
    if len(kl) < 200:
        return None
    return sum(b["c"] for b in kl[-200:]) / 200.0

def bot_tf(bid):
    for b in BOTS:
        if b["id"] == bid:
            return str(b.get("tf") or "")
    return ""

def min_risk_for(bs, min_risk=None):
    """How far the stop must sit from the entry, in percent.

    The floor exists to stop a stop that is closer than the cost of the
    trade (2 Dec: only tax is charged now, so a scalp can live on 0.15%).
    A caller that names its own floor keeps it; a 5m intraday bot gets the
    scalp floor, everything else the swing floor.
    """
    if min_risk is not None:
        return float(min_risk)
    if "intraday" in bot_tf(bot_id_of(bs)).lower():
        return INTRADAY_MIN_RISK
    return MIN_RISK_PCT


def open_position(bs, sym, side, qty, price, stop, reason, now, ctx=None, min_risk=None):
    # Global entry gates. Both live HERE so every strategy (plain and smart_*)
    # goes through them, while exits/management stay untouched.
    if _ACTIVE_BOT in PAUSED_BOTS:
        log(f"  SKIP {sym} ({reason}): {_ACTIVE_BOT} entries paused")
        return False
    if _ACTIVE_BOT in HALTED:
        gh = bs.setdefault("gates", {"cooldown": 0, "rfee": 0, "eod": 0})
        gh["halt"] = gh.get("halt", 0) + 1
        log(f"  SKIP {sym} ({reason}): daily loss stop reached - no new entries today")
        return False
    if not CRYPTO_TRADING and is_crypto(sym):
        # one line an hour, not one per symbol per cycle: the bots keep asking.
        if time.time() - _CRYPTO_LOG["t"] > 3600:
            _CRYPTO_LOG["t"] = time.time()
            log("  SKIP crypto entry: CRYPTO_TRADING is OFF (reason: negative edge + no EOD flatten)")
        return False
    # A position that was closed earlier in THIS cycle must not be re-opened in the
    # same cycle: the smart_* wrapper closes first and the strategy then re-reads
    # the very same signal, which churned (close->re-open at the same price).
    if (id(bs), sym) in _CLOSED_THIS_CYCLE:
        log(f"  SKIP {sym} re-open ({reason}): closed earlier in this cycle")
        return False
    # --- churn gates: measured on the 621 archived trades (see constants) ---
    g = bs.setdefault("gates", {"cooldown": 0, "rfee": 0, "eod": 0})
    last = (bs.get("last_exit") or {}).get(sym)
    if last is not None:
        try:
            mins_since = (time.time() - float(last)) / 60.0
        except Exception:
            mins_since = 1e9
        if mins_since < REENTRY_COOLDOWN_MIN:
            g["cooldown"] += 1
            log(f"  SKIP {sym} ({reason}): re-entry {mins_since:.0f}m after exit "
                f"< {REENTRY_COOLDOWN_MIN}m cooldown")
            return False
    try:
        if "/" in str(sym):
            # pairs trade a LOG-SPREAD, which is negative half the time; dividing
            # by it gave rpct=0 and silently blocked every such pair entry.
            # The stop is a log-spread distance, so x100 is the % move it allows.
            rpct = abs(price - stop) * 100.0
        else:
            rpct = abs(price - stop) / price * 100.0 if price > 0 else 0.0
    except Exception:
        rpct = 0.0
    # Scalps live inside a 0.15-2.0% stop by construction; the swing floor is a
    # fee hurdle for holding periods that do not exist here, so s14 passes its own.
    floor = min_risk_for(bs, min_risk)
    if rpct < floor:
        g["rfee"] += 1
        log(f"  SKIP {sym} ({reason}): risk {rpct:.2f}% < {floor}% fee hurdle")
        return False
    if not mkt_open(sym):
        # India entries at 00:00-09:15 were filling at the previous close: the EOD
        # gate only asked "late in the session?", never "is the session open?".
        # its own counter: 6,766 "eod" blocks on s04 was almost entirely the US
        # market being shut at night, which made a healthy bot look broken
        g["mktclosed"] = g.get("mktclosed", 0) + 1
        log(f"  SKIP {sym} ({reason}): market closed for entries")
        return False
    em = mkt_eod_min(sym)
    if em is not None:
        hm = mkt_hm(time.time() * 1000, sym)
        if hm is not None and hm >= em - EOD_ENTRY_BLOCK_MIN:
            g["eod"] += 1
            log(f"  SKIP {sym} ({reason}): within {EOD_ENTRY_BLOCK_MIN}m of EOD flatten")
            return False
    if side < 0 and SHORT_TREND_GATE:
        s200 = sma200_of(ctx, sym)
        if s200 and price > s200:
            g["ctrend"] = g.get("ctrend", 0) + 1
            log(f"  SKIP short {sym} ({reason}): {price:.2f} is above its 200-day "
                f"average {s200:.2f} - no shorts into an uptrend")
            return False
    # --- fee economy (India cash) -------------------------------------------
    # The Rs 60 fixed block (2x Rs 20 brokerage + Rs 20 DP) plus STT/GST means a
    # Rs 1,000 trade pays ~7% round trip and Rs 25,000 pays ~0.5%. Positions are
    # therefore lifted to the minimum economical size, and skipped if the move
    # being played is not at least FEE_TRIPLE x the real round-trip cost.
    is_pair = "/" in str(sym)
    if not is_pair:
        notional = abs(qty) * price
        if sym.endswith(".NS") and notional < MIN_IN_NOTIONAL and price > 0:
            lift = MIN_IN_NOTIONAL / price
            lift_risk = abs(lift) * abs(price - stop)
            cap = bot_equity(bs) * MAX_TRADE_RISK_PCT / 100.0
            if lift_risk > cap:
                g["rfee"] += 1
                log(f"  SKIP {sym} ({reason}): Rs {notional:.0f} < Rs "
                    f"{MIN_IN_NOTIONAL:.0f} min, lifting it would risk "
                    f"Rs {lift_risk:.0f} > Rs {cap:.0f}")
                return False
            log(f"  SIZE {sym} ({reason}): Rs {notional:.0f} -> Rs "
                f"{MIN_IN_NOTIONAL:.0f} to clear the dust floor")
            qty = lift
            notional = abs(qty) * price
        elif market_of(sym) == "US" and notional < MIN_US_NOTIONAL and price > 0:
            lift = MIN_US_NOTIONAL / price
            lift_risk = abs(lift) * abs(price - stop)
            cap = bot_equity(bs) * MAX_TRADE_RISK_PCT / 100.0
            if lift_risk > cap:
                g["rfee"] += 1
                log(f"  SKIP {sym} ({reason}): Rs {notional:.0f} < Rs "
                    f"{MIN_US_NOTIONAL:.0f} US minimum, lifting it would risk "
                    f"Rs {lift_risk:.0f} > Rs {cap:.0f}")
                return False
            log(f"  SIZE {sym} ({reason}): Rs {notional:.0f} -> Rs "
                f"{MIN_US_NOTIONAL:.0f} so the USD 0.35 order minimum stays small")
            qty = lift
            notional = abs(qty) * price
        trip = trade_fee_for(sym, qty, price, price, side, intraday=True)
        fee_pct = 100.0 * trip / notional if notional > 0 else 0.0
        if rpct < FEE_TRIPLE * fee_pct:
            g["rfee"] += 1
            log(f"  SKIP {sym} ({reason}): move {rpct:.2f}% < {FEE_TRIPLE:.2f}x "
                f"round-trip tax {fee_pct:.2f}%")
            return False
    # --- net exposure caps (council round 2, unanimous on a same-side rule) ---
    # A per-position 30% cap cannot see that s07's SPY short and NVDA short are
    # the same bet. Cap the market instead: 30% net, 20% same direction.
    mk = market_of(sym)
    if mk != "PAIR":
        eqb = bot_equity(bs) or 1.0
        new_n = abs(qty) * price
        net_n = 0.0
        same_n = 0.0
        for s2, p2 in (bs.get("positions") or {}).items():
            if market_of(s2) != mk:
                continue
            n2 = pos_notional(s2, p2)
            net_n += n2 if p2.get("side", 1) > 0 else -n2
            if p2.get("side", 1) == side:
                same_n += n2
        net_n += new_n if side > 0 else -new_n
        same_n += new_n
        cap = net_cap_pct(mk)
        if abs(net_n) > eqb * cap / 100.0:
            g["expo"] = g.get("expo", 0) + 1
            log(f"  SKIP {sym} ({reason}): {mk} net would be "
                f"Rs {abs(net_n):.0f} > {cap:.0f}% of the book")
            return False
        if same_n > eqb * SIDE_CAP_PCT / 100.0:
            g["expo"] = g.get("expo", 0) + 1
            log(f"  SKIP {sym} ({reason}): {mk} same-side would be "
                f"Rs {same_n:.0f} > {SIDE_CAP_PCT:.0f}% of the book")
            return False
    # --- is the feed still alive? (last check before the fill) ---------------
    # Cheap: only runs when every other gate has already passed, and caches per
    # symbol for 4 minutes so a busy bot cannot hammer the quote source.
    age = feed_age_min(sym)
    lim = stale_limit_min(sym)
    if age is not None and age > lim:
        g["stale"] = g.get("stale", 0) + 1
        log(f"  SKIP {sym} ({reason}): newest bar is {age:.0f}m old "
            f"(> {lim:.0f}m) - market closed early or feed is dead")
        return False
    # NOTE: no fee is taken here. close_position() already nets BOTH legs
    # (entry + exit) out of pnl, so charging the entry fee here as well
    # double-taxed every round trip by 0.1% of notional.
    bs["positions"][sym] = {"side": side, "qty": qty, "entry": price, "stop": stop,
                            "opened": now, "reason": reason, "bars": 0,
                            "src": data_src(sym)}
    bs["last_prices"][sym] = price
    log(f"  OPEN {sym} {'LONG' if side>0 else 'SHORT'} qty={qty:.4f} @ {price:.2f} stop={stop:.2f} ({reason})")
    return True

def us_fee_side(qty, value_inr, sell=False):
    """One side of a US trade, in rupees: platform fee (optional) + statutory fees.

    With the flat plan (default) only the regulator's fees are charged, and only
    on the side that sells; a buy side costs nothing."""
    fx = _FX or USDINR_FALLBACK
    usd_val = abs(value_inr) / fx
    if US_PLATFORM_FEE_ON:
        comm = max(US_COMM_MIN, US_COMM_PS * abs(qty)) * (1.0 + US_GST)
        fx_cost = 0.0 if US_PRECONVERTED else max(US_FX_MIN, US_FX_BPS * usd_val)
        platform = (comm + fx_cost) * fx
    else:
        platform = 0.0
    stat = 0.0
    if sell:
        stat = (abs(value_inr) * US_SEC
                + min(US_TAF_MAX, US_TAF_PS * abs(qty)) * fx)
    return platform + stat


# --- feed freshness (council round 3) -------------------------------------
# mkt_open() only knows weekday + clock hours, so a 13:00 ET early close or a
# dead feed still looked tradeable: on 27 Nov 2026 the XOM/CVX pair filled at
# the 13:00 close at 14:10 ET. Instead of an exchange calendar, ask the data:
# how old is the newest CLOSED 5-minute bar?
FEED_BAR_MIN = 5
STALE_MULT = 2
STALE_GRACE_MIN = 10
# US quotes arrive near-live; NSE 5m bars on free feeds lag ~15 min, so India
# gets a looser limit or every NSE entry would be refused as "stale".
STALE_MAX_MIN_US = FEED_BAR_MIN * STALE_MULT + STALE_GRACE_MIN        # 20 min
STALE_MAX_MIN_IN = FEED_BAR_MIN * STALE_MULT + STALE_GRACE_MIN + 15   # 35 min
_FEED_CACHE = {}


def feed_age_min(sym):
    """Age (minutes) of the newest closed 5m bar; None = unknown, do not block."""
    s = str(sym)
    if "/" in s:
        ages = [a for a in (feed_age_min(leg) for leg in s.split("/")) if a is not None]
        return max(ages) if ages else None
    if is_crypto(s):
        return 0.0
    hit = _FEED_CACHE.get(s)
    now_ms = time.time() * 1000
    if hit and now_ms - hit[0] < 240000:
        return hit[1]
    age = None
    try:
        kl = get_candles(s, "5m", "1d")
        if kl:
            last_close = kl[-1]["t"] + FEED_BAR_MIN * 60000
            age = max(0.0, (now_ms - last_close) / 60000.0)
    except Exception as e:
        log(f"  feed check failed {s}: {e}")
    _FEED_CACHE[s] = (now_ms, age)
    return age


def stale_limit_min(sym):
    s = str(sym)
    if "/" in s:
        return max(stale_limit_min(leg) for leg in s.split("/"))
    if is_india(s):
        return STALE_MAX_MIN_IN
    return STALE_MAX_MIN_US


def market_of(sym):
    s = str(sym)
    if "/" in s:
        return "PAIR"
    if is_crypto(s):
        return "CRYPTO"
    if is_india(s):
        return "NSE"
    return "US"


def pos_notional(sym, p):
    if "/" in str(sym):
        return abs(p.get("qty", 0.0))
    return abs(p.get("qty", 0.0)) * abs(p.get("entry", 0.0))


def trade_fee_for(sym, qty, entry, exit_px, side, intraday=None):
    q = abs(qty)
    s = str(sym)
    if "/" in s:
        # pairs (s09): qty is the rupee notional of each leg, not a share count,
        # and the price is a log-spread -- so charge both legs on the notional.
        # A pair can mix markets ("XOM/CVX" has no .NS suffix at all).
        if any(leg.endswith(".NS") for leg in s.split("/")):
            return 2.0 * (fees_in.delivery_charges("BUY", q)["total"]
                          + fees_in.delivery_charges("SELL", q)["total"])
        if is_crypto(s):
            return 2.0 * q * FEE
        return 2.0 * us_fee_side(q, q, sell=True)
    if s.endswith(".NS"):
        buy_v = q * (entry if side > 0 else exit_px)
        sell_v = q * (exit_px if side > 0 else entry)
        # intraday (MIS) pays 0.025% STT on the sell side only, delivery pays 0.1%
        # on both sides -- six times the cost. A position that is carried
        # overnight is a delivery trade, so the mode follows the actual hold.
        mode = FEE_MODE if FEE_MODE in ("intraday", "delivery") else (
            "intraday" if intraday else "delivery")
        ch = fees_in.intraday_charges if mode == "intraday" else fees_in.delivery_charges
        return ch("BUY", buy_v)["total"] + ch("SELL", sell_v)["total"]
    if is_crypto(s):
        return q * (entry + exit_px) * FEE
    buy_v = q * (entry if side > 0 else exit_px)
    sell_v = q * (exit_px if side > 0 else entry)
    return us_fee_side(q, buy_v, sell=False) + us_fee_side(q, sell_v, sell=True)


def trade_fee(sym, qty, entry, exit_px, side, intraday=None):
    # round-trip cost of one position. NSE cash = real Upstox delivery charges
    # (brokerage 20/order + STT 0.1% + stamp + exchange + IPFT + SEBI + DP 20 on
    # sell + GST); everything else keeps the flat 0.1%/side model.
    return trade_fee_for(sym, qty, entry, exit_px, side, intraday=intraday)


def close_position(bs, sym, price, reason, now):
    p = bs["positions"].pop(sym)
    _CLOSED_THIS_CYCLE.add((id(bs), sym))   # per bot: bots must not block each other
    # trade_fee() knows how to charge a pair (notional per leg) and a single
    # position (share count x price), so one formula covers both.
    try:
        intraday = (datetime.fromisoformat(p.get("opened") or now).astimezone(IST).date()
                    == datetime.fromisoformat(now).astimezone(IST).date())
    except Exception:
        intraday = False
    pnl = (p["side"] * p["qty"] * (price - p["entry"])
           - trade_fee(sym, p["qty"], p["entry"], price, p["side"], intraday=intraday))
    bs["cash"] += pnl
    bs["last_prices"][sym] = price
    bs.setdefault("last_exit", {})[sym] = time.time()   # feeds the re-entry cooldown
    eq = bot_equity(bs)
    row = [now, "", sym, "LONG" if p["side"] > 0 else "SHORT", round(p["qty"], 6),
           round(p["entry"], 4), round(price, 4), round(pnl, 2), reason, round(eq, 2)]
    log(f"  CLOSE {sym} @ {price:.2f} pnl={pnl:+.2f} ({reason})")
    return row

def check_invariants(st, now):
    """Cheap self-audit that runs every cycle. It only asks for things that must
    never be true (NaN money, negative cash, a position with no size, a fill
    timestamped in the future), so a broken number shows up as an INVARIANT line
    in the log instead of as a mysterious loss days later."""
    bad = []
    def finite(x):
        return isinstance(x, (int, float)) and not math.isnan(x) and abs(x) != float("inf")
    try:
        now_dt = datetime.fromisoformat(now)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=IST)
    except Exception:
        now_dt = None
    for bid, bs in st.get("bots", {}).items():
        cash = bs.get("cash")
        if not finite(cash):
            bad.append(f"{bid}: cash is not a number ({cash!r})")
        elif cash < -1.0:
            bad.append(f"{bid}: negative cash {cash:,.2f}")
        try:
            eq = bot_equity(bs)
        except Exception as e:
            bad.append(f"{bid}: equity raises {e}")
            continue
        if not finite(eq):
            bad.append(f"{bid}: equity is not a number ({eq!r})")
        for s, p in (bs.get("positions") or {}).items():
            if "/" in s:
                continue   # a pair is marked in log-spread units (entry can be negative)
            if not finite(p.get("qty")) or p.get("qty", 0) <= 0:
                bad.append(f"{bid} {s}: qty {p.get('qty')!r}")
            if not finite(p.get("entry")) or p.get("entry", 0) <= 0:
                bad.append(f"{bid} {s}: entry {p.get('entry')!r}")
            if p.get("side") not in (1, -1):
                bad.append(f"{bid} {s}: side {p.get('side')!r}")
            try:
                op = datetime.fromisoformat(p.get("opened") or "")
                if op.tzinfo is None:
                    op = op.replace(tzinfo=IST)
                if now_dt and op > now_dt + timedelta(minutes=10):
                    bad.append(f"{bid} {s}: opened in the future ({p['opened']})")
            except Exception:
                bad.append(f"{bid} {s}: unreadable opened {p.get('opened')!r}")
            n = abs(p["side"] * p["qty"] * p["entry"]) if finite(p.get("qty")) and finite(p.get("entry")) else 0.0
            if eq and finite(eq) and n > 1.2 * abs(eq):
                bad.append(f"{bid} {s}: notional {n:,.0f} > 120% of equity {eq:,.0f}")
        if bid in NO_EOD_CARRY:
            for s, p in (bs.get("positions") or {}).items():
                if s.endswith(".NS") and (p.get("opened") or "")[:10] < now[:10]:
                    bad.append(f"{bid} {s}: intraday bot still holds an NSE position "
                               f"opened {p['opened'][:10]} (should have flattened at EOD)")
        for r in (bs.get("closed_trades") or [])[-5:]:
            if not finite(r[7]):
                bad.append(f"{bid}: closed trade with pnl {r[7]!r}")
            elif r[7] <= -0.5 * (bs.get("start_equity") or CAPITAL):
                bad.append(f"{bid}: closed {r[2]} for {r[7]:+,.0f} - more than the bot's capital")
    return bad


def day_stats(st, tot, today):
    """(day_start_equity, day_pnl, rebased). A capital injection (a new bot's
    Rs 1 lakh) moves the day-start up by the same amount, so it never shows up as
    profit -- before this, adding s14 showed a fake +6.27% day.

    The baseline also follows the BOOK, not just the capital: when a bot is
    paused its money leaves the total, and it has to leave the day-start too or
    the day prints a phantom loss the size of that bot's capital (it once
    halted every strategy for a whole session at -5.8%)."""
    cur = {bid: bot_equity(bs) for bid, bs in st["bots"].items()
           if live_equity(bs) is not None}
    day0 = st.get("day0") or {}
    if day0.get("d") != today:
        eq0, ids, rebased = float(tot), set(cur), False
    elif "ids" in day0:
        eq0 = float(day0.get("eq") or 0.0)
        ids = set(day0["ids"])
        rebased = ids != set(cur)
        for bid in ids - set(cur):
            eq0 -= bot_equity(st["bots"][bid])
        for bid in set(cur) - ids:
            eq0 += cur[bid]
    else:
        # a day written by older code has eq and cap but no id list: it was
        # measured on every bot, so drop from it only the bots that have since
        # left the book
        eq0 = float(day0.get("eq") or 0.0)
        # capital that joined the book after that snapshot (a new bot's lakh)
        eq0 += max(0.0, sum((st["bots"][i].get("start_equity") or 0) for i in cur)
                   - float(day0.get("cap") or 0.0))
        gone = [bid for bid in st["bots"] if bid not in cur]
        for bid in gone:
            eq0 -= bot_equity(st["bots"][bid])
        ids, rebased = set(st["bots"]), bool(gone)
    day0 = {"d": today, "eq": round(eq0, 2), "ids": sorted(cur),
            "cap": round(sum((st["bots"][i].get("start_equity") or 0)
                            for i in cur), 2)}
    st["day0"] = day0
    return day0["eq"], tot - day0["eq"], rebased


def retire_check(st, now):
    """Owner rule: a bot that cannot pay for itself is closed. Judged only on
    real closed trades (RETIRE_MIN_TRADES), never on a hunch. Returns the list
    of (bot_id, net, trades, win%) it just retired."""
    retired = st.setdefault("retired", {})
    out = []
    for b in BOTS:
        bid = b["id"]
        if bid in retired or bid in PAUSED_BOTS:
            continue
        rows = (st["bots"].get(bid) or {}).get("closed_trades") or []
        net = sum(r[7] for r in rows)
        if len(rows) >= RETIRE_MIN_TRADES and net <= RETIRE_MIN_NET:
            wins = sum(1 for r in rows if r[7] > 0)
            wr = 100.0 * wins / len(rows)
            PAUSED_BOTS.add(bid)
            retired[bid] = {"t": now, "trades": len(rows), "net": round(net, 2),
                            "wr": round(wr, 1)}
            out.append((bid, net, len(rows), wr))
    return out


def size_by_risk(eq, price, stop_dist, max_notional_pct=None, risk=0.01):
    # default resolves at CALL time so POS_PCT (defined further down) can be tuned
    # from the environment without touching every strategy.
    if max_notional_pct is None:
        max_notional_pct = POS_PCT
    if stop_dist <= 0 or price <= 0:
        return 0.0
    qty = (eq * risk) / stop_dist
    return min(qty, (eq * max_notional_pct) / price)

def manage_stops(bs, prices, now, bot_id, trail_fn=None):
    """Generic stop / trailing-stop management. prices: {sym: live_px}."""
    rows = []
    for sym in list(bs["positions"]):
        p = bs["positions"][sym]
        px = prices.get(sym)
        if px is None:
            continue
        bs["last_prices"][sym] = px
        p["bars"] += 1
        if trail_fn:
            new_stop = trail_fn(p, px)
            if new_stop is not None:
                if p["side"] > 0:
                    p["stop"] = max(p["stop"], new_stop)
                else:
                    p["stop"] = min(p["stop"], new_stop)
        hit = (p["side"] > 0 and px <= p["stop"]) or (p["side"] < 0 and px >= p["stop"])
        if hit:
            row = close_position(bs, sym, px, "stop", now)
            row[1] = bot_id
            record_trade(bot_id, bs, row)
            rows.append(row)
    return rows

# ---- house rules: breakeven lock + manual flatten ----------------------
# 4 Dec 2026, owner asked why a +16% winner still had its stop 7.4% below
# entry. Nothing trailed it, so the whole gain could go back over a weekend.
# Two rules that sit ABOVE every strategy and need no per-bot edit:
#   1. BE lock - once a position has paid for itself, the stop goes to entry.
#   2. ARENA_FLATTEN / st["flatten"] - "bot:SYM" closes on the next cycle.
BE_LOCK_PCT = float(os.environ.get("ARENA_BE_LOCK", "0.03"))   # 3% in profit
# Friday's US session ends Saturday 02:30 IST, and nothing trades until Monday
# 20:00 IST. A stop less than this far away is a stop a Monday gap jumps over,
# so those positions are closed instead of carried.
WEEKEND_TIGHT = float(os.environ.get("ARENA_WEEKEND_TIGHT", "0.01"))

def near_weekend_close(dt):
    """True in the tail of Friday's US session (and the small hours of Sat)."""
    return (dt.weekday() == 4 and dt.hour >= 21) or (dt.weekday() == 5 and dt.hour < 3)

def apply_house_rules(st, now=None):
    """Breakeven lock, weekend flatten of a knife-edge stop, flatten list."""
    now = now or datetime.now(IST).isoformat()
    dt = datetime.fromisoformat(now)
    weekend = near_weekend_close(dt)
    want = {x.strip() for x in os.environ.get("ARENA_FLATTEN", "").split(",") if x.strip()}
    want |= {str(x).strip() for x in (st.get("flatten") or []) if str(x).strip()}
    done = []
    for bid in list(st.get("bots") or {}):
        bs = st["bots"][bid]
        for sym in list(bs.get("positions") or {}):
            p = bs["positions"][sym]
            px = (bs.get("last_prices") or {}).get(sym)
            key = f"{bid}:{sym}"
            if px and key in want:
                row = close_position(bs, sym, px, "manual flatten", now)
                try:
                    record_trade(bid, bs, row)
                except Exception as e:
                    log(f"{bid} flatten record failed: {e}")
                done.append(key)
                continue
            # a pair's "stop" is a spread, not a price: never touch it
            if "/" in sym or not px or not p.get("stop") or p.get("be"):
                continue
            if weekend and abs(px - p["stop"]) / px < WEEKEND_TIGHT:
                row = close_position(bs, sym, px, "weekend flatten", now)
                try:
                    record_trade(bid, bs, row)
                except Exception as e:
                    log(f"{bid} weekend flatten record failed: {e}")
                continue
            gain = p["side"] * (px - p["entry"]) / p["entry"]
            if gain < BE_LOCK_PCT:
                continue
            if p["side"] > 0 and p["entry"] > p["stop"]:
                p["stop"], p["be"] = p["entry"], True
                log(f"  BE LOCK {bid} {sym}: +{gain*100:.1f}% - stop to entry {p['entry']:.2f}")
            elif p["side"] < 0 and p["entry"] < p["stop"]:
                p["stop"], p["be"] = p["entry"], True
                log(f"  BE LOCK {bid} {sym}: +{gain*100:.1f}% - stop to entry {p['entry']:.2f}")
    if want:
        st["flatten"] = [x for x in (st.get("flatten") or []) if str(x).strip() and str(x).strip() not in done]
    return done

# =================================================================
#  STRATEGY DEFINITIONS
#  Each strategy exposes run(bs, ctx) where ctx has: candles cache,
#  fx, now, live(sym). It manages its own entries/exits.
# =================================================================

_DATA_LOGGED = False      # one line per process: which feed is actually in use
_DATA_SRC = {}            # sym -> "upstox"|"yahoo": which feed actually answered

def data_src(sym):
    return _DATA_SRC.get(str(sym).upper()) or _DATA_SRC.get(sym)
try:                      # optional: Upstox Analytics Token (read-only, 1 year)
    import data_upstox as upstox
except Exception:         # missing file/token must never stop the paper engine
    upstox = None
DATA_MODE = os.environ.get("ARENA_DATA", "auto")   # auto | yahoo

def _use_upstox(sym):
    """NSE/BSE only: Upstox serves India; US still needs the Yahoo path."""
    if upstox is None or DATA_MODE == "yahoo":
        return False
    try:
        if not upstox.enabled():
            return False
    except Exception:
        return False
    s = str(sym).upper()
    return s.endswith(".NS") or s.endswith(".BO")

class Ctx:
    def __init__(self, fx, now):
        self.fx = fx
        self.now = now
        self._cache = {}
        self._live = {}
    def candles(self, sym, interval="1d", rng="1y", prepost=False, drop_last=True):
        key = (sym, interval, rng, prepost, drop_last)
        if key not in self._cache:
            # during a Yahoo rest every call fails before it is made, so serving
            # the over-the-rest copy beats logging a failure for each of the
            # twenty names the scalper wants - twenty red lines for one outage
            if _yahoo_resting():
                old = _STALE.get(key)
                if old and time.time() - old[0] < _stale_ttl(interval):
                    _STALE_HIT["n"] += 1
                    self._cache[key] = old[1]
                    return old[1]
            ring = _RING.get(key)
            if ring and time.time() - ring[0] < RING_TTL.get(interval, 600):
                _RING_HIT["n"] += 1
                self._cache[key] = ring[1]
                return self._cache[key]
            kl = []
            if _use_upstox(sym):
                try:
                    kl = upstox.get_candles(sym, interval, rng, prepost, drop_last)
                except Exception:
                    kl = []
                if kl:
                    _DATA_SRC[str(sym).upper()] = "upstox"
            if not kl and _use_upstox(sym):
                # Upstox is the feed for India; it failed this pass, so serve the
                # last good copy instead of adding a doomed Yahoo call.
                old = _STALE.get(key)
                if old and time.time() - old[0] < 6 * 3600:
                    kl = old[1]
                    _STALE_HIT["n"] += 1
            if not kl:
                try:
                    kl = get_candles(sym, interval, rng, prepost, drop_last)
                    if is_usd(sym):
                        to_inr(kl, self.fx)
                    if kl:
                        _DATA_SRC[str(sym).upper()] = "yahoo"
                except Exception as e:
                    old = _STALE.get(key)
                    if old and time.time() - old[0] < 6 * 3600:
                        kl = old[1]
                        _STALE_HIT["n"] += 1
                    else:
                        log(f"  candle fetch failed {sym} {interval}: {e}")
                        kl = []
                if kl:
                    _STALE[key] = (time.time(), kl)
            if kl:
                _RING[key] = (time.time(), [dict(b) for b in kl])
            self._cache[key] = kl
        return self._cache[key]
    def live(self, sym):
        if sym not in self._live:
            px = None
            if _use_upstox(sym):
                try:
                    px = upstox.get_live_price(sym)
                except Exception:
                    px = None
                if px is not None:
                    _DATA_SRC[str(sym).upper()] = "upstox"
            if px is None:
                try:
                    px = get_live_price(sym)
                    if is_usd(sym):
                        px *= self.fx
                    if px is not None:
                        _DATA_SRC[str(sym).upper()] = "yahoo"
                except Exception:
                    px = None
            self._live[sym] = px
        return self._live[sym]

def session_slots(bs, key, today):
    """Per-symbol 'already attempted today' record; resets itself on a new market day."""
    s = bs["meta"].get(key) or {}
    if s.get("date") != today:
        s = {"date": today, "done": []}
        bs["meta"][key] = s
    return s

# ---- s01: St. Gallen Opening-Range Noise-Band Breakout (30m, US+India) ----
S01_SYMS = ["NQ=F", "NIFTYBEES.NS"]
def s01(bs, ctx):
    now_ms = time.time() * 1000
    for sym in S01_SYMS:
        if not mkt_open(sym):
            continue
        mins = mkt_hm(now_ms, sym)
        kl = ctx.candles(sym, "30m", "5d", drop_last=True)
        daily = ctx.candles(sym, "1d", "1mo")
        if len(kl) < 3 or len(daily) < 15:
            continue
        # noise band = avg daily range over last 14 days * 0.5, around today's open
        avg_rng = sum(d["h"] - d["l"] for d in daily[-14:]) / 14
        band = avg_rng * 0.5
        # today's day must come from the CLOCK. Taking it from kl[-1] (the last
        # candle) meant a holiday or the first minutes of a session traded the
        # PREVIOUS session's noise band - same bug s07 had.
        today = mkt_day(now_ms, sym)
        today_bars = [k for k in kl if mkt_day(k["t"], sym) == today]
        px = ctx.live(sym) or kl[-1]["c"]
        bs["last_prices"][sym] = px
        a = atr(kl, 14)[-1] or (avg_rng / 4)
        # manage this symbol's position: exit if price back inside band, stop, or EOD
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            p["bars"] += 1
            up = p.get("upper"); lo = p.get("lower")
            inside = up is not None and lo < px < up
            em = mkt_eod_min(sym)
            eod = em is not None and mins >= em
            hit = (p["side"] > 0 and px <= p["stop"]) or (p["side"] < 0 and px >= p["stop"])
            time_exit = is_crypto(sym) and p["bars"] >= 16   # 8h max hold, 24x7 market
            if inside or eod or hit or time_exit:
                reason = "band-revert" if inside else ("stop" if hit else ("eod" if eod else "time-exit"))
                row = close_position(bs, sym, px, reason, ctx.now)
                row[1] = "s01"; record_trade("s01", bs, row)
                # A band-revert exit is the band saying "the break failed". Re-entering
                # the same symbol later the same session (no cooldown) produced three
                # cash-bleeding round trips in 12 minutes on 24 Nov (20:05 -29.74,
                # 20:14 -17.79, 20:17 -33.68). One failed break per symbol per day.
                if reason == "band-revert":
                    cool = session_slots(bs, "s01_cool", mkt_day(now_ms, sym))
                    if sym not in cool["done"]:
                        cool["done"].append(sym)
                        log(f"  s01 {sym} band-revert: no re-entry today")
            continue
        if not today_bars:
            continue
        day_open = today_bars[0]["o"]
        upper, lower = day_open + band, day_open - band
        if len(bs["positions"]) >= 1:
            continue
        sess = session_slots(bs, "s01_session", today)
        cool = session_slots(bs, "s01_cool", today)
        if sym in sess["done"] or sym in cool["done"]:
            continue
        cut = mkt_entry_cutoff_min(sym)
        if cut is not None and mins >= cut:
            continue
        eq = bot_equity(bs)
        last_c = kl[-1]["c"]
        if last_c > upper or last_c < lower:
            side = 1 if last_c > upper else -1
            stop = px - 2 * a if side > 0 else px + 2 * a
            # size against the REAL stop distance (2 ATR), not 1 ATR: the old
            # sizing risked 2% per trade instead of the intended 1%.
            qty = size_by_risk(eq, px, 2 * a, 0.95, 0.01)
            if qty > 0 and open_position(bs, sym, side, qty, px, stop,
                                         "noise-band-break-up" if side > 0 else "noise-band-break-down",
                                         ctx.now):
                bs["positions"][sym].update(upper=upper, lower=lower)
                sess["done"].append(sym)

# ---- s02: Trend-Filtered Mean Reversion (200SMA + BB2.5, daily) ----
S02_SYMS = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META",
            "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "INFY.NS", "BTC-USD", "ETH-USD"]
def s02(bs, ctx):
    for sym in S02_SYMS:
        kl = ctx.candles(sym, "1d", "2y")
        if len(kl) < 210:
            continue
        c = [k["c"] for k in kl]
        sma200 = sma(c, 200)
        _, lower, _ = bollinger(c, 20, 2.5)
        r2 = rsi(c, 2)
        sma5 = sma(c, 5)
        i = len(kl) - 1
        px = ctx.live(sym) or c[i]
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            p["bars"] += 1
            exit_sig = (r2[i] is not None and r2[i] > 50) or (sma5[i] is not None and c[i] > sma5[i]) or p["bars"] >= 10
            stop_hit = px <= p["stop"]
            if exit_sig or stop_hit:
                row = close_position(bs, sym, px, "rsi2>50/sma5" if exit_sig else "stop", ctx.now)
                row[1] = "s02"; record_trade("s02", bs, row)
            continue
        if len(bs["positions"]) >= 5:
            continue
        if sma200[i] and c[i] > sma200[i] and lower[i] and c[i] < lower[i]:
            # size and stop off the price we actually pay (live), not a phantom
            # 3%-below-close limit that is never used -> old stop sat 10.8% below
            # the real entry instead of the intended 8%, and qty was 3% too big
            stop = px * 0.92
            eq = bot_equity(bs)
            qty = (eq * 0.20) / px
            if qty > 0:
                open_position(bs, sym, 1, qty, px, stop, "bb2.5-lower+200sma", ctx.now)

# ---- s03: Multi-Asset ETF Dual Momentum Rotation (monthly) ----
S03_SYMS = ["SPY", "GLD", "TLT", "DBC", "NIFTYBEES.NS", "BTC-USD"]
def s03(bs, ctx):
    data = {}
    for sym in S03_SYMS:
        kl = ctx.candles(sym, "1d", "2y")
        if len(kl) < 260:
            continue
        c = [k["c"] for k in kl]
        data[sym] = {"c": c, "sma200": sma(c, 200)[-1], "roc12": roc(c, 252)[-1], "px": c[-1]}
    if len(data) < 2:
        return
    # rebalance on first trading day of month (meta flag)
    month_key = datetime.now(ET).strftime("%Y-%m")
    if bs["meta"].get("rebal_month") == month_key:
        # still mark prices
        for sym in data:
            bs["last_prices"][sym] = ctx.live(sym) or data[sym]["px"]
        return
    eligible = [s for s, d in data.items() if d["sma200"] and d["px"] > d["sma200"] and d["roc12"] is not None]
    eligible.sort(key=lambda s: -data[s]["roc12"])
    targets = eligible[:2]
    # close positions not in targets
    for sym in list(bs["positions"]):
        if sym not in targets:
            px = ctx.live(sym) or data.get(sym, {}).get("px", bs["positions"][sym]["entry"])
            row = close_position(bs, sym, px, "rotation-out", ctx.now)
            row[1] = "s03"; record_trade("s03", bs, row)
    eq = bot_equity(bs)
    for sym in targets:
        px = ctx.live(sym) or data[sym]["px"]
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            continue
        qty = (eq * 0.5) / px
        if qty > 0:
            open_position(bs, sym, 1, qty, px, px * 0.80, "dual-momentum-top2", ctx.now)
    bs["meta"]["rebal_month"] = month_key

# ---- s04: Multi-Market Trend Following (Donchian 200 + 6ATR chandelier, L+S) ----
S04_SYMS = ["SPY", "QQQ", "GLD", "SLV", "TLT", "DBC", "UUP", "BTC-USD", "ETH-USD",
            "RELIANCE.NS", "TCS.NS", "NIFTYBEES.NS"]
def s04(bs, ctx):
    for sym in S04_SYMS:
        kl = ctx.candles(sym, "1d", "2y")
        if len(kl) < 210:
            continue
        c = [k["c"] for k in kl]
        a = atr(kl, 14)
        i = len(kl) - 1
        px = ctx.live(sym) or c[i]
        bs["last_prices"][sym] = px
        hi200 = max(c[i - 200:i])
        lo200 = min(c[i - 200:i])
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            # chandelier trail 6*ATR from extreme since entry
            ext = p.get("extreme", p["entry"])
            av = a[i] if (a[i] is not None and a[i] > 0) else px * 0.02   # ATR=None must not
            if p["side"] > 0:                                              # collapse the trail
                ext = max(ext, px); p["extreme"] = ext
                p["stop"] = max(p["stop"], ext - 6 * av)
            else:
                ext = min(ext, px); p["extreme"] = ext
                p["stop"] = min(p["stop"], ext + 6 * av)
            hit = (p["side"] > 0 and px <= p["stop"]) or (p["side"] < 0 and px >= p["stop"])
            if hit:
                row = close_position(bs, sym, px, "chandelier-stop", ctx.now)
                row[1] = "s04"; record_trade("s04", bs, row)
            continue
        if len(bs["positions"]) >= 4:
            continue
        eq = bot_equity(bs)
        av = a[i] or (c[i] * 0.02)
        if c[i] >= hi200:
            qty = size_by_risk(eq, px, 6 * av, 0.25, 0.01)
            # open_position can refuse (EOD window, cooldown, fee hurdle, paused),
            # so the trail bookkeeping must only run when the fill really happened.
            if qty > 0 and open_position(bs, sym, 1, qty, px, px - 6 * av, "donchian200-high", ctx.now):
                bs["positions"][sym]["extreme"] = px
        elif c[i] <= lo200:
            qty = size_by_risk(eq, px, 6 * av, 0.25, 0.01)
            if qty > 0 and open_position(bs, sym, -1, qty, px, px + 6 * av, "donchian200-low", ctx.now, ctx=ctx):
                bs["positions"][sym]["extreme"] = px

# ---- s05: Larry Connors RSI(2) Pullback (daily, index ETFs) ----
S05_SYMS = ["SPY", "QQQ", "NIFTYBEES.NS", "BTC-USD"]
def s05(bs, ctx):
    for sym in S05_SYMS:
        kl = ctx.candles(sym, "1d", "2y")
        if len(kl) < 210:
            continue
        c = [k["c"] for k in kl]
        sma200 = sma(c, 200)
        sma5 = sma(c, 5)
        r2 = rsi(c, 2)
        i = len(kl) - 1
        px = ctx.live(sym) or c[i]
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            p["bars"] += 1
            exit_sig = (sma5[i] is not None and c[i] > sma5[i]) or p["bars"] >= 7
            if exit_sig or px <= p["stop"]:
                row = close_position(bs, sym, px, "close>sma5" if exit_sig else "stop", ctx.now)
                row[1] = "s05"; record_trade("s05", bs, row)
            continue
        if len(bs["positions"]) >= 2:
            continue
        if sma200[i] and c[i] > sma200[i] and r2[i] is not None and r2[i] < 5:
            eq = bot_equity(bs)
            qty = (eq * 0.5) / px
            stop = px * 0.93
            if qty > 0:
                open_position(bs, sym, 1, qty, px, stop, "rsi2<5+200sma", ctx.now)

# ---- s06: Previous-Day High/Low Break & Retest (15m) ----
S06_SYMS = ["QQQ", "AAPL", "MSFT", "NVDA", "RELIANCE.NS", "TCS.NS", "BTC-USD"]
def _prev_day_hl(kl, sym):
    days = {}
    for k in kl:
        d = mkt_day(k["t"], sym)
        if d not in days:
            days[d] = {"h": k["h"], "l": k["l"]}
        else:
            days[d]["h"] = max(days[d]["h"], k["h"])
            days[d]["l"] = min(days[d]["l"], k["l"])
    ds = sorted(days)
    if len(ds) < 2:
        return None
    return days[ds[-2]]

def s06(bs, ctx):
    now_ms = time.time() * 1000
    for sym in S06_SYMS:
        if not mkt_open(sym):
            continue
        mins = mkt_hm(now_ms, sym)
        kl = ctx.candles(sym, "15m", "5d")
        if len(kl) < 10:
            continue
        pd = _prev_day_hl(kl, sym)
        if not pd:
            continue
        px = ctx.live(sym) or kl[-1]["c"]
        bs["last_prices"][sym] = px
        a = atr(kl, 14)[-1] or (px * 0.005)
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            p["bars"] += 1
            px_e = sane_px(sym, px, ctx, kl)
            hit = (p["side"] > 0 and px_e <= p["stop"]) or (p["side"] < 0 and px_e >= p["stop"])
            em = mkt_eod_min(sym)
            eod = em is not None and mins >= em
            time_exit = is_crypto(sym) and p["bars"] >= 26   # 6.5h max hold, 24x7
            if hit or eod or time_exit:
                reason = "stop" if hit else ("eod" if eod else "time-exit")
                row = close_position(bs, sym, px_e, reason, ctx.now)
                row[1] = "s06"; record_trade("s06", bs, row)
            continue
        if len(bs["positions"]) >= 3:
            continue
        # no entry on a stale feed (holiday / before today's first candle):
        # _prev_day_hl would then hand over the day BEFORE yesterday's range
        today = mkt_day(now_ms, sym)
        seen = sorted({mkt_day(k["t"], sym) for k in kl})
        if not seen or seen[-1] != today:
            continue
        sess = session_slots(bs, "s06_session", today)
        if sym in sess["done"]:
            continue
        cut = mkt_entry_cutoff_min(sym)
        if cut is not None and mins >= cut:
            continue
        eq = bot_equity(bs)
        last_c = kl[-1]["c"]
        prev_c = kl[-2]["c"]
        # break then retest: prev bar broke level, last bar pulled back toward it
        if prev_c > pd["h"] and last_c <= pd["h"] * 1.002 and last_c > pd["h"] * 0.997:
            stop = pd["h"] - a
            qty = size_by_risk(eq, px, abs(px - stop) or a, POS_PCT, 0.01)
            if qty > 0 and open_position(bs, sym, 1, qty, px, stop, "pd-high-retest", ctx.now):
                sess["done"].append(sym)
        elif prev_c < pd["l"] and last_c >= pd["l"] * 0.998 and last_c < pd["l"] * 1.003:
            stop = pd["l"] + a
            qty = size_by_risk(eq, px, abs(px - stop) or a, POS_PCT, 0.01)
            if qty > 0 and open_position(bs, sym, -1, qty, px, stop, "pd-low-retest", ctx.now, ctx=ctx):
                sess["done"].append(sym)

# ---- s07: First-Candle ORB 15m Break & Retest (NY open) ----
# QQQ and AAPL were dropped after a 60-session 15m backtest: their ORB breaks
# made +5 and +9 total GROSS while paying 623 of fees - no edge, pure cost.
S07_SYMS = ["SPY", "NVDA", "NIFTYBEES.NS", "RELIANCE.NS"]
S07_MIN_STOP_PCT = 0.006   # a stop closer than 0.6% of price cannot pay the fee
# 30 Nov 2026, owner asked for the more profitable side and left the call here.
# A 75-session replay of this exact rule (first 15m break, entries inside the 60m
# window, stop at the other side of the opening range, EOD exit, today's fees)
# found 190 setups: the UP break lost money at EVERY stop filter tried
# (-4,398 with no filter, -2,101 with the live 0.6% floor), the DOWN break made
# money at 7 of 8 filters (+5,464 / +1,605). Season-1's own log agrees: 28 s07
# longs -167.70. So the long break is off; shorts keep the whole rule.
# Set S07_LONG_BREAK = True to trade both directions again.
S07_LONG_BREAK = False
def s07_universe(ctx):
    """The four anchors plus whatever is actually moving in the open markets."""
    out = list(S07_SYMS)
    try:
        if mkt_open("RELIANCE.NS"):
            out += [s for s in top_movers("nifty", ctx, top_n=6) if s not in out]
        if us_open():
            out += [s for s in top_movers("us", ctx, top_n=6) if s not in out]
    except Exception:
        pass
    return out
def s07(bs, ctx):
    now_ms = time.time() * 1000
    for sym in s07_universe(ctx):
        if not mkt_open(sym):
            continue
        mins = mkt_hm(now_ms, sym)
        kl = ctx.candles(sym, "15m", "5d")
        if len(kl) < 5:
            continue
        px = ctx.live(sym) or kl[-1]["c"]
        bs["last_prices"][sym] = px
        a = atr(kl, 14)[-1] or (px * 0.004)
        # The ORB level must be TODAY's first 15m bar. Taking the day from
        # kl[-1] (the last *candle*) meant that before today's first bar
        # existed - 09:15-09:30 IST, 09:30-09:45 ET, or any market holiday
        # with a stale feed - the bot traded YESTERDAY's opening range.
        today = mkt_day(now_ms, sym)
        tb = [k for k in kl if mkt_day(k["t"], sym) == today]
        # --- manage an open position first (clock-based: works even if candles lag) ---
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            p["bars"] += 1
            px_e = sane_px(sym, px, ctx, kl)
            hit = (p["side"] > 0 and px_e <= p["stop"]) or (p["side"] < 0 and px_e >= p["stop"])
            em = mkt_eod_min(sym)
            eod = em is not None and mins >= em
            if eod and hold_through_eod(p, px_e, _day_now()):
                eod = False
            time_exit = is_crypto(sym) and p["bars"] >= 26   # 6.5h max hold, 24x7
            if hit or eod or time_exit:
                reason = "stop" if hit else ("eod" if eod else "time-exit")
                row = close_position(bs, sym, px_e, reason, ctx.now)
                row[1] = "s07"; record_trade("s07", bs, row)
            continue
        # --- entries: today's opening candle must exist (also blocks holidays / stale feed) ---
        if not tb:
            continue
        orb = tb[0]   # first 15m candle of the market's day
        cut = mkt_entry_cutoff_min(sym)
        if len(bs["positions"]) >= 3 or mins > mkt_orb_cutoff(sym) or (cut is not None and mins >= cut):
            continue
        # one attempt per symbol per session - no re-entry loop after a stop-out
        # (the record self-resets on the next market day, so it never grows)
        session = session_slots(bs, "orb_session", today)
        if sym in session["done"]:
            continue
        eq = bot_equity(bs)
        last_c = kl[-1]["c"]
        if last_c > orb["h"]:
            side, stop, why = 1, orb["l"], "orb15-break-up"
        elif last_c < orb["l"]:
            side, stop, why = -1, orb["h"], "orb15-break-down"
        else:
            continue
        # see S07_LONG_BREAK: the up break is the half of this rule with no edge
        if side > 0 and not S07_LONG_BREAK:
            continue
        # risk the 1% against the ACTUAL stop (the ORB level), not a generic ATR
        stop_dist = abs(px - stop) or a
        # fee guard: with a 0.1%/side fee the round trip costs 0.2% of notional.
        # A stop tighter than 0.6% of price makes the fee a third of the risk
        # budget, so the trade cannot be won in expectation - skip it.
        # (60-session backtest: -879 without this filter, +246 with it.)
        if stop_dist < px * S07_MIN_STOP_PCT:
            continue
        qty = size_by_risk(eq, px, stop_dist, POS_PCT, 0.01)
        if qty > 0 and open_position(bs, sym, side, qty, px, stop, why, ctx.now):
            session["done"].append(sym)

# ---- s08: Pre-Market High/Low Breakout & Retest (15m, prepost) ----
S08_SYMS = ["AAPL", "MSFT", "NVDA", "TSLA"]
# PAUSED for new entries (open positions are still managed and exited below).
# A 60-session 15m replay of this exact rule (pre-market high/low break, stop
# 1 ATR, 15:45 exit) lost money BEFORE fees on every symbol: -1783 gross over
# 209 trades, 25% win rate. The pattern has no edge, so the 0.2% round trip
# only deepens the loss. Flip to False to resume once the exit logic is fixed.
S08_PAUSED = False
def s08_universe(ctx):
    """US mover tape, not four names: the day-trade rule is symbol agnostic."""
    out = list(S08_SYMS)
    try:
        out += [s for s in top_movers("us", ctx, top_n=8) if s not in out]
    except Exception:
        pass
    return out[:12]
def s08(bs, ctx):
    if not us_open():
        return
    now_ms = time.time() * 1000
    for sym in s08_universe(ctx):
        kl = ctx.candles(sym, "15m", "5d", prepost=True)
        if len(kl) < 10:
            continue
        px = ctx.live(sym) or kl[-1]["c"]
        bs["last_prices"][sym] = px
        a = atr(kl, 14)[-1] or (px * 0.004)
        # manage first: works even when today's pre-market/regular bars are missing
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            p["bars"] += 1
            px_e = sane_px(sym, px, ctx, kl)
            hit = (p["side"] > 0 and px_e <= p["stop"]) or (p["side"] < 0 and px_e >= p["stop"])
            eod = et_hm(now_ms) >= 15 * 60 + 45
            if eod and hold_through_eod(p, px_e, _day_now()):
                eod = False
            if hit or eod:
                row = close_position(bs, sym, px_e, "stop" if hit else "eod", ctx.now)
                row[1] = "s08"; record_trade("s08", bs, row)
            continue
        if S08_PAUSED:      # new entries off; the manage/exits above still run
            continue
        # today from the CLOCK, not from kl[-1]: on a holiday (or before 09:30 ET)
        # the old code measured YESTERDAY's pre-market range.
        today = day_of(now_ms)
        pre = [k for k in kl if day_of(k["t"]) == today and et_hm(k["t"]) < 9 * 60 + 30]
        reg = [k for k in kl if day_of(k["t"]) == today and et_hm(k["t"]) >= 9 * 60 + 30]
        if len(pre) < 2 or not reg:
            continue
        pm_h = max(k["h"] for k in pre)
        pm_l = min(k["l"] for k in pre)
        if len(bs["positions"]) >= 3:
            continue
        sess = session_slots(bs, "s08_session", today)
        if sym in sess["done"]:
            continue
        cut = mkt_entry_cutoff_min(sym)
        if cut is not None and mkt_hm(now_ms, sym) >= cut:
            continue
        eq = bot_equity(bs)
        last_c = reg[-1]["c"]
        if last_c > pm_h:
            stop = pm_h - a
            # size on the stop we actually place (was 1 ATR while the stop sat
            # a whole ATR away) - keeps risk at the intended 1%
            qty = size_by_risk(eq, px, abs(px - stop) or a, POS_PCT, 0.01)
            if qty > 0 and open_position(bs, sym, 1, qty, px, stop, "pm-high-break", ctx.now):
                sess["done"].append(sym)
        elif last_c < pm_l:
            stop = pm_l + a
            qty = size_by_risk(eq, px, abs(px - stop) or a, POS_PCT, 0.01)
            if qty > 0 and open_position(bs, sym, -1, qty, px, stop, "pm-low-break", ctx.now, ctx=ctx):
                sess["done"].append(sym)

# ---- s09: Statistical Arbitrage / Pairs Trading (daily, z-score) ----
# 2 Dec 2026, measured before adding a pair: seven same-sector Indian pairs
# (chosen by the business they are in, not by their result) on two years of
# daily bars, first year in sample and second out, Rs 1L per pair, delivery tax
# on both legs, z>2 in and |z|<0.5 or ten days out - the rule this bot runs.
# Out-of-sample net was +19,667 across the seven: TCS/INFY +10,193, RELIANCE/LT
# +11,198 and HDFCBANK/KOTAKBANK +4,978 carried it, while SBIN/AXISBANK -386
# and KOTAKBANK/AXISBANK -3,827 lost. The two winners that were missing are in
# now, the losers are not. More pairs on the same 2-pair risk budget means more
# chances to fill, not more money at risk.
S09_PAIRS = [("KO", "PEP"), ("XOM", "CVX"), ("MA", "V"), ("HD", "LOW"), ("JPM", "BAC"),
             ("HDFCBANK.NS", "ICICIBANK.NS"), ("TCS.NS", "INFY.NS"),
 ("RELIANCE.NS", "LT.NS"), ("HDFCBANK.NS", "KOTAKBANK.NS"),
 ("BTC-USD", "ETH-USD")]
# Each pair risks the 0.10 log-spread stop on 30% of the book = 3% of capital,
# and a 10-day hold compounds that. Three pairs (the old limit) allowed 9% of
# capital at risk on one idea family; two is the same shape as the single-name
# bots. ARENA_MAX_PAIRS raises it again.
MAX_PAIRS = int(os.environ.get("ARENA_MAX_PAIRS", "2"))


def s09(bs, ctx):
    for a_sym, b_sym in S09_PAIRS:
        ka = ctx.candles(a_sym, "1d", "1y")
        kb = ctx.candles(b_sym, "1d", "1y")
        if len(ka) < 70 or len(kb) < 70:
            continue
        n = min(len(ka), len(kb))
        ca = [k["c"] for k in ka[-n:]]
        cb = [k["c"] for k in kb[-n:]]
        spread = [math.log(x / y) for x, y in zip(ca, cb)]
        z = zscore(spread, 60)
        i = n - 1
        pa = ctx.live(a_sym) or ca[i]
        pb = ctx.live(b_sym) or cb[i]
        bs["last_prices"][a_sym] = pa
        bs["last_prices"][b_sym] = pb
        key = f"{a_sym}/{b_sym}"
        live_spread = math.log(pa / pb) if (pa and pb and pa > 0 and pb > 0) else spread[i]
        bs["last_prices"][key] = live_spread

        if key in bs["positions"]:
            p = bs["positions"][key]
            p["bars"] += 1
            cur = live_spread
            stop_hit = (p["side"] > 0 and cur <= p["stop"]) or (p["side"] < 0 and cur >= p["stop"])
            # Exit when spread mean-reverts to within 0.5 std dev, or stop hit, or max 10 days
            opened_dt = datetime.fromisoformat(p.get("opened", ctx.now))
            days_held = (datetime.fromisoformat(ctx.now) - opened_dt).total_seconds() / 86400.0
            if z[i] is not None and abs(z[i]) < 0.5:
                row = close_position(bs, key, cur, "z-revert", ctx.now)
                row[1] = "s09"; record_trade("s09", bs, row)
            elif stop_hit:
                row = close_position(bs, key, cur, "spread-stop", ctx.now)
                row[1] = "s09"; record_trade("s09", bs, row)
            elif days_held >= 10.0:
                row = close_position(bs, key, cur, "time-exit-10d", ctx.now)
                row[1] = "s09"; record_trade("s09", bs, row)
            continue
        if len(bs["positions"]) >= MAX_PAIRS or z[i] is None:
            if len(bs["positions"]) >= MAX_PAIRS and z[i] is not None and abs(z[i]) > 2:
                g = bs.setdefault("gates", {})
                g["pair"] = g.get("pair", 0) + 1
                log(f"  SKIP {key} (z={z[i]:+.2f}): {MAX_PAIRS} pairs already open")
            continue
        eq = bot_equity(bs)
        notional = eq * 0.30
        if z[i] > 2:      # spread rich: short A, long B
            entry = live_spread
            qty = notional   # pnl = notional * delta(log-spread)
            if open_position(bs, key, -1, qty, entry, entry + 0.10, "z>2-short-spread", ctx.now):
                bs["positions"][key]["legs"] = (a_sym, b_sym, -1)
                bs["positions"][key]["mark"] = entry
        elif z[i] < -2:   # spread cheap: long A, short B
            entry = live_spread
            qty = notional
            if open_position(bs, key, 1, qty, entry, entry - 0.10, "z<-2-long-spread", ctx.now):
                bs["positions"][key]["legs"] = (a_sym, b_sym, 1)
                bs["positions"][key]["mark"] = entry
    # mark pair positions to current spread for equity
    for key, p in bs["positions"].items():
        if "legs" in p:
            a_sym, b_sym, _ = p["legs"]
            pa = bs["last_prices"].get(a_sym); pb = bs["last_prices"].get(b_sym)
            if pa and pb:
                cur = math.log(pa / pb)
                bs["last_prices"][key] = cur

# ---- s10: Overnight Edge + Turnaround Tuesday (daily, US + India) ----
S10_SYMS = ["SPY", "NIFTYBEES.NS"]
def s10(bs, ctx):
    for sym in S10_SYMS:
        kl = ctx.candles(sym, "1d", "1y")
        if len(kl) < 10:
            continue
        c = [k["c"] for k in kl]
        px = ctx.live(sym) or c[-1]
        bs["last_prices"][sym] = px
        today = datetime.now(mkt_tz(sym))
        today_key = today.strftime("%Y-%m-%d")
        day_meta = f"last_day_{sym}"
        # Overnight edge: buy at close, sell next open. Daily cadence: one entry per day,
        # exit on the next trading day's first cycle.
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            # sell at next day's open (first cycle after market open on a later day)
            if p.get("day") != today_key and mkt_open(sym):
                exit_px = px
                # Stale-quote guard: in the first minutes after the open Yahoo's meta
                # still shows the PREVIOUS close, so "sell at the open" filled at
                # yesterday's close == the entry price -> a fake flat trade that only
                # pays fees (25 Nov: NIFTYBEES entered 289.43, "exited" 289.43 while
                # the real open was 292.86, missing ~35 per bot).
                # If the quote equals the entry, fall back to the day's first intraday
                # print; if that is not available yet, wait one cycle and retry.
                if exit_px and p.get("entry") and abs(exit_px - p["entry"]) <= max(1e-9, abs(p["entry"]) * 1e-6):
                    try:
                        m5 = ctx.candles(sym, "5m", "1d", drop_last=False)
                    except Exception:
                        m5 = []
                    tday = mkt_day(time.time() * 1000, sym)
                    tb5 = [k for k in m5 if mkt_day(k["t"], sym) == tday]
                    if not tb5:
                        continue   # no fresh price yet - retry next cycle
                    exit_px = tb5[0]["o"] or tb5[0]["c"]
                    bs["last_prices"][sym] = exit_px
                    log(f"  s10 {sym} stale open quote {px}; using first 5m print {exit_px}")
                row = close_position(bs, sym, exit_px, "overnight-exit", ctx.now)
                row[1] = "s10"; record_trade("s10", bs, row)
            continue
        if len(bs["positions"]) >= 2 or bs["meta"].get(day_meta) == today_key:
            continue
        # enter only near the close to approximate buy-at-close
        entry_min = 15 * 60 + 15 if is_india(sym) else 15 * 60 + 45
        if not mkt_open(sym) or (today.hour * 60 + today.minute) < entry_min:
            continue
        eq = bot_equity(bs)
        # Turnaround Tuesday: Tuesday after >=2 consecutive down days
        consec_down = 0
        for j in range(len(c) - 1, 0, -1):
            if c[j] < c[j - 1]:
                consec_down += 1
            else:
                break
        is_tuesday = today.weekday() == 1
        overnight = True   # always run overnight edge
        if overnight or (is_tuesday and consec_down >= 2):
            qty = (eq * 0.45) / px
            reason = "turnaround-tuesday" if (is_tuesday and consec_down >= 2) else "overnight-edge"
            if qty > 0 and open_position(bs, sym, 1, qty, px, px * 0.95, reason, ctx.now):
                bs["positions"][sym]["day"] = today_key
                bs["meta"][day_meta] = today_key

# =====================================================================
#  INTRADAY SHORT SUITE (s11-s13) — ported from TradingView Pine v5
#  Universe = top movers per OPEN market, ranked by RVOL x |day-move|
#  (port of top_movers_scanner.py, stdlib only). Pine params kept:
#  10% equity per trade, max 1 position, RR 2:1, entry sessions
#  09:30-15:00 / 13:00-15:05 exchange-local, EOD flatten 15:15.
#  Crypto = 24x7 "exchange" in UTC (same windows, UTC clock).
# =====================================================================
NIFTY_50 = [
    "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS",
    "HINDUNILVR.NS", "ITC.NS", "SBIN.NS", "BHARTIARTL.NS", "KOTAKBANK.NS",
    "LT.NS", "AXISBANK.NS", "ASIANPAINT.NS", "MARUTI.NS", "TITAN.NS",
    "SUNPHARMA.NS", "BAJFINANCE.NS", "WIPRO.NS", "ULTRACEMCO.NS", "NTPC.NS",
    "POWERGRID.NS", "M&M.NS", "TMPV.NS", "TATASTEEL.NS", "ADANIENT.NS",
    "ADANIPORTS.NS", "JSWSTEEL.NS", "COALINDIA.NS", "HCLTECH.NS", "TECHM.NS",
    "ONGC.NS", "INDUSINDBK.NS", "BAJAJFINSV.NS", "GRASIM.NS", "DRREDDY.NS",
    "CIPLA.NS", "BRITANNIA.NS", "NESTLEIND.NS", "EICHERMOT.NS", "HEROMOTOCO.NS",
]
US_TOP_LIQUID = [
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AMD",
    "NFLX", "AVGO", "JPM", "BAC", "GS", "XOM", "CVX", "LLY",
    "UNH", "COIN", "MSTR", "PLTR", "SMCI", "ARM", "MU", "QCOM",
    "INTC", "BA", "DIS", "CRM", "ORCL", "ADBE",
]
CRYPTO_TOP_20 = [
    "BTC-USD", "ETH-USD", "SOL-USD", "BNB-USD", "XRP-USD",
    "DOGE-USD", "ADA-USD", "AVAX-USD", "LINK-USD", "DOT-USD",
    # MATIC/UNI/APT lost their plain "-USD" tickers on Yahoo (404 every cycle,
    # so 3 of 20 movers were silently missing). These suffixed ids resolve.
    "TRX-USD", "POL28321-USD", "SHIB-USD", "LTC-USD", "BCH-USD",
    "UNI7083-USD", "ATOM-USD", "NEAR-USD", "APT21794-USD", "ARB-USD",
]
# Owner decision, 30 Nov: scan the trusted mid/small caps too, not just the
# index. "Olpo olpo kore sob dokane" - more names, same 1% risk each, so the
# book is spread instead of betting the day on one large cap. Every ticker below
# is a live NSE/Yahoo id; a wrong one is skipped silently by the scanner.
NSE_MID_SMALL = [
    "TATAPOWER.NS", "BEL.NS", "HAL.NS", "IRFC.NS", "RVNL.NS", "POLYCAB.NS",
    "DIXON.NS", "TRENT.NS", "PERSISTENT.NS", "CUMMINSIND.NS", "ASTRAL.NS",
    "PIIND.NS", "SRF.NS", "TATAELXSI.NS", "MOTHERSON.NS", "ASHOKLEY.NS",
    "BHARATFORG.NS", "GODREJPROP.NS", "OBEROIRLTY.NS", "INDHOTEL.NS",
    "VOLTAS.NS", "HAVELLS.NS", "HFCL.NS", "IDFCFIRSTB.NS", "ETERNAL.NS",
    "PAYTM.NS", "IRCTC.NS", "DMART.NS", "LICI.NS", "JIOFIN.NS", "NAUKRI.NS",
    "CHOLAFIN.NS", "BANKBARODA.NS", "PNB.NS", "CANBK.NS", "SAIL.NS",
    "NMDC.NS", "IDEA.NS",
]
US_MID_LIQUID = [
    "UBER", "SHOP", "WMT", "COST", "KO", "PEP", "PFE", "MRK", "TXN",
    "LRCX", "AMAT", "NOW", "SNOW", "PANW", "CRWD", "DDOG", "NET", "ZS",
    "TTD", "ROKU", "RBLX", "U", "AFRM", "SOFI",
]
# Owner decision, 1 Dec: scan the whole trusted liquid slice, not a handful of
# names. These are index-league liquid tickers (S&P/Nasdaq 100 core and NSE 100/200)
# so the fee, spread and slippage assumptions still hold. A wrong or delisted id
# is skipped by the scanner instead of breaking the cycle.
US_LIQUID_WIDE = """V MA HON CAT DE GE RTX LMT NOC GD T VZ TMUS CMCSA HD LOW TGT NKE SBUX MCD PG CL KMB GIS KHC MDLZ JNJ ABBV BMY GILD AMGN VRTX REGN TMO DHR ABT ISRG SYK MDT CVS CI ELV MS C WFC SCHW BLK AXP PYPL OXY SLB HAL MPC PSX VLO COP EOG OKE WMB KMI UNP CSX NSC FDX UPS DAL UAL LUV EMR ETN PH ITW IBM CSCO ACN EA ZM DOCU TWLO OKTA MDB SPOT PINS SNAP ADI NXPI ON MRVL MCHP KLAC ASML COF USB PNC TFC BK STT NTRS MCO SPGI ICE CME BRK-B LIN SHW APD ECL NEM FCX AA CLF DOW DD MMM""".split()
NSE_LIQUID_WIDE = """ADANIGREEN.NS ADANIPOWER.NS ATGL.NS AMBUJACEM.NS ACC.NS BAJAJ-AUTO.NS BALKRISIND.NS BANDHANBNK.NS BANKINDIA.NS BHEL.NS BIOCON.NS BOSCHLTD.NS BPCL.NS CGPOWER.NS COLPAL.NS CONCOR.NS CROMPTON.NS DABUR.NS DALBHARAT.NS DEEPAKNTR.NS DIVISLAB.NS DLF.NS GAIL.NS GLENMARK.NS GODREJCP.NS GUJGASLTD.NS HDFCAMC.NS HDFCLIFE.NS HINDALCO.NS HINDPETRO.NS ICICIGI.NS ICICIPRULI.NS IEX.NS INDIGO.NS INDUSTOWER.NS IOC.NS IPCALAB.NS JINDALSTEL.NS JUBLFOOD.NS KPITTECH.NS KALYANKJIL.NS LAURUSLABS.NS LICHSGFIN.NS LODHA.NS LUPIN.NS MUTHOOTFIN.NS NATIONALUM.NS NBCC.NS NHPC.NS NLCINDIA.NS OFSS.NS PAGEIND.NS PIRAMALFIN.NS PETRONET.NS PFC.NS PIDILITIND.NS RECLTD.NS SBICARD.NS SBILIFE.NS SHREECEM.NS SIEMENS.NS SUNTV.NS SUPREMEIND.NS TATACHEM.NS TATACOMM.NS TATACONSUM.NS TIINDIA.NS TORNTPHARM.NS TVSMOTOR.NS UBL.NS UNITDSPR.NS UPL.NS VEDL.NS ZYDUSLIFE.NS ABCAPITAL.NS AUBANK.NS BATAINDIA.NS COFORGE.NS ESCORTS.NS EXIDEIND.NS FEDERALBNK.NS GMRAIRPORT.NS HUDCO.NS IRB.NS JSWENERGY.NS KEI.NS LTTS.NS MFSL.NS MPHASIS.NS MRF.NS RBLBANK.NS SONACOMS.NS SUNDARMFIN.NS UJJIVANSFB.NS VGUARD.NS YESBANK.NS""".split()
MOVER_UNIVERSES = {"nifty": list(dict.fromkeys(NIFTY_50 + NSE_MID_SMALL + NSE_LIQUID_WIDE)),
                   "us": list(dict.fromkeys(US_TOP_LIQUID + US_MID_LIQUID + US_LIQUID_WIDE)),
                   "crypto": CRYPTO_TOP_20}
# Crypto trading is OFF (the 24x7 mover universe is still scanned-in-name only when
# this is True; open crypto positions are still managed and exited normally).
# 6 sessions of live data: crypto 221 round trips, -572 gross and -2324 net, i.e.
# NEGATIVE edge in the signal itself, while India (+595 gross) and US (+247 gross)
# were positive. Flip back to True only after the mover signal proves an edge.
CRYPTO_TRADING = False   # OFF for now (decision 28 Nov 2026): 6 sessions showed a
# negative edge (-2,292 net on 222 round trips, 76% of it fees) and crypto never
# flattens at EOD, so a bad entry can sit open indefinitely. Bots still hold
# crypto symbols in their lists; entries are refused here, exits are untouched.
_CRYPTO_LOG = {"t": 0.0}
# A cold boot fetches every US name at once and Yahoo answers 429 for the whole
# burst (shared Render IP). Until now that emptied the candles and every bot threw.
# Keep the last good bars per symbol and serve them for up to 6h instead.
_STALE = {}             # (sym, interval, rng, prepost, drop_last) -> (ts, kl)
_STALE_HIT = {"n": 0}
# Every cycle used to refetch every candle, so a 2.5 min loop fired hundreds of
# Yahoo calls an hour from one shared IP - that is what actually earned the 429s.
# A bar only changes once per interval, so serve it from memory for a while.
_RING = {}              # same key -> (ts, kl)
_RING_HIT = {"n": 0}
RING_TTL = {"1m": 45, "2m": 90, "5m": 240, "15m": 600, "30m": 900,
            "1h": 1200, "1d": 1800}
_MOVERS_CACHE = {}      # market -> (ts, [sym,...])
_INTRADAY_CACHE = {}    # (sym, interval, rng) -> (ts, kl)
_SCAN = {}              # market -> {"i": cursor, "rows": {sym: (ts, score)}}
MOVERS_TTL = 300        # rescan movers every 5 min
# A 300-name universe cannot be quoted inside one 30 s cycle on a free instance
# (one HTTP call per symbol), so the scanner sweeps a chunk per pass and ranks
# from the scores collected in the last SCAN_TTL. 70 names x 4 passes covers the
# whole book every ~20 min and the top 12 are always the hottest of that sweep.
SCAN_CHUNK = int(os.environ.get("ARENA_SCAN_CHUNK", "70"))
SCAN_TTL = 1500
INTRA_TTL = {"5m": 120, "60m": 3600}

_BULK_SCAN = {"t": 0.0, "n": 0, "top": []}   # last whole-tape NSE sweep

def _bulk_nifty(top_n):
    """The ENTIRE NSE tape in ~15 bulk quote calls, so no 176-name rotation is
    needed while Upstox is live. Liquidity is the trust filter: turnover first,
    then rank by the size of the day move."""
    _BULK_SCAN["try"] = _BULK_SCAN.get("try", 0) + 1
    if upstox is None or not _use_upstox("RELIANCE.NS"):
        _BULK_SCAN["skip"] = "no upstox / mode"
        return []
    try:
        syms = upstox.nse_movers(top_n=top_n)
    except Exception as e:
        _BULK_SCAN.update({"t": time.time(), "err": repr(e)[:200]})
        return []
    _BULK_SCAN["syms"] = len(syms)
    if not syms:
        return []
    snap = getattr(upstox, "_SNAP", {}) or {}
    _BULK_SCAN.update({"t": time.time(), "n": len(snap.get("rows") or []),
                       "top": snap.get("last_pick") or []})
    return syms

def top_movers(market, ctx, top_n=None):
    top_n = top_n or MOVERS_TOP_N
    """Mover_Score = RVOL x |Day_Move_%| on liquid universe (daily bars)."""
    hit = _MOVERS_CACHE.get(market)
    if hit and time.time() - hit[0] < MOVERS_TTL:
        return hit[1]
    if market == "nifty":
        syms = _bulk_nifty(top_n)
        if syms:
            _MOVERS_CACHE[market] = (time.time(), syms)
            return syms
    uni = MOVER_UNIVERSES[market]
    now = time.time()
    sc = _SCAN.setdefault(market, {"i": 0, "rows": {}})
    n = min(SCAN_CHUNK, len(uni))
    for k in range(n):
        sym = uni[(sc["i"] + k) % len(uni)]
        try:
            kl = ctx.candles(sym, "1d", "2mo", drop_last=False)
            if len(kl) < 22:
                continue
            prev_c = kl[-2]["c"]
            cur = kl[-1]
            if prev_c <= 0:
                continue
            avg_vol = sum(k["v"] for k in kl[-21:-1]) / 20.0
            if avg_vol <= 0:
                continue
            rvol = cur["v"] / avg_vol
            move = (cur["c"] - prev_c) / prev_c * 100.0
            sc["rows"][sym] = (now, rvol * abs(move))
        except Exception:
            continue
    sc["i"] = (sc["i"] + n) % max(len(uni), 1)
    rows = [(score, s) for s, (ts, score) in sc["rows"].items() if now - ts < SCAN_TTL]
    rows.sort(reverse=True)
    syms = [s for _, s in rows[:top_n]]
    _MOVERS_CACHE[market] = (time.time(), syms)
    return syms

def mover_universe(ctx):
    syms = []
    if mkt_open("RELIANCE.NS"):
        syms += top_movers("nifty", ctx)
    if us_open():
        syms += top_movers("us", ctx)
    if CRYPTO_TRADING:
        syms += top_movers("crypto", ctx)
    return syms

def intraday(sym, interval, rng, ctx):
    """Cross-cycle TTL cache for intraday bars (Ctx cache is per-cycle)."""
    key = (sym, interval, rng)
    hit = _INTRADAY_CACHE.get(key)
    if hit and time.time() - hit[0] < INTRA_TTL.get(interval, 120):
        return hit[1]
    kl = ctx.candles(sym, interval, rng)
    if kl:
        _INTRADAY_CACHE[key] = (time.time(), kl)
    return kl

def vwap_series(kl, sym):
    """Day-anchored VWAP on hlc3 (Pine ta.vwap), resets each market-local day."""
    out = [None] * len(kl)
    day, pv, vv = None, 0.0, 0.0
    for i, k in enumerate(kl):
        d = mkt_day(k["t"], sym)
        if d != day:
            day, pv, vv = d, 0.0, 0.0
        pv += (k["h"] + k["l"] + k["c"]) / 3.0 * k["v"]
        vv += k["v"]
        out[i] = pv / vv if vv > 0 else k["c"]
    return out

# ---- clock-exit experiment (audit of 599 trades) -------------------------
# 74% of all exits were clock-based (eod 307 + time-exit 138). Those 445 trades
# made +Rs 1,539 gross and paid Rs 3,079 of fees: the bots were closing just to
# close, then paying a fresh entry fee to re-enter. So at EOD a trade that is
# already in profit by more than the round-trip fee is kept; the stop/target
# still manages it overnight. Capped at EOD_HOLD_MAX sessions, and set
# EOD_HOLD_PCT = 99 to turn the whole experiment off.
EOD_HOLD_PCT = 0.25      # % move needed to justify holding through the close
EOD_HOLD_MAX = 3         # at most 3 sessions, then flatten regardless
# Scalp bots are intraday by definition: carrying their winners overnight turned
# s11 MSTR into a 3-day position and s12 DRREDDY into an NSE position still open
# after the 15:30 close, where it silently became a 0.22% delivery trade.
NO_EOD_CARRY = {"s11", "s12", "s13", "s14"}

# ---- churn gates (audit of the 621 archived trades) ----------------------
# Gross was +Rs 74 across 599 trades while fees were Rs 4,389: each marginal
# trade is worth about -Rs 7. Two habits fed that: (a) 76% of a bot's trades on
# the same symbol came within 30 min of its previous exit (median gap 2 min), so
# a forced exit was immediately re-bought at the same price, paying a new fee;
# (b) 26% of stop-outs had a risk distance under 0.3%, i.e. smaller than the
# 0.2% round trip. Both are now blocked at the single entry funnel.
REENTRY_COOLDOWN_MIN = 30    # same bot, same symbol: no re-entry for 30 min
MIN_RISK_PCT = float(os.environ.get("ARENA_MIN_RISK", "0.30"))  # risk distance floor, %
# Owner decision (2 Dec): the book runs on the unlimited plan, so a trade costs
# only statutory tax - 0.036% a round trip intraday on NSE, 0.003% in the US.
# Demanding a move 2x that tax threw away setups that cleared their own charges:
# the hurdle is now 1.25x, a slippage cushion rather than a fat margin. Raise
# ARENA_FEE_MULT to be stricter again without a deploy.
FEE_TRIPLE = float(os.environ.get("ARENA_FEE_MULT", "1.25"))
# A 5m intraday bot holds for minutes and pays 0.036% a round trip, so a 0.15%
# stop already clears the tax four times over; the 0.30% swing floor is for money
# that stays overnight and pays 0.222%.
INTRADAY_MIN_RISK = float(os.environ.get("ARENA_MIN_RISK_INTRADAY", "0.15"))
# NSE ticket floor. It used to be Rs 25,000 because a Rs 60 fixed block (2x Rs 20
# brokerage + Rs 20 DP) made a small ticket pay 2-7%. The platform fee is ZERO now
# (29 Nov), and everything left is proportional (STT, stamp, exchange, GST), so a
# Rs 11,000 delivery trip costs the same 0.222% as a Rs 25,000 one. The floor only
# has to stop dust: Rs 10,000. It was blocking real setups - s03's NIFTYBEES entry
# (Rs 11,564) was refused every cycle because lifting it to Rs 25,000 risked 2.2%.
MIN_IN_NOTIONAL = float(os.environ.get("ARENA_MIN_IN", "10000"))
# US ticket floor: with a funded USD float only the USD 0.35 order minimum applies
# (0.26%/side at Rs 15k). Converting cash per trade adds USD 2 (~Rs 186) a side,
# so the floor has to rise to Rs 45k to keep the fee near 0.5%/side.
MIN_US_NOTIONAL = 15000.0 if US_PRECONVERTED else 45000.0
MAX_TRADE_RISK_PCT = 2.0     # never lift a trade to the minimum if it risks more
# Net-exposure caps, per bot, set by council round 2 (4 of 4 wanted a same-side
# rule; the 30% net cap alone would NOT have stopped SPY short + NVDA short).
MAX_NET_MARKET_PCT = 30.0    # |signed notional| per market, % of that bot's equity
MAX_SAME_SIDE_MARKET_PCT = 40.0   # gross, same direction, per market: a 30% single
# position must stay legal, so this is a belt-and-braces guard for stacked names
# (SPY short 30% + NVDA short 23.6% = 53.6% would be refused here even if the net
# cap were loosened later).
EOD_ENTRY_BLOCK_MIN = 20     # no new entries in the last 20 min before flatten
# Capital-utilisation knobs, set from the Render dashboard > Environment (no code
# change, reversible without a deploy). Defaults are the council's measured 30/40;
# an owner who wants a bigger book raises them and accepts the bigger swings.
# NSE cash costs 0.2224% a round trip vs 0.004% in the US, so the two markets get
# separate ceilings: the US can carry a much larger position for the same fee.
# 20% per position, not 30%: the same-side cap is 50% of the bot book, so 30%+30%
# = 60% was refused and every NSE bot could hold only ONE position at a time
# (s01 saw 72 refusals in one morning). Two 20% slots fit inside the cap with a
# 10% buffer left for the stop. Tunable: ARENA_POS_PCT=0.20
POS_PCT = float(os.environ.get("ARENA_POS_PCT", "0.20"))
NET_CAP_PCT = float(os.environ.get("ARENA_NET_CAP", "50"))
NET_CAP_PCT_US = float(os.environ.get("ARENA_NET_CAP_US", "80"))
SIDE_CAP_PCT = float(os.environ.get("ARENA_SIDE_CAP", "50"))
DAILY_STOP_PCT = float(os.environ.get("ARENA_DAILY_STOP", "2"))
# auto = intraday charges when the position is opened and closed on the same
# exchange day, delivery charges when it is carried overnight. "intraday" or
# "delivery" force one model (useful for a backtest).
FEE_MODE = os.environ.get("ARENA_FEE_MODE", "auto").lower()
# Owner's ask: Rs 600 a day on a Rs 1 lakh book = 0.6% a day. Shown next to the
# real number every cycle so the gap is visible instead of assumed.
DAILY_TARGET_PCT = float(os.environ.get("ARENA_DAILY_TARGET", "0"))
# Owner rule: a bot that cannot pay for itself is closed. Evidence-based, not
# opinion-based: after RETIRE_MIN_TRADES closed trades, a bot whose net P&L is
# <= 0 stops taking new entries (its open positions are still managed out).
RETIRE_MIN_TRADES = int(os.environ.get("ARENA_RETIRE_TRADES", "20"))
RETIRE_MIN_NET = float(os.environ.get("ARENA_RETIRE_NET", "0"))
MOVERS_TOP_N = int(os.environ.get("ARENA_MOVERS", "12"))

def net_cap_pct(market):
    return NET_CAP_PCT_US if market == "US" else NET_CAP_PCT

HALTED = set()   # bot ids with new entries refused after the daily loss stop


def _day_now():
    return str(datetime.now(IST).date())


def hold_through_eod(p, px, day):
    """True = do not flatten this position at EOD (decided once per session)."""
    if p.get("eod_holds", 0) >= EOD_HOLD_MAX:
        return False
    if p.get("eod_held_day") == day:
        return True
    try:
        move = p["side"] * (float(px) - p["entry"]) / p["entry"] * 100.0
    except Exception:
        return False
    if move < EOD_HOLD_PCT:
        return False
    p["eod_holds"] = p.get("eod_holds", 0) + 1
    p["eod_held_day"] = day
    return True


def repair_broken_book(st):
    """A bot can lose its whole Rs 1 lakh but never more (no leverage). A book
    that shows a negative equity was corrupted by a bad fill; undo the single
    implausible trade instead of letting a fake loss poison the season."""
    fixed = []
    for bid, bs in st.get("bots", {}).items():
        try:
            eq = bot_equity(bs)
        except Exception:
            continue
        start = bs.get("start_equity") or CAPITAL
        if eq >= -1.0:
            continue
        rows = bs.get("closed_trades") or []
        worst = None
        for r in rows:
            try:
                if r[7] <= -0.5 * start:
                    worst = r
                    break
            except Exception:
                continue
        if worst is None:
            log(f"  REPAIR {bid}: equity {eq:,.2f} is impossible but no bad trade found")
            continue
        bs["cash"] = round(bs.get("cash", 0.0) - worst[7], 2)
        undo = round(-worst[7], 2)
        rows.remove(worst)
        try:
            if os.path.exists(TRADES_F):
                with open(TRADES_F, encoding="utf-8") as fh:
                    lines = fh.readlines()
                keep = [ln for ln in lines
                        if not (ln.startswith(str(worst[0])) and f",{bid}," in ln
                                and f",{worst[2]}," in ln)]
                if len(keep) != len(lines):
                    with open(TRADES_F, "w", encoding="utf-8", newline="") as fh:
                        fh.writelines(keep)
        except Exception as e:
            log(f"  REPAIR {bid}: could not clean the trade log: {e}")
        for h in st.get("equity_history") or []:
            v = h.get(bid)
            if isinstance(v, (int, float)) and v < -1:
                h[bid] = round(v + undo, 2)
                h["total"] = round(h.get("total", 0.0) + undo, 2)
        pnl_undo = worst[7]
        fixed.append((bid, worst[2], -pnl_undo, bs["cash"]))
        log(f"  REPAIR {bid}: undid {worst[2]} {worst[3]} closed at {worst[6]:,.2f} "
            f"for {pnl_undo:+,.0f} (impossible: more than the bot's capital)")
    return fixed


def sane_px(sym, px, ctx, kl=None):
    """A quote that no recent candle ever touched is a dead feed, not a fill.

    Entries already refuse a stale feed (feed_age_min), exits did not: s07's
    NVDA short was closed at 151.14 while the last trade had been 147.6 for six
    hours, so the book booked a loss the market never printed (and the mirror
    case would have booked a fake profit). Anything more than 0.5% outside the
    last three bars is clipped to that bar's high/low and logged.
    """
    if px is None:
        return px
    if kl is None:
        try:
            kl = intraday(sym, "5m", "5d", ctx)
        except Exception:
            return px
    if not kl:
        return px
    lo = min(k["l"] for k in kl[-3:])
    hi = max(k["h"] for k in kl[-3:])
    if is_usd(sym) and not is_crypto(sym) and lo > 0:
        # Ctx.candles already converts USD to INR. Multiply only when the quote
        # clearly sits at the raw-USD scale, otherwise a second conversion
        # invented a 92x price and closed s11's MSTR short at Rs 670,656.
        f = _FX or USDINR_FALLBACK
        if abs(math.log(max(px, 1e-9) / lo)) > abs(math.log(max(px, 1e-9) / (lo * f))):
            lo, hi = lo * f, hi * f
    if lo * 0.995 <= px <= hi * 1.005:
        return px
    fix = hi if px > hi else lo
    log(f"  STALE QUOTE {sym} {px:.2f} outside the last bars {lo:.2f}-{hi:.2f} -> exit at {fix:.2f}")
    return fix

def _pine_short_exit(bid, bs, sym, px, ctx, mean_exit=False, kl=None):
    """Stop / 2R target / mean-revert / EOD-15:15 (exchange-local) exit."""
    p = bs["positions"][sym]
    p["bars"] += 1
    px = sane_px(sym, px, ctx, kl)
    hit = px >= p["stop"]
    tgt = p.get("target") is not None and px <= p["target"]
    eod = mkt_hm(time.time() * 1000, sym) >= 15 * 60 + 15
    if eod and bid not in NO_EOD_CARRY and hold_through_eod(p, px, _day_now()):
        eod = False
    carried = (bid in NO_EOD_CARRY and (p.get("opened") or "")[:10] not in ("", _day_now()))
    if hit or tgt or mean_exit or eod or carried:
        reason = ("stop" if hit else ("target-2R" if tgt else
                  ("mean-revert" if mean_exit else ("carry-exit" if carried else "eod"))))
        row = close_position(bs, sym, px, reason, ctx.now)
        row[1] = bid
        record_trade(bid, bs, row)
        return True
    return False

def _pine_short_entry(bs, sym, px, stop, reason, ctx, target=None):
    """10% of equity, single position (Pine default_qty_value=10)."""
    if stop <= px or len(bs["positions"]) >= 1:
        return False
    eq = bot_equity(bs)
    qty = (eq * 0.10) / px
    if qty <= 0:
        return False
    if not open_position(bs, sym, -1, qty, px, stop, reason, ctx.now, ctx=ctx):
        return False
    if target is not None:
        bs["positions"][sym]["target"] = target
    return True

def s11(bs, ctx):
    """01. Programmatic Spike & VWAP Rejection Short (5m, top movers).
    Short when a volume-spiked bar crosses back below VWAP after poking
    above VWAP/PDH; stop = 10-bar spike high, target = 2R."""
    for sym in mover_universe(ctx):
        if not mkt_open(sym):
            continue
        px = ctx.live(sym)
        if px is None:
            continue
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            _pine_short_exit("s11", bs, sym, px, ctx)
            continue
        hm = mkt_hm(time.time() * 1000, sym)
        if not (9 * 60 + 30 <= hm < 15 * 60):
            continue
        kl = intraday(sym, "5m", "5d", ctx)
        daily = ctx.candles(sym, "1d", "1mo")
        if len(kl) < 30 or len(daily) < 2:
            continue
        vw = vwap_series(kl, sym)
        c = [k["c"] for k in kl]
        v = [k["v"] for k in kl]
        vs = sma(v, 20)
        i = len(kl) - 1
        if vw[i] is None or vw[i - 1] is None or vs[i] is None or vs[i - 1] is None:
            continue
        pdh = daily[-1]["h"]
        cross_dn = c[i] < vw[i] and c[i - 1] >= vw[i - 1]
        bearish = c[i] < kl[i]["o"]
        spiked = kl[i - 1]["h"] > vw[i - 1] or kl[i]["h"] > pdh
        vol_sp = v[i] > 1.5 * vs[i] or v[i - 1] > 1.5 * vs[i - 1]
        if cross_dn and bearish and spiked and vol_sp:
            stop = max(k["h"] for k in kl[-10:]) * 1.0005
            risk = max(stop - px, px * 0.001)
            tgt = px - 2 * risk
            if _pine_short_entry(bs, sym, px, stop, "vwap-reject-spike-short", ctx, target=tgt):
                log(f"s11 SHORT {sym} @ {px:.2f} stop {stop:.2f} tgt {tgt:.2f} (VWAP reject + vol spike)")

def s12(bs, ctx):
    """02. OHL (Open=High) + CPR Bearish Breakdown Short (5m, top movers).
    First bar Open=High (0.05% tol) arms the day; short on close below
    CPR bottom + prev close; stop = day high, target = 2R, 1 entry/day."""
    for sym in mover_universe(ctx):
        if not mkt_open(sym):
            continue
        px = ctx.live(sym)
        if px is None:
            continue
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            _pine_short_exit("s12", bs, sym, px, ctx)
            continue
        if mkt_hm(time.time() * 1000, sym) >= 15 * 60 + 15:
            continue
        kl = intraday(sym, "5m", "5d", ctx)
        daily = ctx.candles(sym, "1d", "1mo")
        if len(kl) < 5 or len(daily) < 2:
            continue
        today = mkt_day(time.time() * 1000, sym)
        tb = [k for k in kl if mkt_day(k["t"], sym) == today]
        if not tb:
            continue
        meta = bs["meta"].setdefault("ohl", {}).setdefault(sym, {})
        if meta.get("day") != today:
            f = tb[0]
            meta.update(day=today, armed=abs(f["o"] - f["h"]) <= f["o"] * 0.0005, traded=False)
        meta["dayHigh"] = max(k["h"] for k in tb)
        if not meta.get("armed") or meta.get("traded"):
            continue
        pd = daily[-1]
        pivot = (pd["h"] + pd["l"] + pd["c"]) / 3.0
        bc = (pd["h"] + pd["l"]) / 2.0
        tc = 2.0 * pivot - bc
        cpr_bot = min(bc, tc)
        last = kl[-1]
        if mkt_day(last["t"], sym) != today:
            continue
        if last["c"] < cpr_bot and last["c"] < pd["c"] and last["c"] < last["o"]:
            stop = meta["dayHigh"] * 1.0005
            risk = max(stop - px, px * 0.001)
            tgt = px - 2 * risk
            if _pine_short_entry(bs, sym, px, stop, "ohl-cpr-breakdown-short", ctx, target=tgt):
                meta["traded"] = True
                log(f"s12 SHORT {sym} @ {px:.2f} stop {stop:.2f} tgt {tgt:.2f} (OHL + CPR breakdown)")

def s13(bs, ctx):
    """03. Afternoon Reversal / Sell-the-Rip Short (5m + 1h regime).
    Bear regime = 1h close < 1h EMA200. 13:00-15:05: RSI(3)>75 poke above
    BB(20,2) upper + bearish close -> short; stop = bar high + 1.5 ATR;
    exit at VWAP / BB-mid mean reversion, stop, or 15:15 EOD."""
    for sym in mover_universe(ctx):
        if not mkt_open(sym):
            continue
        px = ctx.live(sym)
        if px is None:
            continue
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            mean_exit = False
            kl = intraday(sym, "5m", "5d", ctx)
            if len(kl) >= 21:
                vw = vwap_series(kl, sym)
                mid = sma([k["c"] for k in kl], 20)
                if (vw[-1] is not None and px <= vw[-1]) or (mid[-1] is not None and px <= mid[-1]):
                    mean_exit = True
            _pine_short_exit("s13", bs, sym, px, ctx, mean_exit=mean_exit)
            continue
        hm = mkt_hm(time.time() * 1000, sym)
        if not (13 * 60 <= hm < 15 * 60 + 5):
            continue
        h1 = intraday(sym, "60m", "3mo", ctx)
        if len(h1) < 201:
            continue
        e200 = ema([k["c"] for k in h1], 200)
        if e200[-1] is None or h1[-1]["c"] >= e200[-1]:
            continue    # bearish HTF regime only
        kl = intraday(sym, "5m", "5d", ctx)
        if len(kl) < 30:
            continue
        c = [k["c"] for k in kl]
        r3 = rsi(c, 3)
        _, _, up = bollinger(c, 20, 2.0)
        i = len(kl) - 1
        if r3[i] is None or up[i] is None:
            continue
        if r3[i] > 75 and kl[i]["h"] >= up[i] and c[i] < kl[i]["o"]:
            a = atr(kl, 14)[-1] or px * 0.004
            stop = max(kl[i]["h"], kl[i - 1]["h"]) + 1.5 * a
            if _pine_short_entry(bs, sym, px, stop, "afternoon-rip-short", ctx):
                log(f"s13 SHORT {sym} @ {px:.2f} stop {stop:.2f} (RSI3 {r3[i]:.0f} > BB upper, bear regime)")

# ---- s14: US VWAP + 9 EMA pullback scalp --------------------------------
# Owner's own rule (30 Nov 2026): trend = price above session VWAP *and* 9 EMA,
# a pullback that touches the 9 EMA, then a bullish/bearish candle closing
# through the previous bar. Stop under the pullback low, target 1.5R, out after
# 60 minutes or by the close. US only on purpose: NSE cash costs 0.222% a round
# trip and the same rule measured -43,836 of net loss on 355 NSE trades (gross
# was +3,516 and fees took 47,352), while US costs 0.004% a side - same numbers,
# fee 55x smaller, +2,036 net. See council_log.jsonl round 5.
# The names the 60-day US test actually measured. SNOW, PANW and NVDA carried
# most of the profit, so they are first-class citizens here, not tape extras.
S14_SYMS = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "TSLA", "AMD", "GOOGL",
            "META", "AMZN", "NFLX", "SNOW", "PANW", "NET", "JPM", "AVGO",
            "COST", "CRM", "ORCL", "INTC"]
S14_RR = 1.5            # target = 1.5x the stop distance
S14_MAX_HOLD = 12       # 12 x 5m = 60 minutes, then time-exit
# Each scalp risks 10% of the book, so two can run without passing the 30% US
# net cap; ARENA_SCALP_POS / ARENA_SCALP_DAY tune it from the dashboard env.
S14_MAX_POS = int(os.environ.get("ARENA_SCALP_POS", "2"))
S14_MAX_PER_DAY = int(os.environ.get("ARENA_SCALP_DAY", "4"))   # per symbol, per session
# Two concurrent scalps must still fit the 50% same-side cap, so each is 20%
# (2 x 20 = 40), not the old 30% that made S14_MAX_POS=2 unreachable. Risk is
# still 1% of the book per trade, because the notional is only the second limit.
S14_PCT = float(os.environ.get("ARENA_SCALP_PCT", "0.25"))
# Owner asked for maximum profit, not a target. The honest lever is size, and
# the honest limit is the drawdown: 1.5% risk per scalp, two scalps at 25% each
# so the same-side cap is exactly 50% and the US net cap is never approached.
S14_RISK = float(os.environ.get("ARENA_SCALP_RISK", "0.015"))
# Strict is what the 60-day test found: 1.5x volume on the breakout candle, a
# tighter touch. Loose scored -0.0051% gross over that window; strict +0.0334%.
S14_STRICT = os.environ.get("ARENA_SCALP_STRICT", "1") != "0"
# The 0.30% swing fee floor blocked 37 of 106 strict signals in the session probe,
# and a scalp already cannot size below a 0.15% stop.
S14_MIN_RISK = float(os.environ.get("ARENA_SCALP_MINRISK", "0.15"))
def scalp_series(kl, sym):
    """The indicators the scalp rule reads, computed once per symbol."""
    vols = [k["v"] for k in kl]
    v20 = [None] * len(kl)
    for i in range(20, len(kl)):
        v20[i] = sum(vols[i - 20:i]) / 20.0
    return {"vw": vwap_series(kl, sym),
            "e9": ema([k["c"] for k in kl], 9),
            "atr": atr(kl, 14),
            "vol20": v20}

def scalp_signal(kl, i, px, S, strict=False, rr=None):
    """s14's entry rule at bar i, as a pure decision.

    Pure on purpose: the replay calls this same function, so a backtest can never
    drift away from the bot it is supposed to be measuring.
    """
    if i < 1 or i >= len(kl):
        return None
    vw, e9, a = S["vw"], S["e9"], S["atr"]
    if vw[i] is None or e9[i] is None or vw[i - 1] is None or e9[i - 1] is None:
        return None
    b, p1 = kl[i], kl[i - 1]
    # strict mode asks for the tighter pullback and real participation: the base
    # rule trades 3,064 times for 0.02% each, which is below any real fee
    tol = 0.001 if strict else 0.002
    if strict:
        v20 = S.get("vol20") or [None] * len(kl)
        if not v20[i] or b["v"] < 1.5 * v20[i]:
            return None
    touched_dn = p1["l"] <= e9[i - 1] * (1 + tol)
    touched_up = p1["h"] >= e9[i - 1] * (1 - tol)
    long_ok = (b["c"] > vw[i] and b["c"] > e9[i] and b["c"] > b["o"]
               and b["c"] > p1["h"] and touched_dn)
    short_ok = (b["c"] < vw[i] and b["c"] < e9[i] and b["c"] < b["o"]
                and b["c"] < p1["l"] and touched_up)
    if not (long_ok or short_ok):
        return None
    side = 1 if long_ok else -1
    av = (a[i] if i < len(a) and a[i] else None) or px * 0.004
    swing = min(p1["l"], b["l"]) if side > 0 else max(p1["h"], b["h"])
    stop = swing - side * 0.05 * av
    risk = abs(px - stop)
    if risk > px * 0.02 or risk < px * 0.0015:
        return None
    return {"side": side, "stop": stop, "risk": risk,
            "target": px + side * (rr or S14_RR) * risk}

def s14_universe(ctx):
    """Six anchors plus the US mover tape, so the scalper is never idle by list."""
    out = list(S14_SYMS)
    try:
        if us_open():
            out += [s for s in top_movers("us", ctx, top_n=14) if s not in out]
    except Exception:
        pass
    return out[:24]

def _scalp_exit(bid, bs, sym, px, ctx):
    """Stop / 1.5R target / 60-minute clock / EOD - whichever comes first."""
    p = bs["positions"][sym]
    p["bars"] += 1
    side = p["side"]
    hit = px <= p["stop"] if side > 0 else px >= p["stop"]
    tgt = p.get("target") is not None and (px >= p["target"] if side > 0 else px <= p["target"])
    eod_m = mkt_eod_min(sym)
    hm = mkt_hm(time.time() * 1000, sym)
    eod = eod_m is not None and hm is not None and hm >= eod_m - 10
    if not (hit or tgt or p["bars"] >= S14_MAX_HOLD or eod):
        return False
    if hit:
        reason = "stop"
    elif tgt:
        reason = "target"
    elif p["bars"] >= S14_MAX_HOLD:
        reason = "time-exit"
    else:
        reason = "eod"
    row = close_position(bs, sym, px, reason, ctx.now)
    row[1] = bid
    record_trade(bid, bs, row)
    return True

def s14(bs, ctx):
    """US 5m scalp: VWAP + 9 EMA trend, pullback touch, breakout candle."""
    syms = s14_universe(ctx)
    # Benched and flat: spend no candle calls at all. Without this the bot kept
    # asking Yahoo for 25 symbols every cycle just to be refused entry later,
    # which is what turned one 429 into a storm.
    if "s14" in PAUSED_BOTS and not any(s in bs["positions"] for s in syms):
        return
    for sym in syms:
        if not mkt_open(sym):
            continue
        px = ctx.live(sym)
        if px is None:
            continue
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            _scalp_exit("s14", bs, sym, px, ctx)
            continue
        if len(bs["positions"]) >= S14_MAX_POS:
            continue
        hm = mkt_hm(time.time() * 1000, sym)
        eod_m = mkt_eod_min(sym)
        if hm is None or eod_m is None or not (9 * 60 + 35 <= hm < eod_m - 20):
            continue
        today = mkt_day(time.time() * 1000, sym)
        meta = bs["meta"].setdefault("scalp14", {}).setdefault(sym, {})
        if meta.get("day") != today:
            meta.update(day=today, n=0)
        if meta.get("n", 0) >= S14_MAX_PER_DAY:
            continue
        kl = intraday(sym, "5m", "5d", ctx)
        if len(kl) < 30:
            continue
        # Judge the bar that has finished, not the one still filling: a forming
        # 5m bar holds a fraction of its volume, so a 1.5x participation test on it
        # almost never passes - which is exactly why the first live session took
        # zero trades on twenty names while the same rule fired 106 times in replay.
        i_sig = max(1, len(kl) - 2)
        sig = scalp_signal(kl, i_sig, px, scalp_series(kl, sym),
                           strict=S14_STRICT, rr=S14_RR)
        if sig is None:
            continue
        # a bar has passed since the signal; do not pay up for a move that is gone
        bc = kl[i_sig]["c"]
        if sig["side"] > 0 and not (bc <= px <= bc * 1.002):
            continue
        if sig["side"] < 0 and not (bc * 0.998 <= px <= bc):
            continue
        if (sig["side"] > 0 and px >= sig["target"]) or (sig["side"] < 0 and px <= sig["target"]):
            continue
        side, stop, tgt, risk = sig["side"], sig["stop"], sig["target"], sig["risk"]
        qty = size_by_risk(bot_equity(bs), px, risk, S14_PCT, S14_RISK)
        if qty <= 0:
            continue
        if not open_position(bs, sym, side, qty, px, stop, "vwap9ema-pullback", ctx.now,
                             min_risk=S14_MIN_RISK):
            continue
        pos = bs["positions"][sym]
        pos["target"] = tgt
        meta["n"] = meta.get("n", 0) + 1
        log(f"s14 {'LONG' if side > 0 else 'SHORT'} {sym} @ {px:.2f} stop {stop:.2f} "
            f"tgt {tgt:.2f} (VWAP+9EMA pullback)")

def replay_scalp(kl, sym, eq0=25000.0, fee_rt=0.000357, risk_pct=0.01,
                 pos_pct=0.20, max_hold=S14_MAX_HOLD, per_day=4,
                 strict=False, rr=None):
    """Walk closed bars and trade s14's rule bar by bar.

    Entry is the NEXT bar's open, never the signal bar's close: the live bot
    cannot buy a bar that has already printed. Inside one bar the stop is assumed
    to be hit before the target, which is the pessimistic reading and the one
    that keeps a backtest honest. The round-trip fee is charged on the entry
    notional, the same way the live book charges it.
    """
    if len(kl) < 40:
        return {"sym": sym, "bars": len(kl), "trades": [], "gross": 0.0,
                "fees": 0.0, "net": 0.0, "equity": round(float(eq0), 2)}
    S = scalp_series(kl, sym)
    eq = float(eq0)
    trades, day_n = [], {}
    i = 30
    while i < len(kl) - 1:
        day = mkt_day(kl[i]["t"], sym)
        if day_n.get(day, 0) >= per_day:
            i += 1
            continue
        sig = scalp_signal(kl, i, kl[i]["c"], S, strict=strict, rr=rr)
        if sig is None:
            i += 1
            continue
        side, stop, tgt = sig["side"], sig["stop"], sig["target"]
        entry = kl[i + 1]["o"]
        risk = abs(entry - stop)
        if entry <= 0 or risk <= 0:
            i += 1
            continue
        qty = min(eq * risk_pct / risk, eq * pos_pct / entry)
        if qty <= 0:
            i += 1
            continue
        exit_px, reason, j = None, None, i + 1
        while j < len(kl):
            bar = kl[j]
            if j > i + 1 and mkt_day(bar["t"], sym) != day:
                exit_px, reason = bar["o"], "eod"
                break
            if side > 0:
                if bar["l"] <= stop:
                    exit_px = bar["o"] if bar["o"] < stop else stop
                    reason = "stop"
                elif bar["h"] >= tgt:
                    exit_px = bar["o"] if bar["o"] > tgt else tgt
                    reason = "target"
            else:
                if bar["h"] >= stop:
                    exit_px = bar["o"] if bar["o"] > stop else stop
                    reason = "stop"
                elif bar["l"] <= tgt:
                    exit_px = bar["o"] if bar["o"] < tgt else tgt
                    reason = "target"
            if exit_px is None and (j - i) >= max_hold:
                exit_px, reason = bar["c"], "time"
            j += 1
            if exit_px is not None:
                break
        if exit_px is None:
            exit_px, reason = kl[-1]["c"], "open-at-end"
        gross = side * (exit_px - entry) * qty
        fee = fee_rt * entry * qty
        eq += gross - fee
        trades.append({"sym": sym, "side": side, "entry": round(entry, 2),
                       "exit": round(exit_px, 2), "qty": round(qty, 2),
                       "notional": round(entry * qty, 2),
                       "reason": reason, "gross": round(gross, 2),
                       "fee": round(fee, 2), "net": round(gross - fee, 2)})
        day_n[day] = day_n.get(day, 0) + 1
        i = j
    gross = sum(t["gross"] for t in trades)
    fees = sum(t["fee"] for t in trades)
    return {"sym": sym, "bars": len(kl), "eq0": eq0, "equity": round(eq, 2),
            "trades": trades, "gross": round(gross, 2), "fees": round(fees, 2),
            "net": round(gross - fees, 2)}

def replay_report(series, eq0=25000.0, fee_rt=0.000357, **kw):
    """Total the scalp replay across {sym: closed bars}."""
    per, every = [], []
    for sym, kl in series.items():
        r = replay_scalp(kl, sym, eq0=eq0, fee_rt=fee_rt, **kw)
        per.append({"sym": sym, "trades": len(r["trades"]), "net": r["net"],
                    "gross": r["gross"]})
        every += r["trades"]
    out = _aggregate(per, every, fee_rt)
    out["bars"] = sum(len(k) for k in series.values())
    out["sample"] = every[:3]
    return out

def swing_series(kl):
    """Daily indicators for the swing test."""
    c = [k["c"] for k in kl]
    return {"atr": atr(kl, 14), "sma50": sma(c, 50), "sma200": sma(c, 200),
            "hi": [k["h"] for k in kl]}

def swing_signal(kl, i, S, lb=200, atr_k=2.0, rr=3.0, trend=None):
    """Long entry when today closes above the last lb highs; stop is atr_k ATRs
    away, target is rr times that risk. Optional trend filter: price above a
    named average (sma50 / sma200)."""
    if i < max(lb, 30) + 1 or i >= len(kl):
        return None
    px = kl[i]["c"]
    hi = max(S["hi"][i - lb:i])
    a = S["atr"][i - 1]
    if a <= 0 or px <= hi:
        return None
    if trend:
        t = S.get(trend) or []
        if len(t) <= i or t[i] is None or px <= t[i]:
            return None
    stop = px - atr_k * a
    risk = px - stop
    if risk <= 0:
        return None
    return {"stop": stop, "risk": risk, "target": px + rr * risk}

def replay_swing(kl, sym, eq0=100000.0, fee_rt=0.002224, risk_pct=0.01,
                 pos_pct=0.20, max_hold=20, lb=200, atr_k=2.0, rr=3.0,
                 trend=None, random_entry=False, rand_p=0.01, seed=7):
    """Same honest rules as the scalp replay, on daily bars: enter the next open,
    stop before target inside a bar, fee charged on the round trip. A swing trade
    pays the delivery fee once but rides a much bigger move, which is the whole
    point of testing it."""
    if len(kl) < lb + 20:
        return {"sym": sym, "bars": len(kl), "trades": [], "gross": 0.0,
                "fees": 0.0, "net": 0.0, "equity": round(float(eq0), 2)}
    S = swing_series(kl)
    eq = float(eq0)
    trades = []
    rnd = random.Random(f"{sym}:{seed}")
    i = lb + 1
    while i < len(kl) - 1:
        if random_entry:
            # the control group: same stops, same exits, entry by coin toss. If
            # this earns what the breakout earns, the breakout decided nothing
            # and the profit was just the names going up.
            sig = None
            a = S["atr"][i - 1]
            if a > 0 and rnd.random() < rand_p:
                px0 = kl[i]["c"]
                sig = {"stop": px0 - atr_k * a, "risk": atr_k * a,
                       "target": px0 + rr * atr_k * a}
        else:
            sig = swing_signal(kl, i, S, lb=lb, atr_k=atr_k, rr=rr, trend=trend)
        if sig is None:
            i += 1
            continue
        entry = kl[i + 1]["o"]
        stop, tgt = sig["stop"], sig["target"]
        risk = entry - stop
        if entry <= 0 or risk <= 0:
            i += 1
            continue
        qty = min(eq * risk_pct / risk, eq * pos_pct / entry)
        if qty <= 0:
            i += 1
            continue
        exit_px, reason, j = None, None, i + 1
        while j < len(kl):
            bar = kl[j]
            if bar["l"] <= stop:
                # a gap through the stop fills at the open, which is worse than
                # the stop price; assuming the stop price would flatter the test
                exit_px = bar["o"] if bar["o"] < stop else stop
                reason = "stop"
            elif bar["h"] >= tgt:
                exit_px = bar["o"] if bar["o"] > tgt else tgt
                reason = "target"
            elif (j - i) >= max_hold:
                exit_px, reason = bar["c"], "time"
            j += 1
            if exit_px is not None:
                break
        if exit_px is None:
            exit_px, reason = kl[-1]["c"], "open-at-end"
        gross = (exit_px - entry) * qty
        fee = fee_rt * entry * qty
        eq += gross - fee
        trades.append({"sym": sym, "side": 1, "entry": round(entry, 2),
                       "exit": round(exit_px, 2), "qty": round(qty, 2),
                       "notional": round(entry * qty, 2), "days": j - i - 1,
                       "reason": reason, "gross": round(gross, 2),
                       "fee": round(fee, 2), "net": round(gross - fee, 2)})
        i = j
    gross = sum(t["gross"] for t in trades)
    fees = sum(t["fee"] for t in trades)
    return {"sym": sym, "bars": len(kl), "eq0": eq0, "equity": round(eq, 2),
            "trades": trades, "gross": round(gross, 2), "fees": round(fees, 2),
            "net": round(gross - fees, 2)}

def _aggregate(per, every, fee_rt):
    """One shape of totals for both replays, so the gate numbers never drift."""
    gross = sum(t["gross"] for t in every)
    fees = sum(t["fee"] for t in every)
    notion = sum(t.get("notional") or 0.0 for t in every)
    wins = sum(1 for t in every if t["net"] > 0)
    per.sort(key=lambda x: -x["net"])
    return {"symbols": len(per), "trades": len(every), "wins": wins,
            "win_pct": round(100.0 * wins / len(every), 1) if every else 0.0,
            "gross": round(gross, 2), "fees": round(fees, 2),
            "gross_pct": round(100.0 * gross / notion, 4) if notion else 0.0,
            "avg_notional": round(notion / len(every), 0) if every else 0.0,
            "net": round(gross - fees, 2), "fee_rt": fee_rt,
            "best": per[:5], "worst": per[-3:] if per else []}

def swing_report(series, eq0=100000.0, **kw):
    """Total a swing replay across {sym: daily bars}."""
    per, every = [], []
    for sym, kl in series.items():
        r = replay_swing(kl, sym, eq0=eq0, **kw)
        per.append({"sym": sym, "trades": len(r["trades"]), "net": r["net"],
                    "gross": r["gross"]})
        every += r["trades"]
    out = _aggregate(per, every, kw.get("fee_rt", 0.002224))
    out["bars"] = sum(len(k) for k in series.values())
    out["sample"] = every[:3]
    return out

# =====================================================================
# ---------------- council bots (x01..x03) ----------------
# Built from the AI-council review of the 621-trade audit. The one rule every
# design obeys: the average winner must be many multiples of the 0.2% round
# trip, so these trade weekly at most and never scalp. They are kept on their
# own dashboard (/council) so their first weeks can be judged separately from
# the s01..s13 / smart_* book.
X_SYMS = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "META", "AMD",
          "NIFTYBEES.NS", "RELIANCE.NS", "TCS.NS"]
X_CORE_SYMS = ["AAPL", "GOOGL", "XOM", "MSFT", "NVDA", "JPM",
               "NIFTYBEES.NS", "BANKBEES.NS"]
COUNCIL_IDS = ("x01", "x02", "x03")
COUNCIL_F = os.path.join(BASE, "council_dashboard.html")
COUNCIL_RULES = {
    "x01": "Quiet tape, then a 20-day high break. Stop 2xATR, trail 3xATR, take 4R, "
           "25-session cap. ~1.5 trades/month.",
    "x02": "Every Monday, hold the two strongest of ten names by 120-day return "
           "(only above the 200-day). Stop 2.5xATR trail. ~2 trades/month.",
    "x03": "Long only while SMA50 > SMA200. Stop 3xATR, trail 4xATR, exit on regime flip. "
           "The slow core holding, ~1.4 trades/month.",
}
COUNCIL_KILL = {
    "x01": "Kill if 12 closed trades finish with gross under 3x the fees paid.",
    "x02": "Kill if equity is below Rs 9,700 after 8 weeks.",
    "x03": "Kill if it underperforms simply holding cash for 8 weeks.",
}

def _sessions_held(kl, p):
    """Trading days since entry. Counted from the daily bars, not from cycles:"""
    t0 = p.get("entry_t")
    return 0 if not t0 else sum(1 for k in kl if k["t"] > t0)

def _squeeze_ok(c, a, i, win=60, q=0.30):
    """True when today's ATR% sits in the quietest q of the last `win` days."""
    vals = sorted(a[j] / c[j] for j in range(max(0, i - win), i) if a[j] and c[j])
    if len(vals) < int(win * 0.7) or not a[i]:
        return False
    return a[i] / c[i] <= vals[int(len(vals) * q)]

def x01(bs, ctx):
    """Volatility-squeeze breakout: buy the 20-day high only after a quiet"""
    for sym in X_SYMS:
        kl = ctx.candles(sym, "1d", "2y")
        if len(kl) < 80:
            continue
        c = [k["c"] for k in kl]
        a = atr(kl, 14)
        i = len(kl) - 1
        px = ctx.live(sym) or c[i]
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            av = a[i] if (a[i] and a[i] > 0) else px * 0.02
            ir = p.get("init_risk") or 2 * av
            ext = max(p.get("extreme", p["entry"]), px)
            p["extreme"] = ext
            p["stop"] = max(p["stop"], ext - 3 * av)
            hit = px <= p["stop"]
            tgt = px >= p["entry"] + 4 * ir
            held = _sessions_held(kl, p)
            if hit or tgt or held >= 25:
                why = "squeeze-stop" if hit else ("target-4R" if tgt else "time-exit")
                row = close_position(bs, sym, px, why, ctx.now)
                row[1] = "x01"
                record_trade("x01", bs, row)
            continue
        if len(bs["positions"]) >= 2 or i < 65 or not a[i]:
            continue
        if not _squeeze_ok(c, a, i):
            continue
        if c[i] <= max(k["h"] for k in kl[i - 20:i]):
            continue
        # 0.6% risk, not 1%: the 2-year test showed the squeeze edge leaned on AMD
        qty = size_by_risk(bot_equity(bs), px, 2 * a[i], 0.22, 0.006)
        if qty > 0 and open_position(bs, sym, 1, qty, px, px - 2 * a[i], "squeeze-breakout", ctx.now):
            p = bs["positions"][sym]
            p["extreme"] = px
            p["init_risk"] = 2 * a[i]
            p["entry_t"] = kl[i]["t"]

def x02(bs, ctx):
    """Cross-sectional rotation: once a week, hold the two strongest of ten"""
    data = {}
    for sym in X_SYMS:
        kl = ctx.candles(sym, "1d", "2y")
        if len(kl) < 130:
            continue
        c = [k["c"] for k in kl]
        a = atr(kl, 14)
        i = len(kl) - 1
        px = ctx.live(sym) or c[i]
        bs["last_prices"][sym] = px
        data[sym] = (kl, c, a, i, px)
    if not data:
        return
    scored = []
    for sym, (kl, c, a, i, px) in data.items():
        s200 = sma(c, 200)[i]
        if s200 is None or i < 121 or c[i - 120] <= 0:
            continue
        scored.append((c[i] / c[i - 120] - 1, sym, c[i] > s200))
    scored.sort(reverse=True)
    rank = {s: k for k, (m, s, up) in enumerate(scored)}
    top = [s for m, s, up in scored[:2] if m > 0 and up]
    for sym in list(bs["positions"]):
        if sym not in data:
            continue
        kl, c, a, i, px = data[sym]
        p = bs["positions"][sym]
        av = a[i] if (a[i] and a[i] > 0) else px * 0.02
        ext = max(p.get("extreme", p["entry"]), px)
        p["extreme"] = ext
        p["stop"] = max(p["stop"], ext - 2.5 * av)
        held = _sessions_held(kl, p)
        stop_hit = px <= p["stop"]
        dropped = rank.get(sym, 99) >= 3
        if stop_hit or dropped or held >= 40:
            why = "rotation-stop" if stop_hit else ("rotated-out" if dropped else "time-exit")
            row = close_position(bs, sym, px, why, ctx.now)
            row[1] = "x02"
            record_trade("x02", bs, row)
    week = datetime.now(IST).strftime("%G-%V")
    meta = bs.setdefault("meta", {})
    if meta.get("rebal_week") == week:
        return
    meta["rebal_week"] = week
    for sym in top:
        if sym in bs["positions"] or len(bs["positions"]) >= 3:
            continue
        kl, c, a, i, px = data[sym]
        if not a[i]:
            continue
        qty = size_by_risk(bot_equity(bs), px, 2.5 * a[i], 0.22, 0.006)
        if qty > 0 and open_position(bs, sym, 1, qty, px, px - 2.5 * a[i], "rs-rotation-top2", ctx.now):
            p = bs["positions"][sym]
            p["extreme"] = px
            p["init_risk"] = 2.5 * a[i]
            p["entry_t"] = kl[i]["t"]

def x03(bs, ctx):
    """Core regime trend: long only while 50>200 SMA, 3ATR stop, 4ATR trail,"""
    for sym in X_CORE_SYMS:
        kl = ctx.candles(sym, "1d", "2y")
        if len(kl) < 220:
            continue
        c = [k["c"] for k in kl]
        a = atr(kl, 14)
        i = len(kl) - 1
        s50 = sma(c, 50)[i]
        s200 = sma(c, 200)[i]
        px = ctx.live(sym) or c[i]
        bs["last_prices"][sym] = px
        if sym in bs["positions"]:
            p = bs["positions"][sym]
            av = a[i] if (a[i] and a[i] > 0) else px * 0.02
            ext = max(p.get("extreme", p["entry"]), px)
            p["extreme"] = ext
            p["stop"] = max(p["stop"], ext - 4 * av)
            flip = s50 is not None and s200 is not None and s50 < s200
            if px <= p["stop"] or flip:
                row = close_position(bs, sym, px, "regime-flip" if flip else "trail-stop", ctx.now)
                row[1] = "x03"
                record_trade("x03", bs, row)
            continue
        if len(bs["positions"]) >= 3 or s50 is None or s200 is None or not a[i]:
            continue
        if s50 > s200 and c[i] > s50:
            qty = size_by_risk(bot_equity(bs), px, 3 * a[i], 0.22, 0.006)
            if qty > 0 and open_position(bs, sym, 1, qty, px, px - 3 * a[i], "core-regime-hold", ctx.now):
                p = bs["positions"][sym]
                p["extreme"] = px
                p["init_risk"] = 3 * a[i]
                p["entry_t"] = kl[i]["t"]
# ---------------- bot registry ----------------
BOTS = [
    {"id": "s01", "name": "St. Gallen ORB Noise-Band", "tf": "30m", "market": "US + India + Crypto", "fn": s01},
    {"id": "s02", "name": "Trend-Filtered Mean Reversion", "tf": "daily", "market": "US + India + Crypto", "fn": s02},
    {"id": "s03", "name": "ETF Dual Momentum Rotation", "tf": "monthly", "market": "US + India + Crypto", "fn": s03},
    {"id": "s04", "name": "Multi-Market Trend Following", "tf": "daily", "market": "US + India + Crypto", "fn": s04},
    {"id": "s05", "name": "Connors RSI(2) Pullback", "tf": "daily", "market": "US + India + Crypto", "fn": s05},
    {"id": "s06", "name": "Prev-Day High/Low Retest", "tf": "15m", "market": "US + India + Crypto", "fn": s06},
    {"id": "s07", "name": "First-Candle ORB 15m", "tf": "15m", "market": "US + India + Crypto", "fn": s07},
    {"id": "s08", "name": "Pre-Market High/Low Break", "tf": "15m", "market": "US (pre-market)", "fn": s08},
    {"id": "s09", "name": "Statistical Arbitrage Pairs", "tf": "daily", "market": "US + India + Crypto", "fn": s09},
    {"id": "s10", "name": "Overnight Edge + Turnaround Tue", "tf": "daily", "market": "US + India", "fn": s10},
    {"id": "s11", "name": "Spike & VWAP Rejection Short", "tf": "5m intraday", "market": "Top movers (NSE+US+Crypto)", "fn": s11},
    {"id": "s12", "name": "OHL + CPR Breakdown Short", "tf": "5m intraday", "market": "Top movers (NSE+US+Crypto)", "fn": s12},
    {"id": "s13", "name": "Afternoon Sell-the-Rip Short", "tf": "5m + 1h regime", "market": "Top movers (NSE+US+Crypto)", "fn": s13},
    {"id": "s14", "name": "VWAP + 9 EMA Pullback Scalp", "tf": "5m", "market": "US only (fees 0.004%)", "fn": s14},
    # --- council bots: their own dashboard at /council ---
    {"id": "x01", "name": "Vol Squeeze Breakout (council)", "tf": "daily", "market": "US + India", "fn": x01},
    {"id": "x02", "name": "RS Rotation Top-2 (council)", "tf": "weekly", "market": "US + India", "fn": x02},
    {"id": "x03", "name": "Core Regime Trend (council)", "tf": "daily", "market": "US + India", "fn": x03},
]

# 29 Nov 2026, owner decision: every bot trades. Nothing is paused any more, and
# the books no longer charge a platform fee (see fees_in.BROKERAGE and
# arena.US_PLATFORM_FEE_ON), so the old reason for benching three bots -- their
# gross edge was ~0.1% a trade, eaten whole by a Rs 77 US ticket fee -- no longer
# applies. Their season-1 record for the record: s01 -364.94 (22 trades),
# s06 -240.58 (55), s08 -155.72 (57). PAUSED_BOTS stays here so a future council
# can bench a bot again by id without touching the registry.
# 2026-11-26: the 13 smart_* clones were DELETED (same entry rule as sNN, only the
# exit manager differed, and it lost money). Keeping them doubled every position
# and halved nothing: same idea, twice the fees.
PAUSED_BOTS = set()

# 1 Dec 2026, measured on this account: s14's scalp rule was replayed on the 40
# most liquid NSE names over 21 trading days - 3,063 trades earning 0.020% of the
# money they moved. It was benched, then lifted on 60 days of US 5m bars where
# the strict rule earned 0.0334% a trade against a 0.00278% US fee.
#
# 2 Dec 2026, the lift is withdrawn. That 0.00278% was the fee of a flat-fee
# account, and the owner's flat plan covers NSE only. A US order pays IBKR USD
# 0.35 minimum = Rs 38 a side, Rs 76 a round trip, which is 5x the 0.0334% a
# trade that the replay earned. On this book's own 11 closed s14 trades gross
# was +Rs 148 against Rs 854 of that commission. A 5m US scalp cannot pay a flat
# ticket fee, so s14 and s13 (same 5m scalp family) stop taking new entries.
# Open positions are still managed. Set ARENA_US_SCALP_ON=1 to switch back on
# AFTER the ticket is large enough for Rs 76 to be under ~0.10% (about Rs 76k).
if os.environ.get("ARENA_SCALP_OFF", "") == "1" or \
        os.environ.get("ARENA_US_SCALP_ON", "") != "1":
    PAUSED_BOTS.add("s14")
    PAUSED_BOTS.add("s13")
if os.environ.get("ARENA_SCALP_OFF", "") == "1":
    PAUSED_BOTS.add("s14")

# s07 (opening-range break) closed itself out in the live book: three entries,
# three stops, -1,432 rupees between 27 Nov and 1 Dec, on top of -1,297 in the
# season replay. A range break read on a 30-second clock pays the spread to the
# venue: by the time the bar closes the move has already been sold. Open s07
# positions are still managed. Set ARENA_ORB_ON=1 to switch entries back on.
if os.environ.get("ARENA_ORB_ON", "") != "1":
    PAUSED_BOTS.add("s07")

# ---------------- cycle ----------------
def run_cycle(st):
    fresh_start_if_due(st)   # one-off clean book on/after FRESH_START
    fx = get_usdinr(st)
    globals()["_FX"] = fx or USDINR_FALLBACK
    now = datetime.now(IST).isoformat()
    ctx = Ctx(fx, now)
    repair_broken_book(st)       # a negative bot equity can only be a bad fill
    apply_house_rules(st)        # breakeven lock + owner flatten, above every bot
    _CLOSED_THIS_CYCLE.clear()   # same-cycle re-open guard is per cycle
    log(f"=== ARENA CYCLE  USDINR={fx:.2f}  US_open={us_open()} ===")
    global _DATA_LOGGED
    if not _DATA_LOGGED:
        _DATA_LOGGED = True
        if upstox is not None and _use_upstox("RELIANCE.NS"):
            log("DATA source: Upstox (NSE) + Yahoo (US) - Upstox token is set")
        else:
            log("DATA source: Yahoo only - set UPSTOX_ANALYTICS_TOKEN to move NSE data to Upstox")
    gate_before = {bid: dict(bs.get("gates") or {}) for bid, bs in st["bots"].items()}
    global _ACTIVE_BOT
    for b in BOTS:
        bs = st["bots"][b["id"]]
        bs["cycles"] += 1
        _ACTIVE_BOT = b["id"]      # lets open_position apply PAUSED_BOTS / crypto gate
        try:
            b["fn"](bs, ctx)
        except Exception as e:
            log(f"{b['id']} ERROR: {e}\n{traceback.format_exc()}")
    _ACTIVE_BOT = None
    # snapshot equity history
    # paused-and-flat bots are NOT part of the portfolio (owner rule): no
    # frozen equity in the total and no dead columns in the history
    eq_of = {}
    for _b in BOTS:
        _e = live_equity(st["bots"][_b["id"]])
        if _e is not None:
            eq_of[_b["id"]] = round(_e, 2)
    tot = sum(eq_of.values())
    st["equity_history"].append({"t": now, "total": round(tot, 2), **eq_of})
    st["equity_history"] = st["equity_history"][-2000:]
    # --- daily loss stop: at -N% on the day, keep managing the open book but
    # take no new entries until tomorrow. This is what makes a larger cap safe.
    today = now[:10]
    start_eq, day_pnl, rebased = day_stats(st, tot, today)
    if rebased and st.get("halt_day") == today:
        # the halt was measured against a baseline the book has since left behind;
        # re-test it against the new baseline instead of freezing the day
        HALTED.clear()
        st.pop("halt_day", None)
        log(f" HALT RELEASED: book changed, day baseline rebased to {start_eq:,.0f}")
    if st.get("halt_day") and st["halt_day"] < today:
        HALTED.clear()
        st.pop("halt_day", None)
    if st.get("halt_day") == today:
        HALTED.update(b["id"] for b in BOTS)
    else:
        if start_eq > 0 and day_pnl <= -abs(DAILY_STOP_PCT) / 100.0 * start_eq:
            st["halt_day"] = today
            HALTED.update(b["id"] for b in BOTS)
            log(f"  DAILY STOP: day {day_pnl:+,.0f} on {start_eq:,.0f} "
                f"<= -{DAILY_STOP_PCT:.1f}% -> no new entries until tomorrow")
    save_state(st)
    write_dashboard(st)
    write_report(st)
    write_council_dashboard(st)
    write_site(st)
    dep = sum(abs(pos_notional(s, p)) for bs in st["bots"].values()
              for s, p in (bs.get("positions") or {}).items() if "/" not in s)
    seen = st.setdefault("inv_seen", {})
    for msg in check_invariants(st, now):
        if seen.get(msg) != today:
            seen[msg] = today
            log(f"  INVARIANT {msg}")
    for bid, net, n, wr in retire_check(st, now):
        log(f"  RETIRE {bid}: net {net:+,.0f} over {n} trades ({wr:.0f}% win) "
            f"-> no new entries, open positions still managed out")
    target_rs = start_eq * DAILY_TARGET_PCT / 100.0
    goal = ("" if DAILY_TARGET_PCT <= 0 else
            f" of target {DAILY_TARGET_PCT:.2f}% (Rs {target_rs:,.0f})")
    log(f"cycle done. total equity = Rs {tot:,.2f}  deployed {100.0 * dep / (tot or 1.0):.1f}%  "
        f"day {day_pnl:+,.0f} ({100.0 * day_pnl / (start_eq or 1.0):+.2f}%){goal}")
    # how much of the trusted universe the sweep has quoted so far (0 = untouched)
    cov = "  ".join(f"{mk} {len(v['rows'])}/{len(MOVER_UNIVERSES[mk])}"
                    for mk, v in _SCAN.items())
    if _BULK_SCAN["n"]:
        top3 = ", ".join(f"{r['sym'].replace('.NS', '')} {r['pct']:+.1f}%" for r in _BULK_SCAN["top"][:3])
        log(f"  SCAN nifty {_BULK_SCAN['n']} names via Upstox bulk quotes  top: {top3}")
    elif cov:
        log(f"  SCAN {cov} names scored in the last {SCAN_TTL // 60} min")
    if _STALE_HIT["n"]:
        log(f"  FEED {_STALE_HIT['n']} request(s) served from the last good copy"
            f" (feed throttling, not a data bug)")
        _STALE_HIT["n"] = 0
    if _RING_HIT["n"]:
        log(f"  CACHE {_RING_HIT['n']} candle request(s) served from memory"
            f" (feed budget: fewer calls, same bars)")
        _RING_HIT["n"] = 0
    # why nothing opened: one line per cycle, only when a gate actually bit
    blocked = {}
    for bid, bs in st["bots"].items():
        for k, v in (bs.get("gates") or {}).items():
            d = v - gate_before.get(bid, {}).get(k, 0)
            if d:
                blocked[k] = blocked.get(k, 0) + d
    if blocked:
        log("  gate blocks this cycle: " + ", ".join("%s=%d" % kv for kv in sorted(blocked.items())))

# ---------------- leaderboard / report ----------------
def leaderboard(st):
    rows = []
    for b in BOTS:
        bs = st["bots"][b["id"]]
        eq = bot_equity(bs)
        pnl = eq - bs["start_equity"]
        pct = pnl / bs["start_equity"] * 100
        n_closed = len(bs["closed_trades"])
        wins = sum(1 for t in bs["closed_trades"] if t[7] > 0)
        wr = (wins / n_closed * 100) if n_closed else 0.0
        rows.append({"id": b["id"], "name": b["name"], "equity": eq, "pnl": pnl,
                     "pct": pct, "trades": n_closed, "win_rate": wr,
                     "open": len(bs["positions"])})
    rows.sort(key=lambda r: -r["pnl"])
    return rows

def write_report(st):
    lb = leaderboard(st)
    total = sum(r["equity"] for r in lb)
    lines = [f"# Strategy Arena — Leaderboard",
             f"_Updated: {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}_",
             f"", f"**Total equity: Rs {total:,.2f}** / Rs {CAPITAL*len(BOTS):,.0f} start "
             f"({(total/(CAPITAL*len(BOTS))-1)*100:+.2f}%)", "",
             "| Rank | Bot | Strategy | Equity | P&L | % | Trades | Win% | Open |",
             "|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(lb, 1):
        lines.append(f"| {i} | {r['id']} | {r['name']} | Rs {r['equity']:,.2f} | "
                     f"{r['pnl']:+,.2f} | {r['pct']:+.2f}% | {r['trades']} | {r['win_rate']:.0f}% | {r['open']} |")
    best = lb[0]
    lines += ["", f"**Best so far: {best['id']} — {best['name']} ({best['pct']:+.2f}%)**"]
    with open(REPORT_F, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

def write_dashboard(st):
    # council bots live on their own page (/council) so the 26-bot book stays comparable
    lb = [r for r in leaderboard(st) if r["id"] not in COUNCIL_IDS]
    total = sum(r["equity"] for r in lb)
    start = CAPITAL * len(lb)
    hist = st.get("equity_history", [])
    # sparkline points for total
    pts = ""
    if len(hist) > 1:
        vals = [h["total"] for h in hist]
        lo, hi = min(vals), max(vals)
        rng = (hi - lo) or 1
        w, hgt = 600, 80
        coords = [f"{i/(len(vals)-1)*w:.1f},{hgt-(v-lo)/rng*hgt:.1f}" for i, v in enumerate(vals)]
        pts = " ".join(coords)
    rows_html = ""
    for i, r in enumerate(lb, 1):
        cls = "pos" if r["pnl"] >= 0 else "neg"
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, str(i))
        b = st["bots"][r["id"]]
        inv = sum(p["qty"] if "legs" in p else p["qty"] * p["entry"]
                  for p in b["positions"].values())
        rows_html += (f"<tr><td>{medal}</td><td><b>{r['id']}</b><br><span class='sub'>{r['name']}</span></td>"
                      f"<td class='num'>Rs {r['equity']:,.2f}</td>"
                      f"<td class='num {cls}'>{r['pnl']:+,.2f}</td>"
                      f"<td class='num {cls}'>{r['pct']:+.2f}%</td>"
                      f"<td class='num'>{r['trades']}</td><td class='num'>{r['win_rate']:.0f}%</td>"
                      f"<td class='num'>{r['open']}</td><td class='num'>Rs {inv:,.0f}</td></tr>")
    # ---- holdings: kon bot kothay koto invest koreche ----
    names = {b["id"]: b["name"] for b in BOTS}
    hold_html = ""
    for sid in sorted(st["bots"]):
        if sid in COUNCIL_IDS:
            continue
        b = st["bots"][sid]
        pos = list(b["positions"].items())
        inv = sum(p["qty"] if "legs" in p else p["qty"] * p["entry"] for _, p in pos)
        hold_html += (f"<div class='hold'><div class='hhead'><b>{sid} · {names[sid]}</b>"
                      f"<span class='sub'>invested Rs {inv:,.0f} · cash Rs {b['cash']:,.0f}</span></div>")
        if not pos:
            hold_html += "<div class='sub' style='padding:6px 0'>kono open position nei — puro cash-e</div></div>"
            continue
        hold_html += ("<table><thead><tr><th>Symbol</th><th>Side</th><th>Qty</th><th>Entry</th>"
                      "<th>Invested</th><th>Now</th><th>Value</th><th>Unrealized</th><th>Since</th></tr></thead><tbody>")
        for sym, p in pos:
            px = b["last_prices"].get(sym, p["entry"])
            is_pair = "legs" in p
            inv_p = p["qty"] if is_pair else p["qty"] * p["entry"]
            upnl = p["side"] * p["qty"] * (px - p["entry"])
            val = p["qty"] + upnl if is_pair else p["qty"] * px
            ucls = "pos" if upnl >= 0 else "neg"
            entry_txt = f"{p['entry']:.3f} <span class='sub'>(spread)</span>" if is_pair else f"Rs {p['entry']:,.2f}"
            now_txt = f"{px:.3f}" if is_pair else f"Rs {px:,.2f}"
            hold_html += (f"<tr><td><b>{sym}</b></td>"
                          f"<td class='{'pos' if p['side'] > 0 else 'neg'}'>{'LONG' if p['side'] > 0 else 'SHORT'}</td>"
                          f"<td class='num'>{p['qty']:.4f}</td><td class='num'>{entry_txt}</td>"
                          f"<td class='num'>Rs {inv_p:,.0f}</td><td class='num'>{now_txt}</td>"
                          f"<td class='num'>Rs {val:,.0f}</td>"
                          f"<td class='num {ucls}'>{upnl:+,.2f}</td>"
                          f"<td class='sub'>{(p.get('opened') or '—')[5:16]}</td></tr>")
        hold_html += "</tbody></table></div>"
    best = lb[0]
    html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Strategy Arena — {len(BOTS)} Bot Leaderboard</title>
<style>
:root{{--bg:#0d1117;--card:#161b22;--ink:#e6edf3;--mute:#8b949e;--line:#30363d;--pos:#3fb950;--neg:#f85149;--acc:#58a6ff}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font-family:system-ui,'Segoe UI',sans-serif;padding:20px}}
h1{{font-size:22px;margin:0 0 4px}}.sub{{color:var(--mute);font-size:12px}}
.top{{display:flex;gap:16px;flex-wrap:wrap;margin:16px 0}}
.kpi{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 18px;min-width:150px}}
.kpi .v{{font-size:24px;font-weight:700}}.kpi .l{{color:var(--mute);font-size:12px}}
.pos{{color:var(--pos)}}.neg{{color:var(--neg)}}
table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}}
th,td{{padding:10px 12px;text-align:left;border-bottom:1px solid var(--line);font-size:14px}}
th{{color:var(--mute);font-size:12px;text-transform:uppercase}}
.num{{font-variant-numeric:tabular-nums;text-align:right}}
svg{{width:100%;height:90px;background:var(--card);border:1px solid var(--line);border-radius:10px;margin:12px 0}}
.best{{background:var(--card);border:1px solid var(--acc);border-radius:10px;padding:14px 18px;margin:12px 0}}
.hold{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:10px 0}}
.hhead{{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:6px}}
.hold table{{border:none;margin:0}}
h2{{font-size:17px;margin:22px 0 8px}}
footer{{color:var(--mute);font-size:12px;margin-top:16px}}
</style></head><body>
<h1>📊 Strategy Arena — {len(BOTS)} Autonomous Paper Bots</h1>
<div class="sub">Each bot Rs 10,000 start · total Rs {start:,.0f} · auto-refresh 60s · {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}</div>
<div class="top">
<div class="kpi"><div class="v">Rs {total:,.2f}</div><div class="l">Total equity</div></div>
<div class="kpi"><div class="v {'pos' if total>=start else 'neg'}">{(total/start-1)*100:+.2f}%</div><div class="l">Overall return</div></div>
<div class="kpi"><div class="v">{best['id']}</div><div class="l">Leading bot</div></div>
</div>
<svg viewBox="0 0 600 90" preserveAspectRatio="none"><polyline points="{pts}" fill="none" stroke="var(--acc)" stroke-width="2"/></svg>
<div class="best">🏆 <b>Best so far: {best['id']} — {best['name']}</b> · {best['pct']:+.2f}% · Rs {best['pnl']:+,.2f}</div>
<table><thead><tr><th>#</th><th>Bot / Strategy</th><th>Equity</th><th>P&L</th><th>%</th><th>Trades</th><th>Win%</th><th>Open</th><th>Invested</th></tr></thead>
<tbody>{rows_html}</tbody></table>
<h2>💼 Holdings — kon bot kothay koto invest koreche</h2>
{hold_html}
<footer>Paper trading only — no real money. Data: Yahoo (delayed). Fees 0.1%/side. Not financial advice.</footer>
</body></html>"""
    with open(DASH_F, "w", encoding="utf-8") as f:
        f.write(html)

def write_council_dashboard(st):
    """Separate page for the three council bots (/council), so their first weeks
    are judged on their own instead of being buried in the 26-bot leaderboard."""
    rows = [r for r in leaderboard(st) if r["id"] in COUNCIL_IDS]
    start = CAPITAL * len(rows)
    total = sum(r["equity"] for r in rows)
    pnl = total - start
    cls = "pos" if pnl >= 0 else "neg"
    cards = ""
    for r in rows:
        b = st["bots"][r["id"]]
        inv = sum(p["qty"] if "legs" in p else p["qty"] * p["entry"]
                  for p in b["positions"].values())
        c = "pos" if r["pnl"] >= 0 else "neg"
        cards += (f"<div class='card'><div class='head'><b>{r['id']}</b> "
                  f"<span class='sub'>{r['name']}</span></div>"
                  f"<div class='big {c}'>Rs {r['equity']:,.0f}</div>"
                  f"<div class='{c}'>{r['pnl']:+,.0f} ({r['pct']:+.2f}%)</div>"
                  f"<div class='sub'>{r['trades']} closed · {r['win_rate']:.0f}% win · "
                  f"{r['open']} open · Rs {inv:,.0f} in market</div>"
                  f"<div class='rule'>{COUNCIL_RULES.get(r['id'], '')}</div>"
                  f"<div class='kill'>Stop rule: {COUNCIL_KILL.get(r['id'], '')}</div></div>")
    pos_html = ""
    for r in rows:
        b = st["bots"][r["id"]]
        if not b["positions"]:
            continue
        pos_html += (f"<h3>{r['id']} <span class='sub'>{r['name']}</span></h3>"
                     "<table><thead><tr><th>Symbol</th><th>Side</th><th>Qty</th><th>Entry</th>"
                     "<th>Stop</th><th>Now</th><th>Unrealized</th><th>Since</th></tr></thead><tbody>")
        for sym, p in b["positions"].items():
            px = b["last_prices"].get(sym, p["entry"])
            upnl = p["side"] * p["qty"] * (px - p["entry"])
            uc = "pos" if upnl >= 0 else "neg"
            pos_html += (f"<tr><td><b>{sym}</b></td>"
                         f"<td class='{'pos' if p['side'] > 0 else 'neg'}'>{'LONG' if p['side'] > 0 else 'SHORT'}</td>"
                         f"<td class='num'>{p['qty']:.4f}</td><td class='num'>Rs {p['entry']:,.2f}</td>"
                         f"<td class='num'>Rs {p['stop']:,.2f}</td><td class='num'>Rs {px:,.2f}</td>"
                         f"<td class='num {uc}'>{upnl:+,.2f}</td>"
                         f"<td class='sub'>{(p.get('opened') or '-')[5:16]}</td></tr>")
        pos_html += "</tbody></table>"
    if not pos_html:
        pos_html = "<div class='sub'>No open position in any council bot right now.</div>"
    trades = []
    try:
        with open(TRADES_F, encoding="utf-8") as fh:
            rows_csv = list(csv.reader(fh))
        for row in reversed(rows_csv[1:]):
            if len(row) > 8 and row[1] in COUNCIL_IDS:
                trades.append(row)
                if len(trades) >= 15:
                    break
    except Exception as e:
        log(f"council dashboard: could not read trades: {e}")
    tr_html = ""
    if trades:
        tr_html = ("<table><thead><tr><th>When</th><th>Bot</th><th>Symbol</th><th>Side</th><th>Entry</th>"
                   "<th>Exit</th><th>P&L</th><th>Why</th></tr></thead><tbody>")
    for t in trades:
        p = float(t[7])
        c = "pos" if p >= 0 else "neg"
        tr_html += (f"<tr><td class='sub'>{t[0][5:16]}</td><td><b>{t[1]}</b></td><td>{t[2]}</td>"
                    f"<td>{'LONG' if t[3] == '1' else 'SHORT'}</td><td class='num'>Rs {float(t[5]):,.2f}</td>"
                    f"<td class='num'>Rs {float(t[6]):,.2f}</td><td class='num {c}'>{p:+,.2f}</td>"
                    f"<td class='sub'>{t[8]}</td></tr>")
    tr_html += ("</tbody></table>" if trades
                else "<div class='sub'>No closed trade yet - the first ones will appear here.</div>")
    html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Council Bots - 3 experiments</title>
<style>
:root{{--bg:#0d1117;--card:#161b22;--ink:#e6edf3;--mute:#8b949e;--line:#30363d;--pos:#3fb950;--neg:#f85149;--acc:#58a6ff}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font-family:system-ui,'Segoe UI',sans-serif;padding:20px}}
h1{{font-size:22px;margin:0 0 4px}}h3{{font-size:15px;margin:22px 0 8px}}
.sub{{color:var(--mute);font-size:12px}}.pos{{color:var(--pos)}}.neg{{color:var(--neg)}}
.top{{display:flex;gap:16px;flex-wrap:wrap;margin:16px 0}}
.kpi{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 18px;min-width:150px}}
.kpi .v{{font-size:24px;font-weight:700}}.kpi .l{{color:var(--mute);font-size:12px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px;margin:14px 0}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}}
.card .head{{margin-bottom:6px}}.big{{font-size:22px;font-weight:700}}
.rule{{margin-top:10px;font-size:12px;color:var(--ink)}}.kill{{margin-top:6px;font-size:12px;color:var(--mute)}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin-bottom:10px}}
th,td{{border-bottom:1px solid var(--line);padding:7px 8px;text-align:left}}
th{{color:var(--mute);font-weight:600;font-size:12px}}.num{{text-align:right;white-space:nowrap}}
footer{{color:var(--mute);font-size:12px;margin-top:22px}}
</style></head><body>
<h1>Council Bots - 3 experiments</h1>
<div class="sub">Built after the 621-trade fee audit. Paper only, Rs {CAPITAL:,.0f} each, Upstox delivery charges on NSE, Yahoo daily bars.
Updated {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}</div>
<div class="top">
<div class="kpi"><div class="v {cls}">Rs {total:,.0f}</div><div class="l">total equity of the 3 ({pnl:+,.0f} vs Rs {start:,.0f})</div></div>
<div class="kpi"><div class="v">{sum(r['trades'] for r in rows)}</div><div class="l">closed trades in total</div></div>
<div class="kpi"><div class="v">{sum(r['open'] for r in rows)}</div><div class="l">open positions</div></div>
</div>
<div class="grid">{cards}</div>
{pos_html}
<h3>Last 15 closed trades</h3>
{tr_html}
<footer>Paper trading only - no real money. The other 26 bots stay on the main dashboard at /.
Council design was reviewed by free AI models (GLM 5.3 Flash, Qwen 3.8 Flash, MiniMax M3.1 Flash and more);
every rule was then backtested on 2 years of daily bars before being shipped.</footer>
</body></html>"""
    with open(COUNCIL_F, "w", encoding="utf-8") as f:
        f.write(html)

SITE_F = os.path.join(BASE, "site.html")
SITE_TPL = os.path.join(BASE, "site_template.html")
SITE_FAMILIES = [
    ("council", "Council experiments", ["x01", "x02", "x03"]),
    ("orb", "ORB and breakout", ["s01", "s07", "s08"]),
    ("meanrev", "Mean reversion", ["s02", "s05"]),
    ("trend", "Trend following", ["s04", "s06", "s13"]),
    ("rotation", "Rotation and calendar", ["s03", "s10"]),
    ("arb", "Arbitrage", ["s09"]),
    ("short", "Short-side intraday", ["s11", "s12"]),
    ("scalp", "VWAP scalps", ["s14"]),
]
COUNCIL_RULES_HTML = {
    "x01": "Enters when ATR(14)/price sits in the bottom 30% of the last 60 days (<b>quiet market</b>) and price then breaks the 20-day high. "
           "Stop 2xATR, trail 3xATR, target 4R, max 25 sessions.",
    "x02": "Every Monday buys the top 2 of 10 names by 120-day return, but only if price is above the 200-day average. "
           "Stop/trail 2.5xATR, exits when rank falls to 3 or worse.",
    "x03": "Long only while SMA50 &gt; SMA200. Stop 3xATR, trail 4xATR, exits on a regime flip - a slow hold.",
}


def write_site(st):
    """One website-style page for all bots: grouped cards, per-bot detail view."""
    if not os.path.exists(SITE_TPL):
        return
    now = datetime.now(IST).strftime("%Y-%m-%d %H:%M")
    hist = st.get("equity_history", [])[-120:]
    bots, groups = {}, []
    for key, gname, ids in SITE_FAMILIES:
        present = [i for i in ids if i in st["bots"]]
        if not present:
            continue
        groups.append({"key": key, "name": gname, "bots": present})
        for sid in present:
            bs = st["bots"][sid]
            eq = bot_equity(bs)
            pos, upnl, inv = [], 0.0, 0.0
            for sym, p in bs["positions"].items():
                px = bs["last_prices"].get(sym, p["entry"])
                u = p["side"] * p["qty"] * (px - p["entry"])
                upnl += u
                inv += p["qty"] if "legs" in p else p["qty"] * p["entry"]
                pos.append({"sym": sym, "side": p["side"], "qty": p["qty"],
                            "entry": p["entry"], "now": px, "stop": p.get("stop", p["entry"]),
                            "upnl": round(u, 2)})
            closed = bs.get("closed_trades", [])
            # same model as the fills: Upstox delivery charges on NSE, flat
            # 0.1%/side everywhere else.
            fees = 0.0
            for t in closed:
                if len(t) <= 8:
                    continue
                side = 1 if t[3] == "LONG" else -1
                fees += trade_fee_for(t[2], t[4], t[5], t[6], side)
            wins = sum(1 for t in closed if t[7] > 0)
            sparkv = [h.get(sid) for h in hist if h.get(sid) is not None]
            if len(sparkv) < 2:
                sparkv = [CAPITAL, eq]
            sparkv = [round(v, 2) for v in sparkv]
            meta = next((b for b in BOTS if b["id"] == sid), {})
            rec = {"id": sid, "name": meta.get("name", sid), "tf": meta.get("tf", ""),
                   "market": meta.get("market", ""), "eq": round(eq, 2),
                   "pnl": round(eq - bs["start_equity"], 2),
                   "pct": round((eq / bs["start_equity"] - 1) * 100, 2),
                   "cash": round(bs["cash"], 2), "in_market": round(inv, 2),
                   "upnl": round(upnl, 2), "fees": round(fees, 2),
                   "trades": len(closed), "wr": round(100.0 * wins / len(closed), 1) if closed else 0.0,
                   "open": len(pos), "positions": pos,
                   "closed": [{"t": t[0][5:16], "sym": t[2], "side": t[3],
                               "entry": t[5], "exit": t[6], "pnl": round(t[7], 2),
                               "reason": t[8]} for t in closed[-15:]][::-1],
                   "spark": sparkv, "council": sid in COUNCIL_IDS,
                   "paused": sid in PAUSED_BOTS or (sid == "s08" and S08_PAUSED),
        "gates": bs.get("gates", {})}
            if sid in COUNCIL_IDS:
                rec["rules"] = COUNCIL_RULES_HTML.get(sid, "")
                rec["kill"] = COUNCIL_KILL.get(sid, "")
            bots[sid] = rec
    allb = list(bots.values())
    hp = st.get("equity_history", [])[-180:]
    # a bot that is paused and flat is not in the portfolio, so its frozen
    # column must not be re-added to the chart either
    in_book = [i for i, bs in st["bots"].items() if live_equity(bs) is not None]
    in_book_set = set(in_book)
    inb = [b for b in allb if b["id"] in in_book_set]
    htotal = [round(sum(float(r_.get(i, CAPITAL)) for i in in_book), 2) for r_ in hp]
    hfam = {}
    for key, gname, fam_ids in SITE_FAMILIES:
        fids = [i for i in fam_ids if i in in_book_set]
        if fids:
            hfam[key] = [round(sum(float(r_.get(i, CAPITAL)) for i in fids), 2) for r_ in hp]
    data = {"gen": now, "pool": CAPITAL * len(in_book), "capital": CAPITAL,
            "groups": groups, "bots": bots,
            "hist": {"t": [r_.get("t", "")[11:16] for r_ in hp], "total": htotal, "fam": hfam},
            "bots_all": [{"id": b["id"], "name": b["name"], "pct": b["pct"], "eq": b["eq"],
                          "paused": b["paused"], "in_book": b["id"] in in_book_set} for b in allb],
            "totals": {"eq": round(sum(b["eq"] for b in inb), 2),
                       "pnl": round(sum(b["pnl"] for b in inb), 2),
                       "cash": round(sum(b["cash"] for b in inb), 2),
                       "in_market": round(sum(b["in_market"] for b in inb), 2),
                       "open": sum(b["open"] for b in inb),
                       "trades": sum(b["trades"] for b in allb),
                       "up": sum(1 for b in inb if b["pnl"] > 0.005),
                       "down": sum(1 for b in inb if b["pnl"] < -0.005)}}
    html = (open(SITE_TPL, encoding="utf-8").read()
            .replace("__DATA__", json.dumps(data, ensure_ascii=False))
            .replace("__GEN__", now))
    with open(SITE_F, "w", encoding="utf-8") as f:
        f.write(html)


# ---------------- backtest (daily strategies, simplified) ----------------
def backtest():
    log("=== ARENA BACKTEST (daily strategies on available history) ===")
    fx = get_usdinr()
    results = {}
    # generic daily long-only backtest helper for s02/s05 style
    def bt_daily(sym, entry_fn, exit_fn, capital=CAPITAL, max_pos=1):
        kl = get_candles(sym, "1d", "2y")
        if is_usd(sym):
            to_inr(kl, fx)
        if len(kl) < 220:
            return None
        c = [k["c"] for k in kl]
        cash, pos, trades = capital, None, []
        for i in range(210, len(kl)):
            px = c[i]
            if pos:
                pos["bars"] += 1
                if exit_fn(c, i, pos) or px <= pos["stop"]:
                    pnl = pos["qty"] * (px - pos["entry"]) - pos["qty"] * (px + pos["entry"]) * FEE
                    cash += pnl; trades.append(pnl); pos = None
            elif entry_fn(c, i):
                qty = (cash * 0.95) / px
                pos = {"entry": px, "qty": qty, "stop": px * 0.93, "bars": 0}
                # no separate entry fee here: the exit line already nets both legs
        eq = cash + (pos["qty"] * c[-1] if pos else 0)
        wins = sum(1 for t in trades if t > 0)
        return {"sym": sym, "equity": eq, "pnl": eq - capital, "trades": len(trades),
                "win_rate": wins / len(trades) * 100 if trades else 0}
    # s05 RSI2 on SPY
    def s05_entry(c, i):
        s200 = sma(c[:i+1], 200)[-1]; r2 = rsi(c[:i+1], 2)[-1]
        return s200 and c[i] > s200 and r2 is not None and r2 < 5
    def s05_exit(c, i, pos):
        s5 = sma(c[:i+1], 5)[-1]
        return (s5 and c[i] > s5) or pos["bars"] >= 7
    for sym in ["SPY", "QQQ"]:
        r = bt_daily(sym, s05_entry, s05_exit)
        if r: results[f"s05:{sym}"] = r
    # s02 mean reversion on AAPL
    def s02_entry(c, i):
        s200 = sma(c[:i+1], 200)[-1]; _, lo, _ = bollinger(c[:i+1], 20, 2.5)
        return s200 and c[i] > s200 and lo[-1] and c[i] < lo[-1]
    def s02_exit(c, i, pos):
        r2 = rsi(c[:i+1], 2)[-1]; s5 = sma(c[:i+1], 5)[-1]
        return (r2 is not None and r2 > 50) or (s5 and c[i] > s5) or pos["bars"] >= 10
    for sym in ["AAPL", "MSFT"]:
        r = bt_daily(sym, s02_entry, s02_exit)
        if r: results[f"s02:{sym}"] = r
    for k, r in results.items():
        log(f"  {k}: equity Rs {r['equity']:,.2f}  pnl {r['pnl']:+,.2f}  "
            f"trades {r['trades']}  win {r['win_rate']:.0f}%")
    with open(os.path.join(BASE, "arena_backtest.json"), "w") as f:
        json.dump(results, f, indent=1)
    log("backtest saved -> arena_backtest.json")

# ---------------- main ----------------
# ---------------- serve mode: always-on web service (Render free + UptimeRobot keep-alive) ----------------
import subprocess, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVE_CYCLE_SEC = 60      # 1-minute trading loop
SYNC_EVERY = 5            # push state/dashboard to GitHub every N cycles (~5 min)
REPO_URL = "https://github.com/tusharghosh66-debug/night-trader.git"
SERVE_FILES = ["arena_state.json", "arena_trades.csv", "arena_report.md", "arena_dashboard.html",
               "council_dashboard.html"]
SERVE_STATUS = {"started": None, "last_cycle": None, "cycles": 0,
                "equity": 0.0, "sync": "not-run", "last_sync": None}

def _auth_url():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return REPO_URL.replace("https://", f"https://x-access-token:{token}@")
    return REPO_URL

def _git(*args, timeout=120):
    r = subprocess.run(["git", "-C", BASE] + list(args),
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    return r.stdout

def _git_soft(*args, timeout=180):
    """Run git and return the finished process instead of raising."""
    return subprocess.run(["git", "-C", BASE] + list(args),
                          capture_output=True, text=True, timeout=timeout)

def _rebase_and_push(files, msg):
    """Commit state files, merge origin/main keeping OUR state, push.

    Two instances (old + new on deploy) can write state at the same time, so a
    plain 'pull --rebase' conflicted on state.json and left the work tree with
    '<<<<<<<' markers: json.load() then failed, the bot silently started from a
    fresh Rs 30,000 state, and every later commit died with 'you have unmerged
    files' - state sync stayed dead until the next deploy. So: always abort a
    leftover rebase first, and on conflict keep the LIVE local state
    (-X theirs = the commit being replayed) instead of dying.
    """
    _git("config", "user.email", "arena-bot@users.noreply.github.com")
    _git("config", "user.name", "strategy-arena")
    # 'rebase --abort' restores the work tree to the last commit, which would throw
    # away state saved since then: keep the live bytes and write them back after.
    keep = {}
    for f in files:
        p = os.path.join(BASE, f)
        if os.path.exists(p):
            try:
                keep[f] = open(p, "rb").read()
            except Exception:
                pass
    _git_soft("rebase", "--abort")
    for f, b in keep.items():
        try:
            open(os.path.join(BASE, f), "wb").write(b)
        except Exception:
            pass
    _git("add", *files)
    if _git_soft("diff", "--cached", "--quiet").returncode != 0:
        _git("commit", "-m", msg)
    last = "no attempt"
    for _ in range(3):
        _git_soft("fetch", _auth_url(), "main")
        r = _git_soft("rebase", "-X", "theirs", "FETCH_HEAD")
        if r.returncode != 0:
            _git_soft("rebase", "--abort")
            last = (r.stderr or r.stdout).strip()[:200]
            continue
        p = _git_soft("push", _auth_url(), "HEAD:main")
        if p.returncode == 0:
            return
        last = (p.stderr or p.stdout).strip()[:200]
    raise RuntimeError(f"git sync failed after 3 tries: {last}")

def _boot_pull():
    """Pull origin/main at boot; if that conflicts, hard-reset to the pushed state."""
    if not os.path.isdir(os.path.join(BASE, ".git")):
        return "no .git"
    _git_soft("rebase", "--abort")
    _git_soft("checkout", "--", "arena.log", "decisions.log")
    _git_soft("fetch", _auth_url(), "main")
    r = _git_soft("rebase", "FETCH_HEAD")
    if r.returncode != 0:
        _git_soft("rebase", "--abort")
        _git_soft("reset", "--hard", "FETCH_HEAD")
        return "conflict -> hard reset to origin/main"
    return "clean"

def git_sync():
    """Commit state files and push to GitHub so Pages dashboard + daily verdict stay fresh.
    Without GITHUB_TOKEN the loop still trades, but state is local-only (lost on restart)."""
    if not os.environ.get("GITHUB_TOKEN", "").strip():
        SERVE_STATUS["sync"] = "no-token (state local only)"
        return
    try:
        # arena.log is tracked but never committed from serve mode; restore so rebase is clean
        _git_soft("checkout", "--", "arena.log")
        _rebase_and_push(SERVE_FILES,
                         f"arena serve {datetime.now(IST).strftime('%Y-%m-%dT%H:%M:%S%z')} [skip ci][skip render]")
        SERVE_STATUS["sync"] = "ok"
        SERVE_STATUS["last_sync"] = datetime.now(IST).isoformat()
    except Exception as e:
        SERVE_STATUS["sync"] = f"error: {e}"
        log(f"git sync failed: {e}")

def serve_boot():
    """Pull latest state from GitHub before trading (Render disk is ephemeral)."""
    if os.path.isdir(os.path.join(BASE, ".git")):
        try:
            log(f"serve boot: pulled latest state from GitHub ({_boot_pull()})")
        except Exception as e:
            log(f"serve boot pull failed (using local state): {e}")

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"status": "ok", **SERVE_STATUS}, default=str).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass

def serve_loop():
    st = load_state()
    SERVE_STATUS["started"] = datetime.now(IST).isoformat()
    n = 0
    while True:
        t0 = time.time()
        try:
            run_cycle(st)
            n += 1
            SERVE_STATUS.update(
                cycles=n, last_cycle=datetime.now(IST).isoformat(),
                equity=round(sum(e for e in (live_equity(st["bots"][b["id"]]) for b in BOTS)
                                  if e is not None), 2))
            if n % SYNC_EVERY == 0:
                git_sync()
        except Exception as e:
            log(f"serve cycle error: {e}\n{traceback.format_exc()}")
        time.sleep(max(5, SERVE_CYCLE_SEC - (time.time() - t0)))

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "once"
    if mode == "serve":
        serve_boot()
        port = int(os.environ.get("PORT", "10000"))
        srv = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log(f"serve mode: HTTP on :{port}, cycle every {SERVE_CYCLE_SEC}s, "
            f"GitHub sync every {SYNC_EVERY} cycles")
        serve_loop()
        return
    if mode == "selftest":
        import tests_arena
        sys.exit(tests_arena.main())
    if mode == "backtest":
        backtest(); return
    if mode == "dashboard":
        write_dashboard(load_state()); print("dashboard written"); return
    if mode == "report":
        write_report(load_state()); print(open(REPORT_F, encoding="utf-8").read()); return
    st = load_state()
    if mode == "once":
        run_cycle(st); return
    if mode == "run":
        while True:
            try:
                run_cycle(st)
            except Exception as e:
                log(f"cycle error: {e}\n{traceback.format_exc()}")
            time.sleep(CYCLE_SEC)

if __name__ == "__main__":
    main()
