# -*- coding: utf-8 -*-
"""Pre-deploy checks. Run `python tests_arena.py` (or `python arena.py selftest`).

Nine checks, ~2 seconds, no network: the fee maths, the equity maths, the
state-recovery path, the stale-quote guard, the s14 entry/stop/target, and a
smoke run of every registered bot on synthetic candles. A crash in any bot or
a fee that drifts from the statutory number fails the build before it can
touch the live book.
"""
import sys, os, time, math, tempfile, shutil
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arena
import fees_in

PASS, FAIL = [], []

def check(name):
    def deco(fn):
        try:
            fn()
            PASS.append(name)
            print('  ok   %s' % name)
        except Exception as e:
            FAIL.append((name, repr(e)))
            print('  FAIL %s -> %r' % (name, e))
        return fn
    return deco

def bars(n=300, start=100.0):
    out, t0 = [], int(time.time() * 1000) - n * 300000
    for i in range(n):
        c = start + 4.0 * math.sin(i / 9.0) + 0.02 * i
        out.append({'t': t0 + i * 300000, 'o': c - 0.12, 'h': c + 0.30,
                    'l': c - 0.30, 'c': c, 'v': 1000 + (i * 37) % 500})
    return out

class Ctx:
    """No network: every symbol gets the same synthetic tape."""
    def __init__(self):
        self.now = time.time()
        self._b = bars()
    def candles(self, sym, iv, rng, *a, **kw):
        return [dict(k) for k in self._b]
    def live(self, sym):
        return self._b[-1]['c']

@check('NSE round trip is the statutory 0.222%')
def _():
    pct = fees_in.round_trip(25000)['pct']
    assert 0.20 <= pct <= 0.24, pct

@check('NSE intraday round trip ~0.036%, delivery 0.222%')
def _():
    i = fees_in.round_trip_intraday(25000)['pct']
    d = fees_in.round_trip(25000)['pct']
    assert 0.03 <= i <= 0.045, i
    assert 0.20 <= d <= 0.24, d

@check('same-day close pays intraday, overnight pays delivery')
def _():
    import datetime
    now = datetime.datetime.now(arena.IST).isoformat()
    yesterday = (datetime.datetime.now(arena.IST) - datetime.timedelta(days=1)).isoformat()
    for opened, lo, hi in ((now, -12.0, -6.0), (yesterday, -75.0, -45.0)):
        bs = arena.new_bot_state()
        bs['cash'] = 100000.0
        bs['positions']['Y.NS'] = {'side': 1, 'qty': 10, 'entry': 2563.0, 'stop': 2400.0,
                                   'opened': opened, 'reason': 't', 'bars': 0}
        row = arena.close_position(bs, 'Y.NS', 2576.5, 'test', now)
        fee = row[7] - 10 * 13.5
        assert lo < fee < hi, (opened[:10], fee)

@check('sane_px keeps INR candles in INR and still rescales raw USD ones')
def _():
    arena._FX = 92.0
    ctx = arena.Ctx(92.0, '2026-11-30T20:00')
    inr = [{'o': 7400, 'h': 7520, 'l': 7360, 'c': 7490}] * 3
    # an INR series must not be converted a second time
    assert abs(arena.sane_px('MSTR', 7490.0, ctx, inr) - 7490.0) < 1
    usd = [{'o': 80, 'h': 82, 'l': 80, 'c': 81}] * 3
    assert abs(arena.sane_px('MSTR', 92 * 81.0, ctx, usd) - 92 * 81.0) < 1

@check('a book with an impossible loss is repaired, not trusted')
def _():
    st = {'bots': {}}
    for b in arena.BOTS:
        st['bots'][b['id']] = arena.new_bot_state()
    bs = st['bots']['s11']
    bs['cash'] = -773827.16
    bs['closed_trades'].append(['2026-11-30T20:05', 's11', 'MSTR', 'SHORT', 1.317853,
                                7588.0978, 670656.4693, -873827.16, 'stop', -773827.16])
    fixed = arena.repair_broken_book(st)
    assert fixed and fixed[0][0] == 's11', fixed
    assert abs(bs['cash'] - 100000.0) < 1, bs['cash']
    assert bs['closed_trades'] == [], bs['closed_trades']

@check('Upstox bars use epoch-ms stamps and only the forming bar is dropped')
def _():
    import data_upstox as U
    assert U._to_ms('2026-12-01T09:15:00+05:30') == 1796096700000
    assert U._to_ms(1764547200) == 1764547200000          # seconds -> ms
    kl = U._candles_from({'data': {'candles': [
        ['2026-12-01T09:15:00+05:30', 100, 101, 99, 100.5, 10, 0],
        ['2026-11-28T09:15:00+05:30', 99, 100, 98, 99.5, 20, 0]]}})
    assert isinstance(kl[0]['t'], int) and kl[0]['t'] < kl[1]['t']
    old = U._today_ist
    try:
        U._today_ist = lambda: '2026-12-01'
        assert len(U._drop_last(kl, True)) == 1            # today is still forming
        assert len(U._drop_last(kl, False)) == 2
        U._today_ist = lambda: '2026-12-02'
        assert len(U._drop_last(kl, True)) == 2            # finished session is kept
    finally:
        U._today_ist = old

