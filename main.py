#!/usr/bin/env python3
"""Selective cross-sectional momentum bot for agent-fun/bars-replay/v1.

Strategy (72 hourly bars, long-only, 25% max weight per symbol):
  * Wait 12 bars to build history, then rebalance every 8 bars.
  * Score each symbol by volatility-normalised momentum over 6/12/24h
    plus a fast/slow EMA trend term.
  * Hold only the top-4 symbols whose score clears a positive bar,
    weighted by a softmax of score (capped at 24.5% each).
  * Scale total exposure by the market regime: the median 12h return
    across the universe maps to 10%..100% invested, so a broad
    downtrend parks most capital in cash while a broad uptrend is
    fully invested in the strongest names.
  * A -7% stop versus average cost is checked every bar.
  * If nothing qualifies late in the window and fewer than 8 trades
    have filled, take a small position in the two strongest names so
    the minimum-trades guardrail is met.
  * Sell proceeds cannot fund buys in the same reply, so an
    unfinished target portfolio is retried on the next bar.

Deterministic: no clock, no randomness, sorted iteration everywhere.
Standard library only; speaks the line protocol directly.
"""

import json
import math
import statistics
import sys

WARMUP_BARS = 12          # bars of history before the first decision
REBALANCE_EVERY = 8       # bars between rebalances
LAST_REBALANCE = 64       # no fresh rebalances after this trade-seq
TOP_K = 4                 # max names held from the ranking
MIN_SCORE = 0.3           # score must clear this to be held
SOFTMAX_TEMP = 0.6        # score -> weight concentration
MAX_WEIGHT = 0.245        # per-symbol cap, just under the 25% rule
HYSTERESIS = 0.12         # skip rebalance if target is this close
STOP_LOSS = 0.07          # exit a name 7% below its average cost
MAX_SLIPPAGE_BPS = 400    # accept next-open moves up to 4%
MIN_ORDER_FRAC = 0.004    # ignore orders under 0.4% of equity


