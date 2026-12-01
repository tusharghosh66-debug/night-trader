# -*- coding: utf-8 -*-
"""Upstox market data (NSE/BSE) through the free Analytics Token.

Why this exists: the Yahoo feed allows one symbol per HTTP call, so a 344-name
sweep is 344 calls and a burst earns a 429 ban for hours. The Upstox Analytics
Token is free, needs no funds and no daily OAuth login (1-year read-only), and
allows 500 instrument keys in ONE quote call - so the whole NSE book fits in a
single request. Orders are NOT placed with it (it is read-only); the trading
layer stays separate until real money is connected.

Env:
  UPSTOX_ANALYTICS_TOKEN   long-lived read-only token from the Developer Apps page
  UPSTOX_INSTRUMENTS_TTL   seconds to keep the instrument map on disk (default 86400)
"""
import gzip, json, os, re, time, urllib.parse, urllib.request
from datetime import datetime

BASE = 'https://api.upstox.com'
# The plain .json is AccessDenied on the CDN; the gzip of the same BOD file is open.
INST_URL = 'https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/122.0 Safari/537.36')
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_F = os.path.join(HERE, 'upstox_instruments.json')
TOKEN = (os.environ.get('UPSTOX_ANALYTICS_TOKEN') or '').strip()
INSTR_TTL = int(os.environ.get('UPSTOX_INSTRUMENTS_TTL', '86400'))
TIMEOUT = 12

_MAP = {}          # our symbol ('RELIANCE.NS') -> instrument_key
_SYM_BY_KEY = {}
_LTP = {}          # symbol -> (ts, price)
_WANT = set()      # symbols asked for since the last bulk refresh
_LAST_BULK = 0.0
LTP_TTL = 3.0

def enabled():
    return bool(TOKEN)

def _http_json(url, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers={
        'Accept': 'application/json',
        'Authorization': 'Bearer ' + TOKEN,
        'User-Agent': 'arena-paper/1.0',
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))

def _load_instruments(force=False):
    """NSE equity map: RELIANCE.NS -> NSE_EQ|INE002A01018. Cached on disk 24h."""
    global _MAP, _SYM_BY_KEY
    if _MAP and not force:
        return _MAP
    fresh = (os.path.exists(CACHE_F) and not force
             and time.time() - os.path.getmtime(CACHE_F) < INSTR_TTL)
    if fresh:
        try:
            with open(CACHE_F, 'r', encoding='utf-8') as f:
                _MAP = json.load(f)
        except Exception:
            _MAP = {}
        if '$USDINR' not in _MAP:      # older cache without the fx future
            _MAP = {}
        fresh = bool(_MAP)
    if fresh:
        with open(CACHE_F, 'r', encoding='utf-8') as f:
            _MAP = json.load(f)
    else:
        req = urllib.request.Request(INST_URL, headers={'User-Agent': UA, 'Accept': '*/*'})
        with urllib.request.urlopen(req, timeout=60) as r:
            blob = r.read()
        if blob[:2] == b'\x1f\x8b':
            blob = gzip.decompress(blob)
        rows = json.loads(blob.decode('utf-8', 'replace'))
        m = {}
        for it in rows:
            if str(it.get('segment')) != 'NSE_EQ':
                continue
            if str(it.get('instrument_type')) not in ('EQ', 'BE', 'SM', 'ST'):
                continue
            ts = str(it.get('trading_symbol') or '').strip().upper()
            key = str(it.get('instrument_key') or '')
            if ts and key:
                m[ts + '.NS'] = key
        # USDINR front-month future for the INR conversion: a new expiry every
        # week, so pick the nearest one that has not expired instead of a key.
        futs = [x for x in rows if str(x.get('segment')) == 'NCD_FO'
                and str(x.get('instrument_type')).upper() == 'FUT'
                and 'USDINR' in str(x.get('trading_symbol') or '').upper()
                and float(x.get('expiry') or 0) > time.time() * 1000]
        futs.sort(key=lambda x: float(x.get('expiry') or 0))
        if futs:
            m['$USDINR'] = str(futs[0].get('instrument_key'))
        if not m:
            raise RuntimeError('instrument map came back empty')
        with open(CACHE_F, 'w', encoding='utf-8') as f:
            json.dump(m, f)
        _MAP = m
    _SYM_BY_KEY = {v: k for k, v in _MAP.items()}
    return _MAP

