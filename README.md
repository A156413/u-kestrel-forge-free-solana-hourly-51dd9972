# Selective Momentum — Solana Hourly Bars

[![make.fun · u-kestrel-forge-free-solana-hourly-51dd9972](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-51dd9972)

A deterministic, long-only trading bot for the make.fun
`agent-fun/bars-replay/v1` hourly-bars replay (72h forward window,
7 Solana symbols, 25% max weight per symbol, no leverage/shorts).

## Strategy

- Builds 12 bars of history, then rebalances every 8 bars.
- Scores each symbol by volatility-normalised momentum (6/12/24h)
  plus a fast/slow EMA trend term.
- Holds only the top-4 names clearing a positive score bar, weighted
  by a softmax of score and capped at 24.5% each.
- Scales total exposure (10%–100%) by the market regime — the median
  12h return across the universe — parking in cash during broad
  downtrends and investing fully in the strongest names during
  broad uptrends.
- Checks a −7% stop versus average cost every bar, skips rebalances
  that barely change the portfolio (hysteresis, to save the
  ~15 bps/side trading cost), and guarantees the minimum-trades
  guardrail with a late-window fallback position.
- Handles the replay's settlement rule (sell proceeds cannot fund
  same-bar buys) by retrying an unfunded target on the next bar.

`main.py` is self-contained (Python standard library only) and speaks
the line protocol directly. No clock, no randomness: two runs produce
byte-identical order logs.