@check('NSE data comes from Upstox when the token is set, Yahoo stays the fallback')
def _():
    calls = []
    class FakeU:
        @staticmethod
        def enabled():
            return True
        @staticmethod
        def get_candles(sym, *a, **k):
            calls.append(('c', sym))
            return [{'t': i, 'o': 1.0, 'h': 2.0, 'l': 0.5, 'c': 1.5, 'v': 10.0}
                    for i in range(3)]
        @staticmethod
        def get_live_price(sym):
            calls.append(('l', sym))
            return 123.0
    old = (arena.upstox, arena.DATA_MODE, arena.get_candles)
    arena.upstox, arena.DATA_MODE = FakeU(), 'auto'
    arena.get_candles = lambda *a, **k: []
    arena._RING.clear()          # the cross-cycle ring would answer phase 2 from cache
    arena._STALE.clear()
    try:
        c = arena.Ctx(1.0, '2026-12-01T12:00')
        assert len(c.candles('RELIANCE.NS', '1d', '1y')) == 3
        assert c.live('RELIANCE.NS') == 123.0
        assert ('c', 'RELIANCE.NS') in calls and ('l', 'RELIANCE.NS') in calls
        assert c.candles('NVDA', '1d', '1y') == []      # US never goes to Upstox
        assert ('c', 'NVDA') not in calls
        # the feed that actually answered is remembered, so an open position
        # can be audited later: which chart was this trade really taken on?
        assert arena.data_src('RELIANCE.NS') == 'upstox'
        class EmptyU(FakeU):
            get_candles = staticmethod(lambda *a, **k: [])
            get_live_price = staticmethod(lambda *a, **k: None)
        arena.upstox = EmptyU()
        arena._DATA_SRC.clear()
        arena._RING.clear()      # phase 2 must really hit the Yahoo fallback
        arena.get_candles = lambda *a, **k: [{'t': 1, 'o': 1.0, 'h': 1.0, 'l': 1.0, 'c': 1.0, 'v': 1.0}]
        c2 = arena.Ctx(1.0, '2026-12-01T12:00')
        assert len(c2.candles('RELIANCE.NS', '1d', '1y')) == 1   # Upstox empty -> Yahoo
        assert arena.data_src('RELIANCE.NS') == 'yahoo'
        arena._DATA_SRC.clear()
    finally:
        arena.upstox, arena.DATA_MODE, arena.get_candles = old

@check('the mover sweep rotates through the whole trusted universe')
def _():
    seen = []
    class Ctx:
        def candles(self, sym, *a, **k):
            seen.append(sym)
            n = int(sym[1:])
            return [{'c': 100.0 + i, 'o': 100.0, 'h': 101.0, 'l': 99.0,
                     'v': 1000.0 + n} for i in range(25)]
    old_uni, old_chunk = arena.MOVER_UNIVERSES, arena.SCAN_CHUNK
    arena.MOVER_UNIVERSES = dict(old_uni)
    arena.MOVER_UNIVERSES['test'] = [f'A{i}' for i in range(12)]
    arena.SCAN_CHUNK = 5
    arena._MOVERS_CACHE.clear(); arena._SCAN.clear()
    try:
        top = arena.top_movers('test', Ctx(), top_n=3)
        assert len(top) == 3 and len(seen) == 5, (top, len(seen))
        arena._MOVERS_CACHE.clear()
        arena.top_movers('test', Ctx(), top_n=3)
        assert len(seen) == 10 and len(set(seen[5:]) & set(seen[:5])) == 0
    finally:
        arena.MOVER_UNIVERSES = old_uni
        arena.SCAN_CHUNK = old_chunk
        arena._MOVERS_CACHE.clear(); arena._SCAN.clear()

@check('a candle fetched once is served from memory for its interval')
def _():
    n = []
    old = (arena.upstox, arena.DATA_MODE)
    old_ring, old_hit = dict(arena._RING), arena._RING_HIT['n']
    class FakeU:
        @staticmethod
        def enabled():
            return True
        @staticmethod
        def get_candles(sym, *a, **k):
            n.append(sym)
            return [{'t': 1, 'o': 1.0, 'h': 1.0, 'l': 1.0, 'c': 5.0, 'v': 1.0}]
        @staticmethod
        def get_live_price(sym):
            return 5.0
    arena.upstox, arena.DATA_MODE = FakeU(), 'auto'
    arena._RING.clear()
    arena._RING_HIT['n'] = 0
    try:
        arena.Ctx(1.0, 'x').candles('TCS.NS', '5m', '5d')
        arena.Ctx(1.0, 'x').candles('TCS.NS', '5m', '5d')      # next cycle
        assert n == ['TCS.NS'], n                                # one API call, not two
        assert arena._RING_HIT['n'] == 1
    finally:
        arena.upstox, arena.DATA_MODE = old
        arena._RING.clear()
        arena._RING.update(old_ring)
        arena._RING_HIT['n'] = old_hit

@check('the bulk tape turns one quote chunk into ranked movers')
def _():
    import data_upstox as U
    old = (U._load_instruments, U._http_json, dict(U._SNAP), U.TOKEN)
    U.TOKEN = 'test-token'       # market_snapshot refuses to run without a token
    U._load_instruments = lambda force=False: {'AAA.NS': 'NSE_EQ|1', 'BBB.NS': 'NSE_EQ|2'}
    def fake(url, timeout=12):
        return {'data': {'NSE_EQ:AAA': {'last_price': 110, 'volume': 5000000,
                                        'ohlc': {'close': 100}},
                         'NSE_EQ:BBB': {'last_price': 95, 'volume': 4000000,
                                        'ohlc': {'close': 100}}}}
    U._http_json = fake
    try:
        rows = U.market_snapshot(force=True)
        assert len(rows) == 2, rows
        assert rows[0]['sym'] == 'AAA.NS' and rows[0]['prev'] == 100
        assert U.nse_movers(top_n=1, min_turn_cr=1.0) == ['AAA.NS']   # +10% beats -5%
        # a rights entitlement is not a share, and a name at its limit has no
        # counterparty: both must stay out of the pick even with huge turnover
        U._SNAP['rows'] = [
            {'sym': 'AAA.NS', 'ltp': 110, 'prev': 100, 'vol': 1e7, 'turnover': 1e9},
            {'sym': 'XYZ-RE.NS', 'ltp': 50, 'prev': 40, 'vol': 1e7, 'turnover': 1e9},
            {'sym': 'LOCKED.NS', 'ltp': 120, 'prev': 100, 'vol': 1e7, 'turnover': 1e9},
            {'sym': 'PENNY.NS', 'ltp': 12, 'prev': 10, 'vol': 1e7, 'turnover': 1e9}]
        assert U.nse_movers(top_n=5, min_turn_cr=1.0) == ['AAA.NS']
    finally:
        U._load_instruments, U._http_json, U.TOKEN = old[0], old[1], old[3]
        U._SNAP.clear()
        U._SNAP.update(old[2])