def clamp(value, low, high):
    """Bound ``value`` to the closed interval [low, high]."""
    return max(low, min(high, value))


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {s: [] for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> (qty:int, cost:int)
        self.filled_trades = 0
        self.pending_target = None
        self.order_seq = 0

    # ----- state -----------------------------------------------------
    def apply_batch(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                price = int(bar["c"]) / (10 ** self.price_scale[sym])
                self.closes[sym].append(price)
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
            if int(p["qty"]) > 0
        }

    def position_value(self, sym):
        """Current value of the holding in quote units (float)."""
        if sym not in self.positions or not self.closes[sym]:
            return 0.0
        qty, _cost = self.positions[sym]
        units = qty / (10 ** self.qty_scale[sym])
        return units * self.closes[sym][-1] * (10 ** self.quote_scale)

    def current_weights(self):
        if self.equity <= 0:
            return {s: 0.0 for s in self.symbols}
        return {s: self.position_value(s) / self.equity for s in self.symbols}

    # ----- signals ---------------------------------------------------
    @staticmethod
    def _ema(values, span):
        alpha = 2.0 / (span + 1)
        out = values[0]
        for v in values[1:]:
            out = alpha * v + (1.0 - alpha) * out
        return out

    def score(self, sym):
        hist = self.closes[sym]
        if len(hist) < 7:
            return -999.0

        def ret(n):
            n = min(n, len(hist) - 1)
            return hist[-1] / hist[-1 - n] - 1.0 if n > 0 else 0.0

        log_rets = [
            math.log(hist[i] / hist[i - 1])
            for i in range(max(1, len(hist) - 24), len(hist))
            if hist[i - 1] > 0 and hist[i] > 0
        ]
        vol = statistics.pstdev(log_rets) if len(log_rets) > 2 else 0.01
        vol = max(vol, 0.0015)
        momentum = (
            0.3 * ret(6) / (vol * math.sqrt(6))
            + 0.6 * ret(12) / (vol * math.sqrt(12))
            + 1.0 * ret(24) / (vol * math.sqrt(24))
        )
        segment = hist[-30:]
        trend = (self._ema(segment, 6) / self._ema(segment, 18) - 1.0) / vol
        return momentum + 0.4 * trend

    def regime_exposure(self):
        """Map the median 12h return across the universe to exposure."""
        rets = []
        for sym in self.symbols:
            hist = self.closes[sym]
            if len(hist) >= 2:
                back = min(12, len(hist) - 1)
                rets.append(hist[-1] / hist[-1 - back] - 1.0)
        if not rets:
            return 0.65
        median_ret = statistics.median(rets)
        return clamp(0.65 + 30.0 * median_ret, 0.10, 1.0)

    def target_weights(self, trade_seq):
        scores = {s: self.score(s) for s in self.symbols}
        ranked = sorted(self.symbols, key=lambda s: (-scores[s], s))
        exposure = self.regime_exposure()
        picks = [s for s in ranked[:TOP_K] if scores[s] > MIN_SCORE]
        if not picks:
            # Guardrail fallback: guarantee the minimum trade count.
            if trade_seq >= 42 and self.filled_trades < 8:
                picks = ranked[:2]
                exposure = max(exposure, 0.20)
            else:
                return {s: 0.0 for s in self.symbols}
        raw = {s: math.exp(SOFTMAX_TEMP * scores[s]) for s in picks}
        total = sum(raw.values())
        target = {s: 0.0 for s in self.symbols}
        for sym in picks:
            target[sym] = min(MAX_WEIGHT, exposure * raw[sym] / total)
        return target

    def stopped_out(self):
        """Symbols trading STOP_LOSS below their average cost."""
        out = []
        for sym in sorted(self.positions):
            qty, cost = self.positions[sym]
            if qty <= 0 or cost <= 0 or not self.closes[sym]:
                continue
            units = qty / (10 ** self.qty_scale[sym])
            avg_cost = (cost / (10 ** self.quote_scale)) / units
            if self.closes[sym][-1] < avg_cost * (1.0 - STOP_LOSS):
                out.append(sym)
        return out

    # ----- orders ----------------------------------------------------
    def _client_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def orders_toward(self, target):
        """Orders moving the portfolio toward target weights.

        Sells are emitted first; buys are limited to cash on hand
        because sell proceeds only settle next bar. Returns
        (orders, complete) where complete is False when cash ran
        short and the target should be retried next bar.
        """
        orders = []
        equity = float(self.equity)
        min_order = max(float(self.min_notional), MIN_ORDER_FRAC * equity)
        complete = True
        for sym in sorted(self.symbols):
            current = self.position_value(sym)
            desired = target.get(sym, 0.0) * equity
            if current - desired > min_order and sym in self.positions:
                qty, _cost = self.positions[sym]
                sell_qty = int(qty * (current - desired) / current)
                if sell_qty > 0:
                    orders.append({
                        "side": "sell",
                        "client_id": self._client_id(),
                        "symbol": sym,
                        "qty": str(sell_qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
        cash_left = float(self.cash)
        for sym in sorted(self.symbols):
            current = self.position_value(sym)
            desired = target.get(sym, 0.0) * equity
            need = desired - current
            if need > min_order:
                spend = min(need, cash_left)
                if spend <= min_order:
                    complete = False
                    continue
                if spend < need - min_order:
                    complete = False
                orders.append({
                    "side": "buy",
                    "client_id": self._client_id(),
                    "symbol": sym,
                    "notional_quote_units": str(int(spend)),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                cash_left -= spend
        return orders[: self.max_orders], complete

    def decide(self, seq):
        trade_seq = seq - self.warmup
        if trade_seq < 0:
            return []
        # Hourly protective stop, independent of the rebalance clock.
        stopped = self.stopped_out()
        if stopped:
            target = self.current_weights()
            for sym in stopped:
                target[sym] = 0.0
            self.pending_target = None
            orders, _done = self.orders_toward(target)
            return orders
        # Finish a target that cash could not fund last bar.
        if self.pending_target is not None:
            target = self.pending_target
            orders, complete = self.orders_toward(target)
            if complete:
                self.pending_target = None
            return orders
        if trade_seq < WARMUP_BARS or trade_seq > LAST_REBALANCE:
            return []
        if (trade_seq - WARMUP_BARS) % REBALANCE_EVERY != 0:
            return []
        target = self.target_weights(trade_seq)
        current = self.current_weights()
        drift = sum(abs(target[s] - current[s]) for s in self.symbols)
        holds_only_picks = all(
            current[s] < 0.01 or target[s] > 0.0 for s in self.symbols
        )
        if drift < HYSTERESIS and holds_only_picks:
            return []
        orders, complete = self.orders_toward(target)
        if not complete and orders:
            self.pending_target = target
        return orders


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(msg)
            orders = bot.decide(int(msg["seq"]))
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