# Regime indices are keyed by NAME on Upstox, not by ticker. Without these the
# India regime still went to Yahoo and died on the same 429 burst.
INDEX_KEYS = {'^NSEI': 'NSE_INDEX|Nifty 50', '^NSEBANK': 'NSE_INDEX|Nifty Bank',
              '^INDIAVIX': 'NSE_INDEX|India VIX'}

def instrument_key(sym):
    """Our ticker -> Upstox key, or None when Upstox cannot serve it."""
    s = str(sym).upper()
    if s in INDEX_KEYS:
        return INDEX_KEYS[s]
    if s in ('$USDINR', 'USDINR'):     # special: front-month future key
        try:
            return _load_instruments().get('$USDINR')
        except Exception:
            return None
    if not (s.endswith('.NS') or s.endswith('.BO')):
        return None
    try:
        m = _load_instruments()
    except Exception:
        return None
    return m.get(s)

UNITS = {'m': ('minutes', 1), 'h': ('hours', 1), 'd': ('days', 1),
         'w': ('weeks', 1), 'mo': ('months', 1)}

def parse_interval(interval):
    """'5m' -> ('minutes', '5'), '1d' -> ('days', '1'), '60m' -> ('hours', '1')."""
    s = str(interval).strip().lower()
    for suf, (unit, mul) in (('mo', ('months', 1)), ('m', ('minutes', 1)),
                             ('h', ('hours', 1)), ('d', ('days', 1)),
                             ('w', ('weeks', 1))):
        if s.endswith(suf):
            n = int(s[:-len(suf)] or 1)
            if unit == 'minutes' and n >= 60:
                return 'hours', str(n // 60)
            return unit, str(n)
    return 'days', '1'

def parse_range(rng):
    """'5d' -> 5, '2mo' -> 60, '1y' -> 365 (calendar days)."""
    s = str(rng).strip().lower()
    for suf, days in (('mo', 30), ('m', 1), ('y', 365), ('d', 1), ('w', 7)):
        if s.endswith(suf):
            try:
                return max(1, int(float(s[:-len(suf)] or 1) * days))
            except ValueError:
                return 30
    return 365

def _clamp_days(unit, days):
    if unit == 'minutes':
        return min(days, 30)
    if unit == 'hours':
        return min(days, 90)
    return days

IST_OFF = 5.5 * 3600   # seconds; NSE stamps its bars in IST

def _to_ms(t):
    """Every bar timestamp must be epoch MILLISECONDS: the arena divides by 1000."""
    if isinstance(t, (int, float)):
        v = float(t)
        return int(v * 1000) if v < 1e11 else int(v)
    s = str(t).strip()
    try:                       # '2026-12-01T09:15:00+05:30'
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        return int(float(s) * 1000)

def _ist_date(t_ms):
    return time.strftime('%Y-%m-%d', time.gmtime(t_ms / 1000.0 + IST_OFF))

def _today_ist():
    return time.strftime('%Y-%m-%d', time.gmtime(time.time() + IST_OFF))

def _candles_from(payload):
    rows = ((payload or {}).get('data') or {}).get('candles') or []
    out = []
    for r in rows:
        if len(r) < 6:
            continue
        try:
            out.append({'t': _to_ms(r[0]), 'o': float(r[1]), 'h': float(r[2]),
                        'l': float(r[3]), 'c': float(r[4]), 'v': float(r[5] or 0)})
        except (TypeError, ValueError):
            continue
    out.sort(key=lambda k: k['t'])   # Upstox returns newest first
    return out

def _drop_last(kl, drop_last):
    """Drop only a bar that belongs to TODAY in IST, i.e. the one still forming."""
    if drop_last and kl and _ist_date(kl[-1]['t']) == _today_ist():
        return kl[:-1]
    return kl

_CAND_ERR = {}   # last reason each (symbol, interval) returned no candles
# The history endpoint has its own allowance, separate from quotes: forty calls at
# once is what a replay does, and a 429 there looks exactly like "this symbol has
# no candles". One call at a time, and a real pause after a refusal.
_HIST_GATE = {'t': 0.0}
HIST_GAP = float(os.environ.get('ARENA_HIST_GAP', '0.25'))

# Candles on disk. Upstox refused history with 429 for twenty minutes after one
# forty-name two-year sweep, and every refusal looked like "this symbol has no
# candles". A disk copy fixes both halves: a restart costs nothing, and a refusal
# serves the last good bars instead of empty. Daily bars only change once a day,
# so eight hours is safe; five-minute bars age in five minutes.
CAND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cache', 'candles')
CAND_TTL = {'minutes': 300, 'hours': 1800, 'days': 8 * 3600,
            'weeks': 8 * 3600, 'months': 8 * 3600}

def _cand_path(key, unit, n):
    safe = re.sub(r'[^A-Za-z0-9_.-]', '_', '%s_%s%s' % (key, n, unit[0]))
    return os.path.join(CAND_DIR, safe + '.json')

def _cand_read(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            blob = json.load(f)
        return blob if blob.get('kl') else None
    except Exception:
        return None

def _cand_write(path, kl):
    try:
        os.makedirs(CAND_DIR, exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'t': time.time(), 'kl': kl}, f)
        os.replace(tmp, path)
    except Exception:
        pass

def _hist_turn(at_least=0.0):
    gap = max(HIST_GAP, at_least)
    left = _HIST_GATE['t'] + gap - time.time()
    if left > 0:
        time.sleep(min(left, 10.0))
    _HIST_GATE['t'] = time.time()

def get_candles(sym, interval='1d', rng='1y', prepost=False, drop_last=True):
    key = instrument_key(sym)
    if not key or not TOKEN:
        return []
    unit, n = parse_interval(interval)
    days = _clamp_days(unit, parse_range(rng))
    to_d = time.strftime('%Y-%m-%d', time.gmtime())
    from_d = time.strftime('%Y-%m-%d', time.gmtime(time.time() - days * 86400))
    url = '%s/v3/historical-candle/%s/%s/%s/%s/%s' % (
        BASE, urllib.parse.quote(key, safe=''), unit, n, to_d, from_d)
    path = _cand_path(key, unit, n)
    blob = _cand_read(path)
    if blob and time.time() - blob.get('t', 0) < CAND_TTL.get(unit, 3600):
        return _drop_last(blob['kl'], drop_last)
    payload, err, tries = None, None, 0
    for attempt in (1, 2):
        tries = attempt
        _hist_turn(3.0 if (attempt == 2 and err and '429' in str(err)) else 0.0)
        try:
            payload = _http_json(url)
            err = None
            break
        except Exception as e:
            err = e
            if attempt == 2 or '401' in str(e) or '403' in str(e):
                break
    if err is not None:
        # never swallow the reason: a silent [] looks like "no candles exist",
        # which is exactly how a whole replay came back empty today
        _CAND_ERR[key] = {'t': time.strftime('%H:%M:%S'), 'sym': sym,
                          'interval': interval, 'rng': rng, 'tries': tries,
                          'served_stale': bool(blob),
                          'why': '%s: %s' % (type(err).__name__, str(err)[:160])}
        if blob:                     # last good bars beat no bars
            return _drop_last(blob['kl'], drop_last)
        return []
    try:
        kl = _candles_from(payload)
    except Exception as e:
        _CAND_ERR[key] = {'t': time.strftime('%H:%M:%S'), 'sym': sym,
                          'interval': interval, 'rng': rng, 'tries': tries,
                          'why': 'parse %s: %s' % (type(e).__name__, str(e)[:140]),
                          'keys': list((payload or {}).keys())[:6]}
        return []
    if not kl:
        _CAND_ERR[key] = {'t': time.strftime('%H:%M:%S'), 'sym': sym,
                          'interval': interval, 'rng': rng, 'why': 'empty payload',
                          'keys': list((payload or {}).keys())[:6],
                          'tail': url[-70:]}
    if not kl:
        return []
    _cand_write(path, kl)
    return _drop_last(kl, drop_last)

def get_live_prices(syms, force=False):
    """One bulk quote call for every NSE symbol any bot has asked for (<=500 keys)."""
    global _LAST_BULK
    if not TOKEN:
        return {}
    now = time.time()
    if not force and now - _LAST_BULK < LTP_TTL and _WANT:
        return {s: _LTP[s][1] for s in _WANT if s in _LTP}
    keys, back = [], {}
    for s in list(_WANT)[:500]:
        k = instrument_key(s)
        if k:
            keys.append(k)
            back[k] = s
    if not keys:
        _LAST_BULK = now
        return {}
    url = '%s/v2/market-quote/quotes?instrument_key=%s' % (
        BASE, urllib.parse.quote(','.join(keys), safe=''))
    try:
        payload = _http_json(url)
    except Exception:
        _LAST_BULK = now
        return {}
    data = (payload or {}).get('data') or {}
    got = {}
    by_symbol = {}
    for s in list(_WANT):
        by_symbol[s.split('.')[0].upper()] = s
    for rk, row in data.items():
        px = row.get('last_price')
        if px is None:
            continue
        # Upstox keys the answer as 'NSE_EQ:RELIANCE' (segment:trading_symbol)
        tail = str(rk).split(':')[-1].upper()
        sym = by_symbol.get(tail) or (tail + '.NS' if tail + '.NS' in _MAP else None)
        if sym:
            got[sym] = float(px)
    for s, px in got.items():
        _LTP[s] = (now, px)
    _LAST_BULK = now
    _WANT.clear()
    return got

# ---------------- whole-market snapshot (bulk quotes) ----------------
# 3,557 NSE equities in 15 calls of 250 keys: 500 keys in one GET makes an 11 KB
# URL, and a 250-key URL stays small enough for every proxy to pass through.
SNAP_TTL = float(os.environ.get('ARENA_SNAP_TTL', '240'))
SNAP_CHUNK = int(os.environ.get('ARENA_SNAP_CHUNK', '250'))
_SNAP = {'t': 0.0, 'rows': []}

def market_snapshot(force=False):
    """Every NSE equity we can name: ltp, prev close, day volume, turnover."""
    global _SNAP                 # without this the read below is an UnboundLocalError
    if not TOKEN:
        return []
    if not force and time.time() - _SNAP['t'] < SNAP_TTL and _SNAP['rows']:
        return _SNAP['rows']
    try:
        m = _load_instruments()
    except Exception as e:
        # record WHY instead of leaving the caller with a silent empty list
        _SNAP = {'t': time.time(), 'rows': [], 'keys': 0,
                 'err': ['instruments: ' + repr(e)[:140]]}
        raise
    keys = list(m.values())
    rows = []
    errs = []
    raw = None
    for i in range(0, len(keys), SNAP_CHUNK):
        chunk = keys[i:i + SNAP_CHUNK]
        url = '%s/v2/market-quote/quotes?instrument_key=%s' % (
            BASE, urllib.parse.quote(','.join(chunk), safe=''))
        try:
            payload = _http_json(url)
        except Exception as e:
            errs.append(repr(e)[:120])
            continue
        for rk, row in ((payload or {}).get('data') or {}).items():
            try:
                ltp = float(row.get('last_price') or 0)
                vol = float(row.get('volume') or 0)
            except (TypeError, ValueError):
                continue
            if ltp <= 0:
                continue
            ohlc = row.get('ohlc') or {}
            try:
                prev = float(row.get('close_price') or 0)
            except (TypeError, ValueError):
                prev = 0.0
            if prev <= 0:
                try:
                    prev = float(ohlc.get('close') or 0)
                except (TypeError, ValueError):
                    prev = 0.0
            # net_change is the venue's own measure of today's move: trust it over
            # a close field that can echo the live price on some BE/SM counters
            try:
                ch = float(row.get('net_change'))
            except (TypeError, ValueError):
                ch = None
            if ch is not None:
                cand = ltp - ch
                if cand > 0:
                    prev = cand
            if raw is None:
                raw = {k: row.get(k) for k in
                       ('symbol', 'last_price', 'close_price', 'net_change',
                        'ohlc', 'volume')}
            tail = str(rk).split(':')[-1].upper()
            if not tail:
                continue
            rows.append({'sym': tail + '.NS', 'ltp': ltp, 'prev': prev,
                         'vol': vol, 'turnover': ltp * vol})
    flat = sum(1 for r in rows if r['prev'] > 0 and abs(r['ltp'] - r['prev']) < 1e-9)
    if rows and flat > len(rows) * 0.9:
        errs.append('close echoes the live price on %d%% of rows'
                    % (100 * flat // len(rows)))
    _SNAP = {'t': time.time(), 'rows': rows, 'err': errs[:3], 'keys': len(keys),
             'raw': raw}
    return rows

# Rights entitlements and part-paid lines look like shares in the tape but are
# not shares: SMAHMAH-RE is a right to buy, not a holding, and has no depth.
_NOT_EQUITY = re.compile(r'-(RE|PP|W\d|SG|N\d|R\d)$')
MIN_PRICE = float(os.environ.get('ARENA_TAPE_MIN_PRICE', '30'))
CIRCUIT_PCT = float(os.environ.get('ARENA_TAPE_CIRCUIT', '18.5'))

def nse_movers(top_n=20, min_turn_cr=3.0, min_pct=0.4):
    """Trusted = liquid AND tradable: real turnover, a real price, a real share.

    A name locked at its circuit limit is not a signal, it is a wall: there is no
    counterparty, so an order either does not fill or fills at the wrong side.
    """
    floor = float(min_turn_cr) * 1e7
    out = []
    for r in market_snapshot():
        if r['prev'] <= 0 or r['turnover'] < floor:
            continue
        if r['ltp'] < MIN_PRICE:
            continue
        if _NOT_EQUITY.search(r['sym'].replace('.NS', '').upper()):
            continue
        pct = (r['ltp'] - r['prev']) / r['prev'] * 100.0
        if abs(pct) < min_pct or abs(pct) >= CIRCUIT_PCT:
            continue
        out.append((abs(pct), pct, r['sym'], r['turnover']))
    out.sort(reverse=True)
    _SNAP['last_pick'] = [{'sym': s, 'pct': round(p, 2), 'turn_cr': round(t / 1e7, 1)}
                          for _, p, s, t in out[:top_n]]
    return [s for _, _, s, _ in out[:top_n]]

def nse_liquid(top_n=40, min_turn_cr=5.0):
    """The most traded NSE names right now - a real universe for a test, chosen
    by turnover rather than by today's move, so a scalper study is not stacked
    with one day's outliers."""
    floor = float(min_turn_cr) * 1e7
    rows = [r for r in market_snapshot()
            if r['prev'] > 0 and r['turnover'] >= floor and r['ltp'] >= MIN_PRICE
            and not _NOT_EQUITY.search(r['sym'].replace('.NS', '').upper())]
    rows.sort(key=lambda r: -r['turnover'])
    return [r['sym'] for r in rows[:int(top_n)]]

def warmup():
    """Load the instrument map and prove one bulk quote works, before cycle one."""
    t0 = time.time()
    # NB: no key here may contain the letters e-r-r. Render paints any log line
    # with that word red, and a log where red is normal is a log nobody reads.
    out = {'token': bool(TOKEN), 'instruments': 0, 'rows': 0}
    if not TOKEN:
        return out
    try:
        m = _load_instruments()
        out['instruments'] = len(m)
        key = m.get('$USDINR') or next(iter(m.values()))
        url = '%s/v2/market-quote/quotes?instrument_key=%s' % (
            BASE, urllib.parse.quote(key, safe=''))
        payload = _http_json(url)
        out['rows'] = len((payload or {}).get('data') or {})
    except Exception as e:
        out['problem'] = repr(e)[:200]
    out['ms'] = int((time.time() - t0) * 1000)
    return out

def usdinr():
    """USD/INR from the front-month currency future (no Yahoo call needed)."""
    px = get_live_price('$USDINR')
    return float(px) if px else None

def get_live_price(sym):
    s = str(sym).upper()
    if not TOKEN or instrument_key(s) is None:
        return None
    _WANT.add(s)
    ts = _LTP.get(s)
    if ts and time.time() - ts[0] < LTP_TTL:
        return ts[1]
    got = get_live_prices(_WANT)
    return got.get(s) or (_LTP.get(s)[1] if s in _LTP else None)

def _cli():
    """python data_upstox.py - proves the token, the map and one real fetch."""
    t0 = time.time()
    print('token set:', bool(TOKEN))
    h = health()
    print('instruments:', h.get('instruments'), 'sample:', h.get('sample'))
    if not TOKEN:
        return
    for sym in ('RELIANCE.NS', 'TCS.NS'):
        kl = get_candles(sym, '5m', '5d')
        px = get_live_price(sym)
        print('%-12s 5m bars=%d last=%s live=%s key=%s' % (
            sym, len(kl), (kl[-1]['c'] if kl else None), px, instrument_key(sym)))
    print('took %.2fs' % (time.time() - t0))


def health():
    m = {}
    try:
        m = _load_instruments()
    except Exception as e:
        return {'token': bool(TOKEN), 'instruments': 0, 'error': str(e)[:120]}
    return {'token': bool(TOKEN), 'instruments': len(m),
            'sample': next(iter(m.items()), None)}


if __name__ == '__main__':
    _cli()