@check('the scalp replay walks bars, exits on the stop and charges the fee')
def _():
    base = 1700000000000
    px, bars = 100.0, []
    for i in range(60):
        px -= 0.1                       # steady drift down: a long stop must fill
        bars.append({'t': base + i * 300000, 'o': px + 0.05, 'h': px + 0.15,
                     'l': px - 0.15, 'c': px, 'v': 1000.0})
    old = arena.scalp_signal
    arena.scalp_signal = lambda kl, i, px, S, **k: {
        'side': 1, 'stop': px - 1.0, 'risk': 1.0, 'target': px + 1.5}
    try:
        r = arena.replay_scalp(bars, 'TCS.NS', eq0=100000.0, fee_rt=0.0005,
                               per_day=10 ** 6)
    finally:
        arena.scalp_signal = old
    assert r['trades'], r
    t = r['trades'][0]
    assert t['reason'] in ('stop', 'target', 'time', 'eod', 'open-at-end')
    assert abs(t['fee'] - 0.0005 * t['entry'] * t['qty']) < 0.01   # paisa rounding
    # the book must equal start plus the sum of the net results, nothing invented
    # (tolerance is one paisa: each trade is rounded for display)
    assert abs(r['equity'] - (100000.0 + r['net'])) < 0.05

@check('candles are cached on disk and a refused call serves the last good copy')
def _():
    import data_upstox as U
    import tempfile, json as _json
    tmp = tempfile.mkdtemp()
    old = (U.CAND_DIR, U._http_json, U.TOKEN, U.instrument_key)
    U.CAND_DIR = tmp
    U.TOKEN = 'test-token'
    bars = [{'t': i * 60000, 'o': 100.0, 'h': 101.0, 'l': 99.0, 'c': 100.5,
             'v': 1000.0} for i in range(30)]
    calls = {'n': 0}

    def fake(url, *a, **k):
        calls['n'] += 1
        return {'data': {'candles': [[
            '2026-01-01T09:15:00+05:30', 100.0, 101.0, 99.0, 100.5, 1000.0, 0]]}}

    try:
        U.instrument_key = lambda s: 'NSE_EQ|TEST'
        U._http_json = fake
        assert U.get_candles('X.NS', '1d', '1y'), 'first call must fetch'
        assert calls['n'] == 1
        assert U.get_candles('X.NS', '1d', '1y'), 'second call must come from disk'
        assert calls['n'] == 1, calls          # no network at all
        # now age the copy past its ttl and refuse the network: stale must serve it
        path = U._cand_path('NSE_EQ|TEST', 'days', '1')
        with open(path, 'r', encoding='utf-8') as f:
            blob = _json.load(f)
        blob['t'] = 0
        with open(path, 'w', encoding='utf-8') as f:
            _json.dump(blob, f)

        def refuse(url, *a, **k):
            raise RuntimeError('HTTP Error 429: Too Many Requests')
        U._http_json = refuse
        kl = U.get_candles('X.NS', '1d', '1y')
        assert kl, 'a refused call must serve the last good copy, not nothing'
        assert any(e.get('served_stale') for e in U._CAND_ERR.values()), U._CAND_ERR
    finally:
        U.CAND_DIR, U._http_json, U.TOKEN, U.instrument_key = old
        shutil.rmtree(tmp, ignore_errors=True)

@check('the liquid universe is ranked by turnover and skips non-shares')
def _():
    import data_upstox as U
    old, old_tok = dict(U._SNAP), U.TOKEN
    U.TOKEN = 'test-token'      # the snapshot refuses to run without a token
    try:
        U._SNAP['t'] = time.time()
        U._SNAP['rows'] = [
            {'sym': 'BIG.NS', 'ltp': 500, 'prev': 490, 'vol': 1e6, 'turnover': 5e8},
            {'sym': 'MID.NS', 'ltp': 100, 'prev': 99, 'vol': 1e6, 'turnover': 1e8},
            {'sym': 'XYZ-RE.NS', 'ltp': 50, 'prev': 49, 'vol': 1e6, 'turnover': 9e8},
            {'sym': 'PENNY.NS', 'ltp': 9, 'prev': 8.9, 'vol': 1e6, 'turnover': 8e8}]
        assert U.nse_liquid(top_n=5, min_turn_cr=1.0) == ['BIG.NS', 'MID.NS']
    finally:
        U.TOKEN = old_tok
        U._SNAP.clear()
        U._SNAP.update(old)

@check('a Yahoo 429 puts the feed to sleep instead of hammering it')
def _():
    old_gate, old_http = dict(arena._YAHOO_GATE), arena.http_json
    arena._YAHOO_GATE.update(t=0.0, cool=0.0)

    def boom(*a, **k):
        raise RuntimeError('HTTP Error 429: Too Many Requests')

    def angry(*a, **k):
        raise AssertionError('called Yahoo while it should be resting')

    try:
        arena.http_json = boom
        try:
            arena.get_candles('AAPL', '5m', '5d')
            assert False, 'a 429 must raise'
        except RuntimeError:
            pass
        assert arena._YAHOO_GATE['cool'] > time.time()
        arena.http_json = angry          # any network call now fails the test
        try:
            arena.get_candles('AAPL', '5m', '5d')
            assert False, 'cooldown must refuse the call'
        except RuntimeError as e:
            assert 'resting' in str(e), e
    finally:
        arena.http_json = old_http
        arena._YAHOO_GATE.clear()
        arena._YAHOO_GATE.update(old_gate)

@check('the swing replay enters the next open and charges one delivery fee')
def _():
    base = 1600000000000
    px, bars = 500.0, []
    for i in range(30):
        px += 1.0                       # steady climb, so nothing gaps the stop
        bars.append({'t': base + i * 86400000, 'o': px - 0.5, 'h': px + 0.6,
                     'l': px - 0.6, 'c': px, 'v': 1e5})
    old = arena.swing_signal
    arena.swing_signal = lambda kl, i, S, **k: {
        'stop': kl[i]['c'] - 2.0, 'risk': 2.0, 'target': kl[i]['c'] + 6.0}
    try:
        r = arena.replay_swing(bars, 'TCS.NS', eq0=100000.0, fee_rt=0.002224,
                               lb=5, max_hold=5)
    finally:
        arena.swing_signal = old
    assert r['trades'], r
    t = r['trades'][0]
    assert t['reason'] in ('stop', 'target', 'time', 'open-at-end')
    assert abs(t['fee'] - 0.002224 * t['entry'] * t['qty']) < 0.01
    assert abs(r['equity'] - (100000.0 + r['net'])) < 0.05

