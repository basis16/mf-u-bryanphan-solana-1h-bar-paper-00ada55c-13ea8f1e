#!/usr/bin/env python3
"""Volatility-scaled cross-sectional momentum for hourly Solana bars.

Pure standard library. Speaks agent-fun/bars-replay/v1 on stdin/stdout:
one JSON reply per batch, deterministic (no clock, no randomness, no I/O
beyond the protocol lines).

Strategy (few parameters, chosen for robustness on the dev window rather
than peak backtest score):
  * Every 12 traded bars, rank the universe by 12h momentum divided by
    24h realized volatility (log-return stdev, floored).
  * Hold the top 3 whose 12h momentum clears +1.0%, inverse-vol weighted,
    targeting 75% gross exposure with a 24%-of-equity cap per symbol
    (the harness cap is 25%). This sibling entry runs a lower gate and
    lower exposure than its companion: it deploys more often, smaller.
  * If nothing clears the gate, hold the same top 3 at a reduced 20%
    exposure instead of sitting in cash: the guardrail needs >= 8 trades
    in a 72h final window even when the market goes nowhere, and a small
    basket keeps some upside if the window rallies.
  * Guardrails: 2% cash reserve, $50 minimum rebalance step (fees are
    10 bps + 5 bps slippage + pool impact, so churn is expensive), and a
    hard halt that flattens everything if equity falls 12% below the
    starting capital (final-window max drawdown limit is 25%).
Orders use string-typed notional_quote_units / qty, as the protocol
requires u64 decimal strings.
"""

import json
import math
import sys

LOOKBACK = 12          # momentum window, hours
VOL_WINDOW = 24        # realized-vol window, hours
TOP_K = 3
REBALANCE_EVERY = 12   # traded bars between rebalances
EXPOSURE = 0.75        # gross target when the gate passes
FALLBACK_EXPOSURE = 0.20
MOMENTUM_GATE = 0.010  # minimum 12h momentum to deploy full exposure
MAX_WEIGHT = 0.24      # per-symbol cap (harness cap: 0.25)
CASH_RESERVE = 0.02
MIN_STEP_UNITS = 50_000_000  # $50 in micro-USDC; below this, don't churn
HALT_DRAWDOWN = 0.12
MAX_SLIPPAGE_BPS = 300


class Bot:
    def __init__(self, hello):
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.start_equity = int(hello["capital"]["quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.traded_bars = 0
        self.order_seq = 0
        self.halted = False

    def value_units(self, symbol, qty, price):
        s = self.symbols[symbol]
        return qty * price * 10 ** self.quote_scale // 10 ** (s["qty_scale"] + s["price_scale"])

    def scores(self):
        """symbol -> (score, vol, momentum) for symbols with enough history."""
        out = {}
        for symbol, closes in self.closes.items():
            if len(closes) < LOOKBACK + 1 or closes[-1] <= 0 or closes[-1 - LOOKBACK] <= 0:
                continue
            momentum = closes[-1] / closes[-1 - LOOKBACK] - 1.0
            window = closes[-(VOL_WINDOW + 1):]
            rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))
                    if window[i] > 0 and window[i - 1] > 0]
            if len(rets) < 4:
                continue
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
            vol = max(vol, 0.002)
            out[symbol] = (momentum / vol, vol, momentum)
        return out

    def decide(self, batch):
        for bar in batch["bars"]:
            if bar["symbol"] in self.closes:
                self.closes[bar["symbol"]].append(int(bar["c"]))
        if batch["seq"] < self.warmup:
            return []
        self.traded_bars += 1
        if (self.traded_bars - 1) % REBALANCE_EVERY != 0:
            return []

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= self.start_equity * (1.0 - HALT_DRAWDOWN):
            self.halted = True

        held = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        current = {}
        for symbol, qty in held.items():
            closes = self.closes.get(symbol) or [0]
            current[symbol] = self.value_units(symbol, qty, closes[-1])

        target = {}
        if not self.halted:
            scored = self.scores()
            ranked = sorted(scored, key=lambda s: (-scored[s][0], s))
            picks = [s for s in ranked[:TOP_K] if scored[s][2] > MOMENTUM_GATE]
            exposure = EXPOSURE
            if not picks and ranked:
                picks = ranked[:TOP_K]
                exposure = FALLBACK_EXPOSURE
            if picks:
                weights = {s: 1.0 / scored[s][1] for s in picks}
                total_w = sum(weights.values())
                for s in picks:
                    target[s] = int(min(exposure * equity * weights[s] / total_w,
                                        MAX_WEIGHT * equity))

        orders = []
        # Sells first: their proceeds never fund same-reply buys, but
        # trimming first keeps weights honest at the next open.
        for symbol in sorted(current):
            excess = current[symbol] - target.get(symbol, 0)
            if excess > MIN_STEP_UNITS and current[symbol] > 0:
                qty = held[symbol] * min(excess, current[symbol]) // current[symbol]
                if qty > 0:
                    orders.append(self.order("sell", symbol, qty))
        spendable = int(cash * (1.0 - CASH_RESERVE))
        for symbol in sorted(target):
            deficit = target[symbol] - current.get(symbol, 0)
            if deficit > MIN_STEP_UNITS and spendable > MIN_STEP_UNITS:
                spend = min(deficit, spendable)
                orders.append(self.order("buy", symbol, spend))
                spendable -= spend
        return orders[:16]

    def order(self, side, symbol, amount):
        self.order_seq += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": f"o{self.order_seq}", "symbol": symbol,
                key: str(int(amount)), "max_slippage_bps": MAX_SLIPPAGE_BPS}


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
