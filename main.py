"""Long-only cbBTC scalp-race bot for agent-fun/bars-replay/v1.

Strategy, in two layers:

Core trend position
  A slow exponential average of 1-minute closes (span 190, seeded with the
  first close so it is usable early in a short window) acts as the regime
  line. The bot buys a core position only when the close sits at least
  24 bps above that average *and* the average itself is higher than it was
  45 bars ago, i.e. price is stretched above a rising trend. It sells the
  whole position when the close falls at least 24 bps below the average or
  the position is worth 250 bps less than its cost. The wide hysteresis
  band keeps the bot out of sideways chop, where the ~26 bps round-trip
  cost would otherwise dominate, and lets it ride the multi-hour moves
  that actually clear those costs.

Activity pacing
  The race guardrails ask for at least 20 filled trades. While the core
  position is held, the bot periodically sells a small slice (about
  112 USDC, just over the 100 USDC minimum) and buys it back on the next
  bar; while flat, it occasionally buys the same small slice and sells it
  two bars later. Pacing targets roughly 26 trades early in the window
  and then slows right down, so the activity costs stay small next to the
  core position's moves.

Sizing
  The core buy spends 95% of equity, capped so its constant-product price
  impact against the latest close depth stays near 15 bps. Every order
  allows 150 bps of slippage from the latest close, far above the few
  tens of bps a fill normally moves, so orders fill rather than bounce.

Everything is deterministic: floats only through + - * / on the closes,
integers for money, no clock, no environment, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# Core trend parameters.
EMA_SPAN = 190
BAND_BPS = 24
SLOPE_LOOKBACK = 45
STOP_BPS = 250
MIN_BARS = 12

# Sizing: 95% of equity, impact cap 15 bps of pool depth (15/10000).
CORE_EQUITY_NUM = 95
CORE_EQUITY_DEN = 100
IMPACT_NUM = 15
IMPACT_DEN = 10000
MIN_CORE_Q = 150_000_000  # 150 USDC in quote units

# Activity pacing.
CHURN_Q = 112_000_000  # about 112 USDC per pacing slice
CHURN_TARGET_TRADES = 26
CHURN_SPACING = 15
CHURN_LATE_SPACING = 110
CHURN_HOLD_BARS = 2
CHURN_KEEP_Q = 160_000_000  # core value kept above the slice when pacing
MIN_NOTIONAL_Q = 100_000_000

MAX_SLIPPAGE_BPS = 150


class Bot:
    def __init__(self):
        self.ema = None
        self.ema_hist = []
        self.bar_count = 0
        self.core = False
        self.trades_done = 0
        self.last_churn_bar = -10 ** 9
        # 0 = idle, 1 = slice sold, buy it back next bar, 2 = flat slice held
        self.churn_state = 0
        self.churn_buy_bar = -1

    def on_batch(self, state, batch):
        # Count our own filled trades for pacing (harness closes start with _).
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.trades_done += 1

        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
        if bar is None:
            return []

        close = int(bar["c"])
        if self.ema is None:
            self.ema = float(close)
        else:
            self.ema += (2.0 / (EMA_SPAN + 1)) * (close - self.ema)
        self.ema_hist.append(self.ema)
        self.bar_count += 1
        i = self.bar_count

        if state.warming_up:
            return []

        dev_bps = (close / self.ema - 1.0) * 10000.0
        held = state.positions.get(SYMBOL)
        cash = state.cash

        # A pacing slice was sold last bar: buy it back while the core holds.
        if self.churn_state == 1:
            self.churn_state = 0
            if held is not None and self.core and cash >= MIN_NOTIONAL_Q:
                return [self._buy(min(CHURN_Q, cash))]

        # A flat pacing slice has been held long enough: sell it.
        if self.churn_state == 2:
            if held is not None and i - self.churn_buy_bar >= CHURN_HOLD_BARS:
                self.churn_state = 0
                self.last_churn_bar = i
                return [self._sell_all(held.qty)]
            if held is None:
                self.churn_state = 0  # the buy did not fill; retry later

        if held is not None and self.core:
            value = state.value(SYMBOL, held.qty)
            stopped = value * 10000 <= held.cost * (10000 - STOP_BPS)
            if dev_bps <= -BAND_BPS or stopped:
                self.core = False
                self.churn_state = 0
                return [self._sell_all(held.qty)]
            spacing = CHURN_SPACING if self.trades_done < CHURN_TARGET_TRADES else CHURN_LATE_SPACING
            if i - self.last_churn_bar >= spacing and value > CHURN_Q + CHURN_KEEP_Q:
                sell_qty = held.qty * CHURN_Q // value
                if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL_Q:
                    self.last_churn_bar = i
                    self.churn_state = 1
                    return [self._sell_qty(sell_qty)]
            return []

        if held is None:
            slope_ok = True
            if len(self.ema_hist) > SLOPE_LOOKBACK:
                slope_ok = self.ema_hist[-1] > self.ema_hist[-1 - SLOPE_LOOKBACK]
            if i >= MIN_BARS and dev_bps >= BAND_BPS and slope_ok:
                depth = state.depth_at(SYMBOL)
                stake = state.equity * CORE_EQUITY_NUM // CORE_EQUITY_DEN
                if depth:
                    stake = min(stake, depth[0] * IMPACT_NUM // IMPACT_DEN)
                stake = min(stake, cash)
                if stake >= MIN_CORE_Q:
                    self.core = True
                    return [self._buy(stake)]
            spacing = (CHURN_SPACING + 4) if self.trades_done < CHURN_TARGET_TRADES else CHURN_LATE_SPACING
            if i >= MIN_BARS and i - self.last_churn_bar >= spacing and cash >= CHURN_Q:
                self.last_churn_bar = i
                self.churn_state = 2
                self.churn_buy_bar = i
                return [self._buy(CHURN_Q)]
        return []

    def _buy(self, notional_q):
        return {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": int(notional_q),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell_all(self, qty):
        return self._sell_qty(qty)

    def _sell_qty(self, qty):
        return {
            "side": "sell",
            "symbol": SYMBOL,
            "qty": int(qty),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }


_bot = Bot()
makefun_bars.run(_bot.on_batch)