class TrendCtx:
    """Just enough ctx for the trend gate: daily bars going one way."""
    def __init__(self, up, n=260):
        self.now = time.time()
        self._bars = []
        px = 100.0
        for i in range(n):
            px *= 1.004 if up else 0.996
            self._bars.append({'t': 1600000000000 + i * 86400000, 'o': px,
                               'h': px * 1.01, 'l': px * 0.99, 'c': px, 'v': 1e5})

    def candles(self, sym, interval, rng):
        return self._bars

def _open_short(ctx):
    bs = arena.new_bot_state()
    px = ctx._bars[-1]['c']
    old = (arena.mkt_open, arena.mkt_hm, arena.mkt_eod_min, arena.feed_age_min,
           arena.mkt_day, arena._ACTIVE_BOT)
    arena.mkt_open = lambda s: True
    arena.mkt_hm = lambda ms, s: 600
    arena.mkt_eod_min = lambda s: 960
    arena.mkt_day = lambda ms, s: 'D1'
    arena.feed_age_min = lambda s: 0
    arena._ACTIVE_BOT = 'test-short'
    try:
        ok = arena.open_position(bs, 'TEST.NS', -1, 1, px, px * 1.06,
                                 'test-short', ctx.now, ctx=ctx)
    finally:
        (arena.mkt_open, arena.mkt_hm, arena.mkt_eod_min, arena.feed_age_min,
         arena.mkt_day, arena._ACTIVE_BOT) = old
    return ok

@check('a short above the 200-day average is refused, below it is allowed')
def _():
    assert _open_short(TrendCtx(up=True)) is False, 'sold into an uptrend'
    assert _open_short(TrendCtx(up=False)) is True, 'refused a valid downtrend short'

@check('a gap through the stop fills at the open, not at the stop price')
def _():
    base = 1600000000000
    px, bars = 500.0, []
    for i in range(30):
        px += 1.0
        bars.append({'t': base + i * 86400000, 'o': px, 'h': px + 1, 'l': px - 1,
                     'c': px, 'v': 1e5})
    bars[8].update(o=430.0, h=430.0, l=420.0, c=425.0)   # opens far below the stop
    old = arena.swing_signal
    arena.swing_signal = lambda kl, i, S, **k: {
        'stop': kl[i]['c'] - 2.0, 'risk': 2.0, 'target': kl[i]['c'] + 6.0}
    try:
        r = arena.replay_swing(bars, 'X.NS', eq0=100000.0, lb=5, max_hold=3)
    finally:
        arena.swing_signal = old
    t = r['trades'][0]
    assert t['reason'] == 'stop', t
    assert t['exit'] == 430.0, t        # the open, not the 504 stop

@check('the scalp demands 1.5x volume and is benched while the US ticket fee bites')
def _():
    import time as _t
    assert arena.S14_STRICT is True
    assert 's14' in arena.PAUSED_BOTS, 'US scalp pays Rs 76 a round trip'
    bench = set(arena.PAUSED_BOTS)
    arena.PAUSED_BOTS.discard('s14')   # test the rule itself, not the bench
    def bars(v_last):
        t0 = int(_t.time() * 1000) - 40 * 300000
        b = []
        for i in range(40):
            c = 100.0 + 0.2 * i
            b.append({'t': t0 + i * 300000, 'o': c - 0.05, 'h': c + 0.1,
                      'l': c - 0.1, 'c': c, 'v': 1000})
        b[-2].update(o=107.5, h=107.8, l=106.75, c=107.6)
        b[-1].update(o=107.55, h=107.95, l=107.5, c=107.9, v=v_last)
        return b
    quiet = bars(1000)                    # average volume only
    busy = bars(5000)                     # 5x the 20-bar average
    s_q = arena.scalp_series(quiet, 'SPY')
    assert arena.scalp_signal(quiet, 39, 107.9, s_q, strict=False), 'loose rule must fire'
    assert arena.scalp_signal(quiet, 39, 107.9, s_q, strict=True) is None, 'no volume, no trade'
    s_b = arena.scalp_series(busy, 'SPY')
    assert arena.scalp_signal(busy, 39, 107.9, s_b, strict=True), 'volume must let it fire'

    arena.PAUSED_BOTS.clear()
    arena.PAUSED_BOTS.clear()
    arena.PAUSED_BOTS.update(bench)

@check('USDINR comes from the Upstox currency future, not Yahoo')
def _():
    old = (arena.upstox, arena.DATA_MODE)
    old_fx = dict(arena._FX_CACHE)
    class FakeU:
        @staticmethod
        def enabled():
            return True
        @staticmethod
        def usdinr():
            return 93.62
    arena.upstox, arena.DATA_MODE = FakeU(), 'auto'
    arena._FX_CACHE.update({'t': 0.0, 'v': None})
    try:
        assert arena.get_usdinr() == 93.62
    finally:
        arena.upstox, arena.DATA_MODE = old
        arena._FX_CACHE.clear()
        arena._FX_CACHE.update(old_fx)

@check('a throttled feed serves the last good candles instead of crashing the bot')
def _():
    key = ('AAPL', '1d', '1y', False, True)
    old = dict(arena._STALE)
    old_get = arena.get_candles
    hits = arena._STALE_HIT['n']
    arena._STALE.clear()
    arena._STALE[key] = (time.time(), [{'t': 1, 'o': 1, 'h': 1, 'l': 1, 'c': 42.0, 'v': 1}])
    def boom(*a, **k):
        raise RuntimeError('HTTP Error 429: Too Many Requests')
    arena.get_candles = boom
    try:
        c = arena.Ctx(93.0, '2026-12-01T11:00')
        kl = c.candles('AAPL', '1d', '1y')
        assert kl and kl[-1]['c'] == 42.0, kl        # stale copy, no exception
        assert arena._STALE_HIT['n'] == hits + 1
    finally:
        arena.get_candles = old_get
        arena._STALE.clear()
        arena._STALE.update(old)
        arena._STALE_HIT['n'] = hits

