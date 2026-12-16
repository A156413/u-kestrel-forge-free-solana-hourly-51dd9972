#!/usr/bin/env python3
"""Kestrel hourly sprint bot: cross-sectional momentum, cash-gated.

Protocol (agent-fun/bars-replay/v1): newline-delimited JSON on stdin.
A ``hello`` line describes the universe, scales, caps and capital;
then one ``batch`` per hourly bar carries bars, fills and the account
snapshot; each batch gets one ``reply`` echoing ``seq`` with orders.
Orders fill at the next bar's open, so positions are only ever read
from the account snapshot, never assumed.

Strategy for a 72-bar forward window over seven Solana-ecosystem
tokens, long only, no leverage, per-symbol weight under the 25% cap:

* Rank coins by volatility-normalised momentum (8h/16h/32h legs,
  longer legs weighted more) plus an EMA fast/slow trend term.
* Hold only the top names with a clearly positive score, sized by a
  tempered softmax of score, each capped at 24.5%.
* Gate total exposure by the tape: the median coin's 12h return maps
  to an invested share between 12% and 100%, and a very volatile
  tape trims exposure further.  Broad selloff => mostly cash.
* Protect each holding with a stop 6.5% under average cost and a
  trailing exit 9% under the highest close seen since entry.
* Rebalance on a fixed 6-bar clock after 12 bars of history, stop
  opening new rebalances after bar 63, skip tiny drift to save fees,
  and never fund buys with unsettled sell proceeds (retry next bar).
* If nothing ever qualifies, take a small two-name stake late so the
  eight-trade guardrail stays reachable.

Deterministic: sorted iteration everywhere, no clock, no randomness,
standard library only, no network.
"""

import json
import math
import statistics
import sys

WARM_BARS = 12          # closes needed before the first rebalance
REBALANCE_EVERY = 6     # bars between scheduled rebalances
LAST_ENTRY_BAR = 63     # no fresh rebalance opens after this bar
MAX_NAMES = 4           # basket size ceiling
SCORE_MIN = 0.35        # minimum score worth holding
CAP_PER_NAME = 0.245    # just under the harness 25% weight cap
SOFTMAX_TEMPER = 0.30   # score-to-weight sharpness (kept gentle: scores run large)
DRIFT_SKIP = 0.10       # total weight drift treated as "close enough"
COST_STOP = 0.065       # exit this far below average cost
TRAIL_STOP = 0.09       # exit this far below post-entry peak close
SLIPPAGE_BPS = 400      # max_slippage_bps on every order
DUST_SHARE = 0.004      # orders under this equity share are noise
LATE_STAKE_BAR = 40     # fallback stake timing for the trade minimum


def clamp(value, low, high):
    if value < low:
        return low
    if value > high:
        return high
    return value


def lookback_return(closes, span):
    span = min(span, len(closes) - 1)
    if span <= 0 or closes[-1 - span] <= 0:
        return 0.0
    return closes[-1] / closes[-1 - span] - 1.0


def realised_vol(closes):
    """Stdev of the last 24 hourly log returns, floored."""
    window = closes[-25:]
    steps = [
        math.log(window[i] / window[i - 1])
        for i in range(1, len(window))
        if window[i] > 0 and window[i - 1] > 0
    ]
    if len(steps) <= 2:
        return 0.01
    return max(statistics.pstdev(steps), 0.0015)


def ema(values, span):
    alpha = 2.0 / (span + 1)
    level = values[0]
    for value in values[1:]:
        level += alpha * (value - level)
    return level


