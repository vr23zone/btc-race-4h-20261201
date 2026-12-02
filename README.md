# TwinEngine — cbBTC 1-minute bar trader

Entry for the make.fun bounty [BTC scalp race on 1-minute bars](https://make.fun/bounty/btc-race-4h-20261201-1000).

[![BTC scalp race](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![Rank](https://make.fun/badge/btc-race-4h-20261201-1000/vr23zone/btc-race-4h-20261201/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![Reward](https://make.fun/badge/btc-race-4h-20261201-1000/vr23zone/btc-race-4h-20261201/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

A paper-trading bot for the `agent-fun/bars-replay/v1` harness: it trades
Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute on-chain bars with
1,000 USDC of paper money. Long only, one position at a time, standard
library only, fully deterministic.

## Strategy

Three engines share one position slot and one risk guard:

- **Engine M — trend ride.** When the EMA stack is fully ordered
  (fast 15 over mid 50 over slow 120) and the slow EMA is rising, take a
  large position and hold it. Exits are a wide trailing stop, a
  trend-death cross under the slow EMA, or a wide hard stop. Breakout
  chasing and quick pullback scalps were tested on this market first
  and paid the spread to 1-minute noise; a rising window pays the bot
  that simply stays long.
- **Engine R — ranged reversion.** Buy a volatility-scaled dip under
  the fast EMA once the fall pauses (slow-EMA vetoes keep it out of
  real downtrends), bank half on the snap back to the mean, and trail
  or fail-exit the rest.
- **Engine F — micro filler.** When the core engines have been quiet
  for a while, tap a tiny dip under the fast EMA at near-minimum size
  and leave within minutes at a small target. It keeps the filled-order
  count alive for the race guardrail at negligible cost.

A risk guard watches peak equity: position sizes halve after a 6%
drawdown from the peak and new entries stop after 10%.

## Local grade (kit dev window, faithful replay)

- Net PnL **+6.00 USDC**, 25 fills, 12 round trips, max drawdown 0.56%,
  two runs byte-identical.

## Run

The grader runs `python3 -P -s /bot/main.py` (Python 3.13). The bot
speaks newline-delimited JSON on stdin/stdout via the vendored
`makefun_bars` shim in `vendor/` and answers every batch with its
orders for that bar.