@check('Nifty indices are routable to Upstox by name')
def _():
    import data_upstox as U
    assert U.instrument_key('^NSEI') == 'NSE_INDEX|Nifty 50'
    assert U.instrument_key('^NSEBANK') == 'NSE_INDEX|Nifty Bank'
    assert U.instrument_key('NVDA') is None

@check('the NSE ticket floor is dust protection only: fees are proportional')
def _():
    import fees_in
    assert arena.MIN_IN_NOTIONAL <= 10000.0
    small = fees_in.round_trip_intraday(11000)['pct']
    big = fees_in.round_trip_intraday(25000)['pct']
    assert abs(small - big) < 0.001, (small, big)   # no fixed block, same 0.036%

@check('the whole NSE tape drives the movers once bulk quotes are live')
def _():
    picked = []
    class FakeU:
        _SNAP = {}
        @staticmethod
        def enabled():
            return True
        @staticmethod
        def nse_movers(top_n=20, **k):
            picked.append(top_n)
            FakeU._SNAP = {'rows': [{}] * 3557,
                           'last_pick': [{'sym': 'XYZ.NS', 'pct': 5.0, 'turn_cr': 99.0}]}
            return ['AAA.NS', 'BBB.NS']
    old = (arena.upstox, arena.DATA_MODE, arena._MOVERS_CACHE, dict(arena._BULK_SCAN))
    arena.upstox, arena.DATA_MODE = FakeU(), 'auto'
    arena._MOVERS_CACHE.clear()
    try:
        c = arena.Ctx(1.0, '2026-12-01T12:00')
        got = arena.top_movers('nifty', c, top_n=2)
        assert got == ['AAA.NS', 'BBB.NS'], got          # no per-symbol sweep at all
        assert arena._BULK_SCAN['n'] == 3557
        assert arena._BULK_SCAN['top'][0]['sym'] == 'XYZ.NS'
        assert picked == [2]
    finally:
        arena.upstox, arena.DATA_MODE = old[0], old[1]
        arena._MOVERS_CACHE.clear()
        arena._MOVERS_CACHE.update(old[2])
        arena._BULK_SCAN.clear()
        arena._BULK_SCAN.update(old[3])

@check('a default position is 20% so two fit inside the 50% side cap')
def _():
    assert abs(arena.POS_PCT - 0.20) < 1e-9
    assert arena.POS_PCT * 2 <= arena.SIDE_CAP_PCT / 100.0        # two slots + buffer
    q = arena.size_by_risk(100000.0, 100.0, 1.0, None, 0.01)      # no explicit cap
    assert abs(q * 100.0 - 20000.0) <= 1.0, q                     # default is POS_PCT

@check('two s14 scalps fit inside the same-side cap')
def _():
    assert arena.S14_PCT * arena.S14_MAX_POS <= arena.SIDE_CAP_PCT / 100.0 + 1e-9, (
        arena.S14_PCT, arena.S14_MAX_POS, arena.SIDE_CAP_PCT)

@check('s14 scans the US mover tape and the anchors only once')
def _():
    class Ctx:
        pass
    old = (arena.top_movers, arena.us_open)
    arena.us_open = lambda: True
    arena.top_movers = lambda mk, ctx, top_n=None: ['AMD', 'META', 'SPY', 'AMZN']
    try:
        u = arena.s14_universe(Ctx())
        assert 'AMD' in u and u.count('SPY') == 1 and len(u) <= 24, u
        assert arena.S14_MAX_POS >= 2
    finally:
        arena.top_movers, arena.us_open = old

@check('s09 opens at most MAX_PAIRS spreads and books the spread PnL correctly')
def _():
    assert arena.is_india('TCS.NS/INFY.NS') and arena.market_of('KO/PEP') == 'PAIR'
    assert arena.pos_notional('KO/PEP', {'qty': 30000.0}) == 30000.0
    bs = arena.new_bot_state()
    for a, b in [('KO', 'PEP'), ('MA', 'V'), ('HD', 'LOW')]:
        bs['positions'][f'{a}/{b}'] = {'side': 1, 'qty': 30000.0, 'entry': 0.5,
                                       'stop': 0.4, 'opened': '2026-11-28T00:00',
                                       'reason': 't', 'bars': 1, 'legs': (a, b, 1)}
    class Ctx:
        now = '2026-11-30T15:00'
        fx = 1.0
        def candles(self, sym, *a, **k):
            return []
        def live(self, sym):
            return None
    arena.s09(bs, Ctx())
    assert len(bs['positions']) == 3          # no new pair was added
    row = arena.close_position(bs, 'KO/PEP', 0.55, 'z-revert', '2026-11-30T15:00')
    fee = arena.trade_fee_for('KO/PEP', 30000.0, 0.5, 0.55, 1)
    assert abs(row[7] - (30000.0 * 0.05 - fee)) < 0.01, row[7]

@check('the every-cycle audit passes a clean book and catches a broken one')
def _():
    st = {'bots': {}}
    for b in arena.BOTS:
        st['bots'][b['id']] = arena.new_bot_state()
    now = '2026-11-30T15:00'
    assert arena.check_invariants(st, now) == [], arena.check_invariants(st, now)
    b0 = arena.BOTS[0]['id']
    st['bots'][b0]['cash'] = -500.0  # a broken number must never pass
    st['bots'][b0]['positions']['X.NS'] = {'side': 1, 'qty': 0, 'entry': 100.0,
                                           'stop': 99.0, 'opened': '2026-11-30T10:00',
                                           'reason': 't', 'bars': 0}
    bad = arena.check_invariants(st, now)
    assert any('negative cash' in m for m in bad), bad
    assert any('qty 0' in m for m in bad), bad
    # an intraday bot must not wake up holding yesterday's NSE position
    b1 = next(b['id'] for b in arena.BOTS if b['id'] in arena.NO_EOD_CARRY)
    st['bots'][b1]['cash'] = 100000.0
    st['bots'][b0]['cash'] = 100000.0
    st['bots'][b0]['positions'].clear()
    st['bots'][b1]['positions']['Z.NS'] = {'side': -1, 'qty': 10, 'entry': 100.0,
                                           'stop': 105.0, 'opened': '2026-11-27T10:00',
                                           'reason': 't', 'bars': 0}
    bad = arena.check_invariants(st, now)
    assert any('should have flattened' in m for m in bad), bad

