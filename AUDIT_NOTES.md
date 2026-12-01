# Measured results, no promises

## Scalp (s14): dead
3,063 trades over 21 days on 5m bars. Gross 0.0200% per trade against a 0.0357%
NSE intraday round trip. Break-even fee would have to be 0.0197%, so every
filter that made the rules look better only removed the trades that paid. The
book lost money before fees on the strict variants too. s14 is benched
(entries off, open positions still managed) and returns with ARENA_SCALP_ON=1.

## Swing breakout: dead, and the first number was a mirage
Run 1 (server, 40 names picked by TODAY turnover/movers): +45,529 net, gross
2.46% per trade. Run 2 (fixed 29 blue chips, chosen before looking, Yahoo daily
2y, gap-aware fills):

| variant | trades | win% | gross% | net |
|---|---|---|---|---|
| A 200d breakout 3R | 58 | 22.4 | -1.8067 | -22,770 |
| B 100d breakout 2R | 106 | 27.4 | -1.3013 | -31,481 |
| C 200d wide stop 4R | 51 | 41.2 | -0.1735 | -3,420 |
| D 50d quick 2R | 203 | 38.4 | -0.6349 | -33,785 |
| F coin toss control | 73 | 32.9 | -1.0889 | -18,168 |

Every variant loses, and A loses more than the control. Gross% is negative, so
fees are not the cause: buying a 200-day high on a large cap is buying the top.
The +45,529 came from choosing the universe after seeing which names went up.

## What this means for the money goal
600 rupees a day on one lakh is 0.6% a day, about 150% a year. Nothing measured
here is within one order of magnitude of that. Any bot shown to reach it would
need an edge that survived a control group first.

## Method rules learned the hard way
1. Every rule runs beside a coin-toss control with identical stops and exits.
2. The universe is fixed before the test, never the day movers.
3. A gap through a stop fills at the open, not at the stop price.
4. A refused data call is not "no data": serve the last good copy or say why.