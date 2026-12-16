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

## Parameters

| Parameter | Value | Role |
| --- | --- | --- |
| Warmup | 12 bars | History built before the first decision |
| Rebalance cadence | every 8 bars, last at bar 64 | Limits turnover and end-of-window churn |
| Holdings | top 4, score > 0.3 | Selectivity: weak names stay in cash |
| Per-symbol cap | 24.5% | Just under the replay's 25% max-weight rule |
| Regime exposure | 10%–100% | Median 12h universe return scales total invested weight |
| Stop-loss | −7% vs average cost | Checked every bar, independent of rebalance timing |
| Hysteresis | 0.12 total weight drift | Skips rebalances too small to beat trading costs |
| Min order | max(min notional, 0.4% of equity) | Avoids dust orders |

## Protocol & guardrails

The bot reads newline-delimited JSON on stdin (`hello`, then one
`batch` per bar) and writes one `reply` line per batch with its orders.
Sells are emitted before buys and buys are sized against cash on hand,
because sell proceeds only settle on the next bar; an underfunded target
is retried on the following bar. If nothing clears the score bar late in
the window and fewer than 8 trades have filled, it takes a small position
in the two strongest names so the minimum-trades guardrail is met.
Iteration is sorted everywhere, so output order never depends on dict
ordering.