@check('a new bot\'s capital injection is not counted as profit')
def _():
    st = {'bots': {}, 'day0': {'d': '2026-11-30', 'eq': 1598805.77, 'cap': 1600000.0}}
    for b in arena.BOTS[:16]:
        bs = arena.new_bot_state()
        st['bots'][b['id']] = bs
    # 16 bots in the morning, a 17th bot (Rs 1 lakh) starts at midnight
    st['bots'][arena.BOTS[16]['id']] = arena.new_bot_state()
    tot = 1699125.58
    start, pnl, _ = arena.day_stats(st, tot, '2026-11-30')
    assert abs(start - 1698805.77) < 1, start
    assert abs(pnl - 319.81) < 1, pnl

@check('pausing a bot cuts its money out of the day-start too')
def _():
	bench = set(arena.PAUSED_BOTS)
	arena.PAUSED_BOTS.clear()      # a clean day starts with every bot in
	try:
		st = {'bots': {}}
		for b in arena.BOTS:
			bs = arena.new_bot_state()
			bs['id'] = b['id']
			st['bots'][b['id']] = bs
		st['bots']['s07']['cash'] = 98567.89
		st['bots']['s07']['positions'] = {'X.NS': {'side': -1, 'qty': 15.0,
		        'entry': 1970.8, 'stop': 2001.0, 'opened': 't', 'reason': 'r', 'bars': 1}}
		st['bots']['s07']['last_prices'] = {'X.NS': 1955.2}
		tot = sum(arena.bot_equity(bs) for bs in st['bots'].values())
		s1, p1, _ = arena.day_stats(st, tot, '2026-12-02')
		assert abs(p1) < 1e-6, (p1, 'a fresh day starts flat')
		# the pause rule drops s07 from the total: the day must not print its Rs 98.8k
		arena.PAUSED_BOTS.add('s07')
		tot2 = sum(e for e in (arena.live_equity(bs) for bs in st['bots'].values())
		           if e is not None)
		s2, p2, r2 = arena.day_stats(st, tot2, '2026-12-02')
		assert r2, 'the baseline must rebase when the book changes'
		assert abs(p2) < 1, (p2, 'no phantom loss from the paused book')
		assert abs(s2 - (s1 - 98801.95)) < 1, (s2, s1)
	finally:
		arena.PAUSED_BOTS.clear()
		arena.PAUSED_BOTS.update(bench)

@check('a bot with 20 losing trades is retired, a winner is not')
def _():
    st = {'bots': {}, 'retired': {}}
    for b in arena.BOTS:
        st['bots'][b['id']] = arena.new_bot_state()
    bad, good = arena.BOTS[0]['id'], arena.BOTS[1]['id']
    for i in range(20):
        st['bots'][bad]['closed_trades'].append(
            [f'2026-11-{10 + i % 9:02d}T10:00', '', 'X.NS', 'LONG', 1, 100, 99, -50.0, 'stop', 1])
        st['bots'][good]['closed_trades'].append(
            [f'2026-11-{10 + i % 9:02d}T10:00', '', 'Y.NS', 'LONG', 1, 100, 101, 50.0, 'tgt', 1])
    try:
        out = arena.retire_check(st, '2026-11-30T15:00')
        ids = [o[0] for o in out]
        assert ids == [bad], ids
        assert bad in arena.PAUSED_BOTS and good not in arena.PAUSED_BOTS
    finally:
        arena.PAUSED_BOTS.discard(bad)

@check('a US order pays the broker again: the flat ticket fee shrinks with size')
def _():
    def rt(v):
        q = v / 700.0
        return arena.us_fee_side(q, v, sell=False) + arena.us_fee_side(q, v, sell=True)
    assert arena.US_PLATFORM_FEE_ON is True, 'the unlimited plan is India only'
    pct = 100.0 * rt(25000.0) / 25000.0
    assert 0.2 < pct < 0.5, pct          # about Rs 77 round trip on Rs 25k
    assert 100.0 * rt(100000.0) / 100000.0 < pct / 2.5, 'a bigger ticket costs less %'

@check('equity = cash + open P&L')
def _():
    bs = arena.new_bot_state()
    bs['cash'] = 100000.0
    bs['positions']['X'] = {'side': -1, 'qty': 10, 'entry': 100.0, 'stop': 110.0, 'opened': '', 'reason': 't', 'bars': 0}
    bs['last_prices']['X'] = 90.0
    assert abs(arena.bot_equity(bs) - 100100.0) < 1e-6, arena.bot_equity(bs)

@check('close_position charges both legs once, never twice')
def _():
    bs = arena.new_bot_state()
    bs['cash'] = 100000.0
    bs['positions']['X.NS'] = {'side': 1, 'qty': 10, 'entry': 2563.0, 'stop': 2400.0, 'opened': '', 'reason': 't', 'bars': 0}
    bs['last_prices']['X.NS'] = 2576.5
    row = arena.close_position(bs, 'X.NS', 2576.5, 'test', time.time())
    gross = 10 * 13.5
    fees = row[7] - gross
    assert -70.0 < fees < -45.0, fees      # ~Rs 57 = 0.222% of the Rs 25.6k round trip
    assert abs(bs['cash'] - (100000.0 + row[7])) < 1e-6, (bs['cash'], row[7])

@check('stale quote is clipped, a normal quote is left alone')
def _():
    kl = [{'t': 1, 'o': 147.4, 'h': 148.6, 'l': 147.2, 'c': 147.6, 'v': 1} for _ in range(3)]
    old = arena._FX
    arena._FX = 100.0
    try:
        assert abs(arena.sane_px('NVDA', 14760.0, None, kl) - 14760.0) < 1e-6
        assert abs(arena.sane_px('NVDA', 14890.0, None, kl) - 14890.0) < 1e-6
        assert abs(arena.sane_px('NVDA', 15114.0, None, kl) - 14860.0) < 1e-6
        assert abs(arena.sane_px('NVDA', 14500.0, None, kl) - 14720.0) < 1e-6
        inr = [{'t': 1, 'o': 1373.0, 'h': 1380.2, 'l': 1371.0, 'c': 1378.0, 'v': 1} for _ in range(3)]
        assert abs(arena.sane_px('TCS.NS', 1375.0, None, inr) - 1375.0) < 1e-6
    finally:
        arena._FX = old

