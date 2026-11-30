# -*- coding: utf-8 -*-
"""NSE cash (delivery) charges, statutory taxes only.

Source: https://upstox.com/pricing/ (read 27 Nov 2026). Per executed order:
  brokerage      Rs 0  (flat plan assumed -- see note below)
  STT            0.1% on buy and on sell (delivery)
  stamp duty     0.015% on buy only
  exchange (NSE) 0.00297% on both sides
  IPFT (NSE)     Rs 0.10 per lakh  = 0.0001%
  SEBI           Rs 10 per crore  = 0.0001%
  DP charge      Rs 20 per scrip per day, sell side only
  GST            18% on brokerage + exchange + IPFT + DP
"""

# 29 Nov 2026, owner decision: the book assumes the flat-fee / unlimited plan, so
# the broker's platform fee is NOT charged -- no Rs 20 brokerage per order and no
# Rs 20 DP per scrip on the sell side. Only statutory charges remain: STT, stamp
# duty, NSE exchange + IPFT, SEBI turnover fee, and 18% GST on those exchange
# charges. Set BROKERAGE back to 20.0 and DP to 20.0 to price a pay-per-order
# account again (a Rs 25k round trip then costs Rs 126 instead of ~Rs 56).
BROKERAGE = 0.0
STT = 0.001
STAMP = 0.00015
EXCH = 0.0000297
IPFT = 1e-6
SEBI = 1e-6
DP = 0.0
GST = 0.18

ZERO = {'brokerage': 0.0, 'stt': 0.0, 'stamp': 0.0, 'exchange': 0.0,
        'ipft': 0.0, 'sebi': 0.0, 'dp': 0.0, 'gst': 0.0, 'total': 0.0}


def delivery_charges(side, turnover):
    # charges for one executed delivery order; side is BUY or SELL
    v = abs(float(turnover or 0.0))
    if v <= 0:
        return dict(ZERO)
    buy = str(side).upper() == 'BUY'
    brokerage = BROKERAGE
    stt = v * STT
    stamp = v * STAMP if buy else 0.0
    exch = v * EXCH
    ipft = v * IPFT
    sebi = v * SEBI
    dp = 0.0 if buy else DP
    gst = GST * (brokerage + exch + ipft + dp)
    total = brokerage + stt + stamp + exch + ipft + sebi + dp + gst
    return {'brokerage': round(brokerage, 2), 'stt': round(stt, 2),
            'stamp': round(stamp, 2), 'exchange': round(exch, 2),
            'ipft': round(ipft, 2), 'sebi': round(sebi, 2),
            'dp': round(dp, 2), 'gst': round(gst, 2), 'total': round(total, 2)}


# --- intraday (MIS) desk, InCred Money Rs 999/month unlimited pack ---------
# Read 30 Nov 2026 from https://incredstocko.in/pricing/ :
#   brokerage    Rs 0 on every order with the unlimited pack (0.01% or Rs 9
#                otherwise, on equity intraday)
#   STT          0.025% on the SELL side only (delivery pays 0.1% both sides)
#   stamp        0.003% on buy (delivery 0.015%)
#   exchange     Rs 307/crore = 0.00307% both sides
#   SEBI         Rs 10/crore, GST 18% on brokerage+exchange+SEBI
#   no DP charge (that is a delivery charge)
# A Rs 25k intraday round trip therefore costs ~Rs 9 (0.036%) instead of Rs 56.
STT_INTRA = 0.00025
STAMP_INTRA = 0.00003
EXCH_INTRA = 0.0000307
IPFT_INTRA = 1e-6


def intraday_charges(side, turnover):
    v = abs(float(turnover or 0.0))
    if v <= 0:
        return dict(ZERO)
    buy = str(side).upper() == 'BUY'
    brokerage = BROKERAGE
    stt = v * STT_INTRA if not buy else 0.0
    stamp = v * STAMP_INTRA if buy else 0.0
    exch = v * EXCH_INTRA
    ipft = v * IPFT_INTRA
    sebi = v * SEBI
    dp = 0.0
    gst = GST * (brokerage + exch + ipft + dp)
    total = brokerage + stt + stamp + exch + ipft + sebi + dp + gst
    return {'brokerage': round(brokerage, 2), 'stt': round(stt, 2),
            'stamp': round(stamp, 2), 'exchange': round(exch, 2),
            'ipft': round(ipft, 2), 'sebi': round(sebi, 2),
            'dp': round(dp, 2), 'gst': round(gst, 2), 'total': round(total, 4)}


def round_trip_intraday(turnover):
    v = abs(float(turnover or 0.0))
    b = intraday_charges('BUY', v)
    s = intraday_charges('SELL', v)
    tot = b['total'] + s['total']
    return {'buy': b, 'sell': s, 'total': round(tot, 4),
            'pct': round(100.0 * tot / v, 4) if v else 0.0}


def round_trip(turnover):
    # buy + sell charges on the same turnover, plus the % they cost
    v = abs(float(turnover or 0.0))
    b = delivery_charges('BUY', v)
    s = delivery_charges('SELL', v)
    tot = b['total'] + s['total']
    return {'buy': b, 'sell': s, 'total': round(tot, 2),
            'pct': round(100.0 * tot / v, 4) if v else 0.0}