class SprintBot:
    """One bars-replay session: state in, orders out."""

    def __init__(self, hello):
        self.symbols = [row["symbol"] for row in hello["symbols"]]
        self.price_scale = {r["symbol"]: r["price_scale"] for r in hello["symbols"]}
        self.qty_scale = {r["symbol"]: r["qty_scale"] for r in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.order_cap = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty units, cost units)
        self.peak_close = {}      # symbol -> highest close while held
        self.fills_seen = 0
        self.pending_target = None
        self.order_counter = 0

    # ---- state ingestion -------------------------------------------

    def ingest(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                price = int(bar["c"]) / (10 ** self.price_scale[symbol])
                self.closes[symbol].append(price)
                if symbol in self.positions:
                    self.peak_close[symbol] = max(
                        self.peak_close.get(symbol, price), price
                    )
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills_seen += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            row["symbol"]: (int(row["qty"]), int(row["cost_quote_units"]))
            for row in account["positions"]
            if int(row["qty"]) > 0
        }
        # Forget peaks for names we no longer hold.
        self.peak_close = {
            s: p for s, p in self.peak_close.items() if s in self.positions
        }
        for symbol in self.positions:
            if symbol not in self.peak_close and self.closes[symbol]:
                self.peak_close[symbol] = self.closes[symbol][-1]

    def position_value(self, symbol):
        """Mark-to-market value in quote units (0 when flat)."""
        if symbol not in self.positions or not self.closes[symbol]:
            return 0.0
        qty_units, _cost = self.positions[symbol]
        coins = qty_units / (10 ** self.qty_scale[symbol])
        return coins * self.closes[symbol][-1] * (10 ** self.quote_scale)

    def current_weights(self):
        if self.equity <= 0:
            return {s: 0.0 for s in self.symbols}
        return {s: self.position_value(s) / self.equity for s in self.symbols}

    # ---- signal -----------------------------------------------------

    def score(self, symbol):
        """Vol-normalised momentum (8/16/32h) + EMA trend confirmation."""
        closes = self.closes[symbol]
        if len(closes) < 9:
            return -999.0
        vol = realised_vol(closes)
        total = 0.0
        for span, weight in ((8, 0.35), (16, 0.65), (32, 1.0)):
            total += weight * lookback_return(closes, span) / (vol * math.sqrt(span))
        recent = closes[-32:]
        trend_gap = ema(recent, 6) / ema(recent, 18) - 1.0
        return total + 0.35 * trend_gap / vol

    def exposure_budget(self):
        """Invested share from the median coin's 12h move and tape vol.

        Flat tape invests roughly two thirds; a broad rally goes to
        fully invested; a broad slide parks almost all in cash.  If
        the median coin is swinging hard hour to hour, trim a slice.
        """
        moves, vols = [], []
        for symbol in self.symbols:
            closes = self.closes[symbol]
            if len(closes) >= 2:
                moves.append(lookback_return(closes, 12))
                vols.append(realised_vol(closes))
        if not moves:
            return 0.65
        budget = clamp(0.65 + 28.0 * statistics.median(moves), 0.12, 1.0)
        median_vol = statistics.median(vols)
        if median_vol > 0.02:  # >2%/hour typical swing: de-risk a bit
            budget *= clamp(0.02 / median_vol, 0.6, 1.0)
        return budget

    def target_weights(self, trade_bar):
        scores = {s: self.score(s) for s in self.symbols}
        ranked = sorted(self.symbols, key=lambda s: (-scores[s], s))
        budget = self.exposure_budget()
        picked = [s for s in ranked[:MAX_NAMES] if scores[s] > SCORE_MIN]
        if not picked:
            # Guardrail insurance: if the tape never offered a
            # qualifying name and the window is past halfway with too
            # few fills, hold a small stake in the two least-bad names
            # instead of forfeiting on trade count.
            if trade_bar >= LATE_STAKE_BAR and self.fills_seen < 8:
                picked = ranked[:2]
                budget = max(budget, 0.20)
            else:
                return {s: 0.0 for s in self.symbols}
        tilts = {s: math.exp(SOFTMAX_TEMPER * scores[s]) for s in picked}
        tilt_sum = sum(tilts.values())
        target = {s: 0.0 for s in self.symbols}
        for symbol in picked:
            target[symbol] = min(CAP_PER_NAME, budget * tilts[symbol] / tilt_sum)
        return target

    def stopped_names(self):
        """Held names breaching the cost stop or the trailing stop."""
        out = []
        for symbol in sorted(self.positions):
            qty_units, cost_units = self.positions[symbol]
            closes = self.closes[symbol]
            if qty_units <= 0 or not closes:
                continue
            last = closes[-1]
            if cost_units > 0:
                coins = qty_units / (10 ** self.qty_scale[symbol])
                avg_cost = (cost_units / (10 ** self.quote_scale)) / coins
                if last < avg_cost * (1.0 - COST_STOP):
                    out.append(symbol)
                    continue
            peak = self.peak_close.get(symbol, last)
            if peak > 0 and last < peak * (1.0 - TRAIL_STOP):
                out.append(symbol)
        return out

    # ---- order construction -----------------------------------------

    def next_client_id(self):
        self.order_counter += 1
        return "kestrel-%d" % self.order_counter

    def orders_for(self, target):
        """Sell-then-buy orders moving toward ``target`` weights.

        Sell proceeds settle next bar, so buys spend only cash already
        on hand; an underfunded target is reported so the caller can
        retry it next bar.  Returns ``(orders, fully_funded)``.
        """
        equity = float(self.equity)
        dust = max(float(self.min_notional), DUST_SHARE * equity)
        orders = []
        fully_funded = True

        for symbol in sorted(self.symbols):
            held = self.position_value(symbol)
            excess = held - target.get(symbol, 0.0) * equity
            if excess > dust and symbol in self.positions and held > 0:
                qty_units, _cost = self.positions[symbol]
                sell_qty = int(qty_units * excess / held)
                if sell_qty > 0:
                    orders.append({
                        "side": "sell",
                        "client_id": self.next_client_id(),
                        "symbol": symbol,
                        "qty": str(sell_qty),
                        "max_slippage_bps": SLIPPAGE_BPS,
                    })

        spendable = float(self.cash)
        for symbol in sorted(self.symbols):
            shortfall = target.get(symbol, 0.0) * equity - self.position_value(symbol)
            if shortfall <= dust:
                continue
            spend = min(shortfall, spendable)
            if spend <= dust:
                fully_funded = False
                continue
            if spend < shortfall - dust:
                fully_funded = False
            orders.append({
                "side": "buy",
                "client_id": self.next_client_id(),
                "symbol": symbol,
                "notional_quote_units": str(int(spend)),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            spendable -= spend

        return orders[: self.order_cap], fully_funded

    # ---- per-bar decision -------------------------------------------

    def decide(self, seq):
        trade_bar = seq - self.warmup
        if trade_bar < 0:
            return []

        # Stops run every bar, off the rebalance clock.
        stopped = self.stopped_names()
        if stopped:
            target = self.current_weights()
            for symbol in stopped:
                target[symbol] = 0.0
            self.pending_target = None
            orders, _funded = self.orders_for(target)
            return orders

        # Retry a target cash could not fund last bar.
        if self.pending_target is not None:
            orders, funded = self.orders_for(self.pending_target)
            if funded:
                self.pending_target = None
            return orders

        if trade_bar < WARM_BARS or trade_bar > LAST_ENTRY_BAR:
            return []
        if (trade_bar - WARM_BARS) % REBALANCE_EVERY != 0:
            return []

        target = self.target_weights(trade_bar)
        current = self.current_weights()
        drift = sum(abs(target[s] - current[s]) for s in self.symbols)
        holds_only_targets = all(
            current[s] < 0.01 or target[s] > 0.0 for s in self.symbols
        )
        if drift < DRIFT_SKIP and holds_only_targets:
            return []  # already close enough; save the fees

        orders, funded = self.orders_for(target)
        if orders and not funded:
            self.pending_target = target
        return orders


def main():
    bot = None
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = SprintBot(message)
        elif kind == "batch" and bot is not None:
            bot.ingest(message)
            reply = {
                "type": "reply",
                "seq": message["seq"],
                "orders": bot.decide(int(message["seq"])),
            }
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