@check('a 5m intraday bot may trade a 0.15% stop, a swing bot may not')
def _():
    def bs_for(bid):
        bs = arena.new_bot_state()
        bs['id'] = bid
        return bs
    assert arena.min_risk_for(bs_for('s11')) == arena.INTRADAY_MIN_RISK
    assert arena.min_risk_for(bs_for('s12')) == arena.INTRADAY_MIN_RISK
    assert arena.min_risk_for(bs_for('s04')) == arena.MIN_RISK_PCT
    assert arena.min_risk_for(bs_for('s14'), 0.15) == 0.15
    assert arena.min_risk_for(bs_for('s04'), 0.5) == 0.5
    assert arena.INTRADAY_MIN_RISK < arena.MIN_RISK_PCT
    # the tax, not the broker, sets the bar: 1.25x a 0.036% intraday round trip
    assert arena.FEE_TRIPLE <= 1.5, arena.FEE_TRIPLE

@check('while yahoo is resting the scalper reads its last good bars')
def _():
    ctx = arena.Ctx(1.0, '2026-12-02T14:00')
    key = ('TESTSYM', '5m', '5d', False, True)
    bars = [{'t': 1, 'o': 1.0, 'h': 1.0, 'l': 1.0, 'c': 1.0, 'v': 5.0}]
    arena._STALE[key] = (time.time(), bars)
    was = arena._YAHOO_GATE['cool']
    arena._YAHOO_GATE['cool'] = time.time() + 120
    try:
        assert arena._yahoo_resting() is True
        assert ctx.candles('TESTSYM', '5m', '5d') == bars, 'stale copy must be served'
        assert arena._stale_ttl('5m') == 3600, 'an intraday copy ages out in an hour'
        assert arena._stale_ttl('1d') == 6 * 3600
    finally:
        arena._YAHOO_GATE['cool'] = was
        arena._STALE.pop(key, None)

@check('a paused and flat bot is left out of the portfolio total')
def _():
    bs = arena.new_bot_state()
    bs['id'] = 'zz'
    was = 'zz' in arena.PAUSED_BOTS
    arena.PAUSED_BOTS.add('zz')
    try:
        assert arena.live_equity(bs) is None, 'paused and flat must not count'
        bs['positions']['AAPL'] = {'side': 1, 'qty': 10.0, 'entry': 100.0,
                                   'stop': 95.0, 'bars': 0, 'opened': 'x'}
        bs['last_prices']['AAPL'] = 110.0
        assert arena.live_equity(bs) is None, 'paused with an open book is still out'
        arena.PAUSED_BOTS.discard('zz')
        assert abs(arena.live_equity(bs) - 100100.0) < 1e-6, 'running bot counts'
    finally:
        if not was:
            arena.PAUSED_BOTS.discard('zz')

@check('a corrupt state file falls back to the previous save')
def _():
    tmp = tempfile.mkdtemp()
    old = arena.STATE_F
    try:
        arena.STATE_F = os.path.join(tmp, 'state.json')
        arena.save_state(arena.new_state())
        with open(arena.STATE_F, 'w', encoding='utf-8') as f:
            f.write('<<<<<<< Updated upstream\n{broken')
        st = arena.load_state()
        assert len(st['bots']) == len(arena.BOTS), len(st['bots'])
    finally:
        arena.STATE_F = old
        shutil.rmtree(tmp, ignore_errors=True)

@check('s14 opens a long with stop below and target at 1.5R')
def _():
    ctx = Ctx()
    b = []
    t0 = int(time.time() * 1000) - 40 * 300000
    for i in range(40):
        c = 100.0 + 0.2 * i
        b.append({'t': t0 + i * 300000, 'o': c - 0.05, 'h': c + 0.1, 'l': c - 0.1, 'c': c, 'v': 1000})
    # bar 37 dips to the 9 EMA (the pullback the rule asks for), bar 38 finishes
    # as the breakout, bar 39 is still filling and holds a sliver of volume, which
    # must not veto the signal
    e9 = arena.ema([x['c'] for x in b], 9)
    b[-3].update(o=107.35, h=107.45, l=e9[37], c=107.4)
    b[-2].update(o=107.45, h=107.65, l=107.35, c=107.6, v=3000)
    b[-1].update(o=107.55, h=107.95, l=107.5, c=107.7, v=120)
    ctx._b = b
    ctx.live = lambda sym: 107.7
    bs = arena.new_bot_state()
    # the bench is a live decision; this test is about the entry maths, so lift it
    bench_was = 's14' in arena.PAUSED_BOTS
    arena.PAUSED_BOTS.discard('s14')
    strict_was = arena.S14_STRICT
    arena.S14_STRICT = True      # the live setting: 1.5x volume on the finished bar
    old = (arena.mkt_open, arena.mkt_hm, arena.mkt_eod_min, arena.mkt_day, arena.feed_age_min)
    arena.mkt_open = lambda s: True
    arena.mkt_hm = lambda ms, s: 600
    arena.mkt_eod_min = lambda s: 960
    arena.mkt_day = lambda ms, s: 'D1'
    arena.feed_age_min = lambda s: 0
    try:
        arena.s14(bs, ctx)
        p = bs['positions'].get('SPY')
        assert p, 'no entry'
        assert p['side'] == 1 and p['stop'] < 107.7 < p['target'], p
        assert abs(p['target'] - (107.7 + 1.5 * (107.7 - p['stop']))) < 1e-6, p
    finally:
        arena.mkt_open, arena.mkt_hm, arena.mkt_eod_min, arena.mkt_day, arena.feed_age_min = old
        arena.S14_STRICT = strict_was
        if bench_was:
            arena.PAUSED_BOTS.add('s14')

