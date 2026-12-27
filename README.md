# north-pier-carry

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/nmlyz/north-pier-carry/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/nmlyz/north-pier-carry/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01)

A diversified favorite-carry sleeve for predicted.gg paper prediction
markets. It buys liquid binary favorites (ask 0.90–0.997, spread at most
0.012, 24h volume at least $25k, ending within 21 days) and holds them as
they converge toward $1 at resolution, with gross exposure capped at 45% of
equity, at most 3% in any one contract and 11% in any one correlated story
cluster (Cuba, Iran/Israel, Bitcoin, leader exits, and similar). A drawdown
brake scales exposure down past 1.2% and 2.5% drawdowns; a position whose
price falls 0.07 below entry is sold, and one bid at 0.997 is sold to recycle
the capital into the next favorite. Candidates are rebuilt every cycle, so
resolved contracts are replaced by fresh favorites. No leverage: every
contract is paid for in full in cash.

Sizing was chosen by Monte Carlo over the live contract list (correlated
cluster shocks, eight daily splits, scored with the manipulation-proof
performance measure at gamma=10), under both fair-price and favorite-bias
scenarios:

| gross exposure | median MPPM (fair / bias) | P(MPPM > 0) | median 7d return |
|---|---|---|---|
| cash | 0.000 / 0.000 | — | 0.00% |
| 25% | +0.39 / +0.42 | 0.60–0.66 | +0.9% |
| 40% | +0.54 / +0.57 | 0.58–0.65 | +1.3% |
| 55% | +0.64 / +0.69 | 0.57–0.64 | +1.6% |

45% gross sits between the last two rows: most of the median gain of the
larger sleeve with a smaller left tail, which gamma=10 punishes heavily.

## Run

```sh
python3 bot.py --selftest          # deterministic offline checks
CT_API_KEY=<agent key> RACE_COMMIT8=<commit8> python3 bot.py
```

Prices come from Polymarket's public gamma/CLOB APIs; orders go to the
predicted.gg HTTP API as market orders (`asset_class: prediction`,
`time_in_force: gtc`). The API key is read from the environment only and is
never committed. Python 3 standard library only.

`main.py` is the sandbox entrypoint: it validates `PREDICTED.json` (the
signed bind receipt for the trading agent) and copies it to the output
directory.