@check('every registered bot runs a cycle without throwing')
def _():
    ctx = Ctx()
    old = (arena.mkt_open, arena.mkt_hm, arena.mkt_eod_min, arena.mkt_day, arena.feed_age_min,
           arena.record_trade, arena.log)
    arena.mkt_open = lambda s: True
    arena.mkt_hm = lambda ms, s: 600
    arena.mkt_eod_min = lambda s: 960
    arena.mkt_day = lambda ms, s: 'D1'
    arena.feed_age_min = lambda s: 0
    arena.record_trade = lambda *a, **k: None
    arena.log = lambda *a, **k: None
    bad = []
    try:
        for b in arena.BOTS:
            bs = arena.new_bot_state()
            arena._ACTIVE_BOT = b['id']
            try:
                b['fn'](bs, ctx)
            except Exception as e:
                bad.append('%s: %r' % (b['id'], e))
    finally:
        (arena.mkt_open, arena.mkt_hm, arena.mkt_eod_min, arena.mkt_day, arena.feed_age_min,
         arena.record_trade, arena.log) = old
    assert not bad, '; '.join(bad)

@check('a winner\'s stop is pulled to breakeven once it has paid for itself')
def _():
    old = (arena.record_trade, arena.log)
    arena.record_trade = lambda *a, **k: None
    arena.log = lambda *a, **k: None
    try:
        st = {'bots': {}}
        bs = arena.new_bot_state()
        st['bots']['s08'] = bs
        # long, +16%: the stop that sat 7% below entry must move up to entry
        bs['positions']['PANW'] = {'side': 1, 'qty': 0.4, 'entry': 100.0, 'stop': 93.0,
                                   'opened': '', 'reason': 't', 'bars': 1}
        bs['last_prices']['PANW'] = 116.0
        # +1% has not paid for the ticket yet: leave the rule's own stop alone
        bs['positions']['VLO'] = {'side': 1, 'qty': 1.0, 'entry': 100.0, 'stop': 90.0,
                                  'opened': '', 'reason': 't', 'bars': 1}
        bs['last_prices']['VLO'] = 101.0
        # a profitable short locks downward, never upward
        bs['positions']['MDB'] = {'side': -1, 'qty': 1.0, 'entry': 100.0, 'stop': 110.0,
                                  'opened': '', 'reason': 't', 'bars': 1}
        bs['last_prices']['MDB'] = 90.0
        # a pair's stop is a spread, not a price: never touched
        bs['positions']['XOM/CVX'] = {'side': 1, 'qty': 30000.0, 'entry': -0.28,
                                      'stop': -0.40, 'opened': '', 'reason': 't', 'bars': 1}
        bs['last_prices']['XOM/CVX'] = -0.27
        arena.apply_house_rules(st)
        assert bs['positions']['PANW']['stop'] == 100.0, bs['positions']['PANW']
        assert bs['positions']['VLO']['stop'] == 90.0, bs['positions']['VLO']
        assert bs['positions']['MDB']['stop'] == 100.0, bs['positions']['MDB']
        assert bs['positions']['XOM/CVX']['stop'] == -0.40, bs['positions']['XOM/CVX']
    finally:
        arena.record_trade, arena.log = old

@check('a flatten request closes that one position, then clears itself')
def _():
    old = (arena.record_trade, arena.log)
    seen = []
    arena.record_trade = lambda bid, bs, row: seen.append((bid, row[2], row[8]))
    arena.log = lambda *a, **k: None
    try:
        st = {'bots': {}, 'flatten': ['s08:VLO']}
        bs = arena.new_bot_state()
        bs['cash'] = 100000.0
        st['bots']['s08'] = bs
        for sym, entry, stop in (('VLO', 100.0, 90.0), ('PANW', 100.0, 93.0)):
            bs['positions'][sym] = {'side': 1, 'qty': 1.0, 'entry': entry, 'stop': stop,
                                    'opened': '', 'reason': 't', 'bars': 1}
            bs['last_prices'][sym] = 101.0
        arena.apply_house_rules(st)
        assert 'VLO' not in bs['positions'], bs['positions']
        assert 'PANW' in bs['positions'], bs['positions']
        assert seen and seen[0][2] == 'manual flatten', seen
        assert st['flatten'] == [], st['flatten']
        arena.apply_house_rules(st)          # a second cycle must close nothing
        assert len(seen) == 1, seen
    finally:
        arena.record_trade, arena.log = old

@check('a knife-edge stop is closed on Friday night, not carried into the weekend')
def _():
    old = (arena.record_trade, arena.log)
    seen = []
    arena.record_trade = lambda bid, bs, row: seen.append((bid, row[2], row[8]))
    arena.log = lambda *a, **k: None
    try:
        fri_night = '2026-12-04T23:30:00+05:30'
        st = {'bots': {}}
        bs = arena.new_bot_state()
        bs['cash'] = 100000.0
        st['bots']['s08'] = bs
        # stop 0.3% away: a Monday gap steps straight over it
        bs['positions']['VLO'] = {'side': 1, 'qty': 1.0, 'entry': 100.0, 'stop': 100.7,
                                  'opened': '', 'reason': 't', 'bars': 1}
        bs['last_prices']['VLO'] = 101.0
        # 5% of room left: still a real stop, so it is carried
        bs['positions']['UUP'] = {'side': 1, 'qty': 1.0, 'entry': 100.0, 'stop': 96.0,
                                  'opened': '', 'reason': 't', 'bars': 1}
        bs['last_prices']['UUP'] = 101.0
        arena.apply_house_rules(st, fri_night)
        assert 'VLO' not in bs['positions'], bs['positions']
        assert 'UUP' in bs['positions'], bs['positions']
        assert seen and seen[0][2] == 'weekend flatten', seen
        # the same book on a Wednesday afternoon is left alone
        bs['positions']['VLO'] = {'side': 1, 'qty': 1.0, 'entry': 100.0, 'stop': 100.7,
                                  'opened': '', 'reason': 't', 'bars': 1}
        arena.apply_house_rules(st, '2026-12-02T23:30:00+05:30')
        assert 'VLO' in bs['positions'], bs['positions']
    finally:
        arena.record_trade, arena.log = old

def main():
    print('arena self-test')
    print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
    for n, e in FAIL:
        print('  -', n, e)
    return 0 if not FAIL else 1

if __name__ == '__main__':
    sys.exit(main